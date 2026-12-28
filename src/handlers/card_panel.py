"""Daily list rendering, action pickers and open panel refresh."""
from contextlib import asynccontextmanager
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from . import card_messages as messages
from ..models import get_db
from .card_amount import _edit_notice_full
from .card_common import _active_pair, _group, _is_b_group
from .card_day import _arranged_today, _business_window
from .card_fields import _card_bank
from .card_messages import A_GROUP_ONLY_TEXT
from .card_state import (
    STATUS_ARRANGED,
    STATUS_COMPLETED,
    STATUS_DISPATCHED,
    STATUS_WITHDRAWN,
    STATUS_WITHDRAW_PENDING,
    card_status as _card_status,
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
)
from .card_store import _key, _read, _write
from .card_ux import (
    HTML,
    card_ident_line as _card_ident_line,
    compact_amount as _compact_amount,
    h as _h,
    short_bank_name as _short_bank_name,
    status_badge as _status_badge,
    status_title as _status_title,
)
from .operator import is_operator


def _split_day_items(items):
    active = [x for x in items if not x.get('withdrawn') and not x.get('completed')]
    finished = [x for x in items if x.get('withdrawn') or x.get('completed')]
    return active, finished


def _day_flat_items(items):
    """All latest-round cards in one list: 🛑 -> ⌛ -> 🔵 -> 🟣 -> 🔴."""
    rank = {
        STATUS_WITHDRAW_PENDING: 0,
        STATUS_ARRANGED: 1,
        STATUS_DISPATCHED: 2,
        STATUS_COMPLETED: 3,
        STATUS_WITHDRAWN: 4,
    }
    active_statuses = (STATUS_WITHDRAW_PENDING, STATUS_ARRANGED, STATUS_DISPATCHED)

    def key(x):
        status = x.get('status') or STATUS_ARRANGED
        prio = 0 if (status in active_statuses and (x.get('data') or {}).get('优先')) else 1
        when = x.get('ts') or 0
        if status in (STATUS_COMPLETED, STATUS_WITHDRAWN):
            when = -(x.get('closed_at') or when)
        return (rank.get(status, 1), prio, when, x.get('original') or 0)

    return sorted(items, key=key)


DAY_PAGE_SIZE = 5


