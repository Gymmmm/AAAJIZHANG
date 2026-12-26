"""Unified 19:00 UTC+7 daily cutoff for the billing calculator and 当日排卡."""
import unittest
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from config import config
from src.handlers import basic, billing, group_sync, settings
from src.models import Base, Group, Transaction, get_db
from src.services.billing_service import BillingService
from src.utils.day_cut import DEFAULT_DAY_CUT_HOUR, DEFAULT_DAY_CUT_TIME

TZ = ZoneInfo('Asia/Phnom_Penh')
GID = -4901575022


def utc_naive(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=TZ).astimezone(timezone.utc).replace(tzinfo=None)


class DayCutUnifiedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.enterContext(patch("src.models.database.AsyncSessionLocal", self.sessions))
        self.enterContext(patch.object(config, 'SUPER_ADMIN_ID', 18))
        self.enterContext(patch.object(config, 'TIMEZONE', 'Asia/Phnom_Penh'))
        self.msg = Obj(reply_text=AsyncMock(return_value=Obj(message_id=52)), reply_document=AsyncMock(),
                       message_id=0, reply_to_message=None, text='')
        self.u = Obj(message=self.msg, effective_message=self.msg,
                     effective_user=Obj(id=18, first_name='A', username='a'),
                     effective_chat=Obj(id=GID, title='表弟发财群', type='supergroup'))
        self.ctx = Obj(bot=Obj(id=10, username='example_bot',
                               get_chat_member=AsyncMock(return_value=Obj(status='creator'))),
                       application=Obj(bot_data={}))

    async def send(self, handler, text):
        self.msg.text = text
        self.msg.reply_text.reset_mock()
        await handler(self.u, self.ctx)
        return self.msg.reply_text.call_args.args[0] if self.msg.reply_text.call_args else ''

    async def group(self):
        async with self.sessions() as db:
            return await db.scalar(select(Group).where(Group.group_id == GID))

    async def add_tx(self, kind, amount, when, cny=None, rate=8.5, note=None):
        async with self.sessions() as db:
            db.add(Transaction(group_id=GID, user_id=18, operator_id=18, transaction_type=kind,
                               amount=float(amount), currency='CNY' if kind == 'deposit' else 'USDT',
                               exchange_rate=rate, fee_rate=0, cny_amount=float(cny if cny is not None else amount),
                               final_amount=float(amount), note=note, transaction_date=when, is_deleted=False))
            await db.commit()

    async def seed_live_rows(self):
        # Real 表弟发财群 rows (UTC+7)
        await self.add_tx('deposit', 20000, utc_naive(2026, 12, 25, 15, 24, 13))   # #9
        await self.add_tx('deposit', 36500, utc_naive(2026, 12, 25, 16, 5, 51))    # #10
        await self.add_tx('withdraw', 6647, utc_naive(2026, 12, 25, 16, 22, 46), cny=56499.5)  # #11
        await self.add_tx('deposit', 32000, utc_naive(2026, 12, 26, 10, 40, 5))    # #12

    # (a) new group defaults to 19:00
    async def test_new_group_defaults_to_1900(self):
        self.assertEqual(DEFAULT_DAY_CUT_HOUR, 19)
        self.assertEqual(DEFAULT_DAY_CUT_TIME, time(19, 0))
        self.assertEqual(group_sync.CARD_DAY_CUT_HOUR, DEFAULT_DAY_CUT_HOUR)
        await basic.start_billing(self.u, self.ctx)
        g = await self.group()
        self.assertEqual(g.day_cut_time, time(19, 0))

    async def test_close_day_cut_stays_disabled(self):
        await basic.start_billing(self.u, self.ctx)
        self.assertIn('已关闭', await self.send(settings.set_day_cut_time, '关闭日切'))
        self.assertIsNone((await self.group()).day_cut_time)
        await basic.start_billing(self.u, self.ctx)  # re-「开始」 must not re-enable 19:00
        self.assertIsNone((await self.group()).day_cut_time)
        g = await self.group()
        self.assertEqual(BillingService.period_start(g, utc_naive(2026, 12, 26, 11, 0)), datetime(1970, 1, 1))

    # (b) period_start cuts at 19:00
    async def test_period_start_cuts_at_1900(self):
        await basic.start_billing(self.u, self.ctx)
        await self.seed_live_rows()
        g = await self.group()
        now = utc_naive(2026, 12, 26, 11, 58)
        self.assertEqual(BillingService.period_start(g, now), utc_naive(2026, 12, 25, 19, 0))
        self.assertEqual(BillingService.period_start(g, utc_naive(2026, 12, 26, 19, 0)), utc_naive(2026, 12, 26, 19, 0))
        async with self.sessions() as db:
            rows = await BillingService.get_transactions(db, GID, current_period=True)
            # current_period uses datetime.utcnow(); emulate by explicit range at the fixed "now"
            start = BillingService.period_start(g, now)
            rows = await BillingService.get_transactions(db, GID, start_date=start)
            all_rows = await BillingService.get_transactions(db, GID)
        self.assertEqual(sorted(float(r.amount) for r in rows), [32000.0])
        self.assertEqual(len(all_rows), 4)

    # (c) 今日账单 / 昨日账单 respect 19:00
    async def test_calendar_reports_follow_1900_cutoff(self):
        await basic.start_billing(self.u, self.ctx)
        await self.seed_live_rows()
        fixed = datetime(2026, 12, 26, 11, 58, tzinfo=TZ)

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

        with patch('datetime.datetime', FakeDT):
            today = await self.send(billing.calendar_report, '今日账单')
            yesterday = await self.send(billing.calendar_report, '昨日账单')
        self.assertIn('32000', today)
        self.assertNotIn('20000', today)
        self.assertNotIn('36500', today)
        self.assertIn('2026-12-25 19:00 至 2026-12-26 19:00', today)
        self.assertIn('20000', yesterday)
        self.assertIn('36500', yesterday)
        self.assertNotIn('32000', yesterday)
        self.assertIn('2026-12-24 19:00 至 2026-12-25 19:00', yesterday)

    async def test_calendar_reports_null_cutoff_keeps_midnight(self):
        await basic.start_billing(self.u, self.ctx)
        await self.send(settings.set_day_cut_time, '关闭日切')
        await self.seed_live_rows()
        fixed = datetime(2026, 12, 26, 11, 58, tzinfo=TZ)

        class FakeDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

        with patch('datetime.datetime', FakeDT):
            today = await self.send(billing.calendar_report, '今日账单')
        self.assertIn('2026-12-26 至 2026-12-26', today)
        self.assertIn('32000', today)
        self.assertNotIn('20000', today)


