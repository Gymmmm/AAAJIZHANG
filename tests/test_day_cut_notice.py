"""19:00 day-cut notice: minimal 当日排卡 summary for the business day that just ended."""
import json
import unittest
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from sqlalchemy import select

from config import config
from src.handlers import group_sync
from src.models import Group, Transaction
from src.services.schedule_service import ScheduleService, format_day_cut_notice
from tests.test_card_day_cut import CardDayCutTests

TZ = ZoneInfo('Asia/Phnom_Penh')
A, B = -1, -2


def local_utc(y, mo, d, h, mi=0, s=0):
    """Naive UTC for a local Asia/Phnom_Penh wall time."""
    return datetime(y, mo, d, h, mi, s, tzinfo=TZ).astimezone(timezone.utc).replace(tzinfo=None)


def epoch(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp()


class DayCutNoticeFormatTests(unittest.TestCase):
    def test_no_flow_has_no_zero_rows(self):
        text = format_day_cut_notice({'deposit_count': 0, 'withdraw_count': 0, 'deposit_amount': '0.00',
                                      'withdraw_amount': '0.0000'}, 5, 3, local_utc(2026, 12, 28, 19))
        self.assertEqual(text, '🗓 已日切（12-28）\n当日排卡：共 5 张，已完结 3 张\n新账期已开始')
        for bad in ('0笔', '0.0000U', '——', '#', 'A群', 'B群', '同步'):
            self.assertNotIn(bad, text)

    def test_flow_line_is_compact(self):
        text = format_day_cut_notice({'deposit_count': 3, 'deposit_cny': '50000.00', 'deposit_amount': '5882.3529',
                                      'withdraw_count': 2, 'withdraw_amount': '6800.0000',
                                      'withdraw_cny': '57800.00'}, 6, 4, local_utc(2026, 12, 28, 19))
        self.assertEqual(text, '🗓 已日切（12-28）\n当日排卡：共 6 张，已完结 4 张\n'
                               '入款 3笔 ¥50000｜下发 2笔 6800U\n新账期已开始')

    def test_one_sided_flow_and_fraction(self):
        text = format_day_cut_notice({'deposit_count': 0, 'withdraw_count': 1, 'withdraw_amount': '12.50'},
                                     0, 0, local_utc(2026, 12, 28, 19))
        self.assertIn('\n下发 1笔 12.5U\n', text)
        self.assertNotIn('入款', text)
        text = format_day_cut_notice({'deposit_count': 1, 'deposit_cny': '0', 'deposit_amount': '10'},
                                     0, 0, local_utc(2026, 12, 28, 19))
        self.assertIn('\n入款 1笔 10U\n', text)


class DayCutNoticeScheduleTests(CardDayCutTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        p = patch.object(config, 'TIMEZONE', 'Asia/Phnom_Penh')
        p.start()
        self.addCleanup(p.stop)
        async with self.sessions() as db:
            db.add(Group(group_id=A, group_name='t', is_active=True, day_cut_time=time(19, 0),
                         last_day_cut=local_utc(2026, 12, 27, 19)))
            await db.commit()
        self.bot.send_message = AsyncMock(return_value=NS(message_id=7000))

    async def _put_card(self, original_id, name, arranged_local, bank='工商银行', **flags):
        card = {'id': f'p{original_id}', 'arranged': True, 'peer': B, 'notice': 1000 + original_id,
                'arranged_at': arranged_local, 'data': {'姓名': name, '银行': bank}}
        for k, v in flags.items():
            if k == 'data_completed':
                card['data']['completed'] = v
            else:
                card[k] = v
        async with self.sessions() as db:
            await group_sync._write(db, group_sync._key(900, 'card', A, original_id), card)
            await db.commit()

    async def _seed_mixed_day(self):
        # Ended business day: 12-27 19:00 -> 12-28 19:00 (local).
        await self._put_card(11, '排卡中甲', epoch(2026, 12, 27, 20))
        await self._put_card(12, '已派单乙', epoch(2026, 12, 28, 9), dispatched=True)
        await self._put_card(13, '已完结丙', epoch(2026, 12, 28, 10), completed=True)
        await self._put_card(14, '已完结丁', epoch(2026, 12, 28, 11), data_completed=True)
        await self._put_card(15, '已撤卡戊', epoch(2026, 12, 28, 12), withdrawn=True)
        await self._put_card(16, '已作废己', epoch(2026, 12, 28, 13), voided=True)
        await self._put_card(17, '未排卡庚', epoch(2026, 12, 28, 14), arranged=False)
        # Previous business day (before 12-27 19:00): must not be counted.
        await self._put_card(18, '前一日辛', epoch(2026, 12, 27, 18), completed=True)
        # New business day (after 12-28 19:00): must not be counted.
        await self._put_card(19, '新一天壬', epoch(2026, 12, 28, 19, 0) + 30)

    async def _run_cut(self, when_utc):
        service = ScheduleService(self.bot)
        real = group_sync.expire_all_previous_day_cards

        async def fixed(bot, now=None):
            return await real(bot, now=when_utc)

        class FrozenDT(datetime):
            @classmethod
            def utcnow(cls):
                return when_utc

        with patch('src.services.billing_service.datetime', FrozenDT), \
                patch.object(group_sync, 'expire_all_previous_day_cards', side_effect=fixed):
            await service.execute_day_cut(A)
        calls = self.bot.send_message.call_args_list
        return calls[-1].kwargs['text'] if calls else None

    async def _expected_day_list(self):
        probe = local_utc(2026, 12, 28, 18, 59)
        async with self.sessions() as db:
            _, _, items = await group_sync._arranged_today(db, 900, A, now=probe)
        return items

    async def test_1900_counts_just_ended_business_day(self):
        await self._seed_mixed_day()
        items = await self._expected_day_list()
        self.assertEqual(sorted(i['data']['姓名'] for i in items),
                         ['已完结丁', '已完结丙', '已撤卡戊', '已派单乙', '排卡中甲'])
        text = await self._run_cut(local_utc(2026, 12, 28, 19, 0, 0))
        self.assertEqual(text, '🗓 已日切（12-28）\n当日排卡：共 5 张，已完结 2 张\n新账期已开始')
        self.assertEqual(self.bot.send_message.call_args.kwargs['chat_id'], A)
        # The card refresh ran afterwards and marked the unclosed ended-day cards 已切日.
        async with self.sessions() as db:
            self.assertTrue((await group_sync._read(db, group_sync._key(900, 'card', A, 11))).get('expired_cut'))
            # Counts are unchanged after the refresh.
            self.assertEqual(await group_sync.ended_business_day_card_counts(
                db, 900, A, boundary=local_utc(2026, 12, 28, 19)), (5, 2))

    async def test_late_run_still_counts_ended_day(self):
        await self._seed_mixed_day()
        text = await self._run_cut(local_utc(2026, 12, 28, 19, 25))
        self.assertEqual(text, '🗓 已日切（12-28）\n当日排卡：共 5 张，已完结 2 张\n新账期已开始')

    async def test_flow_is_summarised_on_one_line(self):
        await self._seed_mixed_day()
        async with self.sessions() as db:
            for kind, amount, cny, cur, when in (
                    ('deposit', 20000, 20000, 'CNY', local_utc(2026, 12, 27, 21)),
                    ('deposit', 10000, 10000, 'CNY', local_utc(2026, 12, 28, 10)),
                    ('deposit', 20000, 20000, 'CNY', local_utc(2026, 12, 28, 12)),
                    ('withdraw', 3000, 25500, 'USDT', local_utc(2026, 12, 28, 13)),
                    ('withdraw', 3800, 32300, 'USDT', local_utc(2026, 12, 28, 14)),
                    # Outside the ended business day.
                    ('deposit', 999, 999, 'CNY', local_utc(2026, 12, 27, 18))):
                db.add(Transaction(group_id=A, user_id=1, operator_id=1, transaction_type=kind,
                                   amount=float(amount), currency=cur, exchange_rate=8.5, fee_rate=0,
                                   cny_amount=float(cny), final_amount=float(amount),
                                   transaction_date=when, is_deleted=False))
            await db.commit()
        text = await self._run_cut(local_utc(2026, 12, 28, 19))
        self.assertEqual(text, '🗓 已日切（12-28）\n当日排卡：共 5 张，已完结 2 张\n'
                               '入款 3笔 ¥50000｜下发 2笔 6800U\n新账期已开始')
        self.assertNotIn('0.0000', text)

    async def test_no_cards_and_no_flow(self):
        text = await self._run_cut(local_utc(2026, 12, 28, 19))
        self.assertEqual(text, '🗓 已日切（12-28）\n当日排卡：共 0 张，已完结 0 张\n新账期已开始')

    async def test_manual_day_cut_sends_nothing(self):
        service = ScheduleService(self.bot)
        await service.manual_day_cut(A)
        self.bot.send_message.assert_not_called()