def _day_pages(items) -> int:
    return max(1, (len(items) + DAY_PAGE_SIZE - 1) // DAY_PAGE_SIZE)


def _clamp_page(page, items) -> int:
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    return max(0, min(page, _day_pages(items) - 1))


def _day_window_label(start, end) -> str:
    if start is None or end is None:
        start, end = _business_window()
    return f'{start:%m-%d} {start:%H:%M} — {end:%m-%d} {end:%H:%M}'


DAY_FIELD_SEP = '  ｜  '


def _day_card_line(item) -> str:
    """Format one card row in the 当日排卡 body: 🟢  姓名  ｜  银行  ｜  额度."""
    data = item.get('data') or {}
    name = _h(str(data.get('姓名') or '未命名').strip() or '未命名')
    short_bank = _h(_short_bank_name(_card_bank(data)))
    amt = _h(str(data.get('金额') or '').strip())
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    finished = status in (STATUS_WITHDRAWN, STATUS_COMPLETED) or item.get('withdrawn') or item.get('completed')
    if finished:
        icon = '🔴' if (status == STATUS_WITHDRAWN or item.get('withdrawn')) else '🟣'
        parts = [name]
        if short_bank:
            parts.append(short_bank)
        if amt:
            parts.append(amt)
        return f'{icon}  ' + DAY_FIELD_SEP.join(parts)
    if status == STATUS_DISPATCHED or item.get('dispatched'):
        icon = '🔵'
    else:
        icon = '🟢' if item.get('received') else '⚪'
    parts = [name]
    if short_bank:
        parts.append(short_bank)
    if data.get('优先'):
        parts.append(f'★ {amt}' if amt else '★ 优先')
    elif amt:
        parts.append(amt)
    line = f'{icon}  ' + DAY_FIELD_SEP.join(parts)
    if status == STATUS_WITHDRAW_PENDING or item.get('pending_withdraw'):
        line += '（拉停跟进中）' if item.get('withdraw_followed_up') else '（撤卡待确认）'
    return line


def _day_counts(items):
    active, finished = _split_day_items(items)
    n_dispatched = sum(1 for x in active if x.get('dispatched') or x.get('status') == STATUS_DISPATCHED)
    return len(active) - n_dispatched, n_dispatched, len(finished)


DAY_DIVIDER = '────────────────────'


def _arranged_today_text(start, end, items, page=0) -> str:
    """当日排卡 body (HTML): bold title, date window, full-width divider, bold counts, spaced sections."""
    if not items:
        return '<b>当日排卡</b>\n\n今日暂无排卡记录'
    if start is None or end is None:
        start, end = _business_window()
    n_arranging, n_dispatched, n_finished = _day_counts(items)
    lines = [
        '<b>当日排卡</b>',
        _day_window_label(start, end),
        DAY_DIVIDER,
        f'排卡中 <b>{n_arranging}</b>　｜　已派单 <b>{n_dispatched}</b>　｜　已下卡 <b>{n_finished}</b>',
    ]
    flat = _day_flat_items(items)
    page = _clamp_page(page, flat)
    offset = page * DAY_PAGE_SIZE
    page_items = flat[offset:offset + DAY_PAGE_SIZE]
    page_active = [x for x in page_items if not x.get('withdrawn') and not x.get('completed')]
    page_finished = [x for x in page_items if x.get('withdrawn') or x.get('completed')]
    if page_active:
        lines += ['', '<b>排卡中</b>', '']
        lines.append('\n'.join(_day_card_line(x) for x in page_active))
    if page_finished:
        lines += ['', '<b>已下卡</b>', '']
        lines.append('\n'.join(_day_card_line(x) for x in page_finished))
    return '\n'.join(lines)


def _day_finished_text(start, end, finished, page=0) -> str:
    head = '<b>📁 已下卡</b>\n' + _day_window_label(start, end)
    if not finished:
        return head + '\n暂无已下卡卡片'
    return head + f'\n共 {len(finished)} 张'


def _day_row_label(index, item) -> str:
    data = item.get('data') or {}
    name = str(data.get('姓名') or '未命名').strip()
    amt = _compact_amount(data.get('金额') or '')
    short_bank = _short_bank_name(_card_bank(data))
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    badge = _status_badge(status)
    star = '🌟' if (data.get('优先') and status in (STATUS_ARRANGED, STATUS_DISPATCHED)) else ''
    left = f'{index}｜{badge} {star}{name} {amt}'.strip()
    return f'{left}｜{short_bank}' if short_bank else left


def _day_status_button_label(item) -> str:
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    return _status_title(status)


def _day_name_button_label(item) -> str:
    data = item.get('data') or {}
    name = str(data.get('姓名') or '未命名').strip()
    short_bank = _short_bank_name(_card_bank(data))
    star = '🌟 ' if data.get('优先') else ''
    if short_bank:
        return f'{star}{name}｜{short_bank}'
    return f'{star}{name}'


def _day_action_candidates(items, action):
    """Return candidate items eligible for a V4 当日排卡 bottom function button."""
    flat = _day_flat_items(items)
    def st(x):
        return x.get('status') or _card_status(x, pending_withdraw=bool(x.get('pending_withdraw')))
    if action == 'prio':
        return [x for x in flat if st(x) == STATUS_ARRANGED]
    if action in ('amt', 'resend', 'done', 'wd'):
        return [x for x in flat if st(x) in (STATUS_ARRANGED, STATUS_DISPATCHED)]
    if action == 'remind':
        return [x for x in flat if st(x) == STATUS_WITHDRAW_PENDING]
    if action == 'rearr':
        return [x for x in flat if st(x) in (STATUS_WITHDRAWN, STATUS_COMPLETED)]
    return []


def _day_list_keyboard(pair_id, items, page=0):
    """当日排卡 keyboard: optional pagination, then direct-action buttons packed 2 per row.

    Order: 优先派单 (if arranging), 修改额度 / 完成下卡 / 撤卡请求 (if online),
    撤卡进度 (if pending withdraw), 继续排卡, 收起. Packing by 2 keeps every
    middle row full; only a final odd button (收起) may sit alone at the bottom.
    """
    rows = []
    flat = _day_flat_items(items)
    page = _clamp_page(page, flat)
    pages = _day_pages(flat)
    if pages > 1:
        rows.append([
            InlineKeyboardButton('‹ 上页', callback_data=f'yamdaypage:{pair_id}:{max(0, page - 1)}'),
            InlineKeyboardButton(f'{page + 1}/{pages}', callback_data=f'yamdaypage:{pair_id}:{page}'),
            InlineKeyboardButton('下页 ›', callback_data=f'yamdaypage:{pair_id}:{min(pages - 1, page + 1)}'),
        ])
    buttons = []
    if _day_action_candidates(items, 'prio'):
        buttons.append(InlineKeyboardButton('🌟 优先派单', callback_data=f'yamdayact:{pair_id}:prio'))
    if _day_action_candidates(items, 'amt'):
        buttons.append(InlineKeyboardButton('✏️ 修改额度', callback_data=f'yamdayact:{pair_id}:amt'))
        buttons.append(InlineKeyboardButton('✅ 完成下卡', callback_data=f'yamdayact:{pair_id}:done'))
        buttons.append(InlineKeyboardButton('📌 撤卡请求', callback_data=f'yamdayact:{pair_id}:wd'))
    if _day_action_candidates(items, 'remind'):
        buttons.append(InlineKeyboardButton('🔔 撤卡进度', callback_data=f'yamdayact:{pair_id}:remind'))
    buttons.append(InlineKeyboardButton('🆕 继续排卡', callback_data=f'yamdayact:{pair_id}:continue'))
    buttons.append(InlineKeyboardButton('收起', callback_data=f'yamdayclose:{pair_id}'))
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i:i + 2])
    return InlineKeyboardMarkup(rows)


