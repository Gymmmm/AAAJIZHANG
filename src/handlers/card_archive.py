"""Saved card identities, permissions, edits and private archive input."""
import json
import re
import time
from contextlib import asynccontextmanager
from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from ..models import SystemConfig, get_db
from .card_common import (
    ADMIN_ONLY_TEXT,
    A_GROUP_ONLY_TEXT,
    CARD_A_GROUP_ID,
    CARD_B_GROUP_ID,
    CARD_PENDING_GRACE,
    CARD_PENDING_TTL,
    PRIVATE_ARRANGE_TEXT,
    _active_pair,
    _callback_guard,
    _edit_query_text,
    _group,
    _input_cancel_keyboard,
    _is_b_group,
    _is_private,
    _is_withdrawn,
    _key,
    _read,
    _safe_answer_query,
    _write,
)
from .card_day import _arranged_today, _business_window, _db_utc_epoch
from .card_face import _identity_summary_text, _set_query_markup
from .card_fields import (
    _absorb,
    _bank_from_branch,
    _card_bank,
    _digits,
    _fill_bank,
    _id_photo_keys,
    _identity_id,
    _media_of,
    _name_bank_key,
    _parse_amount,
    _parse_card_fields,
    _parse_remark_amount,
    _resolve_photo,
    _save_id_photo,
)
from .card_state import STATUS_ARRANGED, is_completed as _is_completed
from .card_ux import (
    HTML,
    archive_status_dot as _archive_status_dot,
    h as _h,
    short_bank_name as _short_bank_name,
)
from .operator import is_bot_admin, is_operator


_ARCHIVE_CMD_RE = re.compile(r'^(?:/卡资料(?:@\w+)?|卡资料|查看卡资料)$')


async def _resolve_a_group_id(db, bid):
    """A group whose 卡资料 archive is shared with admin private chats."""
    prefix = _key(bid, 'pair') + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    members = {}
    for row in rows:
        try:
            gid = int(row.key[len(prefix):])
            pair = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(pair, dict) or not pair.get('enabled') or pair.get('peer') is None:
            continue
        other = await _read(db, _key(bid, 'pair', pair['peer']))
        if isinstance(other, dict) and other.get('enabled') and other.get('peer') == gid \
                and other.get('id') == pair.get('id'):
            members[gid] = pair
    if CARD_A_GROUP_ID in members:
        return CARD_A_GROUP_ID
    for gid, pair in members.items():
        if pair.get('peer') == CARD_B_GROUP_ID and gid != CARD_B_GROUP_ID:
            return gid
    candidates = sorted(g for g in members if g != CARD_B_GROUP_ID)
    if not candidates:
        return CARD_A_GROUP_ID
    with_data = []
    for gid in candidates:
        for kind in ('card', 'card_archive'):
            found = await db.scalar(select(SystemConfig.key).where(
                SystemConfig.key.startswith(_key(bid, kind, gid) + ':', autoescape=True)).limit(1))
            if found is None and kind == 'card_archive':
                found = await db.scalar(select(SystemConfig.key).where(
                    SystemConfig.key == _key(bid, kind, gid)).limit(1))
            if found is not None:
                with_data.append(gid)
                break
    if len(set(with_data)) == 1:
        return with_data[0]
    return max(candidates)


