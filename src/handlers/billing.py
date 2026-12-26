"""Ledger handlers. Original messages and bot receipts address the same entry."""
import json
from decimal import Decimal
from telegram import Update
from telegram.ext import ContextTypes
from sqlalchemy import select
from ..models import Group, UserConfig, get_db, LedgerAudit
from ..services.billing_service import BillingService
from ..services.identity import resolve_user
from ..services.exchange_service import ExchangeService
from ..utils.parser import CommandParser
from ..utils.formatter import Formatter
from ..utils.calculator import Calculator
from .operator import is_operator
from .deposit_style import load_style
from .help_menu import bill_keyboard

async def target_user(update, db, name=None):
    if name:
        return await resolve_user(db, update.effective_chat.id, name)
    reply = update.message.reply_to_message
    if reply and reply.from_user and not reply.from_user.is_bot:
        return reply.from_user
    return update.effective_user

async def _record(update, context, kind, correction=False):
    if not update.message or not update.effective_user:
        return
    msg, user, gid = update.message, update.effective_user, update.effective_chat.id
    try:
        info = (CommandParser.parse_correction(msg.text) if correction else
                CommandParser.parse_storage(msg.text) if kind == 'storage' else
                CommandParser.parse_withdraw(msg.text) if kind == 'withdraw' else
                CommandParser.parse_deposit(msg.text))
        if not info:
            await msg.reply_text('格式不正确。入款：+1000；下发：下发1000；USDT 金额加 u；单笔费率用 *3%（3%）。')
            return
        async for db in get_db():
            group = (await db.execute(select(Group).where(Group.group_id == gid))).scalar_one_or_none()
            if not group or not group.is_active:
                await msg.reply_text('记账尚未开启，请管理员发送「开始」。')
                return
            if not await is_operator(user.id, gid, db):
                await msg.reply_text('❌ 您没有操作权限')
                return
            target = await target_user(update, db, info.get('username'))
            personal = (await db.execute(select(UserConfig).where(UserConfig.group_id == gid,
                UserConfig.user_id == target.id))).scalar_one_or_none()
            def effective(key):
                value = info.get(key)
                if value is None and personal:
                    value = getattr(personal, key)
                return value if value is not None else getattr(group, key)
            amount = info['amount']
            currency = info.get('currency', 'CNY')
            if kind == 'storage':
                amount *= 1 if info['operation'] == '+' else -1

            # 汇率：优先使用指定汇率 > 个人汇率 > 群默认；若开启实时汇率且未指定，则取当前欧易价
            rate = info.get('exchange_rate')
            if rate is None and personal and personal.exchange_rate is not None:
                rate = personal.exchange_rate
            if rate is None:
                if group.real_time_rate:
                    live = await ExchangeService.get_okex_usdt_price()
                    if live is None:
                        await msg.reply_text('实时汇率暂不可用，本次未记账。请稍后重试，或在指令中指定汇率。')
                        return
                    rate = Decimal(str(live))
                else:
                    rate = group.exchange_rate

            fee = effective('fee_rate') if kind == 'deposit' else (info.get('fee_rate') or Decimal(0))
            trans = await BillingService.create_transaction(db=db, group_id=gid,
                user_id=target.id, username=target.username, first_name=getattr(target, "full_name", None) or target.first_name,
                operator_id=user.id, operator_username=user.username, operator_first_name=getattr(user, "full_name", None) or user.first_name,
                transaction_type=kind, amount=amount, currency=currency,
                exchange_rate=rate, fee_rate=fee, note=info['note'], message_id=msg.message_id,
                reply_to_message_id=msg.reply_to_message.message_id if msg.reply_to_message else None,
                is_correction=correction)
            if trans is None:
                await msg.reply_text('这条消息已经记账，不会重复入账。')
                return
            if kind in ('deposit', 'withdraw'):
                body = await current_bill(db, group, context.bot.id)
                sent = await reply_chunks(msg, body, reply_markup=bill_keyboard())
            else:
                sent = await msg.reply_text('✅ 寄存成功\n\n' + Formatter.format_transaction(
                    trans, group.display_mode, group.currency_mode))
            await BillingService.bind_reply(db, trans, sent.message_id)
            if group.pin_enabled:
                try:
                    await sent.pin(disable_notification=True)
                except Exception:
                    await msg.reply_text('记账已保存；置顶失败，请检查机器人置顶权限。')
    except ValueError as error:
        await msg.reply_text(str(error))

