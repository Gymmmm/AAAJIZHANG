"""Shared callback feedback and outbound card notification text."""
from .card_ux import h as _h
DUPLICATE_ACTIVE_TEXT = '该卡当前已在排卡中，请勿重复排卡'
IN_FLIGHT_TEXT = '正在处理中，请稍候'
WITHDRAW_COMPLETE_BLOCKED_TOAST = '撤卡确认中，暂不可手动下卡'
A_GROUP_ONLY_TEXT = '当前群不支持此操作'
ADMIN_ONLY_TEXT = '仅限管理员操作'
PRIVATE_ARRANGE_TEXT = '请在排卡群操作'
WITHDRAW_SEND_FAILED_TEXT = '撤卡通知发送失败，已保留原状态，请稍后重试'
WITHDRAW_FOLLOWED_TEXT = '<b>拉停跟进中</b>\n\n<blockquote>等待确认已拉停</blockquote>'
PENDING_AMOUNT_EXPIRED_TOAST = '收录已超时或已取消，请重新发送「排卡」'
PAIKA_ENTRY_TEXT = (
    '<b>💳 排卡</b>\n\n'
    '请选择已保存卡，或点「录入新卡」\n'
    '也可直接发送：\n'
    '· 卡信息\n'
    '· 身份证照片\n'
    '· 额度\n\n'
    '30 分钟内有效'
)
RECEIVED_TOAST = '已标记接卡'
ACK_REPLY_TEXT = '1'
DISPATCH_SYNCED_TEXT = '✅ 已同步'

INVALID_CARD = '卡片无效'
ARRANGE_DISABLED = '排卡功能未开启'
CANCELLED = '已取消'
LINK_EXPIRED = '卡片关联失效'
ALREADY_WITHDRAWN = '该卡已撤卡'
ALREADY_VOIDED = '该卡已作废'
ARRANGE_UNAVAILABLE = '排卡功能未开启，无法排卡'
GROUP_ONLY = '仅限群内操作'
PROFILE_CHANGED = '卡资料已更新，请重新发送「排卡」'
OPERATOR_ONLY = '仅限授权操作人'
ARRANGED = '已排卡，等待派单'
MEMBER_ONLY = '仅限本群成员操作'
INVALID_LIMIT = '额度无效'
NOT_ARRANGED = '该卡片未排'
ARRANGE_CANCELLED = '已取消排卡'
INVALID_PAGE = '页面无效'
CHECK_SENT = '✅ 已通知查账'
CHECK_FAILED = '查账通知发送失败，请重试'
WITHDRAW_BLOCKS_BILLING = '撤卡待确认，本笔未入账，请人工核对。'
BILLING_CLOSED = '记账未开启，暂未入账'
RATE_UNAVAILABLE = '实时汇率暂不可用，本次未入账'
DEPOSIT_FAILED = '入账失败，请人工核对处理'
ALREADY_COMPLETED = '该卡已下卡'
WITHDRAW_BLOCKS_DISPATCH = '该卡撤卡确认中，暂不可派单'

BAD_LIMIT = '<b>⚠️ 额度格式不正确</b>\n请直接输入数字（如 8）或「X万内」（如 5万内）。'
CLOSED_LIMIT = '该卡已结束或撤卡确认中，无法修改额度'
PENDING_RESEND = '该卡撤卡待确认，暂不能重发'
CONFIRM_RESEND = '确认重发卡片？'
RESEND_FAILED = '重发失败'
RESENT = '已重新发送'
CONFIRM_PRIORITY = '确认优先派单？'
PRIORITY_SET = '已设为优先派单'
CONFIRM_UNPRIORITY = '确认取消优先？'
INVALID_ACTION = '操作无效'
NO_CANDIDATES = '当前没有可操作的卡片'
LINK_CHANGED = '关联已变更'
DAY_ACCESS = '只有授权操作人可以查看当日排卡'
COLLAPSED = '已收起'

LIMIT_UNCHANGED = '<b>额度未修改</b>\n该卡片排卡中、已录入或不存在。'
ONLINE_LIMIT = '排卡中，不能修改额度'
SAVED_LIMIT = '已录入，不能修改额度'

ARCHIVE_DENIED = '<b>无法查看卡资料</b>\n只有授权操作人可以查看卡资料。'
INVALID_ARCHIVE = '卡资料无效'
REOPEN_ARCHIVE = '卡资料已更新，请重新打开'
RESTART_ARCHIVE = '卡资料已更新，请重新发送「卡资料」'
CONFIRM_DELETE = '确认删除？'
DELETE_CANCELLED = '已取消删除'
DELETED = '已删除'
ARCHIVE_ACTIVE = '该卡在线中，请先下卡或撤卡'
ARCHIVE_NOT_FOUND = '<b>该卡资料已不存在</b>\n请重新打开「卡资料」。'

