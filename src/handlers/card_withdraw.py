"""Withdrawal requests, stop confirmations, reminders and final receipts."""
import secrets
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from . import card_messages as messages
from ..models import get_db
from .card_actions import (
    _day_callback_card,
    _day_origin_panel,
    _day_page_of,
    _day_prompt,
    _day_show,
)
from .card_buttons import (
    _withdraw_a_receipt_keyboard,
    _withdraw_retry_keyboard,
    _withdraw_stage_keyboard,
    withdrawn_keyboard,
)
from .card_common import (
    _active_pair,
    _callback_guard,
    _group,
    _is_b_group,
    _safe_answer_query,
    logger,
)
from .card_day import _arranged_today
from .card_face import (
    _b_note_ids,
    _b_note_keyboard,
    _card_keyboard,
    _edit_card_by_id,
    _edit_query_card,
    _refresh_all_card_buttons,
    _set_markup_by_id,
    _set_query_markup,
    _withdraw_confirm_keyboard,
)
from .card_messages import A_GROUP_ONLY_TEXT, WITHDRAW_SEND_FAILED_TEXT
from .card_panel import (
    _day_entries,
    _day_entry_of,
    _day_item_from_card,
    _day_lists_key,
    _day_set_view,
    _refresh_day_lists,
)
from .card_reminders import (
    _cancel_withdraw_reminder,
    _card_summary_line,
    _schedule_withdraw_reminder,
)
from .card_state import (
    STATUS_WITHDRAW_PENDING,
    is_closed as _is_closed,
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
    mark_withdrawn,
    set_pending_withdraw,
)
from .card_store import _key, _read, _write
from .card_ux import (
    HTML,
    STATE_CHANGED_TOAST,
    WITHDRAWN_REMARK,
    WITHDRAW_SENT_HTML,
    WITHDRAW_SENT_TEXT,
    card_ident_line as _card_ident_line,
    h as _h,
    withdraw_done_html as _withdraw_done_html,
    withdraw_notice_html as _withdraw_notice_html,
    withdraw_sent_html as _withdraw_sent_html,
)


# Legacy sync_message and sync_card_reply permanently retired for strict isolation.


WITHDRAW_NUDGE_COOLDOWN = 60  # seconds between manual [🔔 再次提醒] nudges per card


async def _set_card_pending_withdraw(db, bot, bid, gid, original_id, pending: bool):
    """Flag the card record and refresh only the bottom buttons of the A card and B copies."""
    key = _key(bid, 'card', gid, original_id)
    card = await _read(db, key)
    if not isinstance(card, dict):
        return
    set_pending_withdraw(card, pending)
    data = card['data']
    await _write(db, key, card)
    await db.commit()
    pair_id = card.get('id')
    b_gid = card.get('peer')
    w = _is_withdrawn_state(card)
    c = _is_completed(card)
    d = _is_dispatched(card)
    pw = bool(pending and not w and not c)
    if card.get('notice') and pair_id:
        await _set_markup_by_id(
            bot, gid, card['notice'],
            _card_keyboard(pair_id, original_id, arranged=bool(card.get('arranged')),
                           data=data, withdrawn=w, completed=c, dispatched=d,
                           expired=bool(card.get('expired_cut'))))
    if b_gid and pair_id:
        markup = _b_note_keyboard(pair_id, original_id, data, withdrawn=w, completed=c, dispatched=d,
                                  pending_withdraw=pw, expired=bool(card.get('expired_cut')))
        for mid in _b_note_ids(card):
            await _set_markup_by_id(bot, b_gid, mid, markup)


async def _edit_withdraw_notice(bot, chat_id, message_id, text, markup, query=None):
    """Edit a withdrawal notice in place (text + buttons). Never deletes it.

    The clicked notice is edited through the callback query when available; the
    buttons are then set explicitly so the notice always ends on the right state.
    """
    if not message_id:
        return
    try:
        if query is not None and hasattr(query, 'edit_message_text'):
            await query.edit_message_text(text, parse_mode=HTML, reply_markup=markup)
        else:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                        parse_mode=HTML, reply_markup=markup)
    except TelegramError as exc:
        if 'not modified' not in str(exc).lower():
            logger.info('Withdraw notice text edit %s skipped (%s)', message_id, type(exc).__name__)
    await _set_markup_by_id(bot, chat_id, message_id, markup)


