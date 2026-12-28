"""Master and copy rendering, inline buttons and status feedback."""
from contextlib import asynccontextmanager
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from . import card_messages as messages
from ..models import get_db
from .card_common import _active_pair, _group, _safe_answer_query, logger
from .card_day import _card_past_day_cut
from .card_fields import _card_bank, _mask_card
from .card_state import (
    STATUS_COMPLETED,
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
)
from .card_store import _key, _read
from .card_ux import (
    CARD_STATUS_TOASTS as _CARD_STATUS_TOASTS,
    CARD_STATUS_TOAST_FALLBACK as _CARD_STATUS_TOAST_FALLBACK,
    EXPIRED_CUT_TOAST as _EXPIRED_CUT_TOAST,
    card_expired_button_label as _card_expired_button_label,
    card_status_button_label as _card_status_button_label,
    card_status_button_row as _card_status_button_row,
    card_status_toast as _card_status_toast,
    h as _h,
)


def _card_text(data: dict, arranged: bool = False, b_group: bool = False) -> str:
    """Card body: always only 姓名/银行/卡号/开户行 (A and B). Never edited after creation."""
    data = data or {}
    return '\n'.join([
        f"姓名：{data.get('姓名') or '—'}",
        f"银行：{_card_bank(data) or '—'}",
        f"卡号：{data.get('卡号') or '—'}",
        f"开户行：{data.get('开户行') or '—'}",
    ])


def _remark_label(data, withdrawn=False, completed=False, dispatched=False) -> str:
    return _card_status_button_label(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched)


def _status_remark_row(labels, left_callback, right_callback=None):
    """Build one row with the single merged card-face button (status · remark). Clicking only toasts."""
    buttons = [InlineKeyboardButton(labels[0], callback_data=left_callback)]
    if len(labels) > 1:
        buttons.append(InlineKeyboardButton(labels[1], callback_data=right_callback or left_callback))
    return [buttons]


def _b_note_keyboard(pair_id, original_id, data, withdrawn=False, completed=False, dispatched=False,
                     pending_withdraw=False, voided=False, expired=False):
    '''Shared B-group card buttons: one merged status · remark button. Identical to the A master card.'''
    data = data or {}
    if expired:
        return _expired_card_keyboard(pair_id, original_id, data)
    labels = _card_status_button_row(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched,
        pending_withdraw=pending_withdraw, voided=voided or bool(data.get('voided')),
    )
    cb = f'yamcardnote:{pair_id}:{original_id}'
    return InlineKeyboardMarkup(_status_remark_row(labels, cb))


def _expired_card_keyboard(pair_id, original_id, data):
    """Card-face button after the 19:00 day cut (A master card and B copies alike)."""
    label = _card_expired_button_label(data or {})
    return InlineKeyboardMarkup(_status_remark_row([label], f'yamcardnote:{pair_id}:{original_id}'))


def _b_remark(data: dict) -> str:
    amount = str(data.get('金额') or '').strip()
    extra = str(data.get('B备注') or '').strip()
    note = str(data.get('备注') or '').strip()
    parts = [p for p in (note, amount, extra) if p]
    return ' '.join(parts) if parts else '—'


def _is_media_message(message) -> bool:
    return bool(getattr(message, 'photo', None) or getattr(message, 'document', None))


async def _edit_query_card(query, text, reply_markup=None):
    """Edit a card notice whether it is a photo/document (caption) or a text message."""
    if _is_media_message(query.message):
        return await query.edit_message_caption(caption=text, reply_markup=reply_markup)
    return await query.edit_message_text(text, reply_markup=reply_markup)


async def _edit_card_by_id(bot, chat_id, message_id, text, media=None):
    if media:
        try:
            return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text)
        except TelegramError:
            pass
    try:
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
    except TelegramError:
        if not media:
            try:
                return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text)
            except TelegramError:
                pass
    return None


