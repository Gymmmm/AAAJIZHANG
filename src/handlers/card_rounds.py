"""Manual completion and starting a fresh round from a closed card."""
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from . import card_messages as messages
from ..models import get_db
from .card_actions import (
    _REARRANGE_INFLIGHT,
    _day_callback_card,
    _day_page_of,
    _day_pair_guard,
    _day_show,
)
from .card_archive import _has_active_same_name_bank
from .card_common import _safe_answer_query, logger
from .card_day import _arranged_today, _card_withdraw_pending
from .card_face import (
    _b_note_keyboard,
    _card_keyboard,
    _card_text,
    _refresh_all_card_buttons,
    _set_markup_by_id,
)
from .card_fields import _name_bank_key
from .card_messages import (
    DUPLICATE_ACTIVE_TEXT,
    IN_FLIGHT_TEXT,
    WITHDRAW_COMPLETE_BLOCKED_TOAST,
)
from .card_panel import (
    _clamp_page,
    _day_confirm_view,
    _day_from_panel,
    _day_item_from_card,
    _day_panel_keyboard,
    _day_panel_text,
    _day_set_view,
    _day_view_of,
    _refresh_day_lists,
    _split_day_items,
)
from .card_state import (
    STATUS_ARRANGED,
    STATUS_COMPLETED,
    STATUS_DISPATCHED,
    STATUS_WITHDRAWN,
    STATUS_WITHDRAW_PENDING,
    is_completed as _is_completed,
    is_withdrawn as _is_withdrawn_state,
    mark_completed,
)
from .card_store import _key, _write
from .card_ux import HTML, STATE_CHANGED_TOAST


async def day_complete_prompt(update, context):
    """[🟣 完结] on an online card panel: show confirmation. Strictly blocked when 🛑 撤卡待确认."""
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
        is_pw = (item.get('status') == STATUS_WITHDRAW_PENDING or item.get('pending_withdraw')
                 or await _card_withdraw_pending(db, bid, gid, pair['id'], original_id))
        if is_pw:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, WITHDRAW_COMPLETE_BLOCKED_TOAST, show_alert=True)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        origin = 'panel' if _day_from_panel(entry) else 'list'
        text, markup = _day_confirm_view(pair['id'], original_id, item, 'done')
        await _day_set_view(db, bid, gid, query.message.message_id, 'confirm',
                            original=original_id, origin=origin, kind='done', page=page)
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def _day_complete_decide(update, context, confirm: bool):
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
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        cancel_target = 'panel' if entry.get('origin') == 'panel' else 'list'
        if not confirm:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, cancel_target, original_id, card)
            await db.commit()
            return await _safe_answer_query(query, messages.CANCELLED)
        # Strict backend iron rule: NEVER allow 完结 while 撤卡待确认 (including cross-day stale buttons)!
        is_pw = (item.get('status') == STATUS_WITHDRAW_PENDING or item.get('pending_withdraw')
                 or await _card_withdraw_pending(db, bid, gid, pair['id'], original_id))
        if is_pw:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, cancel_target, original_id, card)
            await db.commit()
            return await _safe_answer_query(query, WITHDRAW_COMPLETE_BLOCKED_TOAST, show_alert=True)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        mark_completed(card, time.time())
        await _write(db, _key(bid, 'card', gid, original_id), card)
        await db.commit()
        b_gid = card.get('peer') or pair['peer']
        await _refresh_all_card_buttons(context.bot, gid, b_gid, card.get('id') or pair['id'], original_id, card)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    # No extra receipt message in A group (per spec).
    await _safe_answer_query(query, messages.COMPLETED)


async def confirm_day_complete(update, context):
    await _day_complete_decide(update, context, True)


async def cancel_day_complete(update, context):
    await _day_complete_decide(update, context, False)


async def day_finished_list(update, context):
    """[📁 已结束] button / pagination: show today's finished (🟣 已完结 / 🔴 已撤卡) list in-place."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        parts = query.data.split(':')
        pair_id, page = parts[1], int(parts[2])
    except (ValueError, IndexError, AttributeError):
        return await _safe_answer_query(query, messages.INVALID_LIST, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        if pair['id'] != pair_id:
            return await _safe_answer_query(query, messages.ARRANGE_DISABLED, show_alert=True)
        start, end, items = await _arranged_today(db, bid, gid)
        page = _clamp_page(page, items)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
        await db.commit()
    await _safe_answer_query(query)


async def open_day_finished_card(update, context):
    """Tap a card row inside 📁 已结束: show closed card panel with [📤 重新排卡]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
        await db.commit()
    await _safe_answer_query(query)