async def _send_pause(context, gid, original_id, expected_pair=None, source_notice=None):
    """Send only a stop notice, never copy the linked content."""
    bid = context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or (expected_pair is not None and expected_pair != pair['id']):
            return WITHDRAW_SEND_FAILED_TEXT, False
        mapped = await _read(db, _key(bid, 'msg', gid, original_id))
        if not mapped or mapped['id'] != pair['id'] or mapped['peer'] != pair['peer']:
            return WITHDRAW_SEND_FAILED_TEXT, False
        index = _key(bid, 'pause_source', pair['id'], gid, original_id)
        previous = await _read(db, index)
        if previous:
            old = await _read(db, _key(bid, 'pause', previous))
            if old:
                return ('已收到撤卡确认' if old['confirmed'] else '撤卡通知已发送，等待撤卡确认'), True
        card = await _read(db, _key(bid, 'card', gid, original_id))
        card_gid, card_oid = gid, original_id
        if not isinstance(card, dict):
            card = await _read(db, _key(bid, 'card', pair['peer'], mapped['message']))
            card_gid, card_oid = pair['peer'], mapped['message']
        dispatched = _is_dispatched(card) if isinstance(card, dict) else False
        summary = _card_summary_line(card) if isinstance(card, dict) else ''
        ident = secrets.token_hex(12)
        keyboard = _withdraw_stage_keyboard(ident, dispatched=dispatched)
        # Send first: on failure nothing is written, so the card keeps its original status.
        try:
            notice = await context.bot.send_message(
                chat_id=pair['peer'], text=_withdraw_notice_html(summary, dispatched=dispatched), parse_mode=HTML,
                reply_to_message_id=mapped['message'], allow_sending_without_reply=False,
                reply_markup=keyboard)
        except TelegramError:
            return WITHDRAW_SEND_FAILED_TEXT, False
        now = time.time()
        await _write(db, _key(bid, 'pause', ident), {
            'pair': pair['id'], 'pair_id': pair['id'], 'source': gid, 'original': original_id,
            'peer': pair['peer'], 'notice': notice.message_id, 'confirmed': False,
            'source_notice': source_notice,
            'b_chat_id': pair['peer'], 'b_msg_id': mapped['message'],
            'requested_at': now, 'last_reminded_at': now,
            'remind_count': 0, 'reminder_msg_ids': [],
            'dispatched': dispatched, 'card_summary': summary,
            'card_gid': card_gid, 'card_original': card_oid})
        await _write(db, index, ident)
        await db.commit()
        if isinstance(card, dict) and card.get('arranged'):
            try:
                await _set_card_pending_withdraw(db, context.bot, bid, card_gid, card_oid, True)
            except Exception as exc:
                logger.warning('Pending withdraw button refresh failed (%s): %s', type(exc).__name__, exc)
        _schedule_withdraw_reminder(context.bot, bid, ident)
        return '🛑 撤卡通知已发送，等待确认；原消息未删除', True