def _card_keyboard(pair_id: str, msg_id: int, arranged: bool = False, amount=None, data=None,
                   withdrawn: bool = False, completed: bool = False, dispatched: bool = False,
                   record_only: bool = False, expired: bool = False):
    """A-group master card buttons. Body is immutable; all state lives in reply_markup."""
    data = dict(data or {})
    if expired and arranged:
        return _expired_card_keyboard(pair_id, msg_id, data)
    if amount is not None and '金额' not in data:
        data['金额'] = amount
    if withdrawn or data.get('withdrawn'):
        labels = _card_status_button_row(data, withdrawn=True)
        return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcarddown'))
    if completed or data.get('completed'):
        labels = _card_status_button_row(data, completed=True)
        return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcarddone'))
    if data.get('voided'):
        labels = _card_status_button_row(data, voided=True)
        return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcardvoid'))
    if not arranged:
        if record_only:
            return InlineKeyboardMarkup([[
                InlineKeyboardButton('💳 立即排卡', callback_data=f'yamcardarrprompt:{pair_id}:{msg_id}'),
            ]])
        return InlineKeyboardMarkup([
            [InlineKeyboardButton('💳 立即排卡', callback_data=f'yamcardarrprompt:{pair_id}:{msg_id}')],
            [
                InlineKeyboardButton('📑 仅录入', callback_data=f'yamcardonly:{pair_id}:{msg_id}'),
                InlineKeyboardButton('🗑 作废重录', callback_data=f'yamcardvoidprompt:{pair_id}:{msg_id}'),
            ],
        ])
    # Arranged master card: one merged status · remark button, identical to the B copy.
    labels = _card_status_button_row(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched,
        pending_withdraw=bool(data.get('pending_withdraw')),
    )
    return InlineKeyboardMarkup(_status_remark_row(labels, f'yamcardnote:{pair_id}:{msg_id}'))


def _arrange_confirm_keyboard(pair_id: str, msg_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardarr:{pair_id}:{msg_id}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardarrno:{pair_id}:{msg_id}'),
    ]])


def _arrange_retry_keyboard(pair_id: str, msg_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('⚠️ 排卡失败 · 重试', callback_data=f'yamcardarr:{pair_id}:{msg_id}'),
        InlineKeyboardButton('取消', callback_data=f'yamcardarrno:{pair_id}:{msg_id}'),
    ]])


def _void_confirm_keyboard(pair_id: str, msg_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认作废', callback_data=f'yamcardvoidok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardvoidno:{pair_id}:{msg_id}'),
    ]])


def _voided_card_keyboard(data=None):
    labels = _card_status_button_row(data or {}, voided=True)
    return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcardvoid'))


def _withdraw_confirm_keyboard(pair_id, msg_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'yamcardwdok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardwdno:{pair_id}:{msg_id}'),
    ]])


async def _set_query_markup(query, markup):
    """Change only the buttons of a card message (caption/text untouched)."""
    if not hasattr(query, 'edit_message_reply_markup'):
        return None
    try:
        return await query.edit_message_reply_markup(reply_markup=markup)
    except TelegramError as exc:
        if 'not modified' in str(exc).lower():
            return None
        return None


async def _set_markup_by_id(bot, chat_id, message_id, markup):
    """Change only the buttons of a card message by id (caption/text untouched)."""
    if not hasattr(bot, 'edit_message_reply_markup'):
        return None
    try:
        return await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=markup)
    except TelegramError:
        return None


def _identity_summary_text(item) -> str:
    card = _mask_card(item.get('卡号') or '')
    amount = str(item.get('金额') or '').strip() or '未填写'
    lines = [
        '<b>💳 确认排卡</b>',
        '',
        f"姓　名　{_h(item.get('姓名') or '—')}",
        f"银　行　{_h(_card_bank(item) or '—')}",
        f"卡　号　{_h(card or '—')}",
        f"开户行　{_h(item.get('开户行') or '—')}",
        '',
        f"额　度　{_h(amount)}",
    ]
    return '\n'.join(lines)


