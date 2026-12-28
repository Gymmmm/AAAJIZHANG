"""Saved card picker, collection sessions and direct arrangement."""
import json
import re
import time
from contextlib import asynccontextmanager
from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from ..models import SystemConfig, get_db
from .card_actions import _REARRANGE_INFLIGHT, _apply_day_remark, _day_note_key
from .card_amount import _amt_edit_key, _apply_amount_edit
from .card_archive import (
    _apply_archive_edit,
    _archive_card,
    _archive_edit_key,
    _archive_scope,
    _has_active_arranged_card,
    _has_active_same_name_bank,
    _load_archive,
    _private_pending_key,
)
from .card_common import (
    A_GROUP_ONLY_TEXT,
    CARD_PENDING_GRACE,
    CARD_PENDING_TTL,
    DUPLICATE_ACTIVE_TEXT,
    IN_FLIGHT_TEXT,
    _active_pair,
    _callback_guard,
    _cb_index,
    _group,
    _input_cancel_keyboard,
    _is_b_group,
    _is_private,
    _is_withdrawn,
    _key,
    _read,
    _safe_answer_query,
    _write,
    logger,
)
from .card_day import _business_window, _db_utc_epoch
from .card_dispatch import relay_b_card_reply
from .card_face import (
    _arrange_retry_keyboard,
    _b_note_keyboard,
    _card_keyboard,
    _card_text,
    _identity_summary_text,
    _is_media_message,
    _set_markup_by_id,
    _set_query_markup,
)
from .card_fields import (
    _absorb,
    _bank_from_branch,
    _card_bank,
    _digits,
    _fill_bank,
    _has_card_info,
    _identity_id,
    _lookup_id_photo,
    _missing,
    _missing_text,
    _name_bank_key,
    _parse_amount,
    _parse_card_fields,
    _resolve_photo,
    _save_id_photo,
)
from .card_panel import _refresh_day_lists
from .card_state import is_completed as _is_completed
from .card_ux import HTML, h as _h, short_bank_name as _short_bank_name
from .operator import is_operator


async def _send_standalone_card(bot, gid, file_id, media_type, text, markup):
    """Send a generated card as an independent message (no reply quote to a temporary prompt)."""
    if file_id:
        try:
            if media_type == 'document':
                sent = await bot.send_document(chat_id=gid, document=file_id, caption=text, reply_markup=markup)
            else:
                sent = await bot.send_photo(chat_id=gid, photo=file_id, caption=text, reply_markup=markup)
            if sent is not None:
                return sent, ('document' if media_type == 'document' else 'photo')
        except Exception as exc:
            logger.warning('Standalone card photo send failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    try:
        return await bot.send_message(chat_id=gid, text=text, reply_markup=markup), None
    except TelegramError:
        return None, None


async def _delete_missing_prompts(bot, gid, pending, extra_ids=()):
    """Delete temporary 还缺少 / 请选择额度 prompts of this collection. Failures are ignored."""
    ids = []
    if isinstance(pending, dict):
        ids.extend(i for i in (pending.get('missing_prompt_ids') or []) if isinstance(i, int))
    for i in extra_ids or ():
        if isinstance(i, int) and i not in ids:
            ids.append(i)
    for mid in ids:
        try:
            await bot.delete_message(chat_id=gid, message_id=mid)
        except Exception:
            pass
    if isinstance(pending, dict):
        pending.pop('missing_prompt_ids', None)


async def _finish_card(db, msg, bid, gid, uid, pair, pending, source_id, context=None,
                       standalone=False, prompt_ids=()):
    data = dict(pending.get('data') or {})
    data['金额'] = pending.get('amount') or ''
    if pending.get('photo_new'):
        await _save_id_photo(db, bid, data, pending.get('photo_file_id'), pending.get('photo_type'))
    file_id = pending.get('photo_file_id')
    media_type = pending.get('photo_type') or 'photo'
    _fill_bank(data)
    keyboard = _card_keyboard(pair['id'], source_id, data=data)
    notice = None
    notice_media = None
    if standalone and context is not None:
        notice, notice_media = await _send_standalone_card(
            context.bot, gid, file_id, media_type, _card_text(data), keyboard)
        if notice is None:
            return False
        await _delete_missing_prompts(context.bot, gid, pending, prompt_ids)
    else:
        if file_id:
            try:
                if media_type == 'document' and hasattr(msg, 'reply_document'):
                    notice = await msg.reply_document(document=file_id, caption=_card_text(data), reply_markup=keyboard)
                    notice_media = 'document'
                elif hasattr(msg, 'reply_photo'):
                    notice = await msg.reply_photo(photo=file_id, caption=_card_text(data), reply_markup=keyboard)
                    notice_media = 'photo'
            except Exception as exc:
                notice = None
                logger.warning('Card photo send failed in A group (%s: %s); falling back to plain text',
                               type(exc).__name__, exc)
        if notice is None:
            try:
                notice = await msg.reply_text(
                    _card_text(data),
                    reply_markup=keyboard,
                )
            except TelegramError:
                return False
    await _write(db, _key(bid, 'card', gid, source_id), {
        'id': pair['id'], 'peer': pair['peer'], 'notice': notice.message_id,
        'data': data, 'arranged': False,
        'photo_file_id': pending.get('photo_file_id'),
        'photo_type': pending.get('photo_type'),
        'photo_reused': not pending.get('photo_new'),
        'notice_media': notice_media,
    })
    pending_key = pending.get('_key') or _key(bid, 'card_pending', gid, uid)
    await _write(db, pending_key, None)
    await db.commit()
    await _archive_card(db, bid, gid, data, pending)
    return True


async def _find_group_pending(db, bid, gid, exclude_key=None):
    """Most recent pending collection in this group started by any user."""
    prefix = _key(bid, 'card_pending', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    best = None
    for row in rows:
        if row.key == exclude_key:
            continue
        try:
            value = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(value, dict) or value.get('saved_amount_only'):
            continue
        stamp = row.updated_at.timestamp() if getattr(row, 'updated_at', None) else 0
        if best is None or stamp >= best[0]:
            best = (stamp, row.key, value)
    return (best[1], best[2]) if best else (None, None)


def _looks_like_amount_attempt(text: str) -> bool:
    return bool(re.search(r'(?:金额|额度|备注)', text or '')) or _parse_amount(text) is not None


def _paika_cancel_keyboard():
    """[取消] on 排卡 prompts: clears this user's card_pending (cancel_paika_entry)."""
    return InlineKeyboardMarkup([[InlineKeyboardButton('取消', callback_data='yamcardpickcancel')]])


PENDING_AMOUNT_PRESETS = ('3', '5', '10')
PENDING_AMOUNT_EXPIRED_TOAST = '收录已超时或已取消，请重新发送「排卡」'
_PENDING_AMOUNT_INFLIGHT = set()  # pending keys whose preset amount is being applied


def _missing_keyboard(missing):
    """Buttons under a 还缺少 prompt: amount presets only when 额度 is the sole missing item."""
    if list(missing or []) != ['额度']:
        return _paika_cancel_keyboard()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f'{code}万内', callback_data=f'yampendamt:{code}')
         for code in PENDING_AMOUNT_PRESETS],
        [InlineKeyboardButton('其他', callback_data='yampendamt:other'),
         InlineKeyboardButton('取消', callback_data='yamcardpickcancel')],
    ])