def _day_manage_label(item) -> str:
    """管理卡片 row: status dot + 姓名 · 银行 · 额度 (plain text)."""
    line = _day_card_line(item)
    import html as _html
    return _html.unescape(line)


def _day_manage_view(pair_id, items):
    """管理卡片: pick one of today's cards (online first, then ended) to open its panel."""
    flat = _day_flat_items(items)
    if not flat:
        text = '<b>管理卡片</b>\n\n<blockquote>今日暂无排卡记录</blockquote>'
        return text, InlineKeyboardMarkup([[InlineKeyboardButton('返回', callback_data=f'yamdayback:{pair_id}')]])
    rows = [[InlineKeyboardButton(_day_manage_label(x), callback_data=f'yamdaycard:{pair_id}:{x["original"]}')]
            for x in flat]
    rows.append([InlineKeyboardButton('返回', callback_data=f'yamdayback:{pair_id}')])
    return '<b>管理卡片</b>\n\n请选择要操作的卡片：', InlineKeyboardMarkup(rows)


_DAY_ACTION_META = {
    'prio': ('🌟 优先派单', '请选择要切换优先派单的卡片：'),
    'amt': ('✏️ 修改额度', '请选择要修改额度的卡片：'),
    'resend': ('📩 重新发送', '请选择要重新发送的卡片：'),
    'done': ('✅ 完成下卡', '请选择要完成下卡的卡片：'),
    'wd': ('📌 撤卡请求', '请选择要撤卡或拉停的卡片：'),
    'remind': ('🔔 撤卡进度', '点击下方卡片可再次提醒确认：'),
    'rearr': ('🔄 重新排卡', '请选择要重新排卡的已下卡卡片：'),
}