async def _card_face_toast(db, bid, gid, pair, original_id) -> str:
    """Status toast for a clicked card-face button (A master card or any B copy)."""
    card = None
    a_gid = None
    if pair:
        for cand in (gid, pair.get('peer')):
            if cand is None:
                continue
            found = await _read(db, _key(bid, 'card', cand, original_id))
            if isinstance(found, dict):
                card, a_gid = found, cand
                break
    if not isinstance(card, dict):
        return _CARD_STATUS_TOAST_FALLBACK
    if card.get('arranged'):
        try:
            if await _card_past_day_cut(db, bid, a_gid, original_id, card):
                return _EXPIRED_CUT_TOAST
        except Exception as exc:
            logger.info('Day-cut toast check skipped (%s)', type(exc).__name__)
    pending = False
    followed_up = False
    if not card.get('voided') and not _is_withdrawn_state(card) and not _is_completed(card):
        data = card.get('data') or {}
        pending = bool(card.get('pending_withdraw') or data.get('pending_withdraw'))
        try:
            ident = await _read(db, _key(bid, 'pause_source', pair['id'], a_gid, original_id))
            if ident:
                req = await _read(db, _key(bid, 'pause', ident))
                if isinstance(req, dict) and not req.get('confirmed'):
                    pending = True
                    followed_up = bool(req.get('followed_up'))
        except Exception:
            pass
    return _card_status_toast(card, pending_withdraw=pending, followed_up=followed_up)


async def show_card_note(update, context):
    """Card-face button (merged status · remark, or legacy status/remark buttons): toast the status."""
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
        toast = await _card_face_toast(db, bid, gid, pair, original_id)
    await _safe_answer_query(query, toast, show_alert=False)


def _b_note_ids(card) -> list:
    """All B-group copies of a card, oldest first, including the current main binding."""
    ids = []
    for mid in list((card or {}).get('notes') or []) + [(card or {}).get('note')]:
        if mid and mid not in ids:
            ids.append(mid)
    return ids


async def _refresh_b_note_markups(bot, b_gid, pair_id, original_id, card,
                                   withdrawn=False, completed=False, dispatched=None):
    """Refresh reply_markup on every B-group copy; one failure does not stop the rest."""
    if not b_gid:
        return
    data = (card or {}).get('data') or {}
    w = bool(withdrawn or _is_withdrawn_state(card))
    c = bool(completed or _is_completed(card))
    d = _is_dispatched(card) if dispatched is None else bool(dispatched)
    markup = _b_note_keyboard(pair_id, original_id, data, withdrawn=w, completed=c, dispatched=d,
                              expired=bool((card or {}).get('expired_cut')))
    for mid in _b_note_ids(card):
        await _set_markup_by_id(bot, b_gid, mid, markup)


async def _refresh_all_card_buttons(bot, a_gid, b_gid, pair_id, original_id, card):
    """Refresh A master card and ALL B copies using the shared button renderer."""
    if not isinstance(card, dict):
        return
    data = card.get('data') or {}
    w = _is_withdrawn_state(card)
    c = _is_completed(card)
    d = _is_dispatched(card)
    if card.get('notice'):
        await _set_markup_by_id(
            bot, a_gid, card['notice'],
            _card_keyboard(pair_id, original_id, arranged=bool(card.get('arranged')),
                           data=data, withdrawn=w, completed=c, dispatched=d,
                           expired=bool(card.get('expired_cut'))),
        )
    if b_gid:
        await _refresh_b_note_markups(
            bot, b_gid, pair_id, original_id, card, withdrawn=w, completed=c, dispatched=d)


async def card_completed_noop(update, context):
    query = update.callback_query
    if query:
        await _safe_answer_query(query, _CARD_STATUS_TOASTS[STATUS_COMPLETED])