async def _send_pause_request(context, gid, original_id, expected_pair=None, source_notice=None,
                              pending_correction=False, correction_uid=None, notify_a=True):
    """Send the withdrawal confirmation notice to the peer group (deduplicated).

    Returns (status_text, sent, state) where state is 'sent', 'pending', 'confirmed' or 'failed'.
    """
    bid = context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or (expected_pair is not None and expected_pair != pair['id']):
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        mapped = await _read(db, _key(bid, 'msg', gid, original_id))
        if not mapped or mapped['id'] != pair['id'] or mapped['peer'] != pair['peer']:
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        index = _key(bid, 'pause_source', pair['id'], gid, original_id)
        previous = await _read(db, index)
        if previous:
            old_key = _key(bid, 'pause', previous)
            old = await _read(db, old_key)
            if old:
                if old.get('confirmed'):
                    return '该卡已确认撤卡', True, 'confirmed'
                if pending_correction and not old.get('pending_correction'):
                    old['pending_correction'] = True
                    if correction_uid:
                        old['correction_uid'] = correction_uid
                    await _write(db, old_key, old)
                    await db.commit()
                _schedule_withdraw_reminder(context.bot, bid, previous)
                return '撤卡通知已发送，等待确认撤卡', True, 'pending'
        card = await _read(db, _key(bid, 'card', gid, original_id))
        dispatched = _is_dispatched(card)
        summary = _card_summary_line(card)
        notice_html = _withdraw_notice_html(summary, dispatched=dispatched)
        ident = secrets.token_hex(12)
        keyboard = _withdraw_stage_keyboard(ident, dispatched=dispatched)
        # Send the notice FIRST; only a delivered notice commits 🛑 撤卡待确认.
        try:
            notice = await context.bot.send_message(
                chat_id=pair['peer'], text=notice_html, parse_mode=HTML,
                reply_to_message_id=mapped['message'], allow_sending_without_reply=False,
                reply_markup=keyboard)
        except TelegramError as exc:
            logger.warning('Withdrawal notice send failed (%s); card keeps its original status',
                           type(exc).__name__)
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        if notice is None or not getattr(notice, 'message_id', None):
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        reply_to = card.get('notice') if isinstance(card, dict) and card.get('notice') else original_id
        now = time.time()
        await _write(db, _key(bid, 'pause', ident), {
            'pair': pair['id'], 'pair_id': pair['id'],
            'source': gid, 'original': original_id,
            'peer': pair['peer'], 'notice': notice.message_id, 'confirmed': False,
            'source_notice': source_notice,
            'a_chat_id': gid, 'a_msg_id': reply_to,
            'b_chat_id': pair['peer'], 'b_msg_id': mapped['message'],
            'requested_at': now, 'last_reminded_at': now,
            'remind_count': 0, 'reminder_msg_ids': [],
            'dispatched': dispatched,
            'card_summary': summary,
            'card_gid': gid, 'card_original': original_id,
            'pending_correction': bool(pending_correction),
            'correction_uid': correction_uid,
        })
        await _write(db, index, ident)
        await db.commit()
        if isinstance(card, dict) and card.get('arranged'):
            try:
                await _set_card_pending_withdraw(db, context.bot, bid, gid, original_id, True)
            except Exception as exc:
                logger.warning('Pending withdraw button refresh failed (%s): %s', type(exc).__name__, exc)
        if notify_a:
            # Tell the requesting side under its master card (card body untouched).
            a_receipt_html = _withdraw_sent_html(dispatched=dispatched)
            a_receipt_kb = _withdraw_a_receipt_keyboard(pair['id'], original_id)
            a_notice = None
            try:
                a_notice = await context.bot.send_message(
                    chat_id=gid, text=a_receipt_html, parse_mode=HTML,
                    reply_to_message_id=reply_to, allow_sending_without_reply=True,
                    reply_markup=a_receipt_kb)
            except TelegramError:
                try:
                    fallback_html = _withdraw_sent_html(
                        dispatched=dispatched,
                        fallback_ident=_card_ident_line((card or {}).get('data') or {}),
                    )
                    a_notice = await context.bot.send_message(
                        chat_id=gid, text=fallback_html, parse_mode=HTML,
                        reply_markup=a_receipt_kb)
                except TelegramError:
                    a_notice = None
            if a_notice is not None and getattr(a_notice, 'message_id', None):
                req = await _read(db, _key(bid, 'pause', ident))
                if isinstance(req, dict):
                    req['a_notice'] = a_notice.message_id
                    await _write(db, _key(bid, 'pause', ident), req)
                    await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
        _schedule_withdraw_reminder(context.bot, bid, ident)
        return WITHDRAW_SENT_TEXT, True, 'sent'


async def request_pause(update, context):
    if not _group(update):
        return
    gid = update.effective_chat.id
    if _is_b_group(gid):
        return await update.effective_message.reply_text(A_GROUP_ONLY_TEXT)
    msg = update.effective_message
    original = msg.reply_to_message
    if not original:
        return await msg.reply_text(messages.WITHDRAW_REPLY)
    status, sent = await _send_pause(context, gid, original.message_id)
    if not sent:
        markup = None
        async with asynccontextmanager(get_db)() as db:
            pair = await _active_pair(db, context.bot.id, gid)
            card = await _read(db, _key(context.bot.id, 'card', gid, original.message_id))
        if pair and isinstance(card, dict) and card.get('arranged'):
            markup = _withdraw_retry_keyboard(pair['id'], original.message_id)
        return await msg.reply_text(status, reply_markup=markup)
    await msg.reply_text(status)


