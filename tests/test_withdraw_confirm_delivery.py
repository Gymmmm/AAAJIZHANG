"""Regression: B-group [✅ 确认撤卡] must not report 反馈未送达 when the A receipt reply fails.

Live incident 2026-12-26 14:15 UTC+7: 杨麒麟 (oid 774) emergency withdrawal, B group tapped
[✅ 确认撤卡] and got the alert 「反馈未送达，请人工联系或重试。」 because the single
send_message to A (reply under the A master card) raised TelegramError and the handler
aborted before marking the withdrawal confirmed.
"""
import json
import time
import unittest

from sqlalchemy import select
from telegram.error import BadRequest, TimedOut

from src.models import SystemConfig
from src.models import database as db_mod
from src.handlers import card_withdraw
from src.handlers import group_sync
from tests.test_card_ux_v3 import CardUxV3Tests, FakeBot, make_query


class FlakyABot(FakeBot):
    def __init__(self):
        super().__init__()
        self.fail_reply_in_a = None
        self.fail_plain_in_a = None
        self.fail_edit_markup_ids = set()
        self.attempts = []

    async def send_message(self, chat_id, text, **kw):
        self.attempts.append({'chat_id': chat_id, 'text': text, **kw})
        if chat_id == group_sync.CARD_A_GROUP_ID and '已撤卡' in text:
            if kw.get('reply_to_message_id') and self.fail_reply_in_a:
                raise self.fail_reply_in_a
            if not kw.get('reply_to_message_id') and self.fail_plain_in_a:
                raise self.fail_plain_in_a
        return await super().send_message(chat_id, text, **kw)

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        if message_id in self.fail_edit_markup_ids:
            raise BadRequest('Message to edit not found')
        return await super().edit_message_reply_markup(chat_id, message_id, reply_markup)


class WithdrawConfirmDeliveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = CardUxV3Tests.asyncSetUp
    asyncTearDown = CardUxV3Tests.asyncTearDown
    _seed_card = CardUxV3Tests._seed_card
    async def asyncSetUp(self):
        await CardUxV3Tests.asyncSetUp(self)
        self.bot = FlakyABot()
        self.ctx.bot = self.bot

    async def _pending_withdraw(self):
        # 杨麒麟 oid 774, A master card 775, B copy 827 (same ids as the live incident).
        await self._seed_card(oid=774, name='杨麒麟', bank='工商银行', amount='10万内', b_mid=827)
        u, q = make_query(self.bot, self.a_gid, 886, f'yamdaywdok:{self.pair_id}:774')
        await group_sync.confirm_day_withdraw(u, self.ctx)
        notices = [m for m in self.bot.sent if m['chat_id'] == self.b_gid and '撤卡通知' in m.get('text', '')]
        self.assertEqual(len(notices), 1)
        ident = notices[0]['reply_markup'].inline_keyboard[0][0].callback_data.removeprefix('yampause:')
        # one reminder, like the live reminder 900
        await group_sync._send_one_withdraw_reminder(self.bot, self.bot.id, ident)
        return ident, notices[0]['message_id']

    async def _read(self, key):
        async with db_mod.AsyncSessionLocal() as db:
            row = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
            return json.loads(row.value) if row is not None and row.value else None

    async def _pause(self, ident):
        return await self._read(group_sync._key(self.bot.id, 'pause', ident))

    async def _card(self):
        return await self._read(group_sync._key(self.bot.id, 'card', self.a_gid, 774))

    def _a_receipts(self):
        return [m for m in self.bot.sent if m['chat_id'] == self.a_gid and '已撤卡' in m.get('text', '')]

    def _markup_text(self, chat_id, mid):
        edits = [e for e in self.bot.edited_markups if e['chat_id'] == chat_id and e['message_id'] == mid]
        return edits[-1]['reply_markup'].inline_keyboard[0][0].text if edits else None

    async def test_reply_target_missing_falls_back_to_plain_send(self):
        ident, notice_mid = await self._pending_withdraw()
        req = await self._pause(ident)
        reminder_ids = list(req.get('reminder_msg_ids') or [])
        self.assertTrue(reminder_ids)
        self.bot.fail_reply_in_a = BadRequest('Message to be replied not found')

        u, q = make_query(self.bot, self.b_gid, notice_mid, f'yampause:{ident}')
        await group_sync.confirm_pause(u, self.ctx)

        self.assertNotIn('反馈未送达，请人工联系或重试', [a[0] for a in q.answers])
        self.assertEqual(q.answers[-1][0], '已撤卡')
        receipts = self._a_receipts()
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]['text'].startswith('<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>\n杨麒麟 · 工行'))
        self.assertIsNone(receipts[0].get('reply_to_message_id'))
        self.assertTrue((await self._pause(ident))['confirmed'])
        card = await self._card()
        self.assertTrue(card.get('withdrawn') or card['data'].get('withdrawn'))
        # A master card, B copy, B notice + reminder all show 🔴 已撤卡
        self.assertEqual(self._markup_text(self.a_gid, 774), '🔴 已撤卡')  # seeded A master card id == oid
        self.assertEqual(self._markup_text(self.b_gid, 827), '🔴 已撤卡')
        for mid in [notice_mid] + reminder_ids:
            self.assertEqual(self._markup_text(self.b_gid, mid), '🔴 已撤卡')

    async def test_transient_timeout_on_reply_falls_back(self):
        ident, notice_mid = await self._pending_withdraw()
        self.bot.fail_reply_in_a = TimedOut('Timed out')
        u, q = make_query(self.bot, self.b_gid, notice_mid, f'yampause:{ident}')
        await group_sync.confirm_pause(u, self.ctx)
        self.assertEqual(q.answers[-1][0], '已撤卡')
        self.assertTrue((await self._pause(ident))['confirmed'])

    async def test_all_sends_fail_edits_a_notice_into_receipt(self):
        ident, notice_mid = await self._pending_withdraw()
        a_notice = (await self._pause(ident)).get('a_notice')
        self.assertTrue(a_notice)
        self.bot.fail_reply_in_a = BadRequest('Message to be replied not found')
        self.bot.fail_plain_in_a = BadRequest('Bad Request: failed to send')
        u, q = make_query(self.bot, self.b_gid, notice_mid, f'yampause:{ident}')
        await group_sync.confirm_pause(u, self.ctx)
        self.assertEqual(q.answers[-1][0], '已撤卡')
        self.assertTrue((await self._pause(ident))['confirmed'])
        edited = [e for e in self.bot.edited_texts if e['chat_id'] == self.a_gid and e['message_id'] == a_notice]
        self.assertTrue(edited[-1]['text'].startswith('<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>\n杨麒麟 · 工行'))

    async def test_total_delivery_failure_keeps_pending_and_logs(self):
        ident, notice_mid = await self._pending_withdraw()
        self.bot.fail_reply_in_a = BadRequest('Message to be replied not found')
        self.bot.fail_plain_in_a = BadRequest('Bad Request: failed to send')

        async def boom(**kw):
            raise BadRequest('Message to edit not found')
        self.bot.edit_message_text = boom
        u, q = make_query(self.bot, self.b_gid, notice_mid, f'yampause:{ident}')
        with self.assertLogs('src.handlers.group_sync', level='WARNING') as logs:
            await group_sync.confirm_pause(u, self.ctx)
        self.assertEqual(q.answers[-1][0], '反馈未送达，请人工联系或重试')
        self.assertFalse((await self._pause(ident))['confirmed'])
        self.assertTrue(any('Message to be replied not found' in line for line in logs.output))

    async def test_stale_copy_refresh_error_does_not_break_confirmation(self):
        ident, notice_mid = await self._pending_withdraw()
        req = await self._pause(ident)
        reminder_ids = list(req.get('reminder_msg_ids') or [])
        # the clicked notice itself and one B copy can no longer be edited
        self.bot.fail_edit_markup_ids = {notice_mid, 827}
        orig = card_withdraw._mark_card_withdrawn

        async def exploding(*a, **kw):
            await orig(*a, **kw)
            raise RuntimeError('deleted copy')
        card_withdraw._mark_card_withdrawn = exploding
        try:
            u, q = make_query(self.bot, self.b_gid, reminder_ids[0], f'yampause:{ident}')
            await group_sync.confirm_pause(u, self.ctx)
        finally:
            card_withdraw._mark_card_withdrawn = orig
        self.assertEqual(q.answers[-1][0], '已撤卡')
        self.assertTrue((await self._pause(ident))['confirmed'])
        self.assertEqual(self._markup_text(self.b_gid, reminder_ids[0]), '🔴 已撤卡')


if __name__ == '__main__':
    unittest.main()