def _remember_missing_prompt(pending, sent):
    mid = getattr(sent, 'message_id', None)
    if not isinstance(pending, dict) or not isinstance(mid, int):
        return
    ids = [i for i in (pending.get('missing_prompt_ids') or []) if i != mid]
    ids.append(mid)
    pending['missing_prompt_ids'] = ids[-10:]


async def _clear_missing_prompts(bot, gid, pending, keep=None):
    """Remove buttons from earlier 还缺少 prompts of this collection (except `keep`)."""
    if not isinstance(pending, dict):
        return
    for mid in list(pending.get('missing_prompt_ids') or []):
        if keep is not None and mid == keep:
            continue
        await _set_markup_by_id(bot, gid, mid, None)


PAIKA_ENTRY_TEXT = (
    '<b>💳 排卡</b>\n\n'
    '请选择已保存卡，或点「录入新卡」\n'
    '也可直接发送：\n'
    '· 卡信息\n'
    '· 身份证照片\n'
    '· 额度\n\n'
    '30 分钟内有效'
)
PAIKA_PAGE_SIZE = 6  # 2 columns x 3 rows


def _paika_card_label(item) -> str:
    """排卡 entry button: 姓名 · 银行简称 (short bank name, never card digits)."""
    item = item or {}
    name = (item.get('姓名') or '').strip()
    bank = _short_bank_name(_card_bank(item))
    if name and bank:
        return f'{name} · {bank}'
    return name or bank or '未命名'


