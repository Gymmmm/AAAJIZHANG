"""
Telegram记账机器人主程序
"""
import logging
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    MessageReactionHandler,
    filters,
    ContextTypes
)

from config import config
from .models import init_db, close_db
from .services.schedule_service import ScheduleService
from .handlers import basic, operator, billing, settings, query, reports, team, deposit_style, group_sync, help_menu, privacy_summary
from .services.identity import remember_update

# 配置日志
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def answer_arranged_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Acknowledge the disabled button safely so Telegram stops the loading spinner."""
    query = update.callback_query
    if query:
        await group_sync._safe_answer_query(query)


# ---------- B 群纯同步模式 / 关闭记账静默守卫 ----------
import re as _re

# B 群仅放行绑定管理与群限制提示命令（彻底下线 同步 / 删卡，禁止 B 群发起 撤卡）。
_B_ALLOWED_TEXT = tuple(_re.compile(p) for p in (
    r'^(?:绑定群组(?:\s+[A-Za-z0-9]+)?|同步状态|开启同步|关闭同步|解绑同步)$',
    r'^排卡$',
    r'^(?:/卡资料(?:@\w+)?|卡资料|查看卡资料)$',
    r'^(?:/当日排卡(?:@\w+)?|当日排卡)$',
))

# 记账相关指令：群未开启记账（group 不存在或 is_active=False）时一律静默。
_LEDGER_TEXT = tuple(_re.compile(p) for p in (
    r'^(昨日账单|今日账单|本月账单|上月账单|日报|月报)$',
    r'^(开启结转|关闭结转)$',
    r'^(撤销|撤销恢复|恢复)$',
    r'^(撤销入款|撤销下发)$',
    r'^(-\d|下发-\d)',
    r'^(导出|导出账单|导出Excel)$',
    r'^网页账单$',
    r'^(查账单.+|我的账单)$',
    r'^/我(?:@\w+)?$',
    r'^(删除账单|删除全部账单|清除全部账单|清除今日账单)$',
    r'^(结账|保存账单)$',
    r'^\+0$',
    r'^(账单|显示账单)$',
    r'^(全部账单|账单汇总)$',
    r'(?i)^P[+-]\d+',
    r'^余额[+-]\d+',
    r'^\+\d+',
    r'^[^+*/\s]+?\+\d+',
    r'^下发\d+',
    r'^[^+*/\s]+?下发\d+',
    r'^(入款样式|入款账单样式|入款账单样式配置)$',
    r'^设置汇率',
    r'^设置.+?汇率\s*\d+',
    r'^设置费率',
    r'^设置.+?费率\s*-?\d+',
    r'^(查看费汇配置|费汇配置)$',
    r'^删除.*?配置$',
    r'^(设置实时汇率|开启实时汇率|关闭实时汇率)$',
    r'^设置(入款|下发)条数\d+$',
    r'^(显示模式1|显示模式2|显示模式3)$',
    r'^设置币种[A-Z]+$',
    r'^(记账置顶|置顶关闭|开启置顶|关闭置顶)$',
    r'^(双币模式|单币模式)$',
    r'^(纯净模式|显示回复人|显示入账人|显示操作人)$',
    r'^(开启分类|关闭分类)$',
    r'^(设置日切|关闭日切)',
    r'^群组配置$',
    r'^(添加操作[人员]|删除操作[人员]|显示操作人$|设置全员$|取消全员$)',
    r'^(添加全局操作人|删除全局操作人|显示全局操作人$)',
    r'^(设置分组|(设置代收|设置代付)$|拉停$)',
    r'^(创建团队|团队列表$|归档团队)',
))
_LEDGER_CALLBACK = _re.compile(r'^(?:yamledger:|depstyle:)')


def _is_group_chat(chat):
    return bool(chat and chat.type in ('group', 'supergroup'))


def _matches(patterns, text):
    text = (text or '').strip()
    return bool(text) and any(p.search(text) for p in patterns)


async def _ledger_closed(gid):
    from sqlalchemy import select
    from .models import Group, get_db
    async for db in get_db():
        group = (await db.execute(select(Group).where(Group.group_id == gid))).scalar_one_or_none()
        return group is None or not group.is_active
    return True


async def group_feature_guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """B 群只保留同步消息功能；其他群关闭记账后，记账类指令静默忽略。"""
    chat = update.effective_chat
    if not _is_group_chat(chat):
        return
    query = update.callback_query
    if chat.id == group_sync.CARD_B_GROUP_ID:
        if query is not None:
            # Card / withdraw-confirm callbacks never reach this guard (excluded by pattern).
            await group_sync._safe_answer_query(query, '当前操作不可用', show_alert=False)
            raise ApplicationHandlerStop
        else:
            msg = update.effective_message
            text = (getattr(msg, 'text', None) or '') if msg else ''
            if _matches(_B_ALLOWED_TEXT, text):
                return
        raise ApplicationHandlerStop
    if query is not None:
        if _LEDGER_CALLBACK.match(query.data or '') and await _ledger_closed(chat.id):
            raise ApplicationHandlerStop
        return
    msg = update.effective_message
    text = (getattr(msg, 'text', None) or '') if msg else ''
    if _matches(_LEDGER_TEXT, text) and await _ledger_closed(chat.id):
        raise ApplicationHandlerStop


class AccountingBot:
    """记账机器人主类"""

    def __init__(self):
        """初始化机器人"""
        self.application = None
        self.schedule_service = None

    async def post_init(self, application: Application):
        """应用初始化后的操作"""
        from telegram import BotCommand
        await application.bot.set_my_commands([BotCommand("start", "记账菜单"), BotCommand("help", "使用说明"), BotCommand("my", "我的账单")])
        operator.permission_bot = application.bot
        # 初始化数据库
        await init_db()
        logger.info("Database initialized")

        # 初始化定时任务服务
        self.schedule_service = ScheduleService(application.bot)
        application.bot_data["schedule_service"] = self.schedule_service
        await self.schedule_service.start()
        logger.info("Schedule service started")

        # 恢复未完成的撤卡催办循环
        await group_sync.recover_withdraw_reminders(application.bot)

        # 释放重启前发送中断的派单回应占位，允许再次回应
        await group_sync.recover_dispatch_acks()

    async def post_shutdown(self, application: Application):
        """应用关闭时的清理操作"""
        group_sync.stop_withdraw_reminders()
        # 停止定时任务
        if self.schedule_service:
            await self.schedule_service.stop()
            logger.info("Schedule service stopped")

        # 关闭数据库连接
        await close_db()
        logger.info("Database closed")

    def setup_handlers(self, application: Application):
        """设置命令处理器"""

        # Edited messages must never re-enter existing ledger command handlers.
        async def privacy_edit_only(update, context):
            try:
                await privacy_summary.summarize(update, context)
            except Exception as exc:
                logger.warning('Privacy edit failed: %s', type(exc).__name__)
            raise ApplicationHandlerStop

        application.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, privacy_edit_only), group=-100)
        application.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.UpdateType.MESSAGE,
                                               privacy_summary.summarize), group=-4)
        application.add_handler(CallbackQueryHandler(privacy_summary.mark_reviewed,
                                pattern=r'^yamprivacy:\d+$'))
        # Runs after B-group card-reply relay (group -5); blocks everything else in B.
        application.add_handler(MessageHandler(filters.ChatType.GROUPS, group_feature_guard), group=-3)
        application.add_handler(CallbackQueryHandler(
            group_feature_guard, pattern=r'^(?!(?:yamcard|yamday|yampause|yamfollow|yamwdretry))'), group=-3)
        application.add_handler(MessageHandler(filters.ChatType.PRIVATE, basic.private_menu), group=-3)
        application.add_handler(MessageHandler(filters.Regex(r'^(昨日账单|今日账单|本月账单|上月账单|日报|月报)$'), billing.calendar_report))
        application.add_handler(MessageHandler(filters.Regex(r'^(开启结转|关闭结转)$'), billing.toggle_carry))
        application.add_handler(MessageHandler(filters.ALL, remember_update), group=-1)
        application.add_handler(MessageHandler(filters.Regex(r'^(撤销|撤销恢复|恢复)$'), billing.revoke_record))
        application.add_handler(MessageHandler(filters.Regex(r'^(-\d|下发-\d)'), billing.handle_correction))
        application.add_handler(MessageHandler(filters.Regex(r'^(导出|导出账单|导出Excel)$'), reports.export_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^网页账单$'), reports.web_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^删除全局操作人'), operator.remove_global_operator))
        application.add_handler(MessageHandler(filters.Regex(r'^(查账单.+|我的账单)$'), billing.show_my_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^(删除全部账单|清除全部账单|清除今日账单)$'), billing.delete_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^关闭日切$'), settings.set_day_cut_time))
        application.add_handler(MessageHandler(filters.TEXT & filters.REPLY, deposit_style.receive_template), group=-2)
        application.add_handler(CallbackQueryHandler(help_menu.choose_help, pattern=r'^yamhelp:'))
        application.add_handler(CallbackQueryHandler(help_menu.bill_action, pattern=r'^yamledger:(report|help)$'))
        application.add_handler(CallbackQueryHandler(deposit_style.choose_style, pattern=r'^depstyle:'))
        application.add_handler(MessageHandler(filters.Regex(r'^(入款样式|入款账单样式|入款账单样式配置)$'), deposit_style.show_style))
        # Independent cross-group coordination (does not require billing enabled).
        application.add_handler(MessageHandler(filters.Regex(r'^(?:绑定群组(?:\s+[A-Za-z0-9]+)?|同步状态|开启同步|关闭同步|解绑同步)$'), group_sync.manage_sync))
        # Legacy 同步 / 删卡 commands permanently retired for strict cross-group isolation.
        application.add_handler(MessageHandler(filters.Regex(r'^撤卡$'), group_sync.request_pause))
        application.add_handler(MessageHandler(filters.Regex(r'^排卡$'), group_sync.start_collect_card))
        application.add_handler(MessageHandler(filters.Regex(r'^(?:/卡资料(?:@\w+)?|卡资料|查看卡资料)$'), group_sync.show_card_archive))
        application.add_handler(MessageHandler(filters.Regex(r'^(?:/当日排卡(?:@\w+)?|当日排卡)$'), group_sync.show_arranged_today))
        application.add_handler(CallbackQueryHandler(group_sync.view_card_archive, pattern=r'^yamcardview:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.show_archive_list, pattern=r'^yamcardlist(?::\d+)?$'))
        application.add_handler(CallbackQueryHandler(group_sync.close_card_archive, pattern=r'^yamcardarchiveclose$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_archive_input, pattern=r'^yamcardinputcancel$'))
        application.add_handler(CallbackQueryHandler(group_sync.delete_archive_prompt, pattern=r'^yamcarddel:\d+:[0-9a-f]{10}$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_archive_delete, pattern=r'^yamcarddelok:\d+:[0-9a-f]{10}$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_archive_delete, pattern=r'^yamcarddelno:\d+:[0-9a-f]{10}$'))
        application.add_handler(CallbackQueryHandler(group_sync.arrange_archive_now, pattern=r'^yamcardarrnow:\d+:[0-9a-f]{10}$'))
        application.add_handler(CallbackQueryHandler(group_sync.edit_archive_prompt, pattern=r'^yamcardmod:\d+:[0-9a-f]{10}$'))
        application.add_handler(CallbackQueryHandler(group_sync.select_saved_identity, pattern=r'^yamcardsel:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.paika_entry_page, pattern=r'^yamcardpickpage:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.back_to_paika_entry, pattern=r'^yamcardpickback:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.paika_entry_noop, pattern=r'^yamcardpicknoop$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_paika_entry, pattern=r'^yamcardpickcancel$'))
        application.add_handler(CallbackQueryHandler(group_sync.pending_amount_preset, pattern=r'^yampendamt:(?:3|5|10|other)$'))
        application.add_handler(CallbackQueryHandler(group_sync.new_card_entry, pattern=r'^yamcardnew$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_saved_identity, pattern=r'^yamcardok:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.edit_saved_amount, pattern=r'^yamcardedit:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.back_from_saved_amount, pattern=r'^yamcardamtback:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_pause, pattern=r'^yampause:[0-9a-f]{24}$'))
        application.add_handler(CallbackQueryHandler(group_sync.follow_pause, pattern=r'^yamfollow:[0-9a-f]{24}$'))
        application.add_handler(CallbackQueryHandler(group_sync.retry_withdraw, pattern=r'^yamwdretry:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.deprecated_callback_noop, pattern=r'^(?:yampausereq|yamcardwdok|yamcardwdno):[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.edit_day_remark, pattern=r'^yamdaynote:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_priority, pattern=r'^yamdayprio:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_withdrawn_noop, pattern=r'^yamdaydown:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_withdraw_prompt, pattern=r'^yamdaywd:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_day_withdraw, pattern=r'^yamdaywdok:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_day_withdraw, pattern=r'^yamdaywdno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_page, pattern=r'^yamdaypage:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_action_pick, pattern=r'^yamdayact:[0-9a-f]{24}:(?:prio|amt|resend|done|wd|remind|rearr|manage|continue)$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_priority_toggle, pattern=r'^yamdaypick:[0-9a-f]{24}:prio:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.open_day_card, pattern=r'^yamdaycard:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.back_day_list, pattern=r'^yamdayback:[0-9a-f]{24}$'))
        application.add_handler(CallbackQueryHandler(group_sync.close_day_list, pattern=r'^yamdayclose:[0-9a-f]{24}$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_amount_menu, pattern=r'^yamdayamt:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_amount_back, pattern=r'^yamdaypanel:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_amount_preset, pattern=r'^yamdayset:[0-9a-f]{24}:\d+:(?:\d+|other)$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_priority_confirm, pattern=r'^yamdaypriook:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_priority_cancel, pattern=r'^yamdaypriono:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_unpriority_prompt, pattern=r'^yamdayunprio:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_day_unpriority, pattern=r'^yamdayunpriook:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_day_unpriority, pattern=r'^yamdayunpriono:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.master_priority_prompt, pattern=r'^yamcardprio:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.master_priority_confirm, pattern=r'^yamcardpriook:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.master_priority_cancel, pattern=r'^yamcardpriono:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.master_remark_edit, pattern=r'^yamcardrmk:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.resend_card_prompt, pattern=r'^yamcardresend:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_resend_card, pattern=r'^yamcardresendok:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_resend_card, pattern=r'^yamcardresendno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_resend_prompt, pattern=r'^yamdayresend:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_day_resend, pattern=r'^yamdayresendok:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_day_resend, pattern=r'^yamdayresendno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_complete_prompt, pattern=r'^yamdaydone:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_day_complete, pattern=r'^yamdaydoneok:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_day_complete, pattern=r'^yamdaydoneno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_remind_withdraw, pattern=r'^yamdayremind:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.deprecated_callback_noop, pattern=r'^(?:yamdayfin|yamdayfincard):[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_rearrange_prompt, pattern=r'^yamdayrearr:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_day_rearrange, pattern=r'^yamdayrearrok:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_day_rearrange, pattern=r'^yamdayrearrno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.day_amount_cancel, pattern=r'^yamdayamtcancel:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.card_withdrawn_noop, pattern=r'^yamcarddown$'))
        application.add_handler(CallbackQueryHandler(group_sync.card_completed_noop, pattern=r'^yamcarddone$'))
        application.add_handler(CallbackQueryHandler(group_sync.card_voided_noop, pattern=r'^yamcardvoid$'))
        # A-side dispatch acknowledgement: bare '1' or '1' replying to a 派单通知.
        application.add_handler(MessageHandler(
            filters.ChatType.GROUPS & filters.Regex(r'^\s*1\s*$'),
            group_sync.handle_dispatch_ack_text), group=-6)
        application.add_handler(MessageReactionHandler(group_sync.handle_message_reaction))
        # Card info collection after 排卡
        application.add_handler(MessageHandler(
            filters.ChatType.GROUPS & (filters.TEXT | filters.PHOTO | filters.Document.ALL) & ~filters.COMMAND,
            group_sync.collect_card_info), group=-5)
        application.add_handler(CallbackQueryHandler(group_sync.arrange_card_prompt, pattern=r'^yamcardarrprompt:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.arrange_card_cancel, pattern=r'^yamcardarrno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.void_card_prompt, pattern=r'^yamcardvoidprompt:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.confirm_void_card, pattern=r'^yamcardvoidok:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_void_card, pattern=r'^yamcardvoidno:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.arrange_card, pattern=r'^yamcardarr:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.cancel_card, pattern=r'^yamcardcancel$'))
        application.add_handler(CallbackQueryHandler(answer_arranged_card, pattern=r'^yamcardnoop$'))
        application.add_handler(CallbackQueryHandler(group_sync.show_card_note, pattern=r'^yamcardnote:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.edit_card_amount, pattern=r'^yamcardamt:[0-9a-f]{24}:\d+$'))
        application.add_handler(CallbackQueryHandler(group_sync.record_card_only, pattern=r'^yamcardonly:[0-9a-f]{24}:\d+$'))
        # 基础命令
        application.add_handler(CommandHandler("start", basic.start_billing))
        application.add_handler(CommandHandler(["help", "commands"], basic.show_help))
        application.add_handler(MessageHandler(filters.Regex(r'^(帮助|使用说明)$'), basic.show_help))
        application.add_handler(MessageHandler(filters.Regex(r'^(开始|开启记账|开始记账)$'), basic.start_billing))
        application.add_handler(MessageHandler(filters.Regex(r'^(停止|停止记账|关闭记账)$'), basic.stop_billing))
        application.add_handler(MessageHandler(filters.Regex(r'^上课$'), basic.unmute_group))
        application.add_handler(MessageHandler(filters.Regex(r'^下课$'), basic.mute_group))

        # 管理员权限控制

        # 操作人管理
        application.add_handler(MessageHandler(filters.Regex(r'^添加操作[人员]'), operator.add_operator))
        application.add_handler(MessageHandler(filters.Regex(r'^删除操作[人员]'), operator.remove_operator))
        application.add_handler(MessageHandler(filters.Regex(r'^显示操作人$'), operator.show_operators))
        application.add_handler(MessageHandler(filters.Regex(r'^设置全员$'), operator.enable_all_members))
        application.add_handler(MessageHandler(filters.Regex(r'^取消全员$'), operator.disable_all_members))
        application.add_handler(MessageHandler(filters.Regex(r'^显示全局操作人$'), operator.show_global_operators))
        application.add_handler(MessageHandler(filters.Regex(r'^添加全局操作人'), operator.add_global_operator))

        application.add_handler(MessageHandler(filters.Regex(r"^\+0$"), billing.show_bills))
        application.add_handler(MessageHandler(filters.Regex(r"^/我(?:@\w+)?$"), billing.show_my_bills))

        # Specific commands must precede named accounting patterns.
        application.add_handler(MessageHandler(filters.Regex(r'(?i)^P[+-]\d+'), billing.handle_storage))
        application.add_handler(MessageHandler(filters.Regex(r'^余额[+-]\d+'), billing.handle_balance))
        application.add_handler(MessageHandler(filters.Regex(r'^计算.+'), query.calculate_expression))
        # 账单操作
        application.add_handler(MessageHandler(filters.Regex(r'^\+\d+'), billing.handle_deposit))
        application.add_handler(MessageHandler(filters.Regex(r'^[^+*/\s]+?\+\d+'), billing.handle_deposit))
        application.add_handler(MessageHandler(filters.Regex(r'^下发\d+'), billing.handle_withdraw))
        application.add_handler(MessageHandler(filters.Regex(r'^[^+*/\s]+?下发\d+'), billing.handle_withdraw))

        # 账单查询
        application.add_handler(MessageHandler(filters.Regex(r'^(账单|显示账单|\+0)$'), billing.show_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^全部账单$'), billing.show_all_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^账单汇总$'), billing.show_summary))
        application.add_handler(CommandHandler("my", billing.show_my_bills))

        # 账单管理
        application.add_handler(MessageHandler(filters.Regex(r'^撤销入款$'), billing.revoke_deposit))
        application.add_handler(MessageHandler(filters.Regex(r'^撤销下发$'), billing.revoke_withdraw))
        application.add_handler(MessageHandler(filters.Regex(r'^删除账单$'), billing.delete_bills))
        application.add_handler(MessageHandler(filters.Regex(r'^(结账|保存账单)$'), billing.save_bills))

        # 参数设置
        application.add_handler(MessageHandler(filters.Regex(r'^设置汇率'), settings.set_exchange_rate))
        application.add_handler(MessageHandler(filters.Regex(r'^设置.+?汇率\s*\d+'), settings.set_exchange_rate))
        application.add_handler(MessageHandler(filters.Regex(r'^设置费率'), settings.set_fee_rate))
        application.add_handler(MessageHandler(filters.Regex(r'^设置.+?费率\s*-?\d+'), settings.set_fee_rate))
        application.add_handler(MessageHandler(filters.Regex(r'^(查看费汇配置|费汇配置)$'), settings.show_user_configs))
        application.add_handler(MessageHandler(filters.Regex(r'^删除.*?配置$'), settings.delete_user_config))
        application.add_handler(MessageHandler(filters.Regex(r'^(设置实时汇率|开启实时汇率|关闭实时汇率)$'), settings.set_real_time_rate))

        # 显示设置
        application.add_handler(MessageHandler(filters.Regex(r'^设置(入款|下发)条数\d+$'), settings.set_display_count))
        application.add_handler(MessageHandler(filters.Regex(r'^(显示模式1|显示模式2|显示模式3)$'), settings.set_classic_display_mode))
        application.add_handler(MessageHandler(filters.Regex(r'^设置币种[A-Z]+$'), settings.set_currency_display))
        application.add_handler(MessageHandler(filters.Regex(r'^(记账置顶|置顶关闭|开启置顶|关闭置顶)$'), settings.toggle_pin))
        application.add_handler(MessageHandler(filters.Regex(r'^(双币模式|单币模式)$'), settings.toggle_currency_mode))
        application.add_handler(MessageHandler(filters.Regex(r'^(纯净模式|显示回复人|显示入账人|显示操作人)$'), settings.toggle_display_mode))
        application.add_handler(MessageHandler(filters.Regex(r'^(开启分类|关闭分类)$'), settings.toggle_category))
        application.add_handler(MessageHandler(filters.Regex(r'^设置日切'), settings.set_day_cut_time))
        application.add_handler(MessageHandler(filters.Regex(r'^群组配置$'), settings.show_group_config))


        # 查询功能
        application.add_handler(MessageHandler(filters.Regex(r'(?i)^\s*/?h0\s*$'), query.query_huobi_price))
        application.add_handler(MessageHandler(filters.Regex(r'(?i)^\s*/?z(\d+(?:\.\d+)?)\s*$'), query.query_okex_price))
        application.add_handler(MessageHandler(filters.Regex(r'^法币汇率'), query.query_fiat_rate))

        # 团队功能
        application.add_handler(MessageHandler(filters.Regex(r'^创建团队'), team.create_team))
        application.add_handler(MessageHandler(filters.Regex(r'^团队列表$'), team.list_teams))
        application.add_handler(MessageHandler(filters.Regex(r'^归档团队'), team.archive_team))

        # 辅助功能
        application.add_handler(MessageHandler(filters.Regex(r'^设置分组'), query.set_group_tag))
        application.add_handler(MessageHandler(filters.Regex(r'^(设置代收|设置代付)$'), query.set_business_mode))
        application.add_handler(MessageHandler(filters.Regex(r'^拉停$'), query.stop_trading))

        logger.info("All handlers registered")

    async def error_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """错误处理器"""
        logger.error("Yam handler failure: %s", type(context.error).__name__, exc_info=context.error)

        # 如果有消息，尝试回复错误信息
        if update and update.effective_message:
            try:
                await update.effective_message.reply_text(
                    "❌ 处理您的请求时出现错误，请稍后重试。"
                )
            except Exception:
                pass

    def run(self):
        """运行机器人"""
        # 验证配置
        config.validate()

        # 创建应用
        self.application = (
            Application.builder()
            .token(config.BOT_TOKEN)
            .post_init(self.post_init)
            .post_shutdown(self.post_shutdown)
            .build()
        )

        # 注册处理器
        self.setup_handlers(self.application)

        # 注册错误处理器
        self.application.add_error_handler(self.error_handler)

        # 运行机器人
        logger.info("Starting bot...")
        self.application.run_polling(allowed_updates=["message", "edited_message", "callback_query", "message_reaction"])


def main():
    """主函数"""
    bot = AccountingBot()
    bot.run()


if __name__ == "__main__":
    main()
