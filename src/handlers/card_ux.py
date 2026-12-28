"""Centralized UX constants, status helpers, bank short names, and shared A/B card renderers."""
import html
import re

HTML = 'HTML'

# ---------- Business statuses ----------
STATUS_ARRANGED = 'arranged'                  # ⌛ 排卡中
STATUS_DISPATCHED = 'dispatched'              # 🔵 已派单
STATUS_WITHDRAW_PENDING = 'withdraw_pending'  # 🛑 撤卡待确认（业务状态，卡面按钮保留原卡态）
STATUS_WITHDRAWN = 'withdrawn'                # 🔴 已撤卡
STATUS_COMPLETED = 'completed'                # 🟣 已完结
STATUS_VOIDED = 'voided'                      # 🚫 已作废

# ---------- Unified copy & emojis ----------
WITHDRAWN_REMARK = '🔴 已撤卡'
COMPLETED_REMARK = '🟣 已完结'
VOIDED_REMARK = '🚫 已作废'
EXPIRED_CUT_REMARK = '🗓 已切日'
EXPIRED_CUT_TOAST = '该卡已过日切，如需继续请重新排卡'
ARRANGING_LABEL = '⌛ 排卡中'
PRIORITY_SUFFIX = ' 麻烦优先安排'

# Tier 5 (plain text, not bold)
ARRANGE_NOTICE_TEXT = '📢 排卡通知\n\n已发出卡信息，请等待派单'

# State-change guard toast (short plain text, no emoji/period)
STATE_CHANGED_TOAST = '状态已变化，已为你刷新'

# Compact 2-line templates (never mention group labels or syncing)
WITHDRAW_SENT_TEXT = '撤卡申请已发送，等待确认'
WITHDRAW_SENT_HTML = '<b>撤卡申请已发送</b>\n\n<blockquote>等待确认</blockquote>'
WITHDRAW_NOTICE_HTML = '<b>撤卡通知</b>\n\n<blockquote>请求撤卡，请核实后点击下方确认</blockquote>'

# ---------- Short bank names (max 4 chars for narrow mobile buttons) ----------
_SHORT_BANK_EXACT = {
    '中国工商银行': '工行',
    '工商银行': '工行',
    '中国建设银行': '建行',
    '建设银行': '建行',
    '中国农业银行': '农行',
    '农业银行': '农行',
    '中国银行': '中行',
    '交通银行': '交行',
    '招商银行': '招行',
    '中国邮政储蓄银行': '邮储',
    '邮政储蓄银行': '邮储',
    '邮储银行': '邮储',
    '中国民生银行': '民生',
    '民生银行': '民生',
    '中国光大银行': '光大',
    '光大银行': '光大',
    '兴业银行': '兴业',
    '中信银行': '中信',
    '浦发银行': '浦发',
    '上海浦东发展银行': '浦发',
    '平安银行': '平安',
    '华夏银行': '华夏',
    '广发银行': '广发',
    '北京银行': '北京',
    '上海银行': '上海',
    '湖北农村信用社': '湖北农信',
    '农村信用社': '农信',
    '农村商业银行': '农商',
}


def h(value) -> str:
    """Escape dynamic text for parse_mode=HTML."""
    return html.escape(str(value if value is not None else ''), quote=False)