async def handle_deposit(update, context):
    await _record(update, context, 'deposit')

async def handle_withdraw(update, context):
    await _record(update, context, 'withdraw')

async def handle_storage(update, context):
    await _record(update, context, 'storage')

async def handle_correction(update, context):
    await _record(update, context, 'withdraw' if update.message.text.startswith('下发-') else 'deposit', True)

async def handle_balance(update, context):
    """处理余额调整：余额+100 / 余额-100"""
    if not update.message or not update.effective_user:
        return
    msg, user, gid = update.message, update.effective_user, update.effective_chat.id
    try:
        info = CommandParser.parse_balance(msg.text)
        if not info:
            return
        async for db in get_db():
            group = (await db.execute(select(Group).where(Group.group_id == gid))).scalar_one_or_none()
            if not group or not group.is_active:
                await msg.reply_text('记账尚未开启，请管理员发送「开始」。')
                return
            if not await is_operator(user.id, gid, db):
                await msg.reply_text('❌ 您没有操作权限')
                return
            # 余额调整记为特殊的 deposit/或 withdraw，这里用 note 标记
            kind = 'deposit' if info['amount'] > 0 else 'withdraw'
            amount = abs(info['amount'])
            note = info.get('note') or '余额调整'
            trans = await BillingService.create_transaction(
                db=db, group_id=gid,
                user_id=user.id, username=user.username, first_name=user.first_name,
                operator_id=user.id, operator_username=user.username, operator_first_name=getattr(user, "full_name", None) or user.first_name,
                transaction_type=kind, amount=amount, currency=info['currency'],
                exchange_rate=group.exchange_rate, fee_rate=0, note=note,
                message_id=msg.message_id,
                is_correction=False
            )
            if trans is None:
                await msg.reply_text('这条消息已经记账。')
                return
            sign = '+' if info['amount'] > 0 else '-'
            sent = await msg.reply_text(f'✅ 余额{sign}{amount} 已记录 · #{trans.id}\n\n' +
                Formatter.format_transaction(trans, group.display_mode, group.currency_mode,
                    await load_style(db, context.bot.id, gid)))
            await BillingService.bind_reply(db, trans, sent.message_id)
    except ValueError as error:
        await msg.reply_text(str(error))

async def _show(update, context, history=False, personal=False):
    gid = update.effective_chat.id
    async for db in get_db():
        group = (await db.execute(select(Group).where(Group.group_id == gid))).scalar_one_or_none()
        if not group:
            await update.message.reply_text('请管理员先发送「开始」。')
            return
        name = update.message.text.removeprefix('查账单').strip() if update.message.text.startswith('查账单') else None
        target = await target_user(update, db, name) if personal else None
        if target and target.id != update.effective_user.id and not await is_operator(update.effective_user.id, gid, db):
            await update.message.reply_text('❌ 您没有操作权限')
            return
        rows = await BillingService.get_transactions(db, gid, user_id=target.id if target else None,
                                                     current_period=not history)

        if not personal and not history:
            body = await current_bill(db, group, context.bot.id, rows)
        else:
            group.deposit_style = await load_style(db, context.bot.id, gid)
            if history:
                shown = rows[:50]
            else:
                shown = []
                for kind, limit in [('deposit', group.deposit_display_count), ('withdraw', group.withdraw_display_count)]:
                    shown.extend([r for r in rows if r.transaction_type == kind][:limit])
                shown.sort(key=lambda r: r.id, reverse=True)
            summary = Formatter.format_summary(Calculator.calculate_summary(rows),
                                              '历史账单' if history else '本期账单')
            body = summary + '\n\n' + Formatter.format_transaction_list(
                shown, '明细',
                display_mode=group.display_mode,
                currency_mode=group.currency_mode,
                deposit_style=group.deposit_style
            )
            if len(shown) < len(rows):
                body += '\n\n更多明细请发送「导出账单」或「网页账单」。'

        await reply_chunks(update.message, body, reply_markup=bill_keyboard() if not personal and not history else None)