async def _archive_scope(update, context, db, callback=False):
    """Archive access scope: (chat_id, archive_gid, bid, uid, private) or None after refusing.

    chat_id keys per-chat sessions; archive_gid is the A group owning the shared archive.
    """
    query = update.callback_query if callback else None
    bid = context.bot.id
    uid = update.effective_user.id if update.effective_user else None
    if _is_private(update):
        chat_id = update.effective_chat.id
        if not is_bot_admin(uid):
            if callback:
                await _safe_answer_query(query, ADMIN_ONLY_TEXT, show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(ADMIN_ONLY_TEXT)
            return None
        return chat_id, await _resolve_a_group_id(db, bid), bid, uid, True
    if callback:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return None
        gid, bid, uid = ids
        return gid, gid, bid, uid, False
    if not _group(update):
        return None
    msg, gid = update.effective_message, update.effective_chat.id
    if _is_b_group(gid):
        await msg.reply_text(A_GROUP_ONLY_TEXT)
        return None
    if not await is_operator(uid, gid, db):
        await msg.reply_text('<b>无法查看卡资料</b>\n只有授权操作人可以查看卡资料。', parse_mode=HTML)
        return None
    return gid, gid, bid, uid, False


def _private_pending_key(bid, chat_id, uid):
    return _key(bid, 'card_pending', chat_id, uid)


def _missing_archive_entry(pending, photo_ok):
    missing = []
    data = _fill_bank(pending.get('data') or {})
    pending['data'] = data
    for field in ('姓名', '银行', '卡号', '开户行'):
        if not (data.get(field) or '').strip():
            missing.append(field)
    if not photo_ok:
        missing.append('身份证照片')
    return missing


def _archive_key(bid, gid):
    return _key(bid, 'card_archive', gid)


async def _load_archive(db, bid, gid):
    """Saved identities for this group, newest first. Includes cards generated before the archive existed."""
    items = await _read(db, _archive_key(bid, gid))
    items = [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    known = {_identity_id(x) for x in items}
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    legacy = []
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not isinstance(card.get('data'), dict):
            continue
        data = card['data']
        ident = _identity_id(data)
        if not ident or ident in known:
            continue
        known.add(ident)
        stamp = row.updated_at.timestamp() if getattr(row, 'updated_at', None) else 0
        legacy.append({
            '姓名': data.get('姓名', ''), '银行': data.get('银行', ''), '卡号': data.get('卡号', ''),
            '开户行': data.get('开户行', ''), '金额': data.get('金额', ''),
            '备注': data.get('备注', ''),
            'photo_file_id': card.get('photo_file_id'), 'photo_type': card.get('photo_type'),
            'ts': stamp,
        })
    legacy.sort(key=lambda x: x.get('ts') or 0, reverse=True)
    deleted = await _read(db, _archive_deleted_key(bid, gid))
    deleted = set(deleted) if isinstance(deleted, list) else set()
    return [x for x in items + legacy if _identity_id(x) not in deleted]


def _archive_deleted_key(bid, gid):
    return _key(bid, 'card_archive_del', gid)


def _archive_token(item) -> str:
    import hashlib
    return hashlib.sha256(_identity_id(item).encode()).hexdigest()[:10]


async def _archive_card(db, bid, gid, data, pending):
    try:
        items = await _load_archive(db, bid, gid)
        ident = _identity_id(data)
        old = next((x for x in items if _identity_id(x) == ident), None) if ident else None
        entry = {
            '姓名': data.get('姓名', ''), '银行': data.get('银行', ''), '卡号': data.get('卡号', ''),
            '开户行': data.get('开户行', ''), '金额': data.get('金额', ''),
            '备注': data.get('备注', '') or (old or {}).get('备注', ''),
            'photo_file_id': pending.get('photo_file_id') or (old or {}).get('photo_file_id'),
            'photo_type': pending.get('photo_type') or (old or {}).get('photo_type'),
            'ts': time.time(),
        }
        items = [x for x in items if not ident or _identity_id(x) != ident]
        items.insert(0, entry)
        if ident:
            deleted = await _read(db, _archive_deleted_key(bid, gid))
            if isinstance(deleted, list) and ident in deleted:
                await _write(db, _archive_deleted_key(bid, gid), [d for d in deleted if d != ident])
        await _write(db, _archive_key(bid, gid), items[:200])
        await db.commit()
    except Exception:
        pass


ARCHIVE_PAGE_SIZE = 8


def _identity_label(item, *, short_bank: bool = False) -> str:
    '''Button label: name plus bank; bank from 银行 or extracted from 开户行. Never card tail digits.'''
    item = item or {}
    name = (item.get('姓名') or '').strip()
    bank = _card_bank(item)
    if short_bank and bank:
        bank = _short_bank_name(bank)
    if name and bank:
        return f'{name}（{bank}）'
    return name or bank or '未命名'


def _archive_pages(items) -> int:
    return max(1, (len(items) + ARCHIVE_PAGE_SIZE - 1) // ARCHIVE_PAGE_SIZE)


def _archive_clamp_page(page, items) -> int:
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    return max(0, min(page, _archive_pages(items) - 1))


def _archive_list_keyboard(items, status_map=None, page=0):
    status_map = status_map or {}
    page = _archive_clamp_page(page, items)
    pages = _archive_pages(items)
    lo = page * ARCHIVE_PAGE_SIZE
    rows = []
    for i, x in enumerate(items[lo:lo + ARCHIVE_PAGE_SIZE], lo):
        dot = _archive_status_dot(status_map.get(i, ''))
        suffix = f' {dot}' if dot else ''
        label = f'{i + 1}. {_identity_label(x, short_bank=True)}{suffix}'
        rows.append([InlineKeyboardButton(label, callback_data=f'yamcardview:{i}')])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton('‹ 上页', callback_data=f'yamcardlist:{page - 1}'))
        nav.append(InlineKeyboardButton(f'{page + 1}/{pages}', callback_data='yamcardnoop'))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton('下页 ›', callback_data=f'yamcardlist:{page + 1}'))
        rows.append(nav)
    rows.append([
        InlineKeyboardButton('➕ 新增', callback_data='yamcardnew'),
        InlineKeyboardButton('收起', callback_data='yamcardarchiveclose'),
    ])
    return InlineKeyboardMarkup(rows)


def _archive_list_text(items) -> str:
    return f'<b>📚 卡资料</b>（共 {len(items)} 条）'


def _archive_detail_keyboard(index, item, private=False, online_status=None):
    if online_status:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton('‹ 返回列表', callback_data='yamcardlist'),
        ]])
    token = _archive_token(item)
    first = [InlineKeyboardButton('✏️ 修改', callback_data=f'yamcardmod:{index}:{token}')]
    if not private:
        first.insert(0, InlineKeyboardButton('💳 立即排卡', callback_data=f'yamcardarrnow:{index}:{token}'))
    return InlineKeyboardMarkup([
        first,
        [
            InlineKeyboardButton('🗑 删除', callback_data=f'yamcarddel:{index}:{token}'),
            InlineKeyboardButton('‹ 返回列表', callback_data='yamcardlist'),
        ],
    ])