def short_bank_name(bank: str) -> str:
    """Shorten bank names to <= 4 chars for list buttons so iPhone never truncates."""
    raw = str(bank or '').strip()
    if not raw:
        return ''
    if raw in _SHORT_BANK_EXACT:
        return _SHORT_BANK_EXACT[raw]
    cleaned = re.sub(r'(?:股份有限公司|有限公司)$', '', raw).strip()
    if cleaned in _SHORT_BANK_EXACT:
        return _SHORT_BANK_EXACT[cleaned]
    if cleaned.endswith('农村信用社'):
        prefix = cleaned[:-5].removeprefix('中国').rstrip('省市')
        return (prefix[:2] + '农信') if prefix else '农信'
    if cleaned.endswith('农村商业银行'):
        prefix = cleaned[:-6].removeprefix('中国').rstrip('省市')
        return (prefix[:2] + '农商') if prefix else '农商'
    if cleaned.endswith('农商银行'):
        prefix = cleaned[:-4].removeprefix('中国').rstrip('省市')
        return (prefix[:2] + '农商') if prefix else '农商'
    if cleaned.startswith('中国'):
        cleaned = cleaned[2:]
    if cleaned.endswith('银行') and len(cleaned) > 2:
        cleaned = cleaned[:-2]
    return cleaned[:4]


def card_last4(card_num: str) -> str:
    """Return last 4 digits of a card number, or empty string if fewer than 4 digits."""
    digits = re.sub(r'\D', '', str(card_num or ''))
    return digits[-4:] if len(digits) >= 4 else ''


def card_ident_line(data) -> str:
    """Format '<姓名> · <银行简称> · 尾号 <后4位>' (omitting missing parts)."""
    data = data or {}
    name = str(data.get('姓名') or '未命名').strip() or '未命名'
    bank_raw = str(data.get('银行') or data.get('开户行') or '').strip()
    bank = short_bank_name(bank_raw)
    tail = card_last4(data.get('卡号') or '')
    parts = [name]
    if bank:
        parts.append(bank)
    if tail:
        parts.append(f'尾号 {tail}')
    return ' · '.join(parts)


def compact_amount(amount: str) -> str:
    """Compact amount for list row buttons (e.g. 5万内 -> 5万)."""
    text = str(amount or '').strip()
    if not text:
        return '—'
    text = re.sub(r'(?:以内|内)$', '', text).strip()
    return text or '—'


# ---------- Card state predicates ----------
def is_withdrawn(card) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))


def is_completed(card) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(card.get('completed') or (card.get('data') or {}).get('completed'))


def is_dispatched(card) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(card.get('dispatched') or (card.get('data') or {}).get('dispatched'))


def is_received(card) -> bool:
    """True once the arranged card was marked as taken by the receiving side."""
    if not isinstance(card, dict):
        return False
    return bool(card.get('received') or (card.get('data') or {}).get('received'))


def is_closed(card) -> bool:
    return is_withdrawn(card) or is_completed(card)


def card_status(card, *, pending_withdraw: bool = False) -> str:
    if isinstance(card, dict) and card.get('voided'):
        return STATUS_VOIDED
    if is_withdrawn(card):
        return STATUS_WITHDRAWN
    if is_completed(card):
        return STATUS_COMPLETED
    if pending_withdraw or (isinstance(card, dict) and card.get('pending_withdraw')):
        return STATUS_WITHDRAW_PENDING
    if is_dispatched(card):
        return STATUS_DISPATCHED
    return STATUS_ARRANGED


def status_badge(status: str) -> str:
    """Short status badge for 当日排卡 list rows and counts."""
    return {
        STATUS_ARRANGED: '⌛排卡中',
        STATUS_DISPATCHED: '🔵已派单',
        STATUS_WITHDRAW_PENDING: '🛑撤卡待确认',
        STATUS_WITHDRAWN: '🔴已撤卡',
        STATUS_COMPLETED: '🟣已完结',
        STATUS_VOIDED: '🚫已作废',
    }.get(status, '⌛排卡中')


def status_title(status: str) -> str:
    """Full status label for operation panel header."""
    return {
        STATUS_ARRANGED: '⌛ 排卡中',
        STATUS_DISPATCHED: '🔵 已派单',
        STATUS_WITHDRAW_PENDING: '🛑 撤卡待确认',
        STATUS_WITHDRAWN: '🔴 已撤卡',
        STATUS_COMPLETED: '🟣 已完结',
        STATUS_VOIDED: '🚫 已作废',
    }.get(status, '⌛ 排卡中')