async def request_pause_button(update, context):
    """Stop button for an already linked message; no dispatch or ledger actions."""
    query = update.callback_query
    if not query:
        return
    if (not _group(update) or not query.message or not query.data
            or getattr(getattr(query.message, 'from_user', None), 'id', None) != context.bot.id):
        return await _safe_answer_query(query, messages.MEMBER_ONLY, show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_LINK, show_alert=True)
    gid = update.effective_chat.id
    try:
        member = await context.bot.get_chat_member(gid, update.effective_user.id)
    except TelegramError:
        return await _safe_answer_query(query, messages.UNKNOWN_MEMBER, show_alert=True)
    if member.status not in ('member', 'administrator', 'creator') and not (
            member.status == 'restricted' and getattr(member, 'is_member', False)):
        return await _safe_answer_query(query, messages.MEMBER_ONLY, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        card = await _read(db, _key(context.bot.id, 'card', gid, original_id))
    if (isinstance(card, dict) and card.get('arranged')
            and card.get('notice') == query.message.message_id):
        if card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'):
            return await _safe_answer_query(query, WITHDRAWN_REMARK, show_alert=True)
        await _set_query_markup(query, _withdraw_confirm_keyboard(pair_id, original_id))
        return await _safe_answer_query(query, messages.CONFIRM_WITHDRAW)
    status, sent = await _send_pause(context, gid, original_id, expected_pair=pair_id,
                                     source_notice=query.message.message_id)
    await _safe_answer_query(query, status, show_alert=not sent)
    if sent:
        try:
            await _edit_query_card(query, status)
        except TelegramError:
            pass


async def _deliver_withdraw_feedback(bot, request, feedback, reply_to, *,
                                     fallback_text=None, parse_mode=HTML) -> bool:
    """Deliver the "🔴 已撤卡" receipt reliably.

    1) reply under the master card (allow_sending_without_reply=True);
    2) if that fails for ANY Telegram error (reply target deleted/invalid, etc.),
       send fallback_text (with card ident) without reply_to_message_id;
    3) if a new message is refused, fall back to editing the original receipt notice.
    """
    chat_id = request['source']
    plain_text = fallback_text or feedback
    extra = {'parse_mode': parse_mode} if parse_mode else {}
    if reply_to:
        try:
            await bot.send_message(
                chat_id=chat_id, text=feedback,
                reply_to_message_id=reply_to, allow_sending_without_reply=True, **extra)
            return True
        except TelegramError as exc:
            logger.warning('Withdraw receipt reply failed (%s: %s); retrying without reply',
                           type(exc).__name__, exc)
    try:
        await bot.send_message(chat_id=chat_id, text=plain_text, **extra)
        return True
    except TelegramError as exc:
        logger.warning('Withdraw receipt plain send failed (%s: %s)', type(exc).__name__, exc)
    a_notice = request.get('a_notice')
    if a_notice:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=a_notice, text=plain_text, **extra)
            return True
        except TelegramError as exc:
            if 'not modified' in str(exc).lower():
                return True
            logger.warning('Withdraw receipt edit of notice %s failed (%s: %s)',
                           a_notice, type(exc).__name__, exc)
    return False


