"""
基础功能处理器
"""
from datetime import datetime, timedelta
from telegram import Update, ChatMember
from telegram.ext import ContextTypes
from sqlalchemy import select

from ..models import Group, get_db
from .operator import require_manager
from ..utils.day_cut import DEFAULT_DAY_CUT_TIME


async def start_billing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """开始记账"""
    if not update.message or not update.effective_chat:
        return

    if not await require_manager(update, context):
        return

    chat_id = update.effective_chat.id
    chat_title = update.effective_chat.title or "Private Chat"

    async for db in get_db():
        # 查找或创建群组
        query = select(Group).where(Group.group_id == chat_id)
        result = await db.execute(query)
        group = result.scalar_one_or_none()

        if not group:
            group = Group(
                group_id=chat_id,
                group_name=chat_title,
                group_type=update.effective_chat.type,
                is_active=True,
                day_cut_time=DEFAULT_DAY_CUT_TIME,
            )
            from config import config
            group.exchange_rate = config.DEFAULT_EXCHANGE_RATE
            group.fee_rate = config.DEFAULT_FEE_RATE
            db.add(group)
        else:
            group.is_active = True

        await db.commit()

        # 新群默认 19:00 自动日切：立即登记定时任务（已有群保持原设置，含「关闭日切」）。
        service = context.application.bot_data.get("schedule_service") if getattr(context, "application", None) else None
        if service and group.day_cut_time:
            await service.add_day_cut_task(group)

        await update.message.reply_text("✅ 记账已开启。入款默认人民币，下发默认 USDT。发送「账单」查看汇总。群组同步独立运行。")


async def stop_billing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """停止记账"""
    if not update.message or not update.effective_chat:
        return

    if not await require_manager(update, context):
        return

    chat_id = update.effective_chat.id

    async for db in get_db():
        query = select(Group).where(Group.group_id == chat_id)
        result = await db.execute(query)
        group = result.scalar_one_or_none()

        if group:
            group.is_active = False
            await db.commit()
            await update.message.reply_text("⛔ 记账功能已停止，其他群组功能不受影响。")
        else:
            await update.message.reply_text("当前群记账未开启，其他群组功能不受影响。")


async def mute_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """下课（禁言模式）- 需要机器人为管理员"""
    if not update.message or not update.effective_chat:
        return

    if not await require_manager(update, context):
        return

    chat_id = update.effective_chat.id

    try:
        # 检查机器人是否为管理员
        bot_member = await context.bot.get_chat_member(chat_id, context.bot.id)
        if bot_member.status not in [ChatMember.ADMINISTRATOR, ChatMember.OWNER]:
            await update.message.reply_text("❌ 机器人需要管理员权限才能执行此操作")
            return

        # 设置禁言
        from telegram import ChatPermissions
        permissions = ChatPermissions(can_send_messages=False)
        await context.bot.set_chat_permissions(chat_id, permissions)

        async for db in get_db():
            query = select(Group).where(Group.group_id == chat_id)
            result = await db.execute(query)
            group = result.scalar_one_or_none()

            if group:
                group.is_muted = True
                await db.commit()

        await update.message.reply_text("🔇 群组已进入禁言模式（下课）")

    except Exception as e:
        await update.message.reply_text(f"❌ 操作失败: {str(e)}")


async def unmute_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """上课（解除禁言）- 需要机器人为管理员"""
    if not update.message or not update.effective_chat:
        return

    if not await require_manager(update, context):
        return

    chat_id = update.effective_chat.id

    try:
        # 检查机器人是否为管理员
        bot_member = await context.bot.get_chat_member(chat_id, context.bot.id)
        if bot_member.status not in [ChatMember.ADMINISTRATOR, ChatMember.OWNER]:
            await update.message.reply_text("❌ 机器人需要管理员权限才能执行此操作")
            return

        # 解除禁言
        from telegram import ChatPermissions
        permissions = ChatPermissions(can_send_messages=True, can_send_audios=True, can_send_documents=True,
            can_send_photos=True, can_send_videos=True, can_send_video_notes=True, can_send_voice_notes=True,
            can_send_polls=True, can_send_other_messages=True, can_add_web_page_previews=True)
        await context.bot.set_chat_permissions(chat_id, permissions)

        async for db in get_db():
            query = select(Group).where(Group.group_id == chat_id)
            result = await db.execute(query)
            group = result.scalar_one_or_none()

            if group:
                group.is_muted = False
                await db.commit()

        await update.message.reply_text("🔊 群组已解除禁言（上课）")

    except Exception as e:
        await update.message.reply_text(f"❌ 操作失败: {str(e)}")


async def set_group_access(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """管理员设置群组使用权限（白名单 / 延长）"""
    if not update.message or not update.effective_user:
        return
    # 仅机器人所有者可操作（通过环境变量或简单判断）
    from config import config
    if update.effective_user.id not in getattr(config, 'ADMIN_IDS', []):
        await update.message.reply_text("❌ 仅机器人所有者可操作")
        return

    text = update.message.text.strip()
    parts = text.split()
    if len(parts) < 2:
        await update.message.reply_text("格式：\n开通群组 群ID\n白名单 群ID\n取消白名单 群ID")
        return

    action = parts[0]
    try:
        target_gid = int(parts[1])
    except ValueError:
        await update.message.reply_text("❌ 群ID 必须为数字")
        return

    async for db in get_db():
        group = (await db.execute(select(Group).where(Group.group_id == target_gid))).scalar_one_or_none()
        if not group:
            await update.message.reply_text("❌ 未找到该群组，请先在群内发送「开始」")
            return

        if action == "开通群组":
            days = int(parts[2]) if len(parts) > 2 else 30
            group.access_expires = datetime.utcnow() + timedelta(days=days)
            await db.commit()
            await update.message.reply_text(f"✅ 已开通群组 {target_gid} ，有效期 {days} 天")
        elif action == "白名单":
            group.is_whitelisted = True
            await db.commit()
            await update.message.reply_text(f"✅ 已将群组 {target_gid} 加入白名单（永久可用）")
        elif action == "取消白名单":
            group.is_whitelisted = False
            await db.commit()
            await update.message.reply_text(f"✅ 已取消群组 {target_gid} 白名单")
        else:
            await update.message.reply_text("❌ 未知操作")


async def show_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Compact, categorized help with copyable examples."""
    if not update.message:
        return
    from .help_menu import render
    body, keyboard = render(private=update.effective_chat.type == 'private', username=context.bot.username)
    await update.message.reply_text(body, parse_mode='HTML', reply_markup=keyboard)


async def private_menu(update, context):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import ApplicationHandlerStop
    msg = update.message
    if msg:
        from . import group_sync
        if await group_sync.handle_private_card_archive(update, context):
            raise ApplicationHandlerStop
    if msg and msg.text:
        from . import query
        if query.Z_AMOUNT_RE.match(msg.text):
            await query.query_okex_price(update, context)
        elif msg.text.strip().lower().lstrip('/') == 'h0':
            await query.query_huobi_price(update, context)
        elif msg.text.strip().split('@')[0] in ('/help', '/commands', '帮助', '使用说明'):
            await show_help(update, context)
        else:
            await show_help(update, context)
    raise ApplicationHandlerStop