def archive_status_dot(status: str) -> str:
    """Trailing status dot for online cards in 卡资料 list."""
    return {
        STATUS_ARRANGED: '⌛',
        STATUS_DISPATCHED: '🔵',
        STATUS_WITHDRAW_PENDING: '🛑',
    }.get(status, '')


# ---------- Shared A/B card button label renderer ----------
def card_remark_button_label(data) -> str:
    """Right-hand remark/limit button. Empty string means there is no remark to show."""
    data = data or {}
    amount = str(data.get('金额') or '').strip()
    note = str(data.get('备注') or '').strip()
    extra = str(data.get('B备注') or '').strip()
    shown = ' '.join(p for p in (amount, note, extra) if p)
    if shown and data.get('优先'):
        return f'🌟 {shown}'
    return shown


def card_status_left_label(
    data,
    *,
    withdrawn: bool = False,
    completed: bool = False,
    dispatched: bool = False,
    pending_withdraw: bool = False,
    voided: bool = False,
) -> str:
    """Status label for card-face button.

    - Terminal states (🔴 已撤卡 / 🟣 已完结 / 🚫 已作废): status only, no star.
    - Active states during withdrawal/pause pending: retain underlying state
      (⌛ 排卡中 or 🔵 已派单) so operators always see whether the card was dispatched.
    """
    data = data or {}
    if voided or data.get('voided'):
        return VOIDED_REMARK
    if withdrawn or data.get('withdrawn'):
        return WITHDRAWN_REMARK
    if completed or data.get('completed'):
        return COMPLETED_REMARK
    if dispatched or data.get('dispatched'):
        label = '🔵 已派单'
    elif data.get('received'):
        label = '🟢 排卡中'
    else:
        label = '⚪ 已排卡'
    if data.get('优先') and not card_remark_button_label(data):
        return f'🌟 {label}'
    return label


def card_merged_button_label(
    data,
    *,
    withdrawn: bool = False,
    completed: bool = False,
    dispatched: bool = False,
    pending_withdraw: bool = False,
    voided: bool = False,
) -> str:
    """Single card-face button: status, plus remark/limit after ' · ' when active.

    Terminal states: '🔴 已撤卡' / '🟣 已完结' / '🚫 已作废' (no 🌟, no amount).
    Active with remark:    '{状态} · {备注}'  (priority: '{状态} · 🌟{备注}')
    Active without remark: '{状态}'          (priority: '🌟 {状态}')
    """
    data = data or {}
    if voided or data.get('voided'):
        return VOIDED_REMARK
    if withdrawn or data.get('withdrawn'):
        return WITHDRAWN_REMARK
    if completed or data.get('completed'):
        return COMPLETED_REMARK
    status = card_status_left_label(
        data, withdrawn=False, completed=False, dispatched=dispatched,
        pending_withdraw=pending_withdraw, voided=False,
    )
    if status.startswith('🌟 '):
        status = status[2:]
    amount = str(data.get('金额') or '').strip()
    note = str(data.get('备注') or '').strip()
    extra = str(data.get('B备注') or '').strip()
    remark = ' '.join(p for p in (amount, note, extra) if p)
    if remark:
        star = '🌟' if data.get('优先') else ''
        return f'{status} · {star}{remark}'
    if data.get('优先'):
        return f'🌟 {status}'
    return status


def card_status_button_row(
    data,
    *,
    withdrawn: bool = False,
    completed: bool = False,
    dispatched: bool = False,
    pending_withdraw: bool = False,
    voided: bool = False,
) -> list:
    """One row with ONE merged button: [status] or [status · remark]."""
    return [card_merged_button_label(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched,
        pending_withdraw=pending_withdraw, voided=voided,
    )]