async def follow_pause(update, context):
    """[🟡 已跟进，请稍等] on a dispatched withdrawal notice: record progress, move the SAME
    notice to stage 2 [🔴 已拉住，确认撤卡], and tell the requesting side briefly."""
    query = update.callback_query
    if not query:
        return
    if not _group(update) or not query.message or not query.data:
        return await _safe_answer_query(query, messages.PEER_ONLY, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    ident = query.data.removeprefix('yamfollow:')
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pause', ident)
        request = await _read(db, key)
        pair = await _active_pair(db, bid, gid)
        valid_msgs = {request.get('notice')} | set(request.get('reminder_msg_ids') or []) if isinstance(request, dict) else set()
        if (not request or not pair or request['peer'] != gid
                or query.message.message_id not in valid_msgs
                or request['pair'] != pair['id'] or request['source'] != pair['peer']):
            return await _safe_answer_query(query, messages.EXPIRED_WITHDRAW, show_alert=True)
        if request.get('confirmed'):
            _cancel_withdraw_reminder(bid, ident)
            await _set_query_markup(query, withdrawn_keyboard())
            return await _safe_answer_query(query, messages.WITHDRAWN)
        try:
            member = await context.bot.get_chat_member(gid, uid)
        except TelegramError:
            return await _safe_answer_query(query, messages.FOLLOW_NOT_RECORDED, show_alert=True)
        if member.status not in ('member', 'administrator', 'creator') and not (
                member.status == 'restricted' and getattr(member, 'is_member', False)):
            return await _safe_answer_query(query, messages.CONFIRM_MEMBER_ONLY, show_alert=True)
        card = await _read(db, _key(bid, 'card', request['source'], request['original']))
        dispatched = bool(request.get('dispatched') or _is_dispatched(card))
        summary = request.get('card_summary') or _card_summary_line(card)
        already = bool(request.get('followed_up'))
        _cancel_withdraw_reminder(bid, ident)
        if not already:
            request['followed_up'] = True
            request['followed_up_at'] = time.time()
            request['followed_up_by'] = uid
            request['dispatched'] = dispatched
            await _write(db, key, request)
            await db.commit()
        stage2 = _withdraw_stage_keyboard(ident, dispatched=True, followed_up=True)
        stage2_text = _withdraw_notice_html(summary, dispatched=True, followed_up=True)
        targets = [request.get('notice')] + [m for m in (request.get('reminder_msg_ids') or [])
                                             if m != request.get('notice')]
        for mid in targets:
            clicked = query if mid == query.message.message_id else None
            await _edit_withdraw_notice(context.bot, gid, mid, stage2_text, stage2, query=clicked)
        await _safe_answer_query(query, '已确认跟进，拉停后请确认撤卡' if not already else '已确认跟进')
        if not already:
            src_card = card if isinstance(card, dict) else {}
            reply_to = src_card.get('notice') or request.get('a_msg_id') or request['original']
            a_follow_html = _withdraw_sent_html(dispatched=True, followed_up=True)
            a_follow_kb = _withdraw_a_receipt_keyboard(request['pair'], request['original'])
            edited_a = False
            if request.get('a_notice'):
                try:
                    await context.bot.edit_message_text(
                        chat_id=request['source'], message_id=request['a_notice'],
                        text=a_follow_html, parse_mode=HTML, reply_markup=a_follow_kb)
                    edited_a = True
                except TelegramError as exc:
                    if 'not modified' in str(exc).lower():
                        edited_a = True
            if not edited_a:
                try:
                    sent_a = await context.bot.send_message(
                        chat_id=request['source'], text=a_follow_html, parse_mode=HTML,
                        reply_to_message_id=reply_to, allow_sending_without_reply=True,
                        reply_markup=a_follow_kb)
                    if sent_a is not None and getattr(sent_a, 'message_id', None):
                        request['a_notice'] = sent_a.message_id
                        await _write(db, key, request)
                        await db.commit()
                except TelegramError:
                    try:
                        fallback_a = _withdraw_sent_html(
                            dispatched=True, followed_up=True,
                            fallback_ident=_card_ident_line(src_card.get('data') or {}),
                        )
                        await context.bot.send_message(
                            chat_id=request['source'], text=fallback_a, parse_mode=HTML,
                            reply_markup=a_follow_kb)
                    except TelegramError as exc:
                        logger.warning('Follow-up progress notice failed (%s)', type(exc).__name__)
        try:
            await _refresh_day_lists(context.bot, db, bid, request['source'])
        except Exception as exc:
            logger.warning('当日排卡 refresh after follow-up failed (%s): %s', type(exc).__name__, exc)


async def confirm_pause(update, context):
    """Report a human's explicit stop confirmation back to the requesting group."""
    query = update.callback_query
    if not query:
        return
    if not _group(update) or not query.message or not query.data:
        return await _safe_answer_query(query, messages.PEER_ONLY, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    ident = query.data.removeprefix('yampause:')
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pause', ident)
        request = await _read(db, key)
        pair = await _active_pair(db, bid, gid)
        valid_msgs = {request.get('notice')} | set(request.get('reminder_msg_ids') or []) if isinstance(request, dict) else set()
        if (not request or not pair or request['peer'] != gid
                or query.message.message_id not in valid_msgs
                or request['pair'] != pair['id'] or request['source'] != pair['peer']):
            return await _safe_answer_query(query, messages.EXPIRED_WITHDRAW, show_alert=True)
        done_markup = withdrawn_keyboard()
        if request['confirmed']:
            _cancel_withdraw_reminder(bid, ident)
            await _set_query_markup(query, done_markup)
            return await _safe_answer_query(query, messages.WITHDRAWN)
        try:
            member = await context.bot.get_chat_member(gid, uid)
        except TelegramError:
            return await _safe_answer_query(query, messages.NOT_CONFIRMED, show_alert=True)
        if member.status not in ('member', 'administrator', 'creator') and not (
                member.status == 'restricted' and getattr(member, 'is_member', False)):
            return await _safe_answer_query(query, messages.CONFIRM_MEMBER_ONLY, show_alert=True)
        src_card = await _read(db, _key(bid, 'card', request['source'], request['original']))
        cdata = (src_card.get('data') or {}) if isinstance(src_card, dict) else {}
        feedback = _withdraw_done_html()
        fallback_feedback = _withdraw_done_html(fallback_ident=_card_ident_line(cdata))
        reply_to = (src_card.get('notice') if isinstance(src_card, dict) and src_card.get('notice')
                    else request['original'])
        if not await _deliver_withdraw_feedback(
            context.bot, request, feedback, reply_to,
            fallback_text=fallback_feedback, parse_mode=HTML,
        ):
            logger.error('Withdraw confirmation %s could not be delivered to A group %s', ident, request['source'])
            return await _safe_answer_query(query, messages.FEEDBACK_FAILED, show_alert=True)
        _cancel_withdraw_reminder(bid, ident)
        now_ts = time.time()
        request['confirmed'] = True
        request['confirmed_by'] = uid
        request['confirmed_at'] = now_ts
        await _write(db, key, request)
        # Atomic save: persist withdrawal confirmation AND card withdrawn state in ONE commit.
        withdrawn_target = await _stage_card_withdrawn(db, bid, request, pair, now_ts)
        await db.commit()
        await _safe_answer_query(query, messages.WITHDRAWN)
        # Both request and card state are committed atomically; now refresh UI copies safely.
        withdrawn_card = bool(withdrawn_target)
        if withdrawn_target:
            a_gid, b_gid, pair_id, orig_id, wcard = withdrawn_target
            try:
                await _refresh_all_card_buttons(context.bot, a_gid, b_gid, pair_id, orig_id, wcard)
            except Exception as exc:
                logger.warning('Withdraw card refresh failed (%s): %s', type(exc).__name__, exc)
        if not withdrawn_card and request.get('source_notice') and not isinstance(src_card, dict):
            try:
                await _edit_card_by_id(context.bot, request['source'], request['source_notice'], feedback)
            except Exception:
                pass
        # Clear the stale [🔔 再次提醒] button on the original requesting-side receipt if present.
        if request.get('a_notice'):
            await _set_markup_by_id(context.bot, request['source'], request['a_notice'], None)
        # Update ALL stored withdrawal notices in place to 🔴 已撤卡 (never deleted).
        done_text = _withdraw_done_html()
        for mid in valid_msgs:
            if mid:
                try:
                    clicked = query if mid == query.message.message_id else None
                    await _edit_withdraw_notice(context.bot, gid, mid, done_text, done_markup, query=clicked)
                except Exception as exc:
                    logger.warning('Withdraw reminder refresh %s failed (%s): %s',
                                   mid, type(exc).__name__, exc)
        try:
            await _refresh_day_lists(context.bot, db, bid, request['source'])
        except Exception as exc:
            logger.warning('当日排卡 refresh after withdraw failed (%s): %s', type(exc).__name__, exc)


async def _withdraw_target(db, bid, request):
    """Resolve the original card for a request made on either copy."""
    source, original, peer = request['source'], request['original'], request['peer']
    a_gid, original_id = source, original
    key = _key(bid, 'card', source, original)
    card = await _read(db, key)
    if not isinstance(card, dict):
        mapped = await _read(db, _key(bid, 'msg', source, original))
        if not mapped or mapped.get('peer') != peer:
            return None
        a_gid, original_id = peer, mapped.get('message')
        key = _key(bid, 'card', a_gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict):
            return None
    if not card.get('arranged'):
        return None
    b_gid = card.get('peer') or (peer if a_gid == source else source)
    return a_gid, b_gid, original_id, key, card


async def _stage_card_withdrawn(db, bid, request, pair, closed_at=None):
    """Stage card withdrawn=True & pending_withdraw=False in the caller's DB transaction (no commit)."""
    target = await _withdraw_target(db, bid, request)
    if target is None:
        return None
    a_gid, b_gid, original_id, key, card = target
    mark_withdrawn(card, closed_at if closed_at is not None else time.time())
    await _write(db, key, card)
    pair_id = card.get('id') or pair['id']
    return (a_gid, b_gid, pair_id, original_id, card)


async def _mark_card_withdrawn(db, bot, bid, request, pair):
    """After withdrawal confirmation, mark card withdrawn and refresh both card buttons."""
    target = await _withdraw_target(db, bid, request)
    if target is None:
        return False
    a_gid, b_gid, original_id, key, card = target
    mark_withdrawn(card, time.time(), clear_pending=False)
    await _write(db, key, card)
    await db.commit()
    pair_id = card.get('id') or pair['id']
    await _refresh_all_card_buttons(bot, a_gid, b_gid, pair_id, original_id, card)
    await _refresh_day_lists(bot, db, bid, a_gid)
    return True


async def _withdraw_card_callback(update, context, confirm: bool):
    """A-group 确认撤卡 / 取消 on the anti-misclick prompt."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update) or getattr(getattr(query.message, 'from_user', None), 'id', None) != context.bot.id:
        return await _safe_answer_query(query, messages.MEMBER_ONLY, show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    if _is_b_group(gid):
        return await _safe_answer_query(query, A_GROUP_ONLY_TEXT, show_alert=True)
    try:
        member = await context.bot.get_chat_member(gid, uid)
    except TelegramError:
        return await _safe_answer_query(query, messages.UNKNOWN_MEMBER, show_alert=True)
    if member.status not in ('member', 'administrator', 'creator') and not (
            member.status == 'restricted' and getattr(member, 'is_member', False)):
        return await _safe_answer_query(query, messages.MEMBER_ONLY, show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_CARD, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, messages.ARRANGE_DISABLED, show_alert=True)
        key = _key(bid, 'card', gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, messages.LINK_EXPIRED, show_alert=True)
        if not card.get('arranged'):
            return await _safe_answer_query(query, messages.NOT_ARRANGED, show_alert=True)
        if card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'):
            return await _safe_answer_query(query, WITHDRAWN_REMARK)
        if not confirm:
            await _set_query_markup(
                query, _card_keyboard(pair_id, original_id, arranged=True, data=card.get('data') or {}))
            return await _safe_answer_query(query, messages.WITHDRAW_CANCELLED)
        arranged_markup = _card_keyboard(pair_id, original_id, arranged=True, data=card.get('data') or {})
    # Restore the master card buttons; the card stays active until withdrawal is confirmed.
    await _set_query_markup(query, arranged_markup)
    status, sent, state = await _send_pause_request(context, gid, original_id, expected_pair=pair_id,
                                                    source_notice=query.message.message_id)
    if not sent:
        try:
            await context.bot.send_message(
                chat_id=gid, text=WITHDRAW_SEND_FAILED_TEXT,
                reply_to_message_id=query.message.message_id, allow_sending_without_reply=True,
                reply_markup=_withdraw_retry_keyboard(pair_id, original_id))
        except TelegramError:
            pass
    await _safe_answer_query(query, status, show_alert=True)


async def confirm_withdraw_card(update, context):
    await _withdraw_card_callback(update, context, True)


async def cancel_withdraw_card(update, context):
    await _withdraw_card_callback(update, context, False)


async def day_withdraw_prompt(update, context):
    """⛔️撤卡 on a 当日排卡 message: show 确认撤卡？ / [确认撤卡] [取消]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_closed(card):
            _, _, items = await _arranged_today(db, bid, gid)
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        if any(i['original'] == original_id and i.get('pending_withdraw') for i in items) \
                and await _day_origin_panel(db, bid, gid, query.message.message_id):
            return await _safe_answer_query(query, messages.PENDING_WITHDRAW, show_alert=True)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'wd')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, messages.CONFIRM_WITHDRAW)


