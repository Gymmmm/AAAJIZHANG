"""Daily actions: priority, amount, completion and new rounds."""
import re
import time
from contextlib import asynccontextmanager
from sqlalchemy import select
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from ..models import SystemConfig, get_db
from .card_amount import _update_archive_amount
from .card_archive import _has_active_same_name_bank
from .card_common import (
    A_GROUP_ONLY_TEXT,
    CARD_PENDING_TTL,
    DUPLICATE_ACTIVE_TEXT,
    IN_FLIGHT_TEXT,
    WITHDRAW_COMPLETE_BLOCKED_TOAST,
    _active_pair,
    _callback_guard,
    _group,
    _is_b_group,
    _is_withdrawn,
    _key,
    _read,
    _safe_answer_query,
    _write,
    logger,
)
from .card_day import _arranged_today, _card_withdraw_pending, _db_utc_epoch
from .card_face import (
    _b_note_keyboard,
    _card_keyboard,
    _card_text,
    _is_media_message,
    _refresh_all_card_buttons,
    _set_markup_by_id,
    _set_query_markup,
)
from .card_fields import _identity_id, _name_bank_key, _parse_remark_amount
from .card_panel import (
    DAY_AMOUNT_PRESETS,
    _DAY_ACTION_META,
    _arranged_today_text,
    _clamp_page,
    _day_action_candidates,
    _day_amount_keyboard,
    _day_amount_text,
    _day_confirm_view,
    _day_drop_entry,
    _day_entries,
    _day_from_panel,
    _day_item_from_card,
    _day_list_keyboard,
    _day_lists_key,
    _day_panel_keyboard,
    _day_panel_text,
    _day_picker_view,
    _day_set_view,
    _day_view_of,
    _refresh_day_lists,
    _split_day_items,
)
from .card_resend import _record_b_resend, _send_b_card_copy
from .card_state import (
    STATUS_ARRANGED,
    STATUS_COMPLETED,
    STATUS_DISPATCHED,
    STATUS_WITHDRAWN,
    STATUS_WITHDRAW_PENDING,
    is_closed as _is_closed,
    is_completed as _is_completed,
    is_withdrawn as _is_withdrawn_state,
)
from .card_ux import (
    CARD_STATUS_TOASTS as _CARD_STATUS_TOASTS,
    HTML,
    STATE_CHANGED_TOAST,
    card_ident_line as _card_ident_line,
    h as _h,
)
from .operator import is_operator


_REARRANGE_INFLIGHT = set()   # (gid, name|bank) of cards being re-arranged


async def _day_item_for(db, bid, gid, original_id):
    """Build the 当日排卡 item for one card (index unknown -> 0)."""
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict):
        return None, None
    withdrawn = bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))
    if not withdrawn:
        _, _, items = await _arranged_today(db, bid, gid)
        withdrawn = any(i['original'] == original_id and i['withdrawn'] for i in items)
    ts = card.get('arranged_at')
    if not ts:
        link = await db.scalar(select(SystemConfig).where(
            SystemConfig.key == _key(bid, 'msg', gid, original_id)))
        ts = _db_utc_epoch(link.created_at) if link is not None else time.time()
    return card, {'original': original_id, 'ts': ts, 'data': card.get('data') or {}, 'withdrawn': withdrawn}


def _day_note_key(bid, gid, uid):
    return _key(bid, 'day_note_edit', gid, uid)