# Click toast for the card-face button. Never mentions groups or syncing.
CARD_STATUS_TOASTS = {
    STATUS_ARRANGED: '排卡中，等待派单',
    STATUS_DISPATCHED: '已派单，等待入账',
    STATUS_WITHDRAW_PENDING: '撤卡申请已发送，等待确认',
    STATUS_WITHDRAWN: '该卡已撤卡，如需继续请重新排卡',
    STATUS_COMPLETED: '该卡已完结，如需继续请重新排卡',
    STATUS_VOIDED: '该卡已作废',
}
CARD_STATUS_TOAST_FALLBACK = '状态已更新'


def card_status_toast(card, *, pending_withdraw: bool = False, followed_up: bool = False) -> str:
    """Short status toast shown when the card-face button is clicked."""
    if not isinstance(card, dict):
        return CARD_STATUS_TOAST_FALLBACK
    status = card_status(card, pending_withdraw=pending_withdraw)
    if status == STATUS_ARRANGED and not is_received(card):
        return '已排卡，等待接卡'
    if status == STATUS_WITHDRAW_PENDING:
        return '拉停已跟进，等待确认撤卡' if followed_up else '撤卡申请已发送，等待确认'
    return CARD_STATUS_TOASTS.get(status, CARD_STATUS_TOAST_FALLBACK)


def card_status_button_label(
    data,
    *,
    withdrawn: bool = False,
    completed: bool = False,
    dispatched: bool = False,
) -> str:
    """Toast text for a card status button. Status wording only."""
    return card_status_left_label(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched)


def withdraw_notice_html(
    summary: str = '',
    *,
    dispatched: bool = False,
    followed_up: bool = False,
    fallback_ident: str = '',
) -> str:
    """Compact 2-line withdrawal/pause notice (replying to original card).

    Only appends fallback_ident when the message cannot reply to the original card.
    """
    if dispatched and followed_up:
        title, body = '拉停跟进中', '已确认跟进，拉停完成后请点击下方确认撤卡'
    elif dispatched:
        title, body = '拉停通知', '该卡已派单，请先确认跟进，拉停后再确认撤卡'
    else:
        title, body = '撤卡通知', '请求撤卡，请核实后点击下方确认'
    ident = str(fallback_ident or '').strip()
    text = f'<b>{title}</b>\n\n<blockquote>{body}</blockquote>'
    if ident:
        text += f'\n{h(ident)}'
    return text


def withdraw_sent_html(
    *,
    dispatched: bool = False,
    followed_up: bool = False,
    fallback_ident: str = '',
) -> str:
    """Compact 2-line A-side receipt for withdrawal/pause request."""
    if dispatched and followed_up:
        title, body = '拉停跟进中', '等待确认已拉停'
    elif dispatched:
        title, body = '拉停申请已发送', '等待确认'
    else:
        title, body = '撤卡申请已发送', '等待确认'
    ident = str(fallback_ident or '').strip()
    text = f'<b>{title}</b>\n\n<blockquote>{body}</blockquote>'
    if ident:
        text += f'\n{h(ident)}'
    return text


def withdraw_done_html(summary: str = '', *, fallback_ident: str = '') -> str:
    """Compact 2-line withdrawal confirmed notice (edited in place, never deleted)."""
    ident = str(fallback_ident or '').strip()
    text = '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>'
    if ident:
        text += f'\n{h(ident)}'
    return text


def card_expired_button_label(data) -> str:
    """Card-face button after the 19:00 day cut: '🗓 已切日' (+ ' · 备注' when present)."""
    data = data or {}
    amount = str(data.get('金额') or '').strip()
    note = str(data.get('备注') or '').strip()
    extra = str(data.get('B备注') or '').strip()
    remark = ' '.join(p for p in (amount, note, extra) if p)
    if remark:
        star = '🌟' if data.get('优先') else ''
        return f'{EXPIRED_CUT_REMARK} · {star}{remark}'
    if data.get('优先'):
        return f'🌟 {EXPIRED_CUT_REMARK}'
    return EXPIRED_CUT_REMARK
