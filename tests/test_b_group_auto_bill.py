"""B-group reply `+<amount>` to a synced card -> A-group ledger + 🟣 已下卡 + 查账通知."""
import re
import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from telegram import Chat, Message, Update, User
from telegram.ext import Application, ApplicationHandlerStop

from src.models import Base, Group, Transaction, SystemConfig  # noqa: F401
from src.bot import AccountingBot
from src.handlers import group_sync, operator
from config import config

A = group_sync.CARD_A_GROUP_ID
B = group_sync.CARD_B_GROUP_ID
BOT = 900
PAIR = 'a1b2c3d4e5f6a1b2c3d4e5f6'


def btn_texts(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


def reply_target(rec):
    """Replied-to message id; PTB 21 passes reply_text replies as reply_parameters."""
    if rec.get('reply_to_message_id') is not None:
        return rec.get('reply_to_message_id')
    rp = rec.get('reply_parameters')
    return getattr(rp, 'message_id', None) if rp is not None else None


class BGroupAutoBillTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        self.addAsyncCleanup(engine.dispose)
        self.addCleanup(group_sync.stop_withdraw_reminders)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        for target in ('src.models.database.AsyncSessionLocal', 'src.services.identity.AsyncSessionLocal'):
            p = patch(target, self.sessions)
            p.start(); self.addCleanup(p.stop)
        p2 = patch.object(config, 'SUPER_ADMIN_ID', 100)
        p2.start(); self.addCleanup(p2.stop)
        self.sent = []
        self.mid = 5000

        def nxt(*a, **kw):
            self.mid += 1
            rec = dict(kw)
            if a:
                rec.setdefault('chat_id', a[0])
            self.sent.append(rec)
            return NS(message_id=self.mid, chat_id=rec.get('chat_id'))
        self.bot = NS(id=BOT, username='bot',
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
        self.seq = 100
        async with self.sessions() as db:
            db.add(Group(group_id=A, group_name='A', group_type='supergroup', is_active=True,
                         exchange_rate=8.5, fee_rate=0))
            db.add(Group(group_id=B, group_name='B', group_type='supergroup', is_active=False))
            await group_sync._write(db, group_sync._key(BOT, 'pair', A), {'id': PAIR, 'peer': B, 'enabled': True})
            await group_sync._write(db, group_sync._key(BOT, 'pair', B), {'id': PAIR, 'peer': A, 'enabled': True})
            await db.commit()

    async def dispatch(self, update):
        for gid in sorted(self.app.handlers):
            for h in self.app.handlers[gid]:
                if h.check_update(update):
                    try:
                        await h.callback(update, self.ctx)
                    except ApplicationHandlerStop:
                        return
                    break

    def message(self, gid, text, reply_to=None, mid=None, uid=2001):
        self.seq += 1
        chat = Chat(gid, 'supergroup', title='t')
        user = User(uid, '龙', False)
        reply = None
        if reply_to is not None:
            reply = Message(message_id=reply_to, date=datetime.now(timezone.utc), chat=chat,
                            from_user=User(BOT, 'bot', True), text='card')
        m = Message(message_id=mid or self.seq, date=datetime.now(timezone.utc), chat=chat,
                    from_user=user, text=text, reply_to_message=reply)
        m.set_bot(self.bot)
        if reply is not None:
            reply.set_bot(self.bot)
        return Update(update_id=self.seq, message=m)

    async def send(self, gid, text, **kw):
        self.sent.clear()
        self.bot.send_message.reset_mock()
        self.bot.edit_message_reply_markup.reset_mock()
        u = self.message(gid, text, **kw)
        await self.dispatch(u)
        return u

    async def seed(self, oid=771, b_mid=901, *, dispatched=False, completed=False,
                   withdrawn=False, voided=False, pending=False, name='张自尧'):
        data = {'姓名': name, '银行': '湖北农村信用社', '卡号': '6228480000000001234',
                '开户行': '湖北农村信用社营业部', '金额': '5万内'}
        card = {'id': PAIR, 'peer': B, 'notice': oid, 'data': data, 'arranged': not voided,
                'arranged_at': time.time(), 'dispatched': dispatched, 'completed': completed,
                'withdrawn': withdrawn, 'voided': voided, 'note': b_mid, 'notes': [b_mid]}
        async with self.sessions() as db:
            await group_sync._write(db, group_sync._key(BOT, 'card', A, oid), card)
            await group_sync._write(db, group_sync._key(BOT, 'msg', B, b_mid),
                                    {'id': PAIR, 'peer': A, 'message': oid})
            if pending:
                await group_sync._write(db, group_sync._key(BOT, 'pause_source', PAIR, A, oid), 'pid1')
                await group_sync._write(db, group_sync._key(BOT, 'pause', 'pid1'),
                                        {'pair': PAIR, 'source': A, 'original': oid, 'peer': B,
                                         'notice': 950, 'confirmed': False})
            await db.commit()

    async def card(self, oid=771):
        async with self.sessions() as db:
            return await group_sync._read(db, group_sync._key(BOT, 'card', A, oid))

    async def deposits(self):
        async with self.sessions() as db:
            return (await db.scalars(select(Transaction).where(Transaction.transaction_type == 'deposit'))).all()

    def a_texts(self):
        return [s.get('text') or '' for s in self.sent if s.get('chat_id') == A]

    def b_texts(self):
        return [s.get('text') or '' for s in self.sent if s.get('chat_id') == B]

    def last_markup(self, chat, mid):
        calls = [c for c in self.bot.edit_message_reply_markup.await_args_list
                 if c.kwargs.get('chat_id') == chat and c.kwargs.get('message_id') == mid]
        return calls[-1].kwargs.get('reply_markup') if calls else None

    # (a)
    async def test_plus_reply_bills_completes_and_notifies(self):
        for text, oid, b_mid, dispatched in (('+32000', 771, 901, False), ('+ 32000', 772, 902, True),
                                             ('＋32000.5', 773, 903, False)):
            await self.seed(oid=oid, b_mid=b_mid, dispatched=dispatched)
            await self.send(B, text, reply_to=b_mid)
            rows = [t for t in await self.deposits() if t.group_id == A]
            self.assertEqual(len(rows), 1 if oid == 771 else 2 if oid == 772 else 3, text)
            last = rows[-1]
            self.assertEqual(Decimal(str(last.amount)), Decimal('32000.5') if '32000.5' in text else Decimal('32000'))
            self.assertEqual(float(last.exchange_rate), 8.5)
            card = await self.card(oid)
            self.assertFalse(card.get('completed'), text)
            a = self.a_texts()
            self.assertTrue(any('32000' in t and '查账通知' not in t and '派单通知' not in t for t in a), a)
            notices = [s for s in self.sent if s.get('chat_id') == A and '查账通知' in (s.get('text') or '')]
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]['reply_to_message_id'], oid)
            amt = '32000.5' if '32000.5' in text else '32000'
            self.assertEqual(notices[0]['text'], f'<b>查账通知</b>\n\n入账金额：<b>{amt}</b>\n<blockquote>请核实到账</blockquote>')
            self.assertNotIn('+', notices[0]['text'])
            self.assertFalse(any('派单通知' in t for t in a))
        async with self.sessions() as db:
            self.assertEqual(len((await db.scalars(select(Transaction).where(Transaction.group_id == B))).all()), 0)

    async def test_day_list_refreshed(self):
        await self.seed()
        async with self.sessions() as db:
            await group_sync._write(db, group_sync._day_lists_key(BOT, A), [{'id': 4444, 'page': 0, 'view': 'list'}])
            await db.commit()
        await self.send(B, '+32000', reply_to=901)
        edits = [c for c in self.bot.edit_message_text.await_args_list if c.kwargs.get('message_id') == 4444]
        self.assertTrue(edits)
        # +amount does NOT auto-complete; card remains online in 当日排卡
        self.assertIn('⚪  张自尧', edits[-1].kwargs.get('text', ''))
        self.assertNotIn('🟣', edits[-1].kwargs.get('text', ''))

    # (b)
    async def test_plain_amount_still_only_dispatches(self):
        for i, text in enumerate(('32000', '存32000', '湖北 32000')):
            oid, b_mid = 771 + i, 901 + i
            await self.seed(oid=oid, b_mid=b_mid)
            await self.send(B, text, reply_to=b_mid)
            self.assertEqual(await self.deposits(), [], text)
            card = await self.card(oid)
            self.assertFalse(card.get('completed'), text)
            self.assertTrue(card.get('dispatched'), text)
            self.assertTrue(any('派单通知' in t for t in self.a_texts()), (text, self.a_texts()))

    async def test_invalid_plus_forms_do_not_bill_or_dispatch(self):
        await self.seed()
        for text in ('+0', '+-5', '+32000元', '+32000 已收', '+', '+32,000'):
            await self.send(B, text, reply_to=901)
            self.assertEqual(await self.deposits(), [], text)
            self.assertFalse((await self.card()).get('dispatched'), text)
            self.assertFalse(any('派单通知' in t for t in self.a_texts()), text)

    # (c)
    async def test_redelivery_does_not_double_bill(self):
        await self.seed()
        u = await self.send(B, '+32000', reply_to=901, mid=7001)
        self.assertEqual(len(await self.deposits()), 1)
        self.sent.clear()
        await self.dispatch(u)
        self.assertEqual(len(await self.deposits()), 1)
        self.assertFalse(any('查账通知' in t for t in self.a_texts()))

    async def test_closed_states_do_not_bill(self):
        cases = [dict(completed=True), dict(withdrawn=True), dict(pending=True), dict(voided=True)]
        expect = ['该卡已下卡', '该卡已撤卡', '撤卡待确认，本笔未入账，请人工核对。', '该卡已作废']
        for i, (kw, want) in enumerate(zip(cases, expect)):
            oid, b_mid = 771 + i, 901 + i
            await self.seed(oid=oid, b_mid=b_mid, **kw)
            await self.send(B, '+32000', reply_to=b_mid)
            self.assertEqual(await self.deposits(), [], kw)
            self.assertIn(want, self.b_texts(), (kw, self.b_texts()))
            self.assertFalse(any('查账通知' in t for t in self.a_texts()))
        # +amount no longer auto-completes; a second distinct +amount reply on the same online card also bills
        await self.seed(oid=780, b_mid=910)
        await self.send(B, '+32000', reply_to=910, mid=8001)
        await self.send(B, '+15000', reply_to=910, mid=8002)
        self.assertEqual(len(await self.deposits()), 2)
        self.assertFalse((await self.card(780)).get('completed'))

    # (d)
    async def test_standalone_plus_in_b_is_ignored(self):
        await self.seed()
        await self.send(B, '+32000')
        self.assertEqual(await self.deposits(), [])
        self.assertEqual(self.sent, [])
        self.assertFalse((await self.card()).get('completed'))
        # reply to a non-card B message is ignored too
        await self.send(B, '+32000', reply_to=12345)
        self.assertEqual(await self.deposits(), [])
        self.assertEqual(self.sent, [])