def _identity_detail_text(item, *, online_status=None, private=False) -> str:
    lines = [
        '<b>📚 卡资料详情</b>',
        '',
        f"姓名：{_h(item.get('姓名') or '—')}",
        f"银行：{_h(_card_bank(item) or '—')}",
        f"卡号：{_h(item.get('卡号') or '—')}",
        f"开户行：{_h(item.get('开户行') or '—')}",
        f"额度：{_h(item.get('金额') or '—')}",
    ]
    if str(item.get('备注') or '').strip():
        lines.append(f"备注：{_h(item.get('备注').strip())}")
    lines.append('身份证：' + ('有' if item.get('photo_file_id') else '无'))
    if online_status:
        lines.append('')
        lines.append('⚠️ 在线中，请在排卡群处理' if private else '⚠️ 在线中，请先完结或撤卡')
    return '\n'.join(lines)


async def _archive_online_status_map(db, bid, gid, items) -> dict:
    """Map archive index -> active online status (⌛/🔵/🛑) for cards currently online in A group."""
    _, _, day_items = await _arranged_today(db, bid, gid)
    active = [x for x in day_items if not x.get('withdrawn') and not x.get('completed')]
    if not active:
        return {}
    by_ident = {}
    by_digits = {}
    for x in active:
        st = x.get('status') or STATUS_ARRANGED
        ident = _identity_id(x.get('data'))
        digs = _digits((x.get('data') or {}).get('卡号'))
        if ident:
            by_ident[ident] = st
        if digs:
            by_digits[digs] = st
    out = {}
    for i, item in enumerate(items):
        st = by_ident.get(_identity_id(item)) or by_digits.get(_digits(item.get('卡号')))
        if st:
            out[i] = st
    return out