def _day_picker_view(pair_id, items, action):
    """Card-selection screen after tapping a V4 bottom function button."""
    title, subtitle = _DAY_ACTION_META.get(action, ('📋 选择卡片', '请选择要操作的卡片：'))
    cands = _day_action_candidates(items, action)
    if not cands:
        text = f'<b>{title}</b>\n当前没有可操作的卡片。'
        return text, InlineKeyboardMarkup([_day_back_row(pair_id)])
    lines = [f'<b>{title}</b>', subtitle]
    if action == 'remind':
        lines.append('')
        for item in cands:
            ident = _h(_card_ident_line(item.get('data') or {}))
            stage = '🟡 拉停跟进中' if item.get('withdraw_followed_up') else '🛑 撤卡待确认'
            lines.append(f'{stage} · {ident}')
    rows = []
    for item in cands:
        oid = item['original']
        ident = _card_ident_line(item.get('data') or {})
        if action == 'prio':
            label = f'🌟 {ident}（取消优先）' if (item.get('data') or {}).get('优先') else ident
            cb = f'yamdaypick:{pair_id}:prio:{oid}'
        elif action == 'amt':
            label, cb = ident, f'yamdayamt:{pair_id}:{oid}'
        elif action == 'resend':
            label, cb = ident, f'yamdayresend:{pair_id}:{oid}'
        elif action == 'done':
            label, cb = ident, f'yamdaydone:{pair_id}:{oid}'
        elif action == 'wd':
            label, cb = ident, f'yamdaywd:{pair_id}:{oid}'
        elif action == 'remind':
            label, cb = f'🔔 再次提醒 · {ident}', f'yamdayremind:{pair_id}:{oid}'
        else:
            label, cb = ident, f'yamdayrearr:{pair_id}:{oid}'
        rows.append([InlineKeyboardButton(label, callback_data=cb)])
    rows.append(_day_back_row(pair_id))
    return '\n'.join(lines), InlineKeyboardMarkup(rows)


def _day_finished_keyboard(pair_id, finished, page=0):
    rows = []
    page = _clamp_page(page, finished)
    offset = page * DAY_PAGE_SIZE
    for i, item in enumerate(finished[offset:offset + DAY_PAGE_SIZE], offset + 1):
        rows.append([InlineKeyboardButton(_day_row_label(i, item),
                                          callback_data=f'yamdayfincard:{pair_id}:{item["original"]}')])
    pages = _day_pages(finished)
    if pages > 1:
        rows.append([
            InlineKeyboardButton('‹ 上页', callback_data=f'yamdayfin:{pair_id}:{max(0, page - 1)}'),
            InlineKeyboardButton(f'{page + 1}/{pages}', callback_data=f'yamdayfin:{pair_id}:{page}'),
            InlineKeyboardButton('下页 ›', callback_data=f'yamdayfin:{pair_id}:{min(pages - 1, page + 1)}'),
        ])
    rows.append(_day_back_row(pair_id))
    return InlineKeyboardMarkup(rows)


DAY_AMOUNT_PRESETS = ('1万内', '3万内', '5万内', '10万内', '20万内')


def _day_find(items, original_id):
    for index, item in enumerate(items, 1):
        if item['original'] == original_id:
            return index, item
    return None, None


def _day_item_from_card(card, original_id, items):
    """Item for a card: from today's list when present, otherwise from the card record."""
    _, item = _day_find(items, original_id)
    if item is not None:
        return item
    w = _is_withdrawn_state(card)
    c = (not w) and _is_completed(card)
    d = _is_dispatched(card)
    st = _card_status(card)
    return {
        'original': original_id,
        'data': (card or {}).get('data') or {},
        'withdrawn': w,
        'completed': c,
        'dispatched': d,
        'pending_withdraw': False,
        'status': st,
    }