PICKER_DONE = '已完成'
ALREADY_QUEUED = '该卡今日已在排卡中，无需重复排卡'
ARRANGING_BUSY = '已发起排卡，请勿重复点击'
ARRANGE_DENIED = '<b>无法排卡</b>\n只有授权操作人可以排卡。'
ARRANGE_OFF = '<b>无法排卡</b>\n排卡功能未开启，无法排卡。'
ENTRY_EMPTY = '<b>💳 排卡</b>\n\n请直接发送：\n· 卡信息\n· 身份证照片\n· 额度\n\n30 分钟内有效'
NO_COLLECTION = '<b>当前没有进行中的排卡收录</b>\n请先发送「排卡」开始收录。'
COLLECTION_TIMEOUT = '<b>排卡收录已超时</b>\n请重新发送「排卡」后再发送资料。'
BAD_COLLECTION_LIMIT = '<b>⚠️ 额度格式不正确</b>\n请发送额度（如 5万内 或 8）。'
CREATING_CARD = '正在生成卡片，请勿重复点击'
EDIT_OWNER_ONLY = '仅限发起修改额度的操作人'
CARD_SEND_FAILED = '卡片发送失败，请稍后重试'

EXPIRED_BUTTON = '该按钮已失效，请重新打开菜单'
BAD_DEPOSIT = '格式有误，请回复 +金额，例如 +50000'
VOIDED = '已作废'
ARRANGING = '排卡中'
ARRANGE_FAILED = '排卡发送失败，请稍后重试'
CANNOT_CANCEL = '排卡中，不能取消排卡'
SAVED = '已录入'
DAY_DENIED = '<b>无法查看当日排卡</b>\n只有授权操作人可以查看当日排卡。'
CARD_RESENT = '已重发卡片'
COMPLETED = '已下卡'
INVALID_LIST = '列表无效'
REARRANGE_FAILED = '重新排卡失败'

WITHDRAW_REPLY = '请回复已关联的消息发送「撤卡」。'
INVALID_LINK = '关联无效'
UNKNOWN_MEMBER = '无法核实成员身份'
CONFIRM_WITHDRAW = '确认撤卡？'
PEER_ONLY = '仅限对应群成员确认'
EXPIRED_WITHDRAW = '撤卡通知已失效或不属于本群'
WITHDRAWN = '已撤卡'
FOLLOW_NOT_RECORDED = '无法核实成员身份，未记录'
CONFIRM_MEMBER_ONLY = '仅限本群成员确认'
NOT_CONFIRMED = '无法核实成员身份，未确认'
FEEDBACK_FAILED = '反馈未送达，请人工联系或重试'
WITHDRAW_CANCELLED = '已取消撤卡'
PENDING_WITHDRAW = '该卡撤卡待确认'
NO_WITHDRAW = '未找到待确认撤卡记录'
REMIND_COOLDOWN = '刚刚已提醒过，请稍后再试'
REMIND_FAILED = '提醒发送失败，请稍后重试'
REMINDED = '已再次提醒跟进'


def dispatch_notice(region, amount):
    if region:
        detail = f'地区：{_h(region)}\n金额：<b>{_h(amount)}</b>'
    else:
        detail = f'内容：<b>{_h(amount)}</b>'
    return f'<b>派单通知</b>\n\n{detail}'


def check_notice(amount, fallback=None):
    text = (f'<b>查账通知</b>\n\n入账金额：<b>{_h(amount)}</b>\n'
            '<blockquote>请核实到账</blockquote>')
    if fallback is not None:
        text += f'\n{_h(fallback)}'
    return text


def custom_amount_prompt(ident):
    return f'<b>✏️ 自定义额度</b>\n\n{ident}\n请回复本条输入新额度（如 8 或 8万内）'


def dispatch_synced_receipt(region, amount):
    """B-group receipt after a dispatch reply was relayed: ✅ 已同步 + 地区 / 金额 (plain text)."""
    lines = []
    if region:
        lines.append(f'地区：{region}')
    if amount:
        lines.append(f'金额：{amount}')
    if not lines:
        return DISPATCH_SYNCED_TEXT
    return DISPATCH_SYNCED_TEXT + chr(10) * 2 + chr(10).join(lines)