async def _day_callback_card(update, context, db):
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        parts = query.data.split(':')
        pair_id, original_id = parts[1], parts[2]
        original_id = int(original_id)
        original_id = int(original_id)
    except (ValueError, AttributeError, IndexError):
        await _safe_answer_query(query, '卡片无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict) or not card.get('arranged'):
        await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        return None
    return gid, bid, uid, pair, original_id, card


async def edit_day_remark(update, context):
    """✏️修改备注 on a 当日排卡 card message."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        await _write(db, _day_note_key(bid, gid, uid), {
            'original': original_id, 'day_msg': query.message.message_id,
            'expires': time.time() + CARD_PENDING_TTL})
        await db.commit()
        current = (card.get('data') or {}).get('金额') or '—'
    try:
        sent = await context.bot.send_message(
            chat_id=gid, reply_to_message_id=query.message.message_id, allow_sending_without_reply=True,
            text=f'<b>修改额度</b>\n\n请回复本条消息，发送新的额度，格式为「X万内」（如 5万内、10万内）。\n当前：{_h(current)}\n30 分钟内有效。', parse_mode=HTML,
            reply_markup=ForceReply(selective=True))
        if sent is not None and getattr(sent, 'message_id', None):
            async with asynccontextmanager(get_db)() as db:
                ed = await _read(db, _day_note_key(bid, gid, uid))
                if isinstance(ed, dict):
                    ed['prompt_msg_id'] = sent.message_id
                    ed.setdefault('chat_id', gid)
                    ed.setdefault('user_id', uid)
                    await _write(db, _day_note_key(bid, gid, uid), ed)
                    await db.commit()
    except TelegramError:
        pass
    await _safe_answer_query(query)


def _priority_only(text):
    """True when the edit text is only a priority marker (optionally with emoji / 备注 label)."""
    s = (text or '').strip()
    s = re.sub(r'^[📝🌟]\s*', '', s).strip()
    s = re.sub(r'^(?:备注|金额|额度)\s*[:：]?\s*', '', s).strip()
    return s in ('优先', '麻烦优先排单', '麻烦优先排单🔅', '麻烦优先派单', '麻烦优先派单🔅')


async def day_withdrawn_noop(update, context):
    """Withdrawn row button on the 当日排卡 list: just tell the user the card is withdrawn."""
    query = update.callback_query
    if query:
        await _safe_answer_query(query, '该卡已撤卡')


async def _apply_day_remark(db, context, msg, bid, gid, uid, key, edit):
    # Prevent photo/profile mismatch: ignore media messages during amount edit.
    if _is_media_message(msg):
        return False
    if edit.get('chat_id') not in (None, gid) or edit.get('user_id') not in (None, uid):
        return False
    text = (getattr(msg, 'text', None) or '').strip()
    if not text or text in ('排卡', '撤卡', '当日排卡', '卡资料'):
        return False
    replied = getattr(msg, 'reply_to_message', None)
    replied_to_prompt = bool(replied and edit.get('prompt_msg_id')
                             and replied.message_id == edit['prompt_msg_id'])
    card_key = _key(bid, 'card', gid, edit['original'])
    card = await _read(db, card_key)
    if not isinstance(card, dict):
        await _write(db, key, None)
        await db.commit()
        return False
    if edit.get('card_identity') and _identity_id(card.get('data') or {}) != edit['card_identity']:
        await _write(db, key, None)
        await db.commit()
        return False
    value, typed_priority = _parse_remark_amount(text)
    if not value and re.fullmatch(r'\d+(?:\.\d+)?', text):
        num = float(text)
        if 0 < num <= 1000:
            clean_num = text.rstrip('0').rstrip('.') if '.' in text else text
            value = f'{clean_num}万内'
    if not value and typed_priority and _priority_only(text):
        value = str((card.get('data') or {}).get('金额') or '').strip() or '—'
    # Do NOT hijack unrelated ordinary chat (e.g. "今晚见") unless user replied to the prompt!
    if not value:
        if not replied_to_prompt:
            return False
        await msg.reply_text('<b>⚠️ 额度格式不正确</b>\n请直接输入数字（如 8）或「X万内」（如 5万内）。', parse_mode=HTML)
        return True
    # Reject editing if card has become completed / withdrawn / voided / pending_withdraw!
    pair_id = edit.get('pair_id') or card.get('id')
    is_pending_wd = bool(
        (card.get('data') or {}).get('pending_withdraw')
        or card.get('pending_withdraw')
        or (pair_id and await _card_withdraw_pending(db, bid, gid, pair_id, edit['original']))
    )
    if _is_closed(card) or is_pending_wd:
        await _write(db, key, None)
        await db.commit()
        await msg.reply_text('该卡已结束或撤卡确认中，无法修改额度')
        return True
    if typed_priority:
        card['data'] = dict(card.get('data') or {}, 优先=True)
    data = dict(card.get('data') or {})
    data['金额'] = value
    card['data'] = data
    await _write(db, card_key, card)
    await _update_archive_amount(db, bid, gid, data)
    await _write(db, key, None)
    if edit.get('day_msg'):
        entry = await _day_view_of(db, bid, gid, edit['day_msg'])
        if entry.get('view') == 'amount' and entry.get('original') == edit['original']:
            await _day_set_view(db, bid, gid, edit['day_msg'], 'panel', original=edit['original'], origin='panel')
    await db.commit()
    if edit.get('prompt_msg_id'):
        try:
            await context.bot.delete_message(chat_id=gid, message_id=edit['prompt_msg_id'])
        except Exception:
            pass
    await _set_card_remark(db, context, bid, gid, edit['original'], card, value)
    await msg.reply_text(f'已改为 {value}')
    return True


async def day_resend_prompt(update, context):
    """🔁重发 on 当日排卡: ask for confirmation on the list message itself."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        if any(i['original'] == original_id and i.get('pending_withdraw') for i in items):
            return await _safe_answer_query(query, '该卡撤卡待确认，暂不能重发', show_alert=True)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'resend')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认重发卡片？')