async def day_rearrange_prompt(update, context):
    """[📤 重新排卡] on a closed card panel: show in-place confirmation."""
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
        if item.get('status') not in (STATUS_COMPLETED, STATUS_WITHDRAWN):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        text, markup = _day_confirm_view(pair['id'], original_id, item, 'rearr')
        await _day_set_view(db, bid, gid, query.message.message_id, 'confirm',
                            original=original_id, origin='finpanel', kind='rearr', page=entry.get('page') or 0)
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def _day_rearrange_decide(update, context, confirm: bool):
    """Confirm or cancel [📤 重新排卡]: creates a brand-new A master card + B copy; old card stays closed."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        _, finished = _split_day_items(items)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        fpage = _clamp_page(entry.get('page') or 0, finished)
        item = _day_item_from_card(card, original_id, items)
        if not confirm:
            await _day_set_view(db, bid, gid, query.message.message_id, 'finpanel',
                                original=original_id, origin='finpanel', page=fpage)
            await db.commit()
            try:
                await query.edit_message_text(
                    _day_panel_text(item),
                    reply_markup=_day_panel_keyboard(pair['id'], original_id, item, from_finished=True, fin_page=fpage),
                    parse_mode=HTML,
                )
            except TelegramError:
                pass
            return await _safe_answer_query(query, messages.CANCELLED)
        old_data = card.get('data') or {}
        if await _has_active_same_name_bank(db, bid, gid, old_data):
            return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
        flight = (gid, _name_bank_key(old_data) or f'#{original_id}')
        if flight in _REARRANGE_INFLIGHT:
            return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
        _REARRANGE_INFLIGHT.add(flight)
        try:
            return await _day_rearrange_locked(
                query, context, db, gid, bid, pair, original_id, card, old_data)
        finally:
            _REARRANGE_INFLIGHT.discard(flight)


async def _day_rearrange_locked(query, context, db, gid, bid, pair, original_id, card, old_data):
    # Re-check inside the lock: a previous tap may have just created the new online card.
    if await _has_active_same_name_bank(db, bid, gid, old_data):
        return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
    # The old card must still be closed.
    if not (_is_completed(card) or _is_withdrawn_state(card)):
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    try:
        return await _day_rearrange_send(query, context, db, gid, bid, pair, original_id, card, old_data)
    except Exception:
        logger.exception('Re-arrange failed unexpectedly (gid=%s original=%s)', gid, original_id)
        try:
            await _safe_answer_query(query, messages.REARRANGE_FAILED, show_alert=True)
        except Exception:
            pass


async def _day_rearrange_send(query, context, db, gid, bid, pair, original_id, card, old_data):
    # Prepare fresh data (clear closed/dispatched/priority flags on the new card)
    new_data = {k: old_data[k] for k in ('姓名', '银行', '卡号', '开户行', '金额', '备注') if k in old_data}
    card_text = _card_text(new_data, arranged=True)
    file_id = card.get('photo_file_id')
    photo_type = card.get('photo_type') or 'photo'
    # Send new A master card first
    a_msg = None
    a_media = None
    if file_id:
        try:
            if photo_type == 'document':
                a_msg = await context.bot.send_document(chat_id=gid, document=file_id, caption=card_text)
                a_media = 'document'
            else:
                a_msg = await context.bot.send_photo(chat_id=gid, photo=file_id, caption=card_text)
                a_media = 'photo'
        except Exception as exc:
            a_msg = None
            logger.warning('Re-arrange photo send to A group failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if a_msg is None:
        try:
            a_msg = await context.bot.send_message(chat_id=gid, text=card_text)
        except TelegramError:
            return await _safe_answer_query(query, messages.REARRANGE_FAILED, show_alert=True)
    new_oid = a_msg.message_id
    b_markup = _b_note_keyboard(pair['id'], new_oid, new_data)
    b_msg = None
    b_media = None
    if file_id:
        try:
            if photo_type == 'document':
                b_msg = await context.bot.send_document(
                    chat_id=pair['peer'], document=file_id, caption=card_text, reply_markup=b_markup)
                b_media = 'document'
            else:
                b_msg = await context.bot.send_photo(
                    chat_id=pair['peer'], photo=file_id, caption=card_text, reply_markup=b_markup)
                b_media = 'photo'
        except Exception as exc:
            b_msg = None
            logger.warning('Re-arrange photo send to B group failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if b_msg is None:
        try:
            b_msg = await context.bot.send_message(chat_id=pair['peer'], text=card_text, reply_markup=b_markup)
        except TelegramError:
            # Remove the just-sent A master card so no orphan card without a B copy remains.
            try:
                await context.bot.delete_message(chat_id=gid, message_id=new_oid)
            except TelegramError:
                try:
                    await _set_markup_by_id(context.bot, gid, new_oid, None)
                except Exception:
                    pass
            return await _safe_answer_query(query, messages.ARRANGE_FAILED, show_alert=True)
    a_markup = _card_keyboard(pair['id'], new_oid, arranged=True, data=new_data)
    await _set_markup_by_id(context.bot, gid, new_oid, a_markup)
    await _write(db, _key(bid, 'msg', gid, new_oid),
                 {'id': pair['id'], 'peer': pair['peer'], 'message': b_msg.message_id})
    await _write(db, _key(bid, 'msg', pair['peer'], b_msg.message_id),
                 {'id': pair['id'], 'peer': gid, 'message': new_oid})
    new_card = {
        'id': pair['id'],
        'peer': pair['peer'],
        'notice': new_oid,
        'notice_media': a_media,
        'data': new_data,
        'arranged': True,
        'arranged_at': time.time(),
        'note': b_msg.message_id,
        'notes': [b_msg.message_id],
        'note_media': b_media,
        'photo_file_id': file_id,
        'photo_type': photo_type,
    }
    try:
        await _write(db, _key(bid, 'card', gid, new_oid), new_card)
        await db.commit()
    except Exception:
        logger.exception('Re-arrange DB write failed after A/B send (gid=%s new=%s)', gid, new_oid)
        try:
            await db.rollback()
        except Exception:
            pass
    _, _, items = await _arranged_today(db, bid, gid)
    await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
    await db.commit()
    await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, messages.ARRANGED)


async def confirm_day_rearrange(update, context):
    await _day_rearrange_decide(update, context, True)


async def cancel_day_rearrange(update, context):
    await _day_rearrange_decide(update, context, False)
