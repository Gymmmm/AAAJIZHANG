"""Receiving-side card gestures and dispatch acknowledgements."""
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from ..models import get_db
from . import card_messages as messages
from .card_common import (
    CARD_A_GROUP_ID, CARD_B_GROUP_ID, _active_pair, _group, _safe_answer_query, logger,
)
from .card_day import _business_window, _card_owner_gid, _card_withdraw_pending
from .card_face import _b_note_ids, _card_face_toast, _refresh_all_card_buttons
from .card_messages import ACK_REPLY_TEXT, RECEIVED_TOAST
from .card_panel import _refresh_day_lists
from .card_state import (
    is_completed as _is_completed, is_dispatched as _is_dispatched,
    is_received as _is_received, is_withdrawn as _is_withdrawn_state, mark_received,
)
from .card_store import (
    _key, _read, _write, claim_dispatch, dispatch_for_notice, recent_dispatches,
    finish_dispatch_ack, release_dispatch_ack,
)
from .card_ux import CARD_STATUS_TOAST_FALLBACK as _CARD_STATUS_TOAST_FALLBACK


RECEPTION_EMOJIS = frozenset({'❤', '👍', '👌'})
ACK_BARE_MAX_AGE = 12 * 3600


def _norm_emoji(value) -> str:
    return str(value or '').replace('\ufe0f', '')


def _added_ack_reaction(reaction_update) -> bool:
    """True if a ❤ / 👍 / 👌 emoji was newly added (removals and other emoji ignored)."""
    def emojis(items):
        return {_norm_emoji(getattr(r, 'emoji', None)) for r in (items or []) if getattr(r, 'emoji', None)}
    added = emojis(getattr(reaction_update, 'new_reaction', None)) - emojis(getattr(reaction_update, 'old_reaction', None))
    return bool(added & RECEPTION_EMOJIS)


async def _reception_blocked(db, bid, a_gid, pair_id, card) -> bool:
    """Card cannot be marked received: not arranged, already dispatched/received, closed, pending 撤卡, cut."""
    if not isinstance(card, dict) or not card.get('arranged'):
        return True
    if card.get('voided') or _is_withdrawn_state(card) or _is_completed(card):
        return True
    if _is_dispatched(card) or _is_received(card):
        return True
    if card.get('expired_cut'):
        return True
    data = card.get('data') or {}
    if data.get('pending_withdraw') or card.get('pending_withdraw'):
        return True
    try:
        if await _card_withdraw_pending(db, bid, a_gid, pair_id, card.get('_original')):
            return True
    except Exception:
        pass
    return False


async def _mark_card_received(bot, db, bid, a_gid, b_gid, pair_id, original_id) -> bool:
    """One-way, idempotent: mark the arranged card received and refresh A + B buttons only."""
    card_key = _key(bid, 'card', a_gid, original_id)
    card = await _read(db, card_key)
    if not isinstance(card, dict) or card.get('id') != pair_id:
        return False
    probe = dict(card)
    probe['_original'] = original_id
    if await _reception_blocked(db, bid, a_gid, pair_id, probe):
        # Already received but still waiting for dispatch: a repeated gesture re-applies the
        # 🟢 排卡中 buttons on A + B, so a transient button edit failure heals on retry.
        if _is_received(card) and await _reception_retryable(db, bid, a_gid, pair_id, probe):
            await _refresh_all_card_buttons(bot, a_gid, b_gid, card.get('id') or pair_id, original_id, card)
        return False
    mark_received(card, time.time())
    await _write(db, card_key, card)
    await db.commit()
    await _refresh_all_card_buttons(bot, a_gid, b_gid, card.get('id') or pair_id, original_id, card)
    try:
        await _refresh_day_lists(bot, db, bid, a_gid)
    except Exception as exc:
        logger.info('Day list refresh after reception skipped (%s)', type(exc).__name__)
    return True


async def _reception_retryable(db, bid, a_gid, pair_id, card) -> bool:
    """Received card still in 排卡中: not dispatched, closed, pending 撤卡 or cut."""
    probe = dict(card)
    probe.pop('received', None)
    if isinstance(probe.get('data'), dict):
        probe['data'] = dict(probe['data'])
        probe['data'].pop('received', None)
    return not await _reception_blocked(db, bid, a_gid, pair_id, probe)


async def _b_card_for_message(db, bid, b_gid, pair, message_id):
    """(a_gid, original_id, card) if message_id is a synced card copy in the B group, else None."""
    mapped = await _read(db, _key(bid, 'msg', b_gid, message_id))
    if not isinstance(mapped, dict) or mapped.get('id') != pair['id'] or mapped.get('peer') != pair['peer']:
        return None
    a_gid, original_id = pair['peer'], mapped.get('message')
    if original_id is None:
        return None
    card = await _read(db, _key(bid, 'card', a_gid, original_id))
    if not isinstance(card, dict) or card.get('id') != pair['id']:
        return None
    if message_id not in _b_note_ids(card):
        return None
    return a_gid, int(original_id), card


async def _chat_is_b_side(db, bid, gid, pair) -> bool:
    """B side = the peer of the group that owns the card records."""
    if gid == CARD_B_GROUP_ID:
        return True
    if gid == CARD_A_GROUP_ID:
        return False
    owner = await _card_owner_gid(db, bid, gid)
    return owner != gid and owner == pair.get('peer')


async def _dispatch_card_active(db, bid, a_gid, card_id) -> bool:
    card = await _read(db, _key(bid, 'card', a_gid, card_id))
    if not isinstance(card, dict):
        return False
    if card.get('voided') or _is_withdrawn_state(card) or _is_completed(card) or card.get('expired_cut'):
        return False
    return True