class BDispatchFeedbackAndReplyTests(BGroupAutoBillTests):
    """Dispatch feedback to B, and `+金额` replies to the B dispatch message itself."""

    # Inherited cases already ran in the parent class; keep only the new ones here.
    test_plus_reply_bills_completes_and_notifies = None
    test_day_list_refreshed = None
    test_plain_amount_still_only_dispatches = None
    test_invalid_plus_forms_do_not_bill_or_dispatch = None
    test_redelivery_does_not_double_bill = None
    test_closed_states_do_not_bill = None
    test_standalone_plus_in_b_is_ignored = None

    async def mapped_card(self, b_mid, b_gid=B):
        from sqlalchemy import text
        async with self.sessions() as db:
            try:
                row = (await db.execute(text(
                    'SELECT card_id FROM sync_dispatch_messages WHERE b_chat_id = :c AND b_message_id = :m'
                ), {'c': str(b_gid), 'm': b_mid})).first()
            except Exception:
                return None
            return row[0] if row else None

    def feedback(self, reply_to):
        return [s for s in self.sent if s.get('chat_id') == B and s.get('text') == '✅ 已同步\n\n地区：山西\n金额：23800'
                and reply_target(s) == reply_to]

    async def test_dispatch_confirms_to_b_and_records_mapping(self):
        await self.seed()
        u = await self.send(B, '山西 23800', reply_to=901, mid=6001)
        self.assertTrue(any(t == '<b>派单通知</b>\n\n地区：山西\n金额：<b>23800</b>' for t in self.a_texts()), self.a_texts())
        self.assertEqual(len(self.feedback(6001)), 1, self.sent)
        self.assertEqual(await self.mapped_card(6001), 771)
        self.assertTrue((await self.card()).get('dispatched'))
        # Redelivery of the same dispatch message: no second relay, no second feedback.
        self.sent.clear()
        await self.dispatch(u)
        self.assertEqual(self.sent, [])

    async def test_ignored_or_failed_dispatch_sends_no_feedback(self):
        await self.seed()
        # Casual chat is ignored.
        u = await self.send(B, '收到谢谢', reply_to=901, mid=6101)
        self.assertEqual(self.sent, [])
        self.assertIsNone(await self.mapped_card(6101))
        # Relay to A fails: no feedback, nothing recorded.
        from telegram.error import TelegramError
        self.bot.send_message.side_effect = TelegramError('boom')
        try:
            await self.send(B, '山西 23800', reply_to=901, mid=6102)
        finally:
            self.bot.send_message.side_effect = None
        self.assertFalse(any(s.get('text') == '✅ 已同步\n\n地区：山西\n金额：23800' for s in self.sent))
        self.assertIsNone(await self.mapped_card(6102))
        self.assertFalse((await self.card()).get('dispatched'))

    async def test_plus_reply_to_dispatch_message_bills_and_notifies(self):
        await self.seed()
        await self.send(B, '山西 23800', reply_to=901, mid=6201)
        await self.send(B, '+23800', reply_to=6201, mid=6202)
        rows = await self.deposits()
        self.assertEqual(len(rows), 1)
        self.assertEqual(Decimal(str(rows[0].amount)), Decimal('23800'))
        notices = [s for s in self.sent if s.get('chat_id') == A and '查账通知' in (s.get('text') or '')]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['reply_to_message_id'], 771)
        self.assertEqual(notices[0]['text'], '<b>查账通知</b>\n\n入账金额：<b>23800</b>\n<blockquote>请核实到账</blockquote>')
        ack = [s for s in self.sent if s.get('chat_id') == B and s.get('text') == '✅ 已通知查账']
        self.assertEqual(len(ack), 1, self.sent)
        self.assertEqual(reply_target(ack[0]), 6202)
        self.assertFalse((await self.card()).get('completed'))
        # Reply to an unrelated B message is still ignored.
        await self.send(B, '+100', reply_to=6999, mid=6203)
        self.assertEqual(len(await self.deposits()), 1)
        self.assertEqual(self.sent, [])
        # Non-amount reply to the dispatch message is ignored.
        await self.send(B, '山西 100', reply_to=6201, mid=6204)
        self.assertEqual(self.sent, [])

    async def test_plus_reply_to_dispatch_message_respects_guards(self):
        cases = [dict(completed=True), dict(withdrawn=True), dict(pending_withdraw=True), dict(voided=True)]
        expect = ['该卡已下卡', '该卡已撤卡', '撤卡待确认，本笔未入账，请人工核对。', '该卡已作废']
        for i, (kw, want) in enumerate(zip(cases, expect)):
            oid, b_mid, d_mid = 771 + i, 901 + i, 6301 + i
            await self.seed(oid=oid, b_mid=b_mid, dispatched=True)
            # Record the dispatch while the card is still open, then close it.
            async with self.sessions() as db:
                await group_sync._record_dispatch_message(db, B, d_mid, oid)
                card = await group_sync._read(db, group_sync._key(BOT, 'card', A, oid))
                card.update(kw)
                if kw.get('voided'):
                    card['arranged'] = True
                await group_sync._write(db, group_sync._key(BOT, 'card', A, oid), card)
                await db.commit()
            await self.send(B, '+23800', reply_to=d_mid)
            self.assertEqual(await self.deposits(), [], kw)
            self.assertIn(want, self.b_texts(), (kw, self.b_texts()))
            self.assertFalse(any('查账通知' in t for t in self.a_texts()))

    async def test_dispatch_mapping_of_other_pair_is_ignored(self):
        await self.seed()
        async with self.sessions() as db:
            await group_sync._record_dispatch_message(db, B, 6401, 771)
            card = await group_sync._read(db, group_sync._key(BOT, 'card', A, 771))
            card['id'] = 'ffffffffffffffffffffffff'
            await group_sync._write(db, group_sync._key(BOT, 'card', A, 771), card)
            await db.commit()
        await self.send(B, '+23800', reply_to=6401)
        self.assertEqual(await self.deposits(), [])
        self.assertEqual(self.sent, [])