def _paika_pages(items) -> int:
    return max(1, (len(items) + PAIKA_PAGE_SIZE - 1) // PAIKA_PAGE_SIZE)


def _saved_identity_keyboard(items, page=0, arranged_keys=None):
    """排卡 entry: 2-column saved cards (6 per page), optional pager, [➕ 录入新卡] [取消]/[完成].

    Cards already arranged in the current 19:00 business day are prefixed with ✅.
    Once at least one card is arranged from this panel, [取消] becomes [完成].
    """
    items = list(items or [])
    arranged_keys = set(arranged_keys or ())
    pages = _paika_pages(items)
    page = min(max(int(page or 0), 0), pages - 1)
    lo = page * PAIKA_PAGE_SIZE
    buttons = []
    for i, x in enumerate(items[lo:lo + PAIKA_PAGE_SIZE], lo):
        label = _paika_card_label(x)
        if _picker_item_arranged(x, arranged_keys):
            label = '✅ ' + label
        buttons.append(InlineKeyboardButton(label, callback_data=f'yamcardsel:{i}'))
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if pages > 1:
        rows.append([
            InlineKeyboardButton('‹ 上一页', callback_data=f'yamcardpickpage:{max(0, page - 1)}'),
            InlineKeyboardButton(f'{page + 1}/{pages}', callback_data='yamcardpicknoop'),
            InlineKeyboardButton('下一页 ›', callback_data=f'yamcardpickpage:{min(pages - 1, page + 1)}'),
        ])
    rows.append([
        InlineKeyboardButton('➕ 录入新卡', callback_data='yamcardnew'),
        InlineKeyboardButton('完成' if arranged_keys else '取消', callback_data='yamcardpickcancel'),
    ])
    return InlineKeyboardMarkup(rows)


def _picker_item_arranged(item, arranged_keys) -> bool:
    if not arranged_keys:
        return False
    nb = _name_bank_key(item)
    ident = _identity_id(item)
    digits = _digits((item or {}).get('卡号'))
    return bool((nb and nb in arranged_keys) or (ident and ident in arranged_keys)
                or (digits and ('#' + digits) in arranged_keys))


async def _arranged_today_keys(db, bid, gid) -> set:
    """Keys (姓名|银行, identity, #卡号) of cards still online in the current 19:00 business day."""
    start, end = _business_window()
    lo, hi = start.timestamp(), end.timestamp()
    confirmed = set()
    pauses = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(_key(bid, 'pause') + ':', autoescape=True)))).all()
    for row in pauses:
        try:
            req = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(req, dict) and req.get('confirmed'):
            if req.get('source') == gid:
                confirmed.add(req.get('original'))
            elif req.get('peer') == gid:
                mapped = await _read(db, _key(bid, 'msg', req.get('source'), req.get('original')))
                if isinstance(mapped, dict):
                    confirmed.add(mapped.get('message'))
    keys = set()
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not card.get('arranged'):
            continue
        try:
            original_id = int(row.key.rsplit(':', 1)[1])
        except ValueError:
            continue
        if _is_withdrawn(card) or _is_completed(card) or original_id in confirmed or card.get('voided'):
            continue
        ts = card.get('arranged_at')
        if not ts:
            link = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == _key(bid, 'msg', gid, original_id)))
            ts = _db_utc_epoch(link.created_at) if link is not None else None
        if not ts or not (lo <= ts < hi):
            continue
        cdata = card.get('data') or {}
        nb = _name_bank_key(cdata)
        if nb:
            keys.add(nb)
        ident = _identity_id(cdata)
        if ident:
            keys.add(ident)
        digits = _digits(cdata.get('卡号'))
        if digits:
            keys.add('#' + digits)
    return keys


def _picker_panel_key(bid, gid, uid):
    return _key(bid, 'paika_panel', gid, uid)


async def _refresh_picker_panel(bot, db, bid, gid, uid, panel_id, page=0):
    """Re-render the 排卡 picker in place (✅ marks + 完成). Never raises."""
    if not panel_id:
        return
    items = await _load_archive(db, bid, gid)
    if not items:
        return
    keys = await _arranged_today_keys(db, bid, gid)
    try:
        await bot.edit_message_reply_markup(
            chat_id=gid, message_id=panel_id,
            reply_markup=_saved_identity_keyboard(items, page, keys))
    except Exception:
        pass


async def _remember_picker(db, bid, gid, uid, panel_id, page=0):
    if isinstance(panel_id, int):
        await _write(db, _picker_panel_key(bid, gid, uid), {'msg': panel_id, 'page': int(page or 0)})


def _confirm_keyboard(index):
    """排卡 saved-card confirmation: [✅ 确认排卡] [✏️ 修改额度] / [‹ 返回] [取消]."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardok:{index}'),
            InlineKeyboardButton('✏️ 修改额度', callback_data=f'yamcardedit:{index}'),
        ],
        [
            InlineKeyboardButton('‹ 返回', callback_data=f'yamcardpickback:{index}'),
            InlineKeyboardButton('取消', callback_data='yamcardpickcancel'),
        ],
    ])


async def _identity_pending(db, bid, pair, item, uid_amount=None):
    data = {k: item.get(k, '') or '' for k in ('姓名', '银行', '卡号', '开户行', '备注')}
    if not data.get('银行'):
        data['银行'] = _bank_from_branch(data.get('开户行'))
    pending = {'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
               'data': data, 'has_photo': False, 'amount': uid_amount}
    if item.get('photo_file_id'):
        pending.update(has_photo=True, photo_new=False, photo_from_archive=True,
                       photo_file_id=item.get('photo_file_id'), photo_type=item.get('photo_type') or 'photo')
    else:
        saved = await _lookup_id_photo(db, bid, data)
        if saved:
            pending.update(has_photo=True, photo_new=False,
                           photo_file_id=saved.get('file_id'), photo_type=saved.get('type') or 'photo')
    return pending


async def paika_entry_page(update, context):
    """‹ 上一页 / 下一页 › on the 排卡 entry: re-render that page in place."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        try:
            page = int(query.data.split(':')[1])
        except (ValueError, IndexError, AttributeError):
            page = 0
        items = await _load_archive(db, bid, gid)
        keys = await _arranged_today_keys(db, bid, gid)
        if query.message:
            await _remember_picker(db, bid, gid, uid, query.message.message_id, page)
            await db.commit()
    if not items:
        return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
    try:
        await query.edit_message_reply_markup(reply_markup=_saved_identity_keyboard(items, page, keys))
    except TelegramError:
        pass  # same page / unchanged markup: answer quietly
    await _safe_answer_query(query)


async def paika_entry_noop(update, context):
    """[1/2] page indicator on the 排卡 entry: acknowledge only."""
    query = update.callback_query
    if query:
        await _safe_answer_query(query)


