"""Draft confirmation, cancellation, voiding and archive-only actions."""
import json
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from . import card_messages as messages
from ..models import get_db
from .card_archive import _archive_card, _has_active_same_name_bank
from .card_buttons import _paika_cancel_keyboard, arranging_keyboard
from .card_common import (
    CARD_PENDING_TTL,
    _active_pair,
    _callback_guard,
    _group,
    _safe_answer_query,
    logger,
)
from .card_face import (
    _arrange_confirm_keyboard,
    _arrange_retry_keyboard,
    _b_note_keyboard,
    _card_keyboard,
    _card_text,
    _set_query_markup,
    _void_confirm_keyboard,
    _voided_card_keyboard,
)
from .card_fields import _bank_from_branch, _save_id_photo
from .card_messages import DUPLICATE_ACTIVE_TEXT, IN_FLIGHT_TEXT
from .card_panel import _refresh_day_lists
from .card_state import mark_arranged, mark_voided
from .card_store import _clear_amount_edits, _key, _read, _write, config_rows
from .card_ux import ARRANGE_NOTICE_TEXT, STATE_CHANGED_TOAST
from .operator import is_operator


_ARRANGING_INFLIGHT = set()   # (gid, original_id) of draft cards being confirmed


async def arrange_card_prompt(update, context):
    """[💳 立即排卡] on draft master card: show in-place [✅ 确认排卡][❌ 取消]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, messages.GROUP_ONLY, show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, messages.OPERATOR_ONLY, show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, messages.ARRANGE_DISABLED, show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not card or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, messages.LINK_EXPIRED, show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
        if card.get('voided'):
            return await _safe_answer_query(query, messages.ALREADY_VOIDED, show_alert=True)
    await _set_query_markup(query, _arrange_confirm_keyboard(pair_id, original_id))
    await _safe_answer_query(query)


async def arrange_card_cancel(update, context):
    """[❌ 取消] on draft master card arrange confirmation: restore draft buttons."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
    gid, bid = update.effective_chat.id, context.bot.id
    async with asynccontextmanager(get_db)() as db:
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or card.get('arranged') or card.get('voided'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
        markup = _card_keyboard(
            pair_id, original_id, arranged=False, data=card.get('data'),
            record_only=bool(card.get('record_only')),
        )
    await _set_query_markup(query, markup)
    await _safe_answer_query(query, messages.CANCELLED)


async def void_card_prompt(update, context):
    """[作废重录] on draft master card: show [✅ 确认作废][❌ 取消]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, messages.GROUP_ONLY, show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, messages.OPERATOR_ONLY, show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or card.get('arranged') or card.get('voided'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
    await _set_query_markup(query, _void_confirm_keyboard(pair_id, original_id))
    await _safe_answer_query(query)


async def confirm_void_card(update, context):
    """[✅ 确认作废] on draft master card: mark voided, set [🚫 已作废], reply prompt."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, messages.OPERATOR_ONLY, show_alert=True)
        key = _key(bid, 'card', gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict) or card.get('arranged'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
        mark_voided(card)
        await _write(db, key, card)
        await _clear_amount_edits(db, bid, gid, original_id)
        # Reopen collection so the next card info / photo / amount is picked up right away.
        pair = await _active_pair(db, bid, gid)
        if pair and pair['id'] == pair_id:
            await _write(db, _key(bid, 'card_pending', gid, uid), {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
        await db.commit()
    await _set_query_markup(query, _voided_card_keyboard(card.get('data') or {}))
    try:
        await context.bot.send_message(
            chat_id=gid, text='请重新发送图片和资料',
            reply_to_message_id=query.message.message_id, allow_sending_without_reply=True,
            reply_markup=_paika_cancel_keyboard(),
        )
    except TelegramError:
        pass
    await _safe_answer_query(query, messages.VOIDED)


async def cancel_void_card(update, context):
    """[❌ 取消] on draft master card void confirmation: restore draft buttons."""
    await arrange_card_cancel(update, context)


async def arrange_card(update, context):
    """Confirm arrange: briefly show [⌛ 排卡中], sync to B, update button & send plain receipt."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, messages.GROUP_ONLY, show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, messages.OPERATOR_ONLY, show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, messages.ARRANGE_DISABLED, show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not card or card['notice'] != query.message.message_id:
            return await _safe_answer_query(query, messages.LINK_EXPIRED, show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, messages.ARRANGING)
        if card.get('voided'):
            return await _safe_answer_query(query, messages.ALREADY_VOIDED, show_alert=True)
        if card.get('cancelled'):
            return await _safe_answer_query(query, messages.ARRANGE_CANCELLED, show_alert=True)
        if await _has_active_same_name_bank(db, bid, gid, card.get('data') or {}):
            return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
        flight = (gid, original_id)
        if flight in _ARRANGING_INFLIGHT:
            return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
        _ARRANGING_INFLIGHT.add(flight)
        try:
            await _arrange_card_locked(query, context, db, gid, bid, pair, pair_id, original_id, card)
        finally:
            _ARRANGING_INFLIGHT.discard(flight)


async def _arrange_card_locked(query, context, db, gid, bid, pair, pair_id, original_id, card):
    draft_markup = _card_keyboard(
        pair_id, original_id, arranged=False, data=card.get('data'),
        record_only=bool(card.get('record_only')),
    )
    b_sent = False
    committed = False
    try:
        # Show transient ⌛ 排卡中 (never ⏳) while syncing to B
        await _set_query_markup(query, arranging_keyboard(pair_id, original_id))
        note_text = _card_text(card['data'], arranged=True, b_group=True)
        note_markup = _b_note_keyboard(pair_id, original_id, card['data'])
        file_id = card.get('photo_file_id')
        note = None
        note_media = None
        if file_id:
            try:
                if card.get('photo_type') == 'document':
                    note = await context.bot.send_document(
                        chat_id=pair['peer'], document=file_id, caption=note_text, reply_markup=note_markup)
                    note_media = 'document'
                else:
                    note = await context.bot.send_photo(
                        chat_id=pair['peer'], photo=file_id, caption=note_text, reply_markup=note_markup)
                    note_media = 'photo'
            except Exception as exc:
                note = None
                logger.warning('Card photo send to B group failed while arranging (%s: %s); falling back to plain text',
                               type(exc).__name__, exc)
        if note is None:
            try:
                note = await context.bot.send_message(
                    chat_id=pair['peer'], text=note_text, reply_markup=note_markup,
                )
            except TelegramError:
                await _set_query_markup(query, _arrange_retry_keyboard(pair_id, original_id))
                return await _safe_answer_query(query, messages.ARRANGE_FAILED, show_alert=True)
        b_sent = True
        mark_arranged(card, note.message_id, note_media, time.time())
        try:
            await _write(db, _key(bid, 'msg', gid, original_id),
                         {'id': pair['id'], 'peer': pair['peer'], 'message': note.message_id})
            await _write(db, _key(bid, 'msg', pair['peer'], note.message_id),
                         {'id': pair['id'], 'peer': gid, 'message': original_id})
            await _clear_amount_edits(db, bid, gid, original_id)
            await _write(db, _key(bid, 'card', gid, original_id), card)
            await db.commit()
            committed = True
        except Exception:
            # B already has the card: never leave A stuck on ⌛ 排卡中, and never offer a
            # retry that would send B a duplicate. Show the arranged buttons instead.
            logger.exception('Arrange DB write failed after B-group send (gid=%s original=%s b_msg=%s)',
                             gid, original_id, note.message_id)
            try:
                await db.rollback()
            except Exception:
                pass
            try:
                await _set_query_markup(
                    query, _card_keyboard(pair_id, original_id, arranged=True, data=card['data']))
            except Exception:
                logger.exception('Arrange fallback markup failed (gid=%s original=%s)', gid, original_id)
            return await _safe_answer_query(query, messages.ARRANGED)
        await _set_query_markup(
            query, _card_keyboard(pair_id, original_id, arranged=True, data=card['data']))
        await _refresh_day_lists(context.bot, db, bid, gid)
        await _safe_answer_query(query, messages.ARRANGED)
    except Exception:
        logger.exception('Arrange failed unexpectedly (gid=%s original=%s b_sent=%s committed=%s)',
                         gid, original_id, b_sent, committed)
        try:
            if b_sent:
                # B already received the card: show arranged buttons, never the draft/retry buttons.
                await _set_query_markup(
                    query, _card_keyboard(pair_id, original_id, arranged=True, data=card['data']))
            else:
                await _set_query_markup(query, draft_markup)
        except Exception:
            pass
        try:
            await _safe_answer_query(query, messages.ARRANGING if b_sent else messages.ARRANGE_FAILED, show_alert=not b_sent)
        except Exception:
            pass


ARRANGE_NOTICE_HTML = ARRANGE_NOTICE_TEXT


async def _send_arrange_notice(bot, gid, notice_id):
    """Tier 5 plain-text A-group receipt under the master card right after B-group sync succeeds."""
    if not notice_id:
        return None
    try:
        return await bot.send_message(
            chat_id=gid, text=ARRANGE_NOTICE_TEXT,
            reply_to_message_id=notice_id, allow_sending_without_reply=True)
    except TelegramError:
        return None


async def _find_card_by_notice(db, bid, gid, notice_id):
    """Locate the card record whose notice message carries the clicked button."""
    prefix = _key(bid, 'card', gid) + ':'
    rows = await config_rows(db, prefix)
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(card, dict) and card.get('notice') == notice_id:
            return row.key, card
    return None, None


async def cancel_card(update, context):
    """取消排卡: drop an unarranged card's buttons; nothing is sent to the peer group."""
    query = update.callback_query
    if not query or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, messages.GROUP_ONLY, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, messages.OPERATOR_ONLY, show_alert=True)
        key, card = await _find_card_by_notice(db, bid, gid, query.message.message_id)
        if not card:
            return await _safe_answer_query(query, messages.LINK_EXPIRED, show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, messages.CANNOT_CANCEL, show_alert=True)
        if not card.get('cancelled'):
            card['cancelled'] = True
            await _write(db, key, card)
            await db.commit()
        await _set_query_markup(query, None)
        await _safe_answer_query(query, messages.ARRANGE_CANCELLED)


async def record_card_only(update, context):
    """仅录入: archive the card without arranging or syncing to B group."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        try:
            _, pair_id, original_id = query.data.split(':')
            original_id = int(original_id)
        except (ValueError, AttributeError):
            return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, messages.ARRANGE_DISABLED, show_alert=True)
        key = _key(bid, 'card', gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, messages.LINK_EXPIRED, show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, messages.ARRANGING, show_alert=True)
        if card.get('voided'):
            return await _safe_answer_query(query, messages.ALREADY_VOIDED, show_alert=True)
        data = dict(card.get('data') or {})
        if not data.get('银行'):
            data['银行'] = _bank_from_branch(data.get('开户行'))
            card['data'] = data
        if not card.get('record_only'):
            card['record_only'] = True
            await _write(db, key, card)
            if card.get('photo_file_id'):
                await _save_id_photo(db, bid, data, card.get('photo_file_id'), card.get('photo_type'))
            await _clear_amount_edits(db, bid, gid, original_id)
            await db.commit()
            await _archive_card(db, bid, gid, data, {
                'photo_file_id': card.get('photo_file_id'), 'photo_type': card.get('photo_type')})
        await _set_query_markup(
            query,
            _card_keyboard(pair_id, original_id, arranged=False, data=data, record_only=True),
        )
        await _safe_answer_query(query, messages.SAVED)