async def _day_resend_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        failed = False
        blocked = None
        if confirm:
            _, _, cur_items = await _arranged_today(db, bid, gid)
            cur_item = _day_item_from_card(card, original_id, cur_items)
            if cur_item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
                blocked = STATE_CHANGED_TOAST
            else:
                note, note_media = await _send_b_card_copy(context.bot, pair, card, pair['id'], original_id)
                if note is None or getattr(note, 'message_id', None) is None:
                    failed = True
                else:
                    await _record_b_resend(db, bid, gid, pair, original_id, card, note, note_media)
        panel = await _day_origin_panel(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                        'panel' if panel else 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    if blocked:
        return await _safe_answer_query(query, blocked, show_alert=True)
    if not confirm:
        return await _safe_answer_query(query, '已取消')
    if failed:
        return await _safe_answer_query(query, '重发失败', show_alert=True)
    await _safe_answer_query(query, '已重新发送')


async def confirm_day_resend(update, context):
    await _day_resend_decide(update, context, True)


async def cancel_day_resend(update, context):
    await _day_resend_decide(update, context, False)


async def _set_card_remark(db, context, bid, gid, original_id, card, value):
    """Set a card's remark/amount and propagate to A master card, B button and 当日排卡 lists."""
    data = dict(card.get('data') or {})
    data['金额'] = value
    card['data'] = data
    await _write(db, _key(bid, 'card', gid, original_id), card)
    await _update_archive_amount(db, bid, gid, data)
    await db.commit()
    pair_id = card.get('id')
    await _refresh_all_card_buttons(context.bot, gid, card.get('peer'), pair_id, original_id, card)
    await _refresh_day_lists(context.bot, db, bid, gid)


def _priority_confirm_keyboard(pair_id, original_id, day=False):
    ok = 'yamdaypriook' if day else 'yamcardpriook'
    no = 'yamdaypriono' if day else 'yamcardpriono'
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'{ok}:{pair_id}:{original_id}'),
        InlineKeyboardButton('取消', callback_data=f'{no}:{pair_id}:{original_id}'),
    ]])


async def _master_card_for_query(update, context, db, *, arranged=True):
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
    if arranged and not card.get('arranged'):
        await _safe_answer_query(query, '该卡片未排', show_alert=True)
        return None
    return gid, bid, uid, pair, original_id, card


async def card_withdrawn_noop(update, context):
    query = update.callback_query
    if query:
        await _safe_answer_query(query, _CARD_STATUS_TOASTS[STATUS_WITHDRAWN])