async def _ack_dispatch(db, context, b_chat_id, b_message_id) -> bool:
    """Atomically claim the dispatch (acked 0 -> 2), reply literal '1' to the B dispatch
    message, then mark it acknowledged (2 -> 1). A failed send rolls back to 0 so the
    next bare '1', reply '1' or reaction retries cleanly."""
    if not await claim_dispatch(db, b_chat_id, b_message_id):
        await db.rollback()
        return False
    await db.commit()
    try:
        await context.bot.send_message(
            chat_id=int(b_chat_id), text=ACK_REPLY_TEXT,
            reply_to_message_id=int(b_message_id), allow_sending_without_reply=True)
    except Exception as exc:
        try:
            await release_dispatch_ack(db, b_chat_id, b_message_id)
            await db.commit()
        except Exception as rb_exc:
            logger.warning('Dispatch acknowledgement rollback failed (%s)', type(rb_exc).__name__)
        logger.warning('Dispatch acknowledgement reply failed (%s)', type(exc).__name__)
        return False
    await finish_dispatch_ack(db, b_chat_id, b_message_id)
    await db.commit()
    return True


async def _ack_by_notice(db, context, a_chat_id, notice_message_id) -> bool:
    row = await dispatch_for_notice(db, a_chat_id, notice_message_id)
    if not row:
        return False
    return await _ack_dispatch(db, context, row[0], row[1])


async def _ack_latest(db, context, a_chat_id) -> bool:
    """Bare '1': most recent un-acked dispatch in this chat, current business day and last 12h, card active."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    start, _ = _business_window(now)
    floor = max(start.astimezone(timezone.utc), now - timedelta(seconds=ACK_BARE_MAX_AGE))
    floor_s = floor.strftime('%Y-%m-%d %H:%M:%S')
    rows = await recent_dispatches(db, a_chat_id, floor_s)
    pair = await _active_pair(db, context.bot.id, a_chat_id)
    if not pair:
        return False
    for b_chat_id, b_message_id, card_id in rows:
        if str(b_chat_id) != str(pair['peer']):
            continue
        if not await _dispatch_card_active(db, context.bot.id, a_chat_id, card_id):
            continue
        return await _ack_dispatch(db, context, b_chat_id, b_message_id)
    return False


async def handle_dispatch_ack_text(update, context):
    """A-side '1' (bare, or replying to a 派单通知) -> reply '1' under the B dispatch message. Never relays text."""
    return  # Disabled: A-side '1' confirmation is no longer relayed to B.
    from telegram.ext import ApplicationHandlerStop
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type not in ('group', 'supergroup'):
        return
    if (msg.text or '').strip() != '1':
        return
    user = update.effective_user
    if user is not None and user.is_bot:
        return
    gid, bid = chat.id, context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or await _chat_is_b_side(db, bid, gid, pair):
            return
        replied = getattr(msg, 'reply_to_message', None)
        if replied is not None:
            matched = await _ack_by_notice(db, context, gid, replied.message_id)
        else:
            matched = await _ack_latest(db, context, gid)
    if matched:
        raise ApplicationHandlerStop


async def handle_message_reaction(update, context):
    """Reactions: B-side ❤/👍/👌 on a synced card marks it received; A-side reactions do nothing."""
    mr = getattr(update, 'message_reaction', None)
    if mr is None or not mr.chat or mr.chat.type not in ('group', 'supergroup'):
        return
    user = getattr(mr, 'user', None)
    if user is not None and getattr(user, 'is_bot', False):
        return
    if not _added_ack_reaction(mr):
        return
    gid, bid, mid = mr.chat.id, context.bot.id, mr.message_id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return
        if await _chat_is_b_side(db, bid, gid, pair):
            found = await _b_card_for_message(db, bid, gid, pair, mid)
            if not found:
                return
            a_gid, original_id, _card = found
            await _mark_card_received(context.bot, db, bid, a_gid, gid, pair['id'], original_id)
            return
        # A-side reaction on 派单通知 no longer echoes '1' to B (confirmation not needed).
        return


async def show_card_note(update, context):
    """Accept an eligible card on the receiving side, otherwise show its current status."""
    query = update.callback_query
    if not query or not query.data:
        return
    if not _group(update):
        return await _safe_answer_query(query, messages.GROUP_ONLY, show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, _CARD_STATUS_TOAST_FALLBACK)
    gid, bid = update.effective_chat.id, context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, _CARD_STATUS_TOAST_FALLBACK)
        # Receiving side clicking an unreceived arranged card marks it as taken (one-way, silent).
        if await _chat_is_b_side(db, bid, gid, pair):
            if await _mark_card_received(context.bot, db, bid, pair['peer'], gid, pair['id'], original_id):
                return await _safe_answer_query(query, RECEIVED_TOAST, show_alert=False)
        toast = await _card_face_toast(db, bid, gid, pair, original_id)
    await _safe_answer_query(query, toast, show_alert=False)


async def recover_dispatch_acks() -> int:
    """Startup: release acknowledgement sends interrupted by a restart (acked 2 -> 0)."""
    from .card_store import reset_stale_dispatch_acks
    try:
        async with asynccontextmanager(get_db)() as db:
            released = await reset_stale_dispatch_acks(db, all_sending=True)
            await db.commit()
    except Exception as exc:
        logger.warning('Dispatch acknowledgement recovery skipped (%s)', type(exc).__name__)
        return 0
    if released:
        logger.info('Released %d interrupted dispatch acknowledgement(s)', released)
    return released