async def _day_withdraw_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        panel = (not confirm) and await _day_origin_panel(db, bid, gid, query.message.message_id)
        withdrawn = bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))
        if not confirm or withdrawn:
            _, _, items = await _arranged_today(db, bid, gid)
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                            'panel' if panel else 'list', original_id, card)
            await db.commit()
            await _refresh_day_lists(context.bot, db, bid, gid)
    if not confirm:
        return await _safe_answer_query(query, messages.CANCELLED)
    if withdrawn or _is_completed(card):
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    # Ask the other side to confirm; withdrawal only completes after that confirmation.
    status, sent, state = await _send_pause_request(context, gid, original_id, expected_pair=pair['id'])
    if not sent:
        # Keep the card in its original status and offer a one-tap retry.
        async with asynccontextmanager(get_db)() as db:
            await _day_set_view(db, bid, gid, query.message.message_id, 'panel',
                                original=original_id, origin='panel')
            await db.commit()
        try:
            await query.edit_message_text(
                f'<b>{WITHDRAW_SEND_FAILED_TEXT}</b>', parse_mode=HTML,
                reply_markup=_withdraw_retry_keyboard(pair['id'], original_id))
        except TelegramError:
            pass
        return await _safe_answer_query(query, WITHDRAW_SEND_FAILED_TEXT, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, WITHDRAW_SENT_TEXT if sent else status, show_alert=not sent)