async def master_priority_prompt(update, context):
    """🌟优先 on the arranged A-group master card: ask 确认优先派单？ via buttons only."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _master_card_for_query(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡')
        await _set_query_markup(query, _priority_confirm_keyboard(pair['id'], original_id))
    await _safe_answer_query(query, '确认优先派单？')


async def _master_priority_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _master_card_for_query(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            await _set_query_markup(query, _card_keyboard(pair['id'], original_id, arranged=True,
                                                          data=card.get('data') or {}, withdrawn=True))
            return await _safe_answer_query(query, '该卡已撤卡')
        if confirm:
            data = dict(card.get('data') or {})
            data['优先'] = True
            card['data'] = data
            await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
            return await _safe_answer_query(query, '已设为优先派单')
        await _set_query_markup(query, _card_keyboard(pair['id'], original_id, arranged=True,
                                                      data=card.get('data') or {}))
    await _safe_answer_query(query, '已取消')


async def master_priority_confirm(update, context):
    await _master_priority_decide(update, context, True)


async def master_priority_cancel(update, context):
    await _master_priority_decide(update, context, False)


async def master_remark_edit(update, context):
    """✏️改额 on the arranged A-group master card: ForceReply prompt, X万内 only."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _master_card_for_query(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡')
        await _write(db, _day_note_key(bid, gid, uid), {
            'original': original_id, 'expires': time.time() + CARD_PENDING_TTL})
        await db.commit()
        current = (card.get('data') or {}).get('金额') or '—'
    try:
        sent = await context.bot.send_message(
            chat_id=gid, reply_to_message_id=card['notice'], allow_sending_without_reply=True,
            text=f'<b>修改额度</b>\n\n请回复本条消息，发送新的额度，格式为「X万内」（如 5万内、10万内）。\n当前：{_h(current)}\n30 分钟内有效。', parse_mode=HTML,
            reply_markup=ForceReply(selective=True))
        if sent is not None and getattr(sent, 'message_id', None):
            async with asynccontextmanager(get_db)() as db:
                ed = await _read(db, _day_note_key(bid, gid, uid))
                if isinstance(ed, dict):
                    ed['prompt_msg_id'] = sent.message_id
                    ed.setdefault('chat_id', gid)
                    ed.setdefault('user_id', uid)
                    await _write(db, _day_note_key(bid, gid, uid), ed)
                    await db.commit()
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _day_prompt(db, bid, gid, pair, original_id, card, items, page, mid, kind):
    """Unified confirmation screen preserving origin ('panel' vs 'list') and page."""
    entry = await _day_view_of(db, bid, gid, mid)
    item = _day_item_from_card(card, original_id, items)
    origin = 'panel' if _day_from_panel(entry) else 'list'
    text, markup = _day_confirm_view(pair['id'], original_id, item, kind)
    await _day_set_view(db, bid, gid, mid, 'confirm', original=original_id, origin=origin, kind=kind, page=page)
    return text, markup


async def _day_show(query, db, bid, gid, pair, items, mid, target, original_id=None, card=None):
    """Edit the 当日排卡 message to the list or to one card's operation panel, and remember it."""
    entry = await _day_view_of(db, bid, gid, mid)
    page = _clamp_page(entry.get('page') or 0, items)
    if target == 'panel' and original_id is not None:
        item = _day_item_from_card(card or {}, original_id, items)
        await _day_set_view(db, bid, gid, mid, 'panel', original=original_id, origin='panel', page=page)
        text, markup = _day_panel_text(item), _day_panel_keyboard(pair['id'], original_id, item)
    else:
        await _day_set_view(db, bid, gid, mid, 'list', page=page)
        text, markup = _arranged_today_text(None, None, items, page), _day_list_keyboard(pair['id'], items, page)
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
    except TelegramError:
        pass


async def _day_origin_panel(db, bid, gid, mid) -> bool:
    return _day_from_panel(await _day_view_of(db, bid, gid, mid))


async def day_priority(update, context):
    """[N.🌟优先] on the 当日排卡 list: ask 确认优先派单？ first."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'prio')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认优先派单？')


async def _day_page_of(db, bid, gid, message_id, items):
    for entry in _day_entries(await _read(db, _day_lists_key(bid, gid))):
        if entry['id'] == message_id:
            return _clamp_page(entry['page'], items)
    return 0


async def _day_priority_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        state_changed = False
        if confirm:
            _, _, cur_items = await _arranged_today(db, bid, gid)
            cur_item = _day_item_from_card(card, original_id, cur_items)
            if cur_item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
                state_changed = True
            else:
                data = dict(card.get('data') or {})
                data['优先'] = True
                card['data'] = data
                await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
        panel = await _day_origin_panel(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                        'panel' if panel else 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    if state_changed:
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    await _safe_answer_query(query, '已设优先' if confirm else '已取消')


async def day_priority_confirm(update, context):
    await _day_priority_decide(update, context, True)


async def day_priority_cancel(update, context):
    await _day_priority_decide(update, context, False)


async def day_unpriority_prompt(update, context):
    """[N. 取消优先] on the 当日排卡 list: ask 确认取消 <姓名> 优先？ first."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'unprio')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认取消优先？')


