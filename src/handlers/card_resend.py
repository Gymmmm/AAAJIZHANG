"""Resend within the current round and maintain copy IDs."""
from contextlib import asynccontextmanager
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from ..models import get_db
from .card_common import (
    _active_pair,
    _callback_guard,
    _is_withdrawn,
    _key,
    _read,
    _safe_answer_query,
    _write,
    logger,
)
from .card_face import (
    _b_note_ids,
    _b_note_keyboard,
    _card_keyboard,
    _card_text,
    _set_query_markup,
)
from .card_state import (
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
)


def _resend_confirm_keyboard(pair_id, msg_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认重发', callback_data=f'yamcardresendok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('取消', callback_data=f'yamcardresendno:{pair_id}:{msg_id}'),
    ]])


async def _send_b_card_copy(bot, pair, card, pair_id, original_id):
    """Send the immutable 4-line card (with its ID photo) to B, using the latest remark buttons."""
    note_text = _card_text(card.get('data') or {}, arranged=True, b_group=True)
    note_markup = _b_note_keyboard(
        pair_id, original_id, card.get('data') or {},
        withdrawn=_is_withdrawn_state(card),
        completed=_is_completed(card),
        dispatched=_is_dispatched(card),
    )
    file_id = card.get('photo_file_id')
    note = None
    note_media = None
    if file_id:
        try:
            if card.get('photo_type') == 'document':
                note = await bot.send_document(
                    chat_id=pair['peer'], document=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'document'
            else:
                note = await bot.send_photo(
                    chat_id=pair['peer'], photo=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'photo'
        except Exception as exc:
            note = None
            logger.warning('Card photo resend to B group failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if note is None:
        try:
            note = await bot.send_message(
                chat_id=pair['peer'], text=note_text, reply_markup=note_markup)
            note_media = None
        except TelegramError:
            return None, None
    return note, note_media


async def _resend_card_context(update, context, db):
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        await _safe_answer_query(query, '卡片无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
        await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        return None
    if _is_withdrawn(card):
        await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        return None
    if not card.get('arranged'):
        await _safe_answer_query(query, '该卡片未排', show_alert=True)
        return None
    return gid, bid, uid, pair, original_id, card


async def resend_card_prompt(update, context):
    """🔁重发 on an arranged A-group master card: switch buttons to a light confirmation."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _resend_card_context(update, context, db)
        if not got:
            return
        _, _, _, pair, original_id, _ = got
        await _set_query_markup(query, _resend_confirm_keyboard(pair['id'], original_id))
    await _safe_answer_query(query, '确认重发卡片？')


async def cancel_resend_card(update, context):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _resend_card_context(update, context, db)
        if not got:
            return
        _, _, _, pair, original_id, card = got
        await _set_query_markup(query, _card_keyboard(
            pair['id'], original_id, arranged=True, data=card.get('data') or {}))
    await _safe_answer_query(query, '已取消')


async def confirm_resend_card(update, context):
    """Resend the arranged card to B, keeping every earlier B copy and its reverse mapping."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _resend_card_context(update, context, db)
        if not got:
            return
        gid, bid, _, pair, original_id, card = got
        note, note_media = await _send_b_card_copy(context.bot, pair, card, pair['id'], original_id)
        restore = _card_keyboard(pair['id'], original_id, arranged=True, data=card.get('data') or {})
        if note is None or getattr(note, 'message_id', None) is None:
            await _set_query_markup(query, restore)
            return await _safe_answer_query(query, '重发失败', show_alert=True)
        await _record_b_resend(db, bid, gid, pair, original_id, card, note, note_media)
        await _set_query_markup(query, restore)
    await _safe_answer_query(query, '已重发卡片')


async def _record_b_resend(db, bid, gid, pair, original_id, card, note, note_media):
    """Point the card at the new B copy while keeping every earlier B id and reverse mapping."""
    notes = _b_note_ids(card)
    if note.message_id not in notes:
        notes.append(note.message_id)
    card['notes'] = notes
    card['note'] = note.message_id
    card['note_media'] = note_media
    await _write(db, _key(bid, 'msg', gid, original_id),
                 {'id': pair['id'], 'peer': pair['peer'], 'message': note.message_id})
    await _write(db, _key(bid, 'msg', pair['peer'], note.message_id),
                 {'id': pair['id'], 'peer': gid, 'message': original_id})
    await _write(db, _key(bid, 'card', gid, original_id), card)
    await db.commit()
