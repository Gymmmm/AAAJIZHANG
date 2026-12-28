"""Exception-loop fixes (dispatch ack send failure, reception button refresh retry) and the
clean official-card 当日排卡 panel (管理卡片 / 继续排卡)."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock

from sqlalchemy import text as sql
from telegram.error import TelegramError

from src.handlers import card_messages, card_store, group_sync
from tests.test_b_group_auto_bill import A, B, BOT, PAIR, btn_texts
from tests.test_reaction_and_ack_loops import ReactionAndAckLoopTests


def rows_of(markup):
    return btn_texts(markup)


class AckSendFailureTests(ReactionAndAckLoopTests):
    async def _acked(self):
        return (await self.dispatch_rows())[0][5]

    async def _set_acked(self, value, claimed_at=None):
        async with self.sessions() as db:
            await db.execute(sql('UPDATE sync_dispatch_messages SET acked = :a, ack_claimed_at = :t'),
                             {'a': value, 't': claimed_at})
            await db.commit()

    async def _fail_once_then(self, action):
        original = self.bot.send_message.side_effect

        async def failing(*a, **kw):
            if kw.get('text') == '1' or (a and len(a) > 1 and a[1] == '1'):
                raise TelegramError('boom')
            res = original(*a, **kw)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        self.bot.send_message.side_effect = failing
        try:
            await action()
        finally:
            self.bot.send_message.side_effect = original

    async def test_bare_one_send_failure_rolls_back_and_retry_succeeds(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        await self._fail_once_then(lambda: self.send(A, '1'))
        self.assertEqual(await self._acked(), 0)
        await self.send(A, '1')
        self.assertEqual(len(self.b_ones()), 1, self.sent)
        self.assertEqual(await self._acked(), 1)

    async def test_reply_one_send_failure_rolls_back_and_retry_succeeds(self):
        await self.seed()
        n1 = await self.do_dispatch(901, '广东 50000', 6001)
        await self._fail_once_then(lambda: self.send(A, '1', reply_to=n1))
        self.assertEqual(await self._acked(), 0)
        await self.send(A, '1', reply_to=n1)
        self.assertEqual(len(self.b_ones()), 1, self.sent)
        self.assertEqual(await self._acked(), 1)

    async def test_reaction_ack_send_failure_rolls_back_and_retry_succeeds(self):
        await self.seed()
        n1 = await self.do_dispatch(901, '广东 50000', 6001)
        await self._fail_once_then(lambda: self.react(A, n1, ['❤']))
        self.assertEqual(await self._acked(), 0)
        await self.react(A, n1, ['👍'])
        self.assertEqual(len(self.b_ones()), 1, self.sent)
        self.assertEqual(await self._acked(), 1)

    async def test_concurrent_claims_send_once(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        original = self.bot.send_message.side_effect

        async def slow(*a, **kw):
            await asyncio.sleep(0.05)
            res = original(*a, **kw)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        self.bot.send_message.side_effect = slow
        try:
            self.sent.clear()
            await asyncio.gather(
                self.dispatch(self.message(A, '1')),
                self.dispatch(self.message(A, '1')),
                self.dispatch(self.message(A, '1')),
            )
        finally:
            self.bot.send_message.side_effect = original
        self.assertEqual(len(self.b_ones()), 1, self.sent)
        self.assertEqual(await self._acked(), 1)

    async def test_claim_is_in_flight_state_two(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        async with self.sessions() as db:
            self.assertTrue(await card_store.claim_dispatch(db, B, 6001))
            await db.commit()
            self.assertFalse(await card_store.claim_dispatch(db, B, 6001))
            await db.rollback()
        self.assertEqual(await self._acked(), 2)
        # fresh in-flight claim blocks a concurrent bare 1
        await self.send(A, '1')
        self.assertEqual(self.b_ones(), [])
        self.assertEqual(await self._acked(), 2)

    async def test_stale_in_flight_claim_recovers(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        await self._set_acked(2, time.time() - 120)
        await self.send(A, '1')
        self.assertEqual(len(self.b_ones()), 1, self.sent)
        self.assertEqual(await self._acked(), 1)

    async def test_startup_releases_interrupted_claims(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        await self._set_acked(2, time.time())
        self.assertEqual(await group_sync.recover_dispatch_acks(), 1)
        self.assertEqual(await self._acked(), 0)
        await self.send(A, '1')
        self.assertEqual(len(self.b_ones()), 1, self.sent)
        self.assertEqual(await self._acked(), 1)


class ReceptionRefreshRetryTests(ReactionAndAckLoopTests):
    async def _fail_edits_once(self, action):
        calls = {'n': 0}

        async def flaky(*a, **kw):
            calls['n'] += 1
            raise TelegramError('temporary failure')
        self.bot.edit_message_reply_markup = AsyncMock(side_effect=flaky)
        await action()
        self.assertGreater(calls['n'], 0)
        self.bot.edit_message_reply_markup = AsyncMock()

    async def test_reaction_refresh_failure_heals_on_second_reaction(self):
        await self.seed()
        await self._fail_edits_once(lambda: self.react(B, 901, ['❤']))
        self.assertTrue((await self.card()).get('received'))
        self.assertIsNone(self.markup_label(A, 771))
        await self.react(B, 901, ['👍'])
        self.assertEqual(self.markup_label(A, 771), '🟢 排卡中 · 5万内')
        self.assertEqual(self.markup_label(B, 901), '🟢 排卡中 · 5万内')
        self.assertEqual(self.sent, [])

    async def test_button_refresh_failure_heals_on_second_click(self):
        await self.seed()
        upd, q = self.cb(f'yamcardnote:{PAIR}:771', B, 901)
        await self._fail_edits_once(lambda: group_sync.show_card_note(upd, self.ctx))
        self.assertTrue((await self.card()).get('received'))
        upd, q = self.cb(f'yamcardnote:{PAIR}:771', B, 901)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '排卡中，等待派单')
        self.assertEqual(self.markup_label(A, 771), '🟢 排卡中 · 5万内')
        self.assertEqual(self.markup_label(B, 901), '🟢 排卡中 · 5万内')

    async def test_retry_does_not_touch_dispatched_card(self):
        await self.seed()
        await self.react(B, 901, ['❤'])
        async with self.sessions() as db:
            c = await group_sync._read(db, group_sync._key(BOT, 'card', A, 771))
            c['dispatched'] = True
            await group_sync._write(db, group_sync._key(BOT, 'card', A, 771), c)
            await db.commit()
        await self.react(B, 901, ['👍'])
        self.bot.edit_message_reply_markup.assert_not_called()


class DayPanelOfficialStyleTests(ReactionAndAckLoopTests):
    @staticmethod
    def _ekw(q):
        c = q.edit_message_text.call_args
        kw = dict(c.kwargs)
        if c.args:
            kw.setdefault('text', c.args[0])
        return kw

    async def day(self):
        self.sent.clear()
        await self.send(A, '当日排卡')
        msgs = [s for s in self.sent if s.get('chat_id') == A and '当日排卡' in (s.get('text') or '')]
        self.assertEqual(len(msgs), 1, self.sent)
        async with self.sessions() as db:
            ids = await group_sync._read(db, group_sync._day_lists_key(BOT, A))
        msgs[0]['message_id'] = ids[-1]['id'] if isinstance(ids[-1], dict) else ids[-1]
        return msgs[0]

    async def test_main_panel_layout(self):
        await self.seed()
        m = await self.day()
        text = m['text']
        self.assertTrue(text.startswith('<b>当日排卡</b>\n'), text)
        self.assertIn(' — ', text)
        self.assertIn('· 排卡中 1 · 已派单 0 · 已结束 0', text)
        self.assertIn('<blockquote>⚪ 张自尧 · 湖北农信 · 5万内</blockquote>', text)
        self.assertNotIn('📋', text)
        self.assertNotIn('⏳', text)
        self.assertEqual(rows_of(m['reply_markup']), [['管理卡片', '继续排卡', '收起']])

    async def test_empty_panel(self):
        m = await self.day()
        self.assertEqual(m['text'], '<b>当日排卡</b>\n\n<blockquote>今日暂无排卡记录</blockquote>')
        self.assertEqual(rows_of(m['reply_markup']), [['继续排卡', '收起']])

    async def test_manage_then_card_detail_then_back(self):
        await self.seed()
        m = await self.day()
        day_id = m['message_id']
        upd, q = self.cb(f'yamdayact:{PAIR}:manage', A, day_id)
        await group_sync.day_action_pick(upd, self.ctx)
        kw = self._ekw(q)
        self.assertEqual(kw['text'], '<b>管理卡片</b>\n\n请选择要操作的卡片：')
        rows = rows_of(kw['reply_markup'])
        self.assertEqual(rows, [['⚪ 张自尧 · 湖北农信 · 5万内'], ['返回']])
        cb = kw['reply_markup'].inline_keyboard[0][0].callback_data
        self.assertEqual(cb, f'yamdaycard:{PAIR}:771')
        upd, q = self.cb(cb, A, day_id)
        await group_sync.open_day_card(upd, self.ctx)
        kw = self._ekw(q)
        self.assertIn('<blockquote>', kw['text'])
        self.assertEqual(rows_of(kw['reply_markup']), [
            ['优先派单', '修改额度'], ['重新发送', '入金完成'], ['撤卡请求', '返回']])
        upd, q = self.cb(f'yamdayback:{PAIR}', A, day_id)
        await group_sync.back_day_list(upd, self.ctx)
        self.assertEqual(self._ekw(q)['text'], '<b>管理卡片</b>\n\n请选择要操作的卡片：')
        upd, q = self.cb(f'yamdayback:{PAIR}', A, day_id)
        await group_sync.back_day_list(upd, self.ctx)
        self.assertTrue(self._ekw(q)['text'].startswith('<b>当日排卡</b>'))

    async def test_continue_opens_archive_picker(self):
        await self.seed()
        async with self.sessions() as db:
            await group_sync._write(db, group_sync._key(BOT, 'card_archive', A), [
                {'姓名': '李四', '银行': '工商银行', '卡号': '6222021234567890123', '开户行': '北京分行'}])
            await db.commit()
        m = await self.day()
        self.sent.clear()
        upd, q = self.cb(f'yamdayact:{PAIR}:continue', A, m['message_id'])
        await group_sync.day_action_pick(upd, self.ctx)
        pickers = [s for s in self.sent if s.get('chat_id') == A and '排卡' in (s.get('text') or '')]
        self.assertEqual(len(pickers), 1, self.sent)
        labels = [b for row in rows_of(pickers[0]['reply_markup']) for b in row]
        self.assertTrue(any('李四' in x for x in labels), labels)
        self.assertIn('➕ 录入新卡', labels)
        async with self.sessions() as db:
            pending = await group_sync._read(db, group_sync._key(BOT, 'card_pending', A, 2001))
        self.assertIsInstance(pending, dict)

    async def test_continue_without_archive_opens_entry_prompt(self):
        m = await self.day()
        self.sent.clear()
        upd, q = self.cb(f'yamdayact:{PAIR}:continue', A, m['message_id'])
        await group_sync.day_action_pick(upd, self.ctx)
        self.assertTrue(any(s.get('text') == card_messages.ENTRY_EMPTY for s in self.sent), self.sent)

    async def test_legacy_action_callbacks_still_work(self):
        await self.seed()
        m = await self.day()
        upd, q = self.cb(f'yamdayact:{PAIR}:prio', A, m['message_id'])
        await group_sync.day_action_pick(upd, self.ctx)
        kw = self._ekw(q)
        self.assertIn('优先派单', kw['text'])


if __name__ == '__main__':
    unittest.main()