def _day_panel_status(item) -> str:
    data = item.get('data') or {}
    shown = ' '.join(p for p in (str(data.get('备注') or '').strip(), str(data.get('金额') or '').strip()) if p) or '—'
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    title = _status_title(status)
    if status == STATUS_WITHDRAW_PENDING and item.get('withdraw_followed_up'):
        title = f'{title}（已跟进处理中）'
    parts = [title, _h(shown)]
    if data.get('优先') and status in (STATUS_ARRANGED, STATUS_DISPATCHED, STATUS_WITHDRAW_PENDING):
        parts.append('🌟优先')
    return ' · '.join(parts)


def _day_panel_text(item) -> str:
    data = item.get('data') or {}
    name = _h(str(data.get('姓名') or '未命名').strip())
    bank = _h(_card_bank(data) or '—')
    return f'<b>{name} · {bank}</b>\n\n<blockquote>{_day_panel_status(item)}</blockquote>'


def _day_back_row(pair_id, *, to_finished=False, page=0):
    cb = f'yamdayfin:{pair_id}:{page}' if to_finished else f'yamdayback:{pair_id}'
    return [InlineKeyboardButton('‹ 返回', callback_data=cb),
            InlineKeyboardButton('收起', callback_data=f'yamdayclose:{pair_id}')]


def _day_panel_keyboard(pair_id, original_id, item, *, from_finished=False, fin_page=0):
    """Single-card operation panel: plain labels, strict two-column rows, [返回] last."""
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    back = InlineKeyboardButton('返回', callback_data=f'yamdayback:{pair_id}')
    rows = []
    if status == STATUS_ARRANGED:
        if (item.get('data') or {}).get('优先'):
            first = InlineKeyboardButton('🌟 取消优先', callback_data=f'yamdayunprio:{pair_id}:{original_id}')
        else:
            first = InlineKeyboardButton('🌟 优先派单', callback_data=f'yamdayprio:{pair_id}:{original_id}')
        rows.append([first, InlineKeyboardButton('✏️ 修改额度', callback_data=f'yamdayamt:{pair_id}:{original_id}')])
        rows.append([
            InlineKeyboardButton('📩 重新发送', callback_data=f'yamdayresend:{pair_id}:{original_id}'),
            InlineKeyboardButton('✅ 完成下卡', callback_data=f'yamdaydone:{pair_id}:{original_id}'),
        ])
        rows.append([InlineKeyboardButton('📌 撤卡请求', callback_data=f'yamdaywd:{pair_id}:{original_id}'), back])
    elif status == STATUS_DISPATCHED:
        rows.append([
            InlineKeyboardButton('✏️ 修改额度', callback_data=f'yamdayamt:{pair_id}:{original_id}'),
            InlineKeyboardButton('📩 重新发送', callback_data=f'yamdayresend:{pair_id}:{original_id}'),
        ])
        rows.append([
            InlineKeyboardButton('✅ 完成下卡', callback_data=f'yamdaydone:{pair_id}:{original_id}'),
            InlineKeyboardButton('🚨 紧急撤卡', callback_data=f'yamdaywd:{pair_id}:{original_id}'),
        ])
        rows.append([back])
    elif status == STATUS_WITHDRAW_PENDING:
        rows.append([InlineKeyboardButton('🔔 再次提醒', callback_data=f'yamdayremind:{pair_id}:{original_id}'), back])
    else:
        rows.append([InlineKeyboardButton('🔄 重新排卡', callback_data=f'yamdayrearr:{pair_id}:{original_id}'), back])
    return InlineKeyboardMarkup(rows)


def _day_amount_text(item) -> str:
    data = item.get('data') or {}
    ident = _h(_card_ident_line(data))
    current = _h(str(data.get('金额') or '未设置').strip() or '未设置')
    return f'<b>✏️ 修改额度</b>\n\n{ident}\n当前额度：{current}'