async def retry_withdraw(update, context):
    pass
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
            return await _safe_answer_query(query, WITHDRAW_SEND_FAILED_TEXT, show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or not card.get('arranged'):
            return await _safe_answer_query(query, messages.LINK_EXPIRED, show_alert=True)
        if _is_closed(card):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    status, sent, state = await _send_pause_request(context, gid, original_id, expected_pair=pair_id)
    if not sent:
        try:
            await query.edit_message_text(
                f'<b>{WITHDRAW_SEND_FAILED_TEXT}</b>', parse_mode=HTML,
                reply_markup=_withdraw_retry_keyboard(pair_id, original_id))
        except TelegramError:
            pass
        return await _safe_answer_query(query, WITHDRAW_SEND_FAILED_TEXT, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
        if _day_entry_of(entries, query.message.message_id) is not None:
            _, _, items = await _arranged_today(db, bid, gid)
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
        else:
            try:
                await query.edit_message_text(WITHDRAW_SENT_HTML, parse_mode=HTML)
            except TelegramError:
                pass
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, WITHDRAW_SENT_TEXT)


async def confirm_day_withdraw(update, context):
    await _day_withdraw_decide(update, context, True)


async def cancel_day_withdraw(update, context):
    await _day_withdraw_decide(update, context, False)


def _withdraw_nudge_text(card, dispatched: bool, *, fallback_ident: str = '') -> str:
    if dispatched:
        title, body = '拉停提醒', '该卡已派单，请尽快核实能否拉停'
    else:
        title, body = '撤卡提醒', '请尽快确认撤卡'
    ident = str(fallback_ident or '').strip()
    text = f'<b>{title}</b>\n\n<blockquote>{body}</blockquote>'
    if ident:
        text += f'\n{_h(ident)}'
    return text


async def day_remind_withdraw(update, context):
    """[🔔 再催一次] in 🛑 撤卡待确认 panel: send a new reminder replying to the original
    withdrawal notice (never deleting it), with a 60s per-card cooldown."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        if item.get('status') != STATUS_WITHDRAW_PENDING:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        ident = await _read(db, _key(bid, 'pause_source', pair['id'], gid, original_id))
        if not ident:
            return await _safe_answer_query(query, messages.NO_WITHDRAW, show_alert=True)
        key = _key(bid, 'pause', ident)
        req = await _read(db, key)
        if not isinstance(req, dict) or req.get('confirmed'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        now = time.time()
        last = float(req.get('last_nudged_at') or 0)
        if last and now - last < WITHDRAW_NUDGE_COOLDOWN:
            return await _safe_answer_query(query, messages.REMIND_COOLDOWN)
        dispatched = bool(req.get('dispatched') or _is_dispatched(card))
        followed = bool(req.get('followed_up'))
        text = _withdraw_nudge_text(card, dispatched)
        markup = _withdraw_stage_keyboard(ident, dispatched=dispatched, followed_up=followed)
        peer = req.get('peer')
        sent = None
        notice_id = req.get('notice')
        if notice_id:
            try:
                sent = await context.bot.send_message(
                    chat_id=peer, text=text, parse_mode=HTML, reply_to_message_id=notice_id,
                    allow_sending_without_reply=False, reply_markup=markup)
            except TelegramError:
                sent = None
        if sent is None:
            fallback_text = _withdraw_nudge_text(
                card, dispatched, fallback_ident=_card_ident_line((card or {}).get('data') or {}))
            try:
                sent = await context.bot.send_message(
                    chat_id=peer, text=fallback_text, parse_mode=HTML, reply_markup=markup)
            except TelegramError:
                return await _safe_answer_query(query, messages.REMIND_FAILED, show_alert=True)
        req['last_nudged_at'] = now
        req['remind_count'] = int(req.get('remind_count') or 0) + 1
        ids_ = list(req.get('reminder_msg_ids') or [])
        if getattr(sent, 'message_id', None):
            ids_.append(sent.message_id)
        req['reminder_msg_ids'] = ids_[-200:]
        await _write(db, key, req)
        await db.commit()
    _schedule_withdraw_reminder(context.bot, bid, ident)
    await _safe_answer_query(query, messages.REMINDED)
