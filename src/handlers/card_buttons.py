"""Inline keyboards for collection, saved identities and workflow actions.

Card faces and daily navigation have their own renderers in card_face and card_panel.
"""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from .card_fields import _card_bank, _digits, _identity_id, _name_bank_key
from .card_ux import (
    ARRANGING_LABEL,
    WITHDRAWN_REMARK,
    archive_status_dot as _archive_status_dot,
    short_bank_name as _short_bank_name,
)


def _input_cancel_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton('❌ 取消', callback_data='yamcardinputcancel')]])


PENDING_AMOUNT_PRESETS = ('3', '5', '10')


def _paika_cancel_keyboard():
    """[取消] on 排卡 prompts: clears this user's card_pending (cancel_paika_entry)."""
    return InlineKeyboardMarkup([[InlineKeyboardButton('取消', callback_data='yamcardpickcancel')]])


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


def _picker_item_arranged(item, arranged_keys) -> bool:
    if not arranged_keys:
        return False
    nb = _name_bank_key(item)
    ident = _identity_id(item)
    digits = _digits((item or {}).get('卡号'))
    return bool((nb and nb in arranged_keys) or (ident and ident in arranged_keys)
                or (digits and ('#' + digits) in arranged_keys))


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


ARCHIVE_PAGE_SIZE = 8


def _archive_token(item) -> str:
    import hashlib
    return hashlib.sha256(_identity_id(item).encode()).hexdigest()[:10]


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


def _priority_confirm_keyboard(pair_id, original_id, day=False):
    ok = 'yamdaypriook' if day else 'yamcardpriook'
    no = 'yamdaypriono' if day else 'yamcardpriono'
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'{ok}:{pair_id}:{original_id}'),
        InlineKeyboardButton('取消', callback_data=f'{no}:{pair_id}:{original_id}'),
    ]])


def _resend_confirm_keyboard(pair_id, msg_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认重发', callback_data=f'yamcardresendok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('取消', callback_data=f'yamcardresendno:{pair_id}:{msg_id}'),
    ]])


def _withdraw_stage_keyboard(ident, dispatched=False, followed_up=False):
    """Button on a pending withdrawal/pause notice.

    arranged:   [✅ 确认撤卡]                 (one step, yampause)
    dispatched: [🟡 确认跟进]                 (stage 1, yamfollow)
                [🔴 已拉停，确认撤卡]         (stage 2, yampause)
    """
    if dispatched and not followed_up:
        return InlineKeyboardMarkup([[InlineKeyboardButton('🟡 确认跟进', callback_data='yamfollow:' + ident)]])
    if dispatched:
        return InlineKeyboardMarkup([[InlineKeyboardButton('🔴 已拉停，确认撤卡', callback_data='yampause:' + ident)]])
    return InlineKeyboardMarkup([[InlineKeyboardButton('✅ 确认撤卡', callback_data='yampause:' + ident)]])


def _withdraw_a_receipt_keyboard(pair_id, original_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('🔔 再次提醒', callback_data=f'yamdayremind:{pair_id}:{original_id}')
    ]])


def _withdraw_retry_keyboard(pair_id, original_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('🔄 重试撤卡', callback_data=f'yamwdretry:{pair_id}:{original_id}'),
        InlineKeyboardButton('‹ 返回', callback_data=f'yamdaypanel:{pair_id}:{original_id}'),
    ]])


def arranging_keyboard(pair_id, original_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(ARRANGING_LABEL, callback_data=f'yamcardnote:{pair_id}:{original_id}')
    ]])


def delete_keyboard(index, token):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'yamcarddelok:{index}:{token}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcarddelno:{index}:{token}'),
    ]])


def archive_arrange_keyboard(index):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardok:{index}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardview:{index}'),
    ]])


def saved_amount_keyboard(index):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('‹ 返回', callback_data=f'yamcardamtback:{index}'),
        InlineKeyboardButton('取消', callback_data='yamcardpickcancel'),
    ]])


def custom_amount_keyboard(pair_id, original_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('‹ 返回', callback_data=f'yamdayamt:{pair_id}:{original_id}'),
        InlineKeyboardButton('取消', callback_data=f'yamdayamtcancel:{pair_id}:{original_id}'),
    ]])


def withdrawn_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(WITHDRAWN_REMARK, callback_data='yamcarddown')
    ]])