def _day_amount_keyboard(pair_id, original_id):
    def btn(label, code):
        return InlineKeyboardButton(label, callback_data=f'yamdayset:{pair_id}:{original_id}:{code}')
    return InlineKeyboardMarkup([
        [btn('1万内', '1'), btn('3万内', '3')],
        [btn('5万内', '5'), btn('10万内', '10')],
        [btn('✏️ 自定义', 'other'), InlineKeyboardButton('‹ 返回', callback_data=f'yamdaypanel:{pair_id}:{original_id}')],
    ])


def _day_confirm_view(pair_id, original_id, item, kind):
    ident = _h(_card_ident_line(item.get('data') or {}))
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    if kind == 'prio':
        text = f'<b>🌟 优先派单</b>\n\n{ident}\n确认设为优先派单？'
        ok_label, no_label, ok, no = '确认优先', '‹ 返回', 'yamdaypriook', 'yamdaypriono'
    elif kind == 'unprio':
        text = f'<b>🌟 取消优先</b>\n\n{ident}\n确认取消优先派单？'
        ok_label, no_label, ok, no = '确认取消', '‹ 返回', 'yamdayunpriook', 'yamdayunpriono'
    elif kind == 'resend':
        text = f'<b>📩 重新发送</b>\n\n{ident}\n确认重新发送这张卡？'
        ok_label, no_label, ok, no = '确认发送', '‹ 返回', 'yamdayresendok', 'yamdayresendno'
    elif kind == 'done':
        text = f'<b>✅ 完成下卡</b>\n\n{ident}\n确认完成下卡？本次操作仅下卡。'
        ok_label, no_label, ok, no = '确认下卡', '‹ 返回', 'yamdaydoneok', 'yamdaydoneno'
    elif kind == 'rearr':
        text = f'<b>🔄 重新排卡</b>\n\n{ident}\n确认重新排一轮？旧卡与历史账单不变。'
        ok_label, no_label, ok, no = '确认重排', '‹ 返回', 'yamdayrearrok', 'yamdayrearrno'
    else:
        if status == STATUS_DISPATCHED or item.get('dispatched'):
            text = f'<b>🚨 拉停确认</b>\n\n{ident}\n该卡已派单，确认通知拉停？'
            ok_label, no_label = '确认拉停', '取消'
        else:
            text = f'<b>🛑 撤卡确认</b>\n\n{ident}\n确认撤回这张卡？'
            ok_label, no_label = '确认撤卡', '取消'
        ok, no = 'yamdaywdok', 'yamdaywdno'
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(ok_label, callback_data=f'{ok}:{pair_id}:{original_id}'),
        InlineKeyboardButton(no_label, callback_data=f'{no}:{pair_id}:{original_id}'),
    ]])
    return text, markup


def _day_entry_of(entries, mid):
    for entry in entries:
        if entry['id'] == mid:
            return entry
    return None


async def _day_set_view(db, bid, gid, mid, view, original=None, origin=None, kind=None, page=None):
    """Remember what a tracked 当日排卡 message currently shows."""
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    entry = _day_entry_of(entries, mid)
    if entry is None:
        entry = {'id': mid, 'page': 0}
        entries.append(entry)
    entry['view'] = view
    if page is not None:
        entry['page'] = page
    if original is not None:
        entry['original'] = original
    if origin is not None:
        entry['origin'] = origin
    if kind is not None:
        entry['kind'] = kind
    elif view not in ('confirm', 'pick'):
        entry.pop('kind', None)
    await _write(db, _day_lists_key(bid, gid), entries[-10:])


async def _day_view_of(db, bid, gid, mid):
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    return _day_entry_of(entries, mid) or {'id': mid, 'page': 0}


def _day_from_panel(entry) -> bool:
    """True when this message is (or was, before a confirm/amount screen) a card operation panel."""
    view = entry.get('view') or 'list'
    if view in ('panel', 'finpanel', 'amount'):
        return True
    return view == 'confirm' and entry.get('origin') in ('panel', 'finpanel')