async def _day_unpriority_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        changed = False
        state_changed = False
        if confirm:
            _, _, cur_items = await _arranged_today(db, bid, gid)
            cur_item = _day_item_from_card(card, original_id, cur_items)
            if cur_item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
                state_changed = True
            else:
                data = dict(card.get('data') or {})
                if data.get('优先'):
                    data['优先'] = False
                    card['data'] = data
                    changed = True
                await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
        panel = await _day_origin_panel(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                        'panel' if panel else 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    if not confirm:
        return await _safe_answer_query(query, '已取消')
    if state_changed:
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    await _safe_answer_query(query, '已取消优先' if changed else '该卡未设优先')


async def confirm_day_unpriority(update, context):
    await _day_unpriority_decide(update, context, True)


async def cancel_day_unpriority(update, context):
    await _day_unpriority_decide(update, context, False)


async def day_action_pick(update, context):
    """V4 当日排卡 bottom function button: show eligible cards to pick from."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, pair_id, action = query.data.split(':')
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '操作无效', show_alert=True)
    if action not in _DAY_ACTION_META:
        return await _safe_answer_query(query, '操作无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        _, _, items = await _arranged_today(db, bid, gid)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        cands = _day_action_candidates(items, action)
        if not cands:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
            await db.commit()
            return await _safe_answer_query(query, '当前没有可操作的卡片', show_alert=True)
        text, markup = _day_picker_view(pair['id'], items, action)
        await _day_set_view(db, bid, gid, query.message.message_id, 'pick', kind=action, origin='list', page=page)
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def day_priority_toggle(update, context):
    """V4 🌟 优先派单 card pick: directly toggle priority and return to 当日排卡."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        parts = query.data.split(':')
        pair_id, original_id = parts[1], int(parts[3])
    except (ValueError, IndexError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        if pair['id'] != pair_id:
            return await _safe_answer_query(query, '关联已变更', show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or not card.get('arranged'):
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        _, _, cur_items = await _arranged_today(db, bid, gid)
        cur_item = _day_item_from_card(card, original_id, cur_items)
        if cur_item.get('status') != STATUS_ARRANGED:
            await _day_show(query, db, bid, gid, pair, cur_items, query.message.message_id, 'list')
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        data = dict(card.get('data') or {})
        new_prio = not bool(data.get('优先'))
        data['优先'] = new_prio
        card['data'] = data
        await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, '已设为优先派单' if new_prio else '已取消优先')


async def day_page(update, context):
    """上一页 / 下一页 on the 当日排卡 list: edit the list message in place."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    try:
        _, pair_id, page = query.data.split(':')
        page = int(page)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '页面无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        if _is_b_group(gid):
            return await _safe_answer_query(query, A_GROUP_ONLY_TEXT, show_alert=True)
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '只有授权操作人可以查看当日排卡', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        page = _clamp_page(page, items)
        entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
        mid = query.message.message_id
        found = False
        for entry in entries:
            if entry['id'] == mid:
                entry['page'] = page
                entry['view'] = 'list'
                found = True
        if not found:
            entries.append({'id': mid, 'page': page, 'view': 'list'})
        await _write(db, _day_lists_key(bid, gid), entries[-10:])
        await db.commit()
        try:
            await query.edit_message_text(_arranged_today_text(None, None, items, page),
                                          reply_markup=_day_list_keyboard(pair['id'], items, page),
                                          parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def _day_pair_guard(update, context, db):
    """Guard for 当日排卡 navigation callbacks: A group + operator + active pair. Returns (gid, bid, pair) or None."""
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        pair_id = query.data.split(':')[1]
    except (IndexError, AttributeError):
        await _safe_answer_query(query, '页面无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    return gid, bid, pair


async def open_day_card(update, context):
    """Full-width card row on 当日排卡: switch the same message to the card's operation panel."""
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


async def back_day_list(update, context):
    """‹ 返回 on a card panel: back to the 当日排卡 list on the same page."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
        await db.commit()
    await _safe_answer_query(query)


async def close_day_list(update, context):
    """收起: delete the temporary 当日排卡 message (best effort)."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        await _day_drop_entry(db, bid, gid, query.message.message_id)
        await db.commit()
    try:
        await context.bot.delete_message(chat_id=gid, message_id=query.message.message_id)
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
    await _safe_answer_query(query, '已收起')


async def _day_clear_amount_edit(db, bid, gid, uid, original_id=None):
    key = _day_note_key(bid, gid, uid)
    edit = await _read(db, key)
    if isinstance(edit, dict) and (original_id is None or edit.get('original') == original_id):
        await _write(db, key, None)


async def day_amount_menu(update, context):
    """改额 on the card panel: show quick amount presets on the same message."""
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
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            return await _safe_answer_query(query, '该卡已结束或撤卡确认中，无法修改额度', show_alert=True)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        origin = 'panel' if _day_from_panel(entry) else 'list'
        await _day_set_view(db, bid, gid, query.message.message_id, 'amount', original=original_id, origin=origin)
        await db.commit()
        try:
            await query.edit_message_text(_day_amount_text(item),
                                          reply_markup=_day_amount_keyboard(pair['id'], original_id),
                                          parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def day_amount_back(update, context):
    """‹ 返回 on the 改额 presets: back to the card panel (or the list for an old list message)."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        await _day_clear_amount_edit(db, bid, gid, uid, original_id)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        view = entry.get('view') or 'list'
        if view in ('list', 'finished'):
            target = 'panel'
        else:
            target = 'list' if entry.get('origin') == 'list' else 'panel'
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, target, original_id, card)
        await db.commit()
    await _safe_answer_query(query)


async def day_amount_preset(update, context):
    """Preset amount (or 其他) on the 改额 screen."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        code = query.data.split(':')[3]
    except (IndexError, AttributeError):
        return await _safe_answer_query(query, '额度无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        if code == 'other':
            ident = _h(_card_ident_line(card.get('data') or {}))
            prompt_id = None
            try:
                sent = await context.bot.send_message(
                    chat_id=gid,
                    reply_to_message_id=query.message.message_id,
                    allow_sending_without_reply=True,
                    text=f'<b>✏️ 自定义额度</b>\n\n{ident}\n请回复本条输入新额度（如 8 或 8万内）',
                    parse_mode=HTML,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton('‹ 返回', callback_data=f'yamdayamt:{pair["id"]}:{original_id}'),
                        InlineKeyboardButton('取消', callback_data=f'yamdayamtcancel:{pair["id"]}:{original_id}'),
                    ]]),
                )
                prompt_id = getattr(sent, 'message_id', None)
            except TelegramError:
                pass
            await _write(db, _day_note_key(bid, gid, uid), {
                'chat_id': gid,
                'user_id': uid,
                'pair_id': pair['id'],
                'original': original_id,
                'card_identity': _identity_id(card.get('data') or {}),
                'day_msg': query.message.message_id,
                'prompt_msg_id': prompt_id,
                'expires': time.time() + CARD_PENDING_TTL,
            })
            await db.commit()
            return await _safe_answer_query(query)
        amount = f'{code}万内'
        if amount not in DAY_AMOUNT_PRESETS:
            return await _safe_answer_query(query, '额度无效', show_alert=True)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        back_target = 'list' if entry.get('origin') == 'list' else 'panel'
        await _day_clear_amount_edit(db, bid, gid, uid, original_id)
        data = dict(card.get('data') or {})
        data['金额'] = amount
        card['data'] = data
        await _write(db, _key(bid, 'card', gid, original_id), card)
        await db.commit()
        await _set_card_remark(db, context, bid, gid, original_id, card, amount)
        _, _, items = await _arranged_today(db, bid, gid)
        card = await _read(db, _key(bid, 'card', gid, original_id)) or card
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, back_target, original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, f'已改为 {amount}')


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
            return await _safe_answer_query(query, '已取消')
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
        data = dict(card.get('data') or {})
        data['completed'] = True
        card['data'] = data
        card['completed'] = True
        card['closed_at'] = time.time()
        await _write(db, _key(bid, 'card', gid, original_id), card)
        await db.commit()
        b_gid = card.get('peer') or pair['peer']
        await _refresh_all_card_buttons(context.bot, gid, b_gid, card.get('id') or pair['id'], original_id, card)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    # No extra receipt message in A group (per spec).
    await _safe_answer_query(query, '已完结')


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
        return await _safe_answer_query(query, '列表无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        if pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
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
            return await _safe_answer_query(query, '已取消')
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
            await _safe_answer_query(query, '重新排卡失败', show_alert=True)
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
            return await _safe_answer_query(query, '重新排卡失败', show_alert=True)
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
            return await _safe_answer_query(query, '排卡发送失败，请稍后重试', show_alert=True)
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
    await _safe_answer_query(query, '已排卡，等待派单')


async def confirm_day_rearrange(update, context):
    await _day_rearrange_decide(update, context, True)


async def cancel_day_rearrange(update, context):
    await _day_rearrange_decide(update, context, False)


async def day_amount_cancel(update, context):
    """[❌ 取消] on ✏️ 改额 其他 prompt: clear pending edit and delete prompt."""
    query = update.callback_query
    if not query or not query.message:
        return
    gid, bid, uid = query.message.chat_id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        await _write(db, _day_note_key(bid, gid, uid), None)
        await db.commit()
    try:
        await context.bot.delete_message(chat_id=gid, message_id=query.message.message_id)
    except TelegramError:
        await _set_query_markup(query, None)
    await _safe_answer_query(query, '已取消')