async def show_card_archive(update, context):
    """卡资料 / /卡资料 / 查看卡资料: list cards recorded in this group."""
    msg = update.effective_message
    async with asynccontextmanager(get_db)() as db:
        scope = await _archive_scope(update, context, db)
        if not scope:
            return
        chat_id, gid, bid, uid, private = scope
        items = await _load_archive(db, bid, gid)
        status_map = await _archive_online_status_map(db, bid, gid, items)
    await msg.reply_text(
        _archive_list_text(items),
        reply_markup=_archive_list_keyboard(items, status_map=status_map, page=0),
        parse_mode=HTML,
    )


async def view_card_archive(update, context):
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        index = int(query.data.split(':')[1])
    except (ValueError, IndexError):
        return await _safe_answer_query(query, '卡资料无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        scope = await _archive_scope(update, context, db, callback=True)
        if not scope:
            return
        chat_id, gid, bid, uid, private = scope
        items = await _load_archive(db, bid, gid)
        if index < 0 or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新打开', show_alert=True)
        status_map = await _archive_online_status_map(db, bid, gid, items)
        online_status = status_map.get(index)
    try:
        await query.edit_message_text(
            _identity_detail_text(items[index], online_status=online_status, private=private),
            reply_markup=_archive_detail_keyboard(index, items[index], private, online_status=online_status),
            parse_mode=HTML,
        )
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _archive_callback_item(update, context, db):
    """Resolve a 卡资料 detail callback to (gid, bid, items, index). Answers and returns None on failure."""
    query = update.callback_query
    scope = await _archive_scope(update, context, db, callback=True)
    if not scope:
        return None
    chat_id, gid, bid, uid, private = scope
    parts = query.data.split(':')
    try:
        index = int(parts[1])
    except (ValueError, IndexError):
        await _safe_answer_query(query, '卡资料无效', show_alert=True)
        return None
    items = await _load_archive(db, bid, gid)
    token = parts[2] if len(parts) > 2 else None
    if token and not (0 <= index < len(items) and _archive_token(items[index]) == token):
        index = next((i for i, x in enumerate(items) if _archive_token(x) == token), -1)
    if index < 0 or index >= len(items):
        await _safe_answer_query(query, '卡资料已更新，请重新发送「卡资料」', show_alert=True)
        return None
    return gid, bid, items, index, chat_id, private


async def show_archive_list(update, context):
    """‹ 返回列表 / pagination: show the 卡资料 list."""
    query = update.callback_query
    if not query:
        return
    page = 0
    if query.data and ':' in query.data:
        try:
            page = int(query.data.split(':')[1])
        except ValueError:
            page = 0
    async with asynccontextmanager(get_db)() as db:
        scope = await _archive_scope(update, context, db, callback=True)
        if not scope:
            return
        chat_id, gid, bid, uid, private = scope
        items = await _load_archive(db, bid, gid)
        status_map = await _archive_online_status_map(db, bid, gid, items)
    await _edit_query_text(
        query, _archive_list_text(items),
        _archive_list_keyboard(items, status_map=status_map, page=page),
    )
    await _safe_answer_query(query)


async def close_card_archive(update, context):
    """[收起] on 卡资料: delete the list/detail message."""
    query = update.callback_query
    if not query or not query.message:
        return
    try:
        await context.bot.delete_message(chat_id=query.message.chat_id, message_id=query.message.message_id)
    except TelegramError:
        await _set_query_markup(query, None)
    await _safe_answer_query(query)


async def delete_archive_prompt(update, context):
    """🗑 删除 on a 卡资料 detail page: ask for confirmation first."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
    item = items[index]
    token = _archive_token(item)
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'yamcarddelok:{index}:{token}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcarddelno:{index}:{token}'),
    ]])
    await _edit_query_text(query, f'<b>确认删除</b>\n\n确认删除「{_h(_identity_label(item))}」的卡资料？', markup)
    await _safe_answer_query(query, '确认删除？')


async def cancel_archive_delete(update, context):
    """❌ 取消: restore the 卡资料 detail page."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
    await _edit_query_text(query, _identity_detail_text(items[index]),
                           _archive_detail_keyboard(index, items[index], private))
    await _safe_answer_query(query, '已取消删除')


async def _forget_unused_photo(db, bid, removed, remaining):
    """Drop saved ID-photo index entries of a deleted profile unless another profile still uses them."""
    still_used = set()
    for other in remaining:
        still_used.update(_id_photo_keys(bid, other))
    for key in _id_photo_keys(bid, removed):
        if key not in still_used:
            await _write(db, key, None)


async def confirm_archive_delete(update, context):
    """✅ 确认: remove the profile from the saved 卡资料 (historical cards untouched)."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
        removed = items[index]
        ident = _identity_id(removed)
        stored = await _read(db, _archive_key(bid, gid))
        stored = [x for x in stored if isinstance(x, dict)] if isinstance(stored, list) else []
        stored = [x for x in stored if _identity_id(x) != ident]
        await _write(db, _archive_key(bid, gid), stored)
        deleted = await _read(db, _archive_deleted_key(bid, gid))
        deleted = list(deleted) if isinstance(deleted, list) else []
        if ident and ident not in deleted:
            deleted.append(ident)
        await _write(db, _archive_deleted_key(bid, gid), deleted[-500:])
        remaining = [x for i, x in enumerate(items) if i != index]
        await _forget_unused_photo(db, bid, removed, remaining)
        await db.commit()
    await _edit_query_text(
        query,
        f'<b>已删除「{_h(_identity_label(removed))}」的卡资料。</b>\n\n' + _archive_list_text(remaining),
        _archive_list_keyboard(remaining))
    await _safe_answer_query(query, '已删除')


def _archive_edit_key(bid, gid, uid):
    return _key(bid, 'archive_edit', gid, uid)


ARRANGED_EDIT_BLOCKED_TEXT = '该卡在线中，请先完结或撤卡后再修改'
ARRANGED_EDIT_BLOCKED_HTML = '<b>该卡在线中，请先完结或撤卡后再修改</b>'


async def _has_active_same_name_bank(db, bid, gid, item) -> bool:
    """True if an online card (排卡中 / 已派单 / 撤卡待确认) with the same 姓名 + 银行
    exists in the current 19:00 business-day window. Unlike _has_active_arranged_card,
    a shared 卡号 alone does not count: the duplicate guard is strictly 姓名 + 银行."""
    target = _name_bank_key(item or {})
    if not target or '|' not in target:
        return await _has_active_arranged_card(db, bid, gid, item)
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
        if _name_bank_key(card.get('data') or {}) == target:
            return True
    return False


async def _has_active_arranged_card(db, bid, gid, item) -> bool:
    """True if this profile (by 姓名+银行 or 卡号) has an unclosed arranged card in the current 19:00 window."""
    start, end = _business_window()
    lo, hi = start.timestamp(), end.timestamp()
    target_ident = _identity_id(item)
    target_digits = _digits((item or {}).get('卡号'))
    if not target_ident and not target_digits:
        return False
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
        if _is_withdrawn(card) or _is_completed(card) or original_id in confirmed:
            continue
        if card.get('voided'):
            continue
        # 全部切: an unclosed card arranged before the latest 19:00 cutoff is no longer
        # online, so the profile can be re-arranged (会重排) in the new business day.
        ts = card.get('arranged_at')
        if not ts:
            link = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == _key(bid, 'msg', gid, original_id)))
            ts = _db_utc_epoch(link.created_at) if link is not None else None
        if not ts or not (lo <= ts < hi):
            continue
        cdata = card.get('data') or {}
        same_ident = bool(target_ident and _identity_id(cdata) == target_ident)
        same_num = bool(target_digits and _digits(cdata.get('卡号')) == target_digits)
        if same_ident or same_num:
            return True
    return False


async def cancel_archive_input(update, context):
    """[❌ 取消] on 卡资料 新增 / 修改 prompt: clear pending input and delete prompt."""
    query = update.callback_query
    if not query or not query.message:
        return
    chat_id, bid, uid = query.message.chat_id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        await _write(db, _archive_edit_key(bid, chat_id, uid), None)
        await _write(db, _private_pending_key(bid, chat_id, uid), None)
        await _write(db, _key(bid, 'card_pending', chat_id, uid), None)
        await db.commit()
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=query.message.message_id)
    except TelegramError:
        await _set_query_markup(query, None)
    await _safe_answer_query(query, '已取消')


async def arrange_archive_now(update, context):
    """💳 立即排卡 on a 卡资料 detail page: show in-place [✅ 确认排卡][❌ 取消]."""
    query = update.callback_query
    if not query or not query.data:
        return
    if _is_private(update):
        if not is_bot_admin(update.effective_user.id):
            return await _safe_answer_query(query, ADMIN_ONLY_TEXT, show_alert=True)
        return await _safe_answer_query(query, PRIVATE_ARRANGE_TEXT, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
        if await _has_active_arranged_card(db, bid, gid, items[index]):
            return await _safe_answer_query(query, '该卡在线中，请先完结或撤卡', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardok:{index}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardview:{index}'),
    ]])
    await _edit_query_text(query, _identity_summary_text(items[index]), markup)
    await _safe_answer_query(query)


async def edit_archive_prompt(update, context):
    """✏️ 修改 on a 卡资料 detail page: prompt with inline [❌ 取消] button."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
        uid = update.effective_user.id
        item = items[index]
        if await _has_active_arranged_card(db, bid, gid, item):
            return await _safe_answer_query(query, ARRANGED_EDIT_BLOCKED_TEXT, show_alert=True)
        await _write(db, _archive_edit_key(bid, chat_id, uid), {
            'archive_gid': gid,
            'ident': _identity_id(item),
            'token': _archive_token(item),
            'msg_id': query.message.message_id if query.message else None,
            'expires': time.time() + CARD_PENDING_TTL,
        })
        await db.commit()
    try:
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=(f'<b>✏️ 修改卡资料</b>\n{_h(_identity_label(item))}\n'
                  '请回复本条消息，输入要更新的资料、身份证照片或额度。'),
            reply_to_message_id=query.message.message_id if query.message else None,
            allow_sending_without_reply=True,
            reply_markup=_input_cancel_keyboard(),
            parse_mode=HTML,
        )
        if sent and getattr(sent, 'message_id', None):
            async with asynccontextmanager(get_db)() as db:
                ed = await _read(db, _archive_edit_key(bid, chat_id, uid))
                if isinstance(ed, dict):
                    ed['prompt_msg_id'] = sent.message_id
                    await _write(db, _archive_edit_key(bid, chat_id, uid), ed)
                    await db.commit()
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _apply_archive_edit(db, context, msg, bid, gid, uid, edit_key, edit) -> bool:
    """Apply updated fields, photo, or amount to a saved 卡资料 profile."""
    text = msg.text or msg.caption or ''
    fields = _parse_card_fields(text)
    media = _media_of(msg)
    amount = _parse_amount(text) or _parse_remark_amount(text)
    if not fields and not media and not amount:
        return False
    chat_id = gid
    gid = edit.get('archive_gid') or gid
    items = await _load_archive(db, bid, gid)
    target_ident = edit.get('ident')
    target_token = edit.get('token')
    old = next((x for x in items if _identity_id(x) == target_ident), None)
    if old is None and target_token:
        old = next((x for x in items if _archive_token(x) == target_token), None)
    if old is None:
        await _write(db, edit_key, None)
        await db.commit()
        await msg.reply_text('<b>该卡资料已不存在</b>\n请重新打开「卡资料」。', parse_mode=HTML)
        return True
    if await _has_active_arranged_card(db, bid, gid, old):
        await _write(db, edit_key, None)
        await db.commit()
        await msg.reply_text(ARRANGED_EDIT_BLOCKED_HTML, parse_mode=HTML)
        return True
    updated = dict(old)
    for k in ('姓名', '银行', '卡号', '开户行'):
        if fields.get(k):
            updated[k] = fields[k]
    if fields.get('开户行') and not fields.get('银行'):
        extracted = _bank_from_branch(updated.get('开户行'))
        if extracted:
            updated['银行'] = extracted
    elif not updated.get('银行'):
        updated['银行'] = _bank_from_branch(updated.get('开户行'))
    if amount:
        updated['金额'] = amount
    if media:
        updated['photo_file_id'] = media['file_id']
        updated['photo_type'] = media.get('type') or 'photo'
    updated['ts'] = time.time()
    old_ident = _identity_id(old)
    new_ident = _identity_id(updated)
    stored = await _read(db, _archive_key(bid, gid))
    stored = [x for x in stored if isinstance(x, dict)] if isinstance(stored, list) else []
    stored = [x for x in stored if _identity_id(x) not in (old_ident, new_ident)]
    stored.insert(0, updated)
    await _write(db, _archive_key(bid, gid), stored[:200])
    deleted = await _read(db, _archive_deleted_key(bid, gid))
    deleted = list(deleted) if isinstance(deleted, list) else []
    if old_ident and old_ident != new_ident and old_ident not in deleted:
        deleted.append(old_ident)
    if new_ident and new_ident in deleted:
        deleted = [d for d in deleted if d != new_ident]
    await _write(db, _archive_deleted_key(bid, gid), deleted[-500:])
    if updated.get('photo_file_id'):
        await _save_id_photo(db, bid, updated, updated['photo_file_id'], updated.get('photo_type'))
    await _write(db, edit_key, None)
    await db.commit()
    await msg.reply_text('<b>✅ 卡资料已更新</b>\n\n' + _identity_detail_text(updated),
                         reply_markup=_archive_detail_keyboard(0, updated, chat_id != gid),
                         parse_mode=HTML)
    return True