async def _day_drop_entry(db, bid, gid, mid):
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    kept = [e for e in entries if e['id'] != mid]
    if len(kept) != len(entries):
        await _write(db, _day_lists_key(bid, gid), kept)


def _day_render_entry(pair_id, entry, items, start=None, end=None):
    """Text + keyboard for a tracked 当日排卡 message according to its stored view."""
    view = entry.get('view') or 'list'
    oid = entry.get('original')
    _, item = _day_find(items, oid) if oid is not None else (None, None)
    if view == 'manage':
        return _day_manage_view(pair_id, items)
    if view == 'pick' and entry.get('kind'):
        cands = _day_action_candidates(items, entry['kind'])
        if cands:
            return _day_picker_view(pair_id, items, entry['kind'])
    if view == 'finished':
        page = _clamp_page(entry.get('page') or 0, items)
        return _arranged_today_text(start, end, items, page), _day_list_keyboard(pair_id, items, page)
    if view == 'finpanel' and item is not None:
        return _day_panel_text(item), _day_panel_keyboard(pair_id, oid, item)
    if view != 'list' and item is not None:
        if view == 'amount' and item.get('status') in (STATUS_ARRANGED, STATUS_DISPATCHED):
            return _day_amount_text(item), _day_amount_keyboard(pair_id, oid)
        if view == 'confirm':
            return _day_confirm_view(pair_id, oid, item, entry.get('kind') or 'prio')
        if view == 'panel':
            return _day_panel_text(item), _day_panel_keyboard(pair_id, oid, item)
    page = _clamp_page(entry.get('page') or 0, items)
    return _arranged_today_text(start, end, items, page), _day_list_keyboard(pair_id, items, page)


def _day_entries(ids):
    """Stored 当日排卡 list messages as [{'id', 'page'}] (legacy entries were plain ids)."""
    out = []
    for x in ids if isinstance(ids, list) else []:
        if isinstance(x, dict) and x.get('id'):
            entry = dict(x)
            entry['page'] = x.get('page') or 0
            out.append(entry)
        elif isinstance(x, int):
            out.append({'id': x, 'page': 0})
    return out


def _day_lists_key(bid, gid):
    return _key(bid, 'day_lists', gid)


async def _refresh_day_lists(bot, db, bid, gid):
    """Re-render stored 当日排卡 list messages for the current business day."""
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    if not entries:
        return
    pair = await _active_pair(db, bid, gid)
    if not pair:
        return
    start, end, items = await _arranged_today(db, bid, gid)
    for entry in entries[-10:]:
        text, markup = _day_render_entry(pair['id'], entry, items, start=start, end=end)
        await _edit_notice_full(bot, gid, entry['id'], text, markup, media=None, parse_mode=HTML)


async def show_arranged_today(update, context):
    """当日排卡: one concise list of cards arranged in the current 19:00 business-day window."""
    if not _group(update):
        return
    msg, gid, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if _is_b_group(gid):
            return await msg.reply_text(A_GROUP_ONLY_TEXT)
        if not await is_operator(uid, gid, db):
            return await msg.reply_text(messages.DAY_DENIED, parse_mode=HTML)
        start, end, items = await _arranged_today(db, bid, gid)
        pair = await _active_pair(db, bid, gid)
        markup = _day_list_keyboard(pair['id'], items, 0) if pair else None
        sent = await msg.reply_text(_arranged_today_text(start, end, items, 0), reply_markup=markup, parse_mode=HTML)
        if sent is not None and getattr(sent, 'message_id', None):
            ids = _day_entries(await _read(db, _day_lists_key(bid, gid)))
            ids.append({'id': sent.message_id, 'page': 0, 'view': 'list'})
            await _write(db, _day_lists_key(bid, gid), ids[-10:])
            await db.commit()
