"""T-26: B group is sync-only; groups with billing closed stay silent for ledger commands."""
import re
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from telegram import Chat, Message, Update, User, CallbackQuery
from telegram.ext import Application, ApplicationHandlerStop

from src.models import Base, Group, Transaction, KnownMember  # noqa: F401
from src.bot import AccountingBot
from src.handlers import group_sync, operator, basic
from config import config

A = group_sync.CARD_A_GROUP_ID
B = group_sync.CARD_B_GROUP_ID
OTHER = -5131858987
CARD = '姓名：张三\n银行：工商银行\n卡号：6222021234567890123\n开户行：北京分行'


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        self.addAsyncCleanup(engine.dispose)
        self.addCleanup(group_sync.stop_withdraw_reminders)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        p1 = patch('src.models.database.AsyncSessionLocal', self.sessions)
        p1.start(); self.addCleanup(p1.stop)
        p1b = patch('src.services.identity.AsyncSessionLocal', self.sessions)
        p1b.start(); self.addCleanup(p1b.stop)
        p2 = patch.object(config, 'SUPER_ADMIN_ID', 100)
        p2.start(); self.addCleanup(p2.stop)
        self.sent = []
        self.mid = 5000

        def nxt(*a, **kw):
            self.mid += 1
            self.sent.append(kw)
            return NS(message_id=self.mid, chat_id=kw.get('chat_id'))
        self.bot = NS(id=900, username='bot',
                      send_message=AsyncMock(side_effect=nxt),
                      send_photo=AsyncMock(side_effect=nxt),
                      send_document=AsyncMock(side_effect=nxt),
                      copy_message=AsyncMock(side_effect=nxt),
                      edit_message_reply_markup=AsyncMock(), edit_message_text=AsyncMock(),
                      edit_message_caption=AsyncMock(), delete_message=AsyncMock(),
                      pin_chat_message=AsyncMock(),
                      get_chat_member=AsyncMock(return_value=NS(status='administrator')))
        self.ctx = NS(bot=self.bot, user_data={}, chat_data={}, bot_data={})
        p3 = patch.object(operator, 'permission_bot', self.bot)
        p3.start(); self.addCleanup(p3.stop)
        self.app = Application.builder().token('123:test').build()
        AccountingBot().setup_handlers(self.app)
        self.uid_seq = 100
        async with self.sessions() as db:
            db.add(Group(group_id=A, group_name='A', group_type='supergroup', is_active=True))
            db.add(Group(group_id=B, group_name='B', group_type='supergroup', is_active=False))
            db.add(Group(group_id=OTHER, group_name='O', group_type='supergroup', is_active=True))
            await db.commit()

    # ---- dispatcher simulation (same order as PTB: groups ascending, first match per group) ----
    async def dispatch(self, update):
        for gid in sorted(self.app.handlers):
            for h in self.app.handlers[gid]:
                if h.check_update(update):
                    try:
                        await h.callback(update, self.ctx)
                    except ApplicationHandlerStop:
                        return
                    break

    def replies(self):
        out = []
        for kw in self.sent:
            out.append(kw.get('text') or kw.get('caption') or '')
        return out

    def message(self, gid, text=None, reply_to=None, uid=100):
        self.uid_seq += 1
        chat = Chat(gid, 'supergroup', title='t')
        user = User(uid, 'u', False)
        reply = None
        if reply_to is not None:
            reply = Message(message_id=reply_to, date=datetime.now(timezone.utc), chat=chat,
                            from_user=User(900, 'bot', True), text='card')
        m = Message(message_id=self.uid_seq, date=datetime.now(timezone.utc), chat=chat,
                    from_user=user, text=text, reply_to_message=reply)
        m.set_bot(self.bot)
        if reply is not None:
            reply.set_bot(self.bot)
        return Update(update_id=self.uid_seq, message=m)

    def callback(self, gid, data, message_id, uid=100):
        chat = Chat(gid, 'supergroup', title='t')
        m = Message(message_id=message_id, date=datetime.now(timezone.utc), chat=chat,
                    from_user=User(900, 'bot', True), text='notice')
        m.set_bot(self.bot)
        q = CallbackQuery(id='q', from_user=User(uid, 'u', False), chat_instance='ci', data=data, message=m)
        q.set_bot(self.bot)
        return Update(update_id=1, callback_query=q)

    async def send(self, gid, text, **kw):
        self.sent.clear()
        self.bot.send_message.reset_mock()
        u = self.message(gid, text, **kw)
        await self.dispatch(u)
        return u

    async def set_active(self, gid, active):
        async with self.sessions() as db:
            g = await db.scalar(select(Group).where(Group.group_id == gid))
            g.is_active = active
            await db.commit()

    async def pair_ab(self):
        await self.send(A, '绑定群组')
        code = None
        for t in self.replies():
            mm = re.search(r'[0-9A-F]{12}', t or '')
            if mm:
                code = mm.group()
        self.assertIsNotNone(code, self.replies())
        await self.send(B, '绑定群组 ' + code)

    # ---- B group: everything except sync is silent ----
    async def test_b_group_silences_ledger_rates_help_and_start(self):
        for text in ('+0', '+100', '下发100', '账单', '显示账单', '撤销', '-100', '今日账单',
                     'z0', 'z100', 'h0', '帮助', '使用说明', '/start', '开始', '开始记账', '开启记账',
                     '关闭记账', '设置汇率7.3', '设置费率3', '计算1+1', '添加操作人', '我的账单',
                     '导出账单', '全部账单', '查账'):
            await self.send(B, text)
            self.assertEqual(self.bot.send_message.await_count, 0, text)
            self.assertEqual(self.replies(), [], text)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(Transaction)))
            g = await db.scalar(select(Group).where(Group.group_id == B))
            self.assertFalse(g.is_active)

    async def test_b_group_keeps_a_group_only_replies(self):
        for text in ('排卡', '当日排卡', '卡资料'):
            await self.send(B, text)
            self.assertIn(group_sync.A_GROUP_ONLY_TEXT, ' '.join(self.replies()), text)

    async def test_b_group_callbacks_non_card_silent(self):
        for data in ('yamhelp:home', 'yamledger:report', 'depstyle:classic'):
            self.sent.clear()
            u = self.callback(B, data, 700)
            with patch.object(CallbackQuery, 'answer', new=AsyncMock()) as ans:
                await self.dispatch(u)
                ans.assert_not_awaited()
            self.assertEqual(self.sent, [], data)

    async def test_b_group_sync_relay_and_withdraw_confirm_still_work(self):
        await self.pair_ab()
        # A issues and arranges a card -> B receives synced card
        await self.send(A, '排卡')
        from telegram import PhotoSize
        chat = Chat(A, 'supergroup', title='t')
        self.uid_seq += 1
        m = Message(message_id=self.uid_seq, date=datetime.now(timezone.utc), chat=chat,
                    from_user=User(100, 'u', False), caption=CARD + '\n金额 5万内',
                    photo=[PhotoSize('PH1', 'u', 10, 10)])
        m.set_bot(self.bot)
        self.bot.send_photo.side_effect = lambda *a, **kw: NS(message_id=700)
        await self.dispatch(Update(update_id=self.uid_seq, message=m))
        async with self.sessions() as db:
            rows = await group_sync._read(db, group_sync._key(900, 'card_pending', A, 100))
        # find generated card via DB
        from src.models import SystemConfig
        async with self.sessions() as db:
            cards = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith(group_sync._key(900, 'card', A) + ':', autoescape=True)))).all()
        import json
        found = [(r.key, json.loads(r.value)) for r in cards if r.value]
        self.assertTrue(found)
        key, card = found[-1]
        original_id = int(key.rsplit(':', 1)[1])
        self.bot.send_photo.reset_mock()
        b_ids = iter([800])
        self.bot.send_photo.side_effect = lambda *a, **kw: NS(message_id=next(b_ids, 801))
        self.bot.send_message.side_effect = lambda *a, **kw: NS(message_id=next(b_ids, 801))
        u = self.callback(A, f"yamcardarr:{card['id']}:{original_id}", card.get('notice') or original_id)
        with patch.object(CallbackQuery, 'answer', new=AsyncMock()):
            await self.dispatch(u)
        async with self.sessions() as db:
            card = await group_sync._read(db, key)
        self.assertTrue(card.get('arranged'), card)
        b_msg = card.get('note')
        self.assertIsNotNone(b_msg, card)

        # B replies to synced card -> dispatch notice relayed to A
        self.bot.send_message.reset_mock()
        await self.dispatch(self.message(B, '山西 20000', reply_to=b_msg))
        texts = [c.kwargs.get('text', '') for c in self.bot.send_message.call_args_list]
        self.assertTrue(any('派单通知' in t for t in texts), texts)

        # A requests withdraw -> B gets notice; B confirms
        self.bot.send_message.reset_mock()
        u = self.callback(A, f"yamcardwdok:{card['id']}:{original_id}", original_id)
        # trigger withdrawal through the request path used by the master card
        upd_req = self.callback(A, f"yampausereq:{card['id']}:{original_id}", original_id)
        with patch.object(CallbackQuery, 'answer', new=AsyncMock()):
            await self.dispatch(upd_req)
        async with self.sessions() as db:
            pauses = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith(group_sync._key(900, 'pause') + ':', autoescape=True)))).all()
        reqs = [(r.key.rsplit(':', 1)[1], json.loads(r.value)) for r in pauses if r.value]
        self.assertTrue(reqs, 'withdraw request not created')
        ident, req = reqs[-1]
        with patch.object(CallbackQuery, 'answer', new=AsyncMock()) as ans:
            await self.dispatch(self.callback(B, 'yampause:' + ident, req.get('notice') or 1))
        async with self.sessions() as db:
            req = await group_sync._read(db, group_sync._key(900, 'pause', ident))
        self.assertTrue(req.get('confirmed'), req)

    # ---- generic 关闭记账 ----
    async def test_closed_billing_is_silent_and_reopen_restores(self):
        await self.send(OTHER, '关闭记账')
        self.assertTrue(any('记账功能已停止' in t for t in self.replies()), self.replies())
        for text in ('+0', '+100', '下发100', '账单', '撤销', '今日账单', '-100', '全部账单',
                     '设置汇率7.3', '导出账单', '我的账单'):
            await self.send(OTHER, text)
            self.assertEqual(self.bot.send_message.await_count, 0, text)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(Transaction)))
        # non-ledger features still answer in a billing-closed group
        await self.send(OTHER, 'z0')
        # (rate lookup may fail offline; it must at least try to reply or not be blocked silently by guard)
        await self.send(OTHER, '开启记账')
        self.assertTrue(any('记账已开启' in t for t in self.replies()), self.replies())
        await self.send(OTHER, '+100')
        self.assertGreater(self.bot.send_message.await_count, 0)
        async with self.sessions() as db:
            self.assertIsNotNone(await db.scalar(select(Transaction)))
        await self.send(OTHER, '+0')
        self.assertGreater(self.bot.send_message.await_count, 0)

    async def test_group_without_record_is_silent_for_ledger(self):
        for text in ('+0', '账单', '+100'):
            await self.send(-999999, text)
            self.assertEqual(self.bot.send_message.await_count, 0, text)

    async def test_active_group_still_bills(self):
        await self.send(A, '+0')
        self.assertGreater(self.bot.send_message.await_count, 0)
        await self.send(A, '+100')
        async with self.sessions() as db:
            self.assertIsNotNone(await db.scalar(select(Transaction)))


if __name__ == '__main__':
    unittest.main()
