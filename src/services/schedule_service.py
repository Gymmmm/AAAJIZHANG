"""Per-chat closing schedule using the same period rules as manual save."""
import json
import logging
from datetime import timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from config import config
from ..models import Group, get_db
from .billing_service import BillingService
from ..utils.day_cut import DEFAULT_DAY_CUT_HOUR as CARD_DAY_CUT_HOUR

logger = logging.getLogger(__name__)


def _compact_number(value) -> str:
    """Plain number without trailing zeros: 50000.00 -> 50000, 6800.50 -> 6800.5."""
    try:
        d = Decimal(str(value if value is not None else 0))
    except (InvalidOperation, ValueError):
        return '0'
    if d == 0:
        return '0'
    text = format(d.normalize(), 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text


def _nonzero(value) -> bool:
    try:
        return Decimal(str(value if value is not None else 0)) != 0
    except (InvalidOperation, ValueError):
        return False


def _flow_part(label, count, primary, primary_fmt, secondary, secondary_fmt) -> str:
    part = f'{label} {int(count or 0)}笔'
    if _nonzero(primary):
        part += ' ' + primary_fmt.format(_compact_number(primary))
    elif _nonzero(secondary):
        part += ' ' + secondary_fmt.format(_compact_number(secondary))
    return part


def format_flow_line(summary) -> str:
    """Concise one-line ledger summary; a side without records is left out."""
    summary = summary or {}
    parts = []
    if int(summary.get('deposit_count') or 0) > 0:
        # 入款 is recorded in CNY; fall back to U only when no CNY amount exists.
        parts.append(_flow_part('入款', summary.get('deposit_count'), summary.get('deposit_cny'), '¥{}',
                                summary.get('deposit_amount'), '{}U'))
    if int(summary.get('withdraw_count') or 0) > 0:
        # 下发 is recorded in USDT; fall back to ¥ when no U amount exists.
        parts.append(_flow_part('下发', summary.get('withdraw_count'), summary.get('withdraw_amount'), '{}U',
                                summary.get('withdraw_cny'), '¥{}'))
    return '｜'.join(parts)


def _local_tz():
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:
        return ZoneInfo('Asia/Phnom_Penh')


def format_day_cut_notice(summary, total_cards, completed_cards, boundary_utc) -> str:
    """Minimal 19:00 day-cut notice for the business day that just ended."""
    if boundary_utc.tzinfo is None:
        boundary_utc = boundary_utc.replace(tzinfo=timezone.utc)
    local_end = boundary_utc.astimezone(_local_tz())
    # The ended business day is the one in progress one minute before the boundary.
    day = (local_end - timedelta(minutes=1)).strftime('%m-%d')
    lines = [f'🗓 已日切（{day}）', f'当日排卡：共 {int(total_cards)} 张，已下卡 {int(completed_cards)} 张']
    flow = format_flow_line(summary)
    if flow:
        lines.append(flow)
    lines.append('新账期已开始')
    return '\n'.join(lines)


class ScheduleService:
    def __init__(self, bot):
        self.bot=bot
        self.scheduler=AsyncIOScheduler(timezone=config.TIMEZONE)

    async def start(self):
        self.scheduler.start()
        async for db in get_db():
            await self.load_day_cut_tasks(db)
        # Fixed 19:00 card day cut: refresh previous-day card-face buttons to 🗓 已切日.
        self.scheduler.add_job(self.execute_card_day_cut,
            trigger=CronTrigger(hour=CARD_DAY_CUT_HOUR, minute=0, timezone=config.TIMEZONE),
            id='card_day_cut', replace_existing=True, coalesce=True, misfire_grace_time=3600)
        # Catch up if the bot was offline at 19:00 (idempotent).
        await self.execute_card_day_cut()

    async def stop(self):
        if self.scheduler.running:
            self.scheduler.shutdown()

    async def load_day_cut_tasks(self, db):
        groups=(await db.execute(select(Group).where(Group.day_cut_time.is_not(None)))).scalars().all()
        for group in groups:
            await self.add_day_cut_task(group)

    async def add_day_cut_task(self, group):
        await self.remove_day_cut_task(group.group_id)
        if group.day_cut_time:
            self.scheduler.add_job(self.execute_day_cut,
                trigger=CronTrigger(hour=group.day_cut_time.hour, minute=group.day_cut_time.minute,
                                    timezone=config.TIMEZONE), args=[group.group_id],
                id=f'day_cut_{group.group_id}', replace_existing=True, coalesce=True, misfire_grace_time=3600)

    async def remove_day_cut_task(self, group_id):
        if self.scheduler.get_job(f'day_cut_{group_id}'):
            self.scheduler.remove_job(f'day_cut_{group_id}')

    async def _ended_day_card_counts(self, db, group_id, boundary):
        from ..handlers import group_sync
        bid = getattr(self.bot, 'id', None)
        if not bid or boundary is None:
            return 0, 0
        try:
            return await group_sync.ended_business_day_card_counts(db, bid, group_id, boundary=boundary)
        except Exception:
            logger.exception('Day-cut card count failed for chat %s', group_id)
            return 0, 0

    async def execute_day_cut(self, group_id):
        try:
            async for db in get_db():
                group=(await db.execute(select(Group).where(Group.group_id==group_id))).scalar_one_or_none()
                if not group or not group.is_active:
                    return
                period=await BillingService.close_period(db,group_id,scheduled=True)
                if period:
                    summary={k:Decimal(v) if isinstance(v,str) else v for k,v in json.loads(period.summary).items()}
                    # Counted before the card refresh; the 已切日 flag does not affect the counts anyway.
                    total, completed = await self._ended_day_card_counts(db, group_id, period.end_at)
                    await self.bot.send_message(chat_id=group_id,
                        text=format_day_cut_notice(summary, total, completed, period.end_at))
        except Exception:
            logging.exception('Yam scheduled close failed for chat %s',group_id)
        finally:
            await self.execute_card_day_cut()

    async def execute_card_day_cut(self):
        """19:00 day cut for cards: previous-day unclosed card buttons become 🗓 已切日."""
        try:
            from ..handlers import group_sync
            await group_sync.expire_all_previous_day_cards(self.bot)
        except Exception:
            logging.exception('Yam card day cut failed')

    async def manual_day_cut(self,group_id):
        async for db in get_db():
            await BillingService.close_period(db,group_id)