async def current_bill(db, group, bot_id, rows=None):
    if rows is None:
        rows = await BillingService.get_transactions(db, group.group_id, current_period=True)
    group.deposit_style = await load_style(db, bot_id, group.group_id)
    group.opening_usdt, group.opening_cny = await opening_balance(db, group)
    limit = -1 if group.deposit_display_count == 0 else group.deposit_display_count
    return Formatter.format_classic_bill(rows, Calculator.calculate_summary(rows), group, display_limit=limit)

async def reply_chunks(message, body, reply_markup=None):
    first = None
    while body:
        end = min(3800, len(body))
        if len(body) > end:
            split = body.rfind('\n', 0, end)
            if split > 0:
                end = split
        if reply_markup is not None and end == len(body):
            sent = await message.reply_text(body[:end], reply_markup=reply_markup)
        else:
            sent = await message.reply_text(body[:end])
        if first is None:
            first = sent
        body = body[end:].lstrip('\n')
    return first

async def show_bills(update, context):
    await _show(update, context)

async def show_all_bills(update, context):
    await _show(update, context, history=True)

async def show_summary(update, context):
    await _show(update, context)

async def show_my_bills(update, context):
    try:
        await _show(update, context, personal=True)
    except ValueError as error:
        await update.message.reply_text(str(error))

async def _void(update, context, kind=None):
    async for db in get_db():
        gid, uid = update.effective_chat.id, update.effective_user.id
        if not await is_operator(uid, gid, db):
            await update.message.reply_text('❌ 您没有操作权限')
            return
        reply = update.message.reply_to_message
        if kind is None and not reply:
            await update.message.reply_text('请回复要操作的原始记账消息或机器人回执，再发送「撤销」或「撤销恢复」。')
            return
        try:
            row, changed = await BillingService.set_void(db, gid, reply.message_id if reply else None,
                uid, restore=update.message.text in ('撤销恢复','恢复'), kind=kind)
            await update.message.reply_text(f'✅ 记录 #{row.id} ' + ('已恢复' if not row.is_deleted else '已撤销') +
                                            ('，历史痕迹保留。' if changed else '，无需重复操作。'))
        except ValueError as error:
            await update.message.reply_text(str(error))

async def revoke_deposit(update, context):
    await _void(update, context, 'deposit')

async def revoke_withdraw(update, context):
    await _void(update, context, 'withdraw')

async def revoke_record(update, context):
    await _void(update, context)

async def delete_bills(update, context):
    """Logical deletion preserves evidence. Group and member permissions are still checked."""
    async for db in get_db():
        gid, uid = update.effective_chat.id, update.effective_user.id
        if not await is_operator(uid, gid, db):
            await update.message.reply_text('❌ 您没有操作权限')
            return
        all_history = update.message.text in ('删除全部账单','清除全部账单')
        rows = await BillingService.get_transactions(db, gid, current_period=not all_history)
        for row in rows:
            row.is_deleted = True
            db.add(LedgerAudit(group_id=gid, actor_id=uid, transaction_id=row.id, action='void_all' if all_history else 'void_period'))
        await db.commit()
        await update.message.reply_text(f'✅ 已作废 {len(rows)} 笔{"历史" if all_history else "本期"}记录，原始记录及操作痕迹保留。')

async def save_bills(update, context):
    async for db in get_db():
        gid, uid = update.effective_chat.id, update.effective_user.id
        if not await is_operator(uid, gid, db):
            await update.message.reply_text('❌ 您没有操作权限')
            return
        period = await BillingService.close_period(db, gid, uid)
        if not period:
            await update.message.reply_text('该账期已经保存。')
            return
        summary = {k:Decimal(v) if k.endswith(('amount','cny','fee')) else v for k,v in json.loads(period.summary).items()}
        await update.message.reply_text(Formatter.format_summary(summary, f'账期 #{period.id} 已保存') +
                                       '\n\n本期重新计账；历史记录可查，可导出。')