async def collect_private_archive(update, context) -> bool:
    """Admin private chat: continue a 卡资料 新增 / 修改 session. Returns True if handled."""
    if not _is_private(update) or not update.effective_message:
        return False
    msg, chat_id, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    if not is_bot_admin(uid):
        return False
    async with asynccontextmanager(get_db)() as db:
        edit_key = _archive_edit_key(bid, chat_id, uid)
        edit = await _read(db, edit_key)
        if isinstance(edit, dict) and edit.get('expires', 0) >= time.time():
            if await _apply_archive_edit(db, context, msg, bid, chat_id, uid, edit_key, edit):
                return True
        pending_key = _private_pending_key(bid, chat_id, uid)
        pending = await _read(db, pending_key)
        if not isinstance(pending, dict) or not pending.get('archive_only'):
            return False
        now = time.time()
        if pending.get('expires', 0) + CARD_PENDING_GRACE < now:
            return False
        archive_gid = pending.get('archive_gid') or await _resolve_a_group_id(db, bid)
        pending.setdefault('data', {})
        if not _absorb(pending, msg):
            return False
        pending['expires'] = now + CARD_PENDING_TTL
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing_archive_entry(pending, photo_ok)
        if missing:
            await _write(db, pending_key, pending)
            await db.commit()
            await msg.reply_text(
                '<b>还缺少：' + '、'.join(missing) + '</b>\n请继续发送补齐后保存到卡资料。\n30 分钟内有效。',
                parse_mode=HTML, reply_markup=_input_cancel_keyboard())
            return True
        data = dict(pending.get('data') or {})
        if pending.get('amount'):
            data['金额'] = pending['amount']
        _fill_bank(data)
        if pending.get('photo_new') and pending.get('photo_file_id'):
            await _save_id_photo(db, bid, data, pending['photo_file_id'], pending.get('photo_type'))
        await _write(db, pending_key, None)
        await db.commit()
        await _archive_card(db, bid, archive_gid, data, pending)
        items = await _load_archive(db, bid, archive_gid)
    await msg.reply_text('<b>✅ 已保存到卡资料</b>\n\n' + _archive_list_text(items),
                         reply_markup=_archive_list_keyboard(items), parse_mode=HTML)
    return True


async def handle_private_card_archive(update, context) -> bool:
    """Private chat entry: 卡资料 command (admin only) or an active admin archive session."""
    if not _is_private(update) or not update.effective_message:
        return False
    msg = update.effective_message
    text = (msg.text or '').strip()
    if text and _ARCHIVE_CMD_RE.match(text):
        if not is_bot_admin(update.effective_user.id):
            await msg.reply_text(ADMIN_ONLY_TEXT)
            return True
        await show_card_archive(update, context)
        return True
    if msg.text and not msg.photo and not msg.document:
        from . import query as _query
        if _query.Z_AMOUNT_RE.match(msg.text) or text.lower().lstrip('/') == 'h0':
            return False
    return await collect_private_archive(update, context)