async def cancel_paika_entry(update, context):
    """[取消] on the 排卡 entry: clear this user's pending 排卡 session and mark 已取消."""
    query = update.callback_query
    if not query or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        await _write(db, _key(bid, 'card_pending', gid, uid), None)
        panel = await _read(db, _picker_panel_key(bid, gid, uid))
        await _write(db, _picker_panel_key(bid, gid, uid), None)
        keys = await _arranged_today_keys(db, bid, gid)
        await db.commit()
    on_panel = bool(isinstance(panel, dict) and panel.get('msg') == query.message.message_id)
    if on_panel and keys:
        # [完成] after arranging from the picker: remove the panel cleanly.
        try:
            await context.bot.delete_message(chat_id=gid, message_id=query.message.message_id)
        except Exception:
            try:
                await query.edit_message_text('已完成')
            except TelegramError:
                pass
        return await _safe_answer_query(query, '已完成')
    try:
        await query.edit_message_text('已取消')
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
    await _safe_answer_query(query, '已取消')


async def back_to_paika_entry(update, context):
    """[‹ 返回] on the saved-card confirmation: restore the 排卡 entry list on that card's page."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        index = _cb_index(query) or 0
        items = await _load_archive(db, bid, gid)
        if not items:
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        # Keep an in-progress collection; otherwise make sure direct typing still works.
        pending_key = _key(bid, 'card_pending', gid, uid)
        pending = await _read(db, pending_key)
        if (not isinstance(pending, dict) or pending.get('pair') != pair['id']
                or pending.get('expires', 0) + CARD_PENDING_GRACE < time.time()):
            await _write(db, pending_key, {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
    page = max(0, index) // PAIKA_PAGE_SIZE
    async with asynccontextmanager(get_db)() as db:
        keys = await _arranged_today_keys(db, bid, gid)
    try:
        await query.edit_message_text(PAIKA_ENTRY_TEXT,
                                      reply_markup=_saved_identity_keyboard(items, page, keys),
                                      parse_mode=HTML)
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def select_saved_identity(update, context):
    """Saved-card button on the 排卡 picker: arrange it right away and keep the picker open.

    The picker is refreshed in place: cards arranged in the current business day get a ✅
    prefix and [取消] becomes [完成]. Clicking an already arranged card only shows a toast.
    """
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        item = items[index]
        panel_id = query.message.message_id if query.message else None
        page = max(0, index) // PAIKA_PAGE_SIZE
        await _remember_picker(db, bid, gid, uid, panel_id, page)
        await db.commit()
        if await _has_active_arranged_card(db, bid, gid, item) or await _has_active_same_name_bank(db, bid, gid, item):
            await _refresh_picker_panel(context.bot, db, bid, gid, uid, panel_id, page)
            return await _safe_answer_query(query, '该卡今日已在排卡中，无需重复排卡', show_alert=False)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        pending = await _identity_pending(db, bid, pair, item, item.get('金额') or None)
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            nb_key = (gid, _name_bank_key(item) or f'msg:{panel_id}')
            if nb_key in _REARRANGE_INFLIGHT:
                return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
            _REARRANGE_INFLIGHT.add(nb_key)
            try:
                if await _has_active_same_name_bank(db, bid, gid, item):
                    await _refresh_picker_panel(context.bot, db, bid, gid, uid, panel_id, page)
                    return await _safe_answer_query(query, '该卡今日已在排卡中，无需重复排卡')
                ok, toast = await _direct_arrange_card(
                    db, query.message, bid, gid, uid, pair, pending, panel_id or query.message.message_id,
                    context, standalone=True, key_by_notice=True)
            finally:
                _REARRANGE_INFLIGHT.discard(nb_key)
            # Keep the picker: restore an empty collection session and refresh ✅ marks.
            await _write(db, _key(bid, 'card_pending', gid, uid), {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
            await _refresh_picker_panel(context.bot, db, bid, gid, uid, panel_id, page)
            return await _safe_answer_query(query, toast, show_alert=not ok)
        # Incomplete saved card: ask for the missing parts in a separate prompt, keep the picker.
        pending['picker_msg_id'] = panel_id
        pending['picker_page'] = page
        pending['_key'] = _key(bid, 'card_pending', gid, uid)
        await _write(db, pending['_key'], pending)
        await db.commit()
        try:
            sent = await context.bot.send_message(
                chat_id=gid, text=_missing_text(missing), parse_mode=HTML,
                reply_markup=_missing_keyboard(missing))
        except TelegramError:
            sent = None
        _remember_missing_prompt(pending, sent)
        pending.pop('_key', None)
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        await _safe_answer_query(query)


async def new_card_entry(update, context):
    """录入新卡: start the original fresh collection flow."""
    query = update.callback_query
    if not query:
        return
    private = _is_private(update)
    async with asynccontextmanager(get_db)() as db:
        if private:
            scope = await _archive_scope(update, context, db, callback=True)
            if not scope:
                return
            chat_id, archive_gid, bid, uid, private = scope
            await _write(db, _private_pending_key(bid, chat_id, uid), {
                'archive_only': True, 'archive_gid': archive_gid,
                'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
        else:
            ids = await _callback_guard(update, context, db)
            if not ids:
                return
            gid, bid, uid = ids
            pair = await _active_pair(db, bid, gid)
            if not pair:
                return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
            await _write(db, _key(bid, 'card_pending', gid, uid), {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
    try:
        if private:
            await query.edit_message_text(
                '<b>✏️ 新增卡资料</b>\n请发送卡信息（姓名 / 银行 / 卡号 / 开户行）和身份证照片，额度可选。',
                reply_markup=_input_cancel_keyboard(),
                parse_mode=HTML,
            )
        else:
            await query.edit_message_text(
                '<b>✏️ 新增卡资料</b>\n请发送卡信息（姓名 / 银行 / 卡号 / 开户行）、身份证照片和额度。',
                reply_markup=_input_cancel_keyboard(),
                parse_mode=HTML,
            )
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _direct_arrange_card(db, msg, bid, gid, uid, pair, pending, source_id, context,
                               standalone=False, prompt_ids=(), key_by_notice=False):
    """One-step direct arrange for a confirmed saved card: issue immutable 4-line A card + B card."""
    data = dict(pending.get('data') or {})
    data['金额'] = pending.get('amount') or ''
    if pending.get('photo_new'):
        await _save_id_photo(db, bid, data, pending.get('photo_file_id'), pending.get('photo_type'))
    _fill_bank(data)
    pair_id = pair['id']
    file_id = pending.get('photo_file_id')
    media_type = pending.get('photo_type') or 'photo'
    # Picker clicks reuse the same panel message, so key the card by its own A message id.
    a_markup = None if key_by_notice else _card_keyboard(pair_id, source_id, arranged=True, data=data)
    notice = None
    notice_media = None
    if standalone and context is not None:
        notice, notice_media = await _send_standalone_card(
            context.bot, gid, file_id, media_type, _card_text(data), a_markup)
        if notice is None:
            return False, '排卡发送失败，请稍后重试'
        await _delete_missing_prompts(context.bot, gid, pending, prompt_ids)
    else:
        if file_id:
            try:
                if media_type == 'document' and hasattr(msg, 'reply_document'):
                    notice = await msg.reply_document(document=file_id, caption=_card_text(data), reply_markup=a_markup)
                    notice_media = 'document'
                elif hasattr(msg, 'reply_photo'):
                    notice = await msg.reply_photo(photo=file_id, caption=_card_text(data), reply_markup=a_markup)
                    notice_media = 'photo'
            except Exception as exc:
                notice = None
                logger.warning('Direct arrange photo send failed in A (%s: %s); falling back to plain text',
                               type(exc).__name__, exc)
        if notice is None:
            try:
                notice = await msg.reply_text(_card_text(data), reply_markup=a_markup)
            except TelegramError:
                return False, '排卡发送失败，请稍后重试'

    if key_by_notice:
        source_id = notice.message_id
        a_markup = _card_keyboard(pair_id, source_id, arranged=True, data=data)
        await _set_markup_by_id(context.bot, gid, notice.message_id, a_markup)

    # Send immutable 4-line synced card to peer group
    note_text = _card_text(data, arranged=True, b_group=True)
    note_markup = _b_note_keyboard(pair_id, source_id, data)
    note = None
    note_media = None
    if file_id:
        try:
            if media_type == 'document':
                note = await context.bot.send_document(
                    chat_id=pair['peer'], document=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'document'
            else:
                note = await context.bot.send_photo(
                    chat_id=pair['peer'], photo=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'photo'
        except Exception as exc:
            note = None
            logger.warning('Direct arrange photo send failed in peer (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if note is None:
        try:
            note = await context.bot.send_message(
                chat_id=pair['peer'], text=note_text, reply_markup=note_markup)
        except TelegramError:
            # Peer send failed: keep A card as draft with retry button so operator can retry cleanly.
            card_doc = {
                'id': pair_id, 'peer': pair['peer'], 'notice': notice.message_id,
                'data': data, 'arranged': False,
                'photo_file_id': file_id, 'photo_type': pending.get('photo_type'),
                'photo_reused': not pending.get('photo_new'), 'notice_media': notice_media,
            }
            await _write(db, _key(bid, 'card', gid, source_id), card_doc)
            pending_key = pending.get('_key') or _key(bid, 'card_pending', gid, uid)
            await _write(db, pending_key, None)
            await db.commit()
            await _set_markup_by_id(context.bot, gid, notice.message_id, _arrange_retry_keyboard(pair_id, source_id))
            await _archive_card(db, bid, gid, data, pending)
            return False, '排卡发送失败，请稍后重试'

    now_ts = time.time()
    card_doc = {
        'id': pair_id, 'peer': pair['peer'], 'notice': notice.message_id,
        'data': data, 'arranged': True, 'record_only': False,
        'note': note.message_id, 'notes': [note.message_id],
        'arranged_at': now_ts, 'note_media': note_media,
        'photo_file_id': file_id, 'photo_type': pending.get('photo_type'),
        'photo_reused': not pending.get('photo_new'), 'notice_media': notice_media,
    }
    await _write(db, _key(bid, 'msg', gid, source_id),
                 {'id': pair_id, 'peer': pair['peer'], 'message': note.message_id})
    await _write(db, _key(bid, 'msg', pair['peer'], note.message_id),
                 {'id': pair_id, 'peer': gid, 'message': source_id})
    await _write(db, _key(bid, 'card', gid, source_id), card_doc)
    pending_key = pending.get('_key') or _key(bid, 'card_pending', gid, uid)
    await _write(db, pending_key, None)
    await db.commit()
    await _archive_card(db, bid, gid, data, pending)
    await _refresh_day_lists(context.bot, db, bid, gid)
    return True, '已排卡，等待派单'


async def confirm_saved_identity(update, context):
    """确认排卡: one-step direct arrange from saved info, photo and amount (no extra draft)."""
    query = update.callback_query
    if not query or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        item = items[index]
        if await _has_active_arranged_card(db, bid, gid, item) or await _has_active_same_name_bank(db, bid, gid, item):
            return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
        pending = await _identity_pending(db, bid, pair, item, item.get('金额') or None)
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            nb_key = (gid, _name_bank_key(item) or f'msg:{query.message.message_id}')
            if nb_key in _REARRANGE_INFLIGHT:
                return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
            lock = _key(bid, 'card_confirm', gid, query.message.message_id)
            if await _read(db, lock):
                return await _safe_answer_query(query, '已发起排卡，请勿重复点击', show_alert=True)
            _REARRANGE_INFLIGHT.add(nb_key)
            try:
                if await _has_active_same_name_bank(db, bid, gid, item):
                    return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
                await _write(db, lock, {'ts': time.time(), 'by': uid})
                await db.commit()
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                ok, toast = await _direct_arrange_card(
                    db, query.message, bid, gid, uid, pair, pending, query.message.message_id, context)
                await _safe_answer_query(query, toast, show_alert=not ok)
            finally:
                _REARRANGE_INFLIGHT.discard(nb_key)
            return
        _remember_missing_prompt(pending, query.message)
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        try:
            await query.edit_message_text(_missing_text(missing), parse_mode=HTML,
                                          reply_markup=_missing_keyboard(missing))
        except TelegramError:
            pass
        await _safe_answer_query(query)


async def edit_saved_amount(update, context):
    """修改额度: strictly bind saved card to (gid, uid, card_identity) and wait for new amount only."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        item = items[index]
        pending = await _identity_pending(db, bid, pair, item, None)
        pending['saved_amount_only'] = True
        pending['owner_uid'] = uid
        pending['card_identity'] = _identity_id(item)
        pending['prompt_msg_id'] = query.message.message_id if query.message else None
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        last = item.get('金额')
        hint = f'（上次额度：{last}）' if last else ''
    try:
        await query.edit_message_text(
            f'<b>修改额度</b>\n\n请发送新的额度{_h(hint)}，收到后直接排卡。\n30 分钟内有效。',
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton('‹ 返回', callback_data=f'yamcardamtback:{index}'),
                InlineKeyboardButton('取消', callback_data='yamcardpickcancel'),
            ]]))
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def back_from_saved_amount(update, context):
    """[‹ 返回] on the 修改额度 prompt: back to that card's 请确认排卡信息 and drop the amount-waiting state."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        # Replace the saved-card amount-edit pending with the plain 排卡 entry session,
        # so a number typed later cannot generate this saved card.
        await _write(db, _key(bid, 'card_pending', gid, uid), {
            'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
            'data': {}, 'has_photo': False, 'amount': None})
        await db.commit()
        text = _identity_summary_text(items[index])
    try:
        await query.edit_message_text(text, reply_markup=_confirm_keyboard(index), parse_mode=HTML)
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def start_collect_card(update, context):
    """Send 排卡 to start collecting. Reply to existing info, or send info next.

    A card is generated only when 卡信息 + 身份证照片 + 额度 are all present
    (a stored ID photo for the same 姓名/卡号 counts as the photo).
    """
    if not _group(update):
        return
    msg, gid, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if _is_b_group(gid):
            return await msg.reply_text(A_GROUP_ONLY_TEXT)
        if not await is_operator(uid, gid, db):
            return await msg.reply_text('<b>无法排卡</b>\n只有授权操作人可以排卡。', parse_mode=HTML)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await msg.reply_text('<b>无法排卡</b>\n排卡功能未开启，无法排卡。', parse_mode=HTML)
        if not msg.reply_to_message:
            saved = await _load_archive(db, bid, gid)
            if saved:
                await _write(db, _key(bid, 'card_pending', gid, uid), {
                    'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                    'data': {}, 'has_photo': False, 'amount': None})
                await db.commit()
                sent = await msg.reply_text(
                    PAIKA_ENTRY_TEXT,
                    reply_markup=_saved_identity_keyboard(
                        saved, 0, await _arranged_today_keys(db, bid, gid)), parse_mode=HTML)
                await _remember_picker(db, bid, gid, uid, getattr(sent, 'message_id', None), 0)
                await db.commit()
                return
        pending = {'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                   'data': {}, 'has_photo': False, 'amount': None}
        source_id = msg.message_id
        if msg.reply_to_message:
            _absorb(pending, msg.reply_to_message)
            source_id = msg.reply_to_message.message_id
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            if await _finish_card(db, msg, bid, gid, uid, pair, pending, source_id, context):
                return
            return
        sent = None
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        if msg.reply_to_message:
            sent = await msg.reply_text(_missing_text(missing), parse_mode=HTML,
                                        reply_markup=_missing_keyboard(missing))
        else:
            await msg.reply_text(
                '<b>💳 排卡</b>\n\n'
                '请直接发送：\n'
                '· 卡信息\n'
                '· 身份证照片\n'
                '· 额度\n\n'
                '30 分钟内有效', parse_mode=HTML, reply_markup=_paika_cancel_keyboard())
        _remember_missing_prompt(pending, sent)
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()


async def collect_card_info(update, context):
    """While collection is pending, gather card info, ID photo and amount from later messages.

    The pending collection belongs to the group: any member may continue one started by
    another operator. Each accepted partial submission refreshes the 30-minute TTL, and a
    collection that expired less than 24h ago is resumed instead of silently ignored.
    """
    if not _group(update):
        return
    msg, gid, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    text = msg.text or msg.caption or ''
    if text.strip() in ('排卡', '撤卡'):
        return
    if msg.reply_to_message:
        await relay_b_card_reply(update, context)
    if _is_b_group(gid):
        return
    async with asynccontextmanager(get_db)() as db:
        edit_key = _amt_edit_key(bid, gid, uid)
        edit = await _read(db, edit_key)
        if isinstance(edit, dict) and edit.get('expires', 0) >= time.time():
            if await _apply_amount_edit(db, context, msg, bid, gid, uid, edit_key, edit):
                return
        day_key = _day_note_key(bid, gid, uid)
        day_edit = await _read(db, day_key)
        if isinstance(day_edit, dict) and day_edit.get('expires', 0) >= time.time():
            if await _apply_day_remark(db, context, msg, bid, gid, uid, day_key, day_edit):
                return
        arch_edit_key = _archive_edit_key(bid, gid, uid)
        arch_edit = await _read(db, arch_edit_key)
        if isinstance(arch_edit, dict) and arch_edit.get('expires', 0) >= time.time():
            if await _apply_archive_edit(db, context, msg, bid, gid, uid, arch_edit_key, arch_edit):
                return
        own_key = _key(bid, 'card_pending', gid, uid)
        pending_key, pending = own_key, await _read(db, own_key)
        if not isinstance(pending, dict):
            pending_key, pending = await _find_group_pending(db, bid, gid, exclude_key=own_key)
        if not isinstance(pending, dict):
            if _looks_like_amount_attempt(text) and re.search(r'(?:金额|额度|备注)', text):
                await msg.reply_text('<b>当前没有进行中的排卡收录</b>\n请先发送「排卡」开始收录。', parse_mode=HTML)
            return
        now = time.time()
        expires = pending.get('expires', 0)
        if expires + CARD_PENDING_GRACE < now:
            if _looks_like_amount_attempt(text) and re.search(r'(?:金额|额度|备注)', text):
                await msg.reply_text('<b>排卡收录已超时</b>\n请重新发送「排卡」后再发送资料。', parse_mode=HTML)
            return
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pending.get('pair'):
            return
        pending.setdefault('data', {})
        if pending.get('saved_amount_only'):
            # Strict saved-card amount edit: bound to owner_uid & card_identity, ignore media/profiles/casual chat.
            if pending.get('owner_uid') not in (None, uid) or _is_media_message(msg):
                return
            if _has_card_info(_parse_card_fields(text)):
                return  # never overwrite saved card fields with another person's profile
            new_amt = _parse_amount(text)
            replied = getattr(msg, 'reply_to_message', None)
            replied_to_prompt = bool(replied and pending.get('prompt_msg_id')
                                     and replied.message_id == pending['prompt_msg_id'])
            if not new_amt:
                if replied_to_prompt:
                    await msg.reply_text('<b>⚠️ 额度格式不正确</b>\n请发送额度（如 5万内 或 8）。', parse_mode=HTML)
                return
            if await _has_active_same_name_bank(db, bid, gid, pending.get('data') or {}):
                await _write(db, pending_key, None)
                await db.commit()
                await msg.reply_text(DUPLICATE_ACTIVE_TEXT)
                return
            pending['amount'] = new_amt
            pending['_key'] = pending_key
            photo_ok = await _resolve_photo(db, bid, pending)
            missing = _missing(pending, photo_ok)
            if not missing:
                await _clear_missing_prompts(context.bot, gid, pending)
                prompts = list(pending.get('missing_prompt_ids') or [])
                if isinstance(pending.get('prompt_msg_id'), int):
                    prompts.append(pending['prompt_msg_id'])
                ok, err = await _direct_arrange_card(
                    db, msg, bid, gid, uid, pair, pending, msg.message_id, context)
                if ok and prompts:
                    await _delete_missing_prompts(context.bot, gid, {'missing_prompt_ids': prompts})
                if not ok:
                    await msg.reply_text(err)
                elif pending.get('picker_msg_id'):
                    await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                                pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                return
            pending.pop('_key', None)
            pending.pop('saved_amount_only', None)
            await _clear_missing_prompts(context.bot, gid, pending)
            sent = await msg.reply_text(_missing_text(missing), parse_mode=HTML,
                                        reply_markup=_missing_keyboard(missing))
            _remember_missing_prompt(pending, sent)
            await _write(db, pending_key, pending)
            await db.commit()
            return
        if not _absorb(pending, msg):
            return  # unrelated message: leave it to the normal handlers
        pending['expires'] = now + CARD_PENDING_TTL
        pending['_key'] = pending_key
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            pending.pop('_key', None)
            pending['_key'] = pending_key
            await _clear_missing_prompts(context.bot, gid, pending)
            if pending.get('picker_msg_id'):
                # Completed a saved card picked from the 排卡 picker: arrange directly, keep picker.
                ok, err = await _direct_arrange_card(
                    db, msg, bid, gid, uid, pair, pending, msg.message_id, context,
                    standalone=True, key_by_notice=True)
                if not ok:
                    await msg.reply_text(err)
                await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                            pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                return
            had_prompt = bool(pending.get('missing_prompt_ids'))
            prompts = list(pending.get('missing_prompt_ids') or [])
            ok = await _finish_card(db, msg, bid, gid, uid, pair, pending, msg.message_id, context)
            if ok and had_prompt:
                await _delete_missing_prompts(context.bot, gid, {'missing_prompt_ids': prompts})
            return
        pending.pop('_key', None)
        await _clear_missing_prompts(context.bot, gid, pending)
        prefix = '已恢复之前超时的收录。\n\n' if expires < now else ''
        sent = await msg.reply_text(prefix + _missing_text(missing), parse_mode=HTML,
                                    reply_markup=_missing_keyboard(missing))
        _remember_missing_prompt(pending, sent)
        await _write(db, pending_key, pending)
        await db.commit()


async def pending_amount_preset(update, context):
    """[3万内]/[5万内]/[10万内]/[其他] on a 还缺少：额度 prompt of a pending 排卡 collection."""
    query = update.callback_query
    if not query or not query.message:
        return
    try:
        code = (query.data or '').split(':')[1]
    except IndexError:
        code = ''
    if code not in PENDING_AMOUNT_PRESETS and code != 'other':
        return await _safe_answer_query(query, '额度无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        own_key = _key(bid, 'card_pending', gid, uid)
        pending_key, pending = own_key, await _read(db, own_key)
        if not isinstance(pending, dict):
            pending_key, pending = await _find_group_pending(db, bid, gid, exclude_key=own_key)
        pair = await _active_pair(db, bid, gid)
        now = time.time()
        if (not isinstance(pending, dict) or pending.get('expires', 0) < now
                or not pair or pair['id'] != pending.get('pair')):
            await _set_query_markup(query, None)
            return await _safe_answer_query(query, PENDING_AMOUNT_EXPIRED_TOAST, show_alert=True)
        pending.setdefault('data', {})
        if code == 'other':
            pending['expires'] = now + CARD_PENDING_TTL
            _remember_missing_prompt(pending, query.message)
            await _write(db, pending_key, pending)
            await db.commit()
            text = '<b>请输入额度</b>（如 8万内、20万内 或直接发数字）\n30 分钟内有效。'
            try:
                await query.edit_message_text(text, parse_mode=HTML, reply_markup=_paika_cancel_keyboard())
            except TelegramError:
                pass
            return await _safe_answer_query(query)
        if pending_key in _PENDING_AMOUNT_INFLIGHT:
            return await _safe_answer_query(query, '正在生成卡片，请勿重复点击', show_alert=True)
        _PENDING_AMOUNT_INFLIGHT.add(pending_key)
        try:
            amount = f'{code}万内'
            saved_only = bool(pending.get('saved_amount_only'))
            if saved_only and pending.get('owner_uid') not in (None, uid):
                return await _safe_answer_query(query, '仅限发起修改额度的操作人', show_alert=True)
            if saved_only and await _has_active_same_name_bank(db, bid, gid, pending.get('data') or {}):
                await _write(db, pending_key, None)
                await db.commit()
                await _clear_missing_prompts(context.bot, gid, pending)
                await _set_query_markup(query, None)
                await query.message.reply_text(DUPLICATE_ACTIVE_TEXT)
                return await _safe_answer_query(query)
            pending['amount'] = amount
            pending['data']['金额'] = amount
            pending['_key'] = pending_key
            photo_ok = await _resolve_photo(db, bid, pending)
            missing = _missing(pending, photo_ok)
            if not missing:
                await _clear_missing_prompts(context.bot, gid, pending)
                await _set_query_markup(query, None)
                if saved_only:
                    ok, err = await _direct_arrange_card(
                        db, query.message, bid, gid, uid, pair, pending, query.message.message_id, context,
                        standalone=True, prompt_ids=(query.message.message_id,))
                    if not ok:
                        await query.message.reply_text(err)
                    elif pending.get('picker_msg_id'):
                        await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                                    pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                    return await _safe_answer_query(query, '已排卡，等待派单' if ok else None)
                ok = await _finish_card(
                    db, query.message, bid, gid, uid, pair, pending, query.message.message_id, context,
                    standalone=True, prompt_ids=(query.message.message_id,))
                if ok and pending.get('picker_msg_id'):
                    await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                                pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                if not ok:
                    pending.pop('_key', None)
                    await _write(db, pending_key, pending)
                    await db.commit()
                    return await _safe_answer_query(query, '卡片发送失败，请稍后重试', show_alert=True)
                return await _safe_answer_query(query, f'已改为 {amount}')
            # Still missing something else (e.g. photo removed meanwhile): keep collecting.
            pending.pop('_key', None)
            if saved_only:
                pending.pop('saved_amount_only', None)
            await _clear_missing_prompts(context.bot, gid, pending)
            await _set_query_markup(query, None)
            sent = await query.message.reply_text(_missing_text(missing), parse_mode=HTML,
                                                  reply_markup=_missing_keyboard(missing))
            _remember_missing_prompt(pending, sent)
            await _write(db, pending_key, pending)
            await db.commit()
            return await _safe_answer_query(query, f'已改为 {amount}')
        finally:
            _PENDING_AMOUNT_INFLIGHT.discard(pending_key)