async def calendar_report(update, context):
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    from config import config
    zone = ZoneInfo(config.TIMEZONE)
    today = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    key = update.message.text
    start, end = today, today + timedelta(days=1)
    daily = key in ('今日账单', '昨日账单', '日报')
    cut = None
    if key == '昨日账单':
        start, end = today - timedelta(days=1), today
    elif key in ('月报', '本月账单', '上月账单'):
        start = today.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
        if key == '上月账单':
            start, end = (start - timedelta(days=1)).replace(day=1), start

    def utc(dt):
        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    gid = update.effective_chat.id
    async for db in get_db():
        group = (await db.execute(select(Group).where(Group.group_id == gid))).scalar_one_or_none()
        if not group:
            return await update.message.reply_text('请管理员先发送「开始」。')
        cut = group.day_cut_time if daily else None
        if cut is not None:
            # 今日/昨日 follow the group's day-cut business day (e.g. 19:00 -> 19:00).
            # day_cut_time NULL (关闭日切) keeps the calendar 00:00-00:00 day.
            now_local = datetime.now(zone)
            start = now_local.replace(hour=cut.hour, minute=cut.minute, second=0, microsecond=0)
            if start > now_local:
                start -= timedelta(days=1)
            end = start + timedelta(days=1)
            if key == '昨日账单':
                start, end = start - timedelta(days=1), start
        rows = await BillingService.get_transactions(db, gid, start_date=utc(start), end_date=utc(end))
        group.deposit_style = await load_style(db, context.bot.id, gid)
        totals = Calculator.calculate_summary(rows)
        body = Formatter.format_classic_bill(rows, totals, group,
                                            display_limit=0 if end-start == timedelta(days=1) else -1,
                                            period_label="昨日" if key == "昨日账单" else "今日")
        body += f"\n手续费净额：{totals['total_fee']:.2f} 元"
        await reply_chunks(update.message, (f'{key} · {start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}' if cut is not None
                        else f'{key} · {start:%Y-%m-%d} 至 {end-timedelta(days=1):%Y-%m-%d}') + f'\n{body}')


async def toggle_carry(update, context):
    from datetime import datetime, timezone
    from ..models import SystemConfig, LedgerAudit
    from .operator import require_manager
    if not await require_manager(update, context):
        return
    gid = update.effective_chat.id
    enabled = update.message.text == '开启结转'
    async for db in get_db():
        group = await db.scalar(select(Group).where(Group.group_id == gid))
        if not group:
            return await update.message.reply_text('请管理员先发送「开始」。')
        key = f'carry:{gid}'
        cfg = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
        if not cfg:
            cfg = SystemConfig(key=key, value='', is_public=False)
            db.add(cfg)
        if enabled and not cfg.value:
            cfg.value = BillingService.period_start(group, datetime.now(timezone.utc).replace(tzinfo=None)).isoformat()
        elif not enabled:
            cfg.value = ''
        db.add(LedgerAudit(group_id=gid,actor_id=update.effective_user.id,action='carry_config',detail=cfg.value))
        await db.commit()
        await update.message.reply_text('已开启结转，从本期开始累计未下发金额。' if enabled else '已关闭结转，只显示本期金额。')


async def opening_balance(db, group):
    from datetime import datetime
    from ..models import SystemConfig
    from ..utils.deposit_style import deposit_usdt
    from decimal import ROUND_HALF_UP
    since = await db.scalar(select(SystemConfig.value).where(SystemConfig.key == f'carry:{group.group_id}'))
    if not since:
        return None, None
    rows = await BillingService.get_transactions(db,group.group_id,start_date=datetime.fromisoformat(since),
                                                  end_date=BillingService.period_start(group))
    due = sum((deposit_usdt(t) for t in rows if t.transaction_type=='deposit'),Decimal(0))
    paid = Calculator.calculate_summary(rows)['withdraw_amount']
    due_cny = sum((Decimal(str(t.final_amount)) for t in rows if t.transaction_type=='deposit'), Decimal(0))
    paid_cny = sum((Decimal(str(t.cny_amount)) for t in rows if t.transaction_type=='withdraw'), Decimal(0))
    return due.quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)-paid, due_cny-paid_cny
