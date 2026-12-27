"""还缺少：额度 prompt: preset amount buttons 3万内 / 5万内 / 10万内 / 其他 (isolated DB)."""
import re
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from src.models import Base, SystemConfig
from src.handlers import group_sync, operator
from config import config

CARD = '姓名：张三\n银行：工商银行\n卡号：6222021234567890123\n开户行：北京分行'
CARD2 = '姓名：李四\n银行：建设银行\n卡号：6217001234567890123\n开户行：上海分行'


class _Setup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        self.addAsyncCleanup(engine.dispose)
        self.addCleanup(group_sync.stop_withdraw_reminders)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        p1 = patch('src.models.database.AsyncSessionLocal', self.sessions)
        p1.start(); self.addCleanup(p1.stop)
        p2 = patch.object(config, 'SUPER_ADMIN_ID', 100)
        p2.start(); self.addCleanup(p2.stop)
        self.notices = []

        async def reply(text, reply_markup=None, **kw):
            self.notices.append((text, reply_markup))
            return NS(message_id=5000 + len(self.notices))
        self.reply = reply
        self.bot = NS(id=900, username='bot', send_message=AsyncMock(return_value=NS(message_id=802)),
                      edit_message_reply_markup=AsyncMock(), edit_message_text=AsyncMock(),
                      edit_message_caption=AsyncMock(),
                      get_chat_member=AsyncMock(return_value=NS(status='administrator')))
        self.ctx = NS(bot=self.bot)
        p3 = patch.object(operator, 'permission_bot', self.bot)
        p3.start(); self.addCleanup(p3.stop)
        self.seq = 10
        await self.pair()

    def msg(self, text=None, caption=None, photo=None, document=None, reply=None, uid=100):
        self.seq += 1
        return NS(text=text, caption=caption, photo=photo, document=document, message_id=self.seq,
                  reply_to_message=reply, reply_text=AsyncMock(side_effect=self.reply),
                  from_user=NS(id=uid))

    def update(self, msg, gid=-1, uid=100):
        return NS(effective_chat=NS(id=gid, type='supergroup', title='t'),
                  effective_user=NS(id=uid, is_bot=False), effective_message=msg, message=msg)

    async def call(self, handler, text=None, reply=None, uid=100, **kw):
        m = self.msg(text=text, reply=reply, uid=uid, **kw)
        await handler(self.update(m, uid=uid), self.ctx)
        return m

    async def pair(self):
        u = await self.call(group_sync.manage_sync, '绑定群组')
        code = re.search(r'[0-9A-F]{12}', u.reply_text.call_args.args[0]).group()
        m = self.msg(text='绑定群组 ' + code)
        await group_sync.manage_sync(self.update(m, gid=-2), self.ctx)
        self.notices.clear()

    async def rows(self, prefix):
        async with self.sessions() as db:
            rows = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith(prefix, autoescape=True)))).all()
            import json
            return {r.key: (json.loads(r.value) if r.value else None) for r in rows}

    async def cards(self):
        return {k: v for k, v in (await self.rows('group_sync:900:card:-1:')).items() if v}

    async def pending(self, uid=100):
        return (await self.rows(f'group_sync:900:card_pending:-1:{uid}')).get(
            f'group_sync:900:card_pending:-1:{uid}')

    def last(self):
        return self.notices[-1][0] if self.notices else ''

    def card_notices(self):
        found = [(t, k) for t, k in self.notices if t.startswith('姓名：')]
        # Cards completed from a 额度 prompt are sent standalone via bot.send_* (no reply quote).
        for name in ('send_photo', 'send_document', 'send_message'):
            mock = getattr(self.bot, name, None)
            for c in getattr(mock, 'call_args_list', []) or []:
                if c.kwargs.get('chat_id') != -1:
                    continue
                text = c.kwargs.get('caption') if name != 'send_message' else c.kwargs.get('text')
                if text and text.startswith('姓名：'):
                    markup = c.kwargs.get('reply_markup')
                    mid = getattr(c, 'unused', None)
                    if markup is None:
                        # key_by_notice: markup is attached right after sending.
                        for e in self.bot.edit_message_reply_markup.call_args_list:
                            mk = e.kwargs.get('reply_markup')
                            if mk is not None and e.kwargs.get('chat_id') == -1 and any(
                                    '排卡中' in b.text for row in mk.inline_keyboard for b in row):
                                markup = mk
                    found.append((text, markup))
        return found

    @staticmethod
    def photo(fid='PH1'):
        return (NS(file_id=fid + 's'), NS(file_id=fid))


A, B = -1, -2


class PendingAmountPresetTests(_Setup):
    def cb(self, data, gid=A, uid=100, message_id=700):
        message = NS(message_id=message_id, text='prompt', reply_markup=None,
                     reply_text=AsyncMock(side_effect=self.reply),
                     reply_photo=AsyncMock(side_effect=self.reply),
                     reply_document=AsyncMock(side_effect=self.reply),
                     from_user=NS(id=900), chat_id=gid)
        query = NS(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
                   edit_message_reply_markup=AsyncMock())
        upd = NS(callback_query=query, effective_chat=NS(id=gid, type='supergroup', title='t'),
                 effective_user=NS(id=uid, is_bot=False), effective_message=message)
        return upd, query

    @staticmethod
    def labels(kb):
        return [[b.text for b in row] for row in kb.inline_keyboard] if kb else None

    async def reach_missing_amount(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        await self.call(group_sync.collect_card_info, None, photo=self.photo())
        self.assertEqual(self.last(), '请选择额度（或直接发数字）：')
        return self.notices[-1]

    async def test_only_amount_missing_shows_presets(self):
        _, kb = await self.reach_missing_amount()
        self.assertEqual(self.labels(kb), [['3万内', '5万内', '10万内'], ['其他', '取消']])
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertEqual(data, ['yampendamt:3', 'yampendamt:5', 'yampendamt:10',
                                'yampendamt:other', 'yamcardpickcancel'])
        self.assertIn(self.notices and (await self.pending())['missing_prompt_ids'][-1], [5000 + len(self.notices)])

    async def test_photo_and_amount_missing_shows_cancel_only(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        self.assertIn('还缺少：身份证照片、额度', self.last())
        self.assertEqual(self.labels(self.notices[-1][1]), [['取消']])

    async def test_click_preset_generates_card_and_blocks_double_click(self):
        await self.reach_missing_amount()
        prompt_id = 5000 + len(self.notices)
        upd, q = self.cb('yampendamt:5', message_id=prompt_id)
        await group_sync.pending_amount_preset(upd, self.ctx)
        cards = await self.cards()
        self.assertEqual(len(cards), 1)
        card = next(iter(cards.values()))
        self.assertEqual(card['data']['金额'], '5万内')
        self.assertFalse(card['arranged'])
        text, kb = self.card_notices()[-1]
        self.assertEqual(text.splitlines(), ['姓名：张三', '银行：工商银行',
                                             '卡号：6222021234567890123', '开户行：北京分行'])
        draft = [b.text for row in kb.inline_keyboard for b in row]
        self.assertEqual(draft, ['💳 立即排卡', '📑 仅录入', '🗑 作废重录'])
        for t, _ in self.notices:
            for leak in ('A群', 'B群', '同步'):
                self.assertNotIn(leak, t)
        self.assertIsNone(await self.pending())
        q.edit_message_reply_markup.assert_awaited_with(reply_markup=None)
        # Double click: no second card, clear toast.
        upd2, q2 = self.cb('yampendamt:5', message_id=prompt_id)
        await group_sync.pending_amount_preset(upd2, self.ctx)
        self.assertEqual(len(await self.cards()), 1)
        self.assertEqual(q2.answer.call_args.args[0], group_sync.PENDING_AMOUNT_EXPIRED_TOAST)
        q2.edit_message_reply_markup.assert_awaited_with(reply_markup=None)

    async def test_click_other_then_typed_amount_completes(self):
        for typed in ('8万内', '10'):
            with self.subTest(typed=typed):
                before = len(await self.cards())
                await self.reach_missing_amount()
                expires_before = (await self.pending())['expires']
                upd, q = self.cb('yampendamt:other')
                await group_sync.pending_amount_preset(upd, self.ctx)
                pend = await self.pending()
                self.assertIsNotNone(pend)
                self.assertFalse(pend.get('amount'))
                self.assertGreaterEqual(pend['expires'], expires_before)
                text = q.edit_message_text.call_args.args[0]
                self.assertIn('请输入额度', text)
                kb = q.edit_message_text.call_args.kwargs['reply_markup']
                self.assertEqual(self.labels(kb), [['取消']])
                await self.call(group_sync.collect_card_info, typed)
                cards = await self.cards()
                self.assertEqual(len(cards), before + 1)
                self.assertIsNone(await self.pending())
                cleared = [c.kwargs.get('message_id') for c in self.bot.edit_message_reply_markup.call_args_list]
                self.assertIn(700, cleared)

    async def test_typed_amount_still_works_and_clears_prompt_buttons(self):
        await self.reach_missing_amount()
        prompt_id = 5000 + len(self.notices)
        await self.call(group_sync.collect_card_info, '10')
        self.assertEqual(len(await self.cards()), 1)
        cleared = [c.kwargs.get('message_id') for c in self.bot.edit_message_reply_markup.call_args_list
                   if c.kwargs.get('reply_markup') is None]
        self.assertIn(prompt_id, cleared)

    async def test_typed_quota_label_completes_and_stores_internal_amount_key(self):
        for typed in ('额度：5万内', '额度 5万内', '金额：5万内'):
            with self.subTest(typed=typed):
                before = len(await self.cards())
                await self.reach_missing_amount()
                self.assertEqual(self.last(), '请选择额度（或直接发数字）：')
                await self.call(group_sync.collect_card_info, typed)
                cards = await self.cards()
                self.assertEqual(len(cards), before + 1, typed)
                card = list(cards.values())[-1]
                self.assertEqual(card['data']['金额'], '5万内', typed)
                self.assertNotIn('额度', card['data'])
                self.assertIsNone(await self.pending())

    async def test_expired_pending_is_rejected(self):
        await self.reach_missing_amount()
        pend = await self.pending()
        async with self.sessions() as db:
            pend['expires'] = time.time() - 5
            await group_sync._write(db, 'group_sync:900:card_pending:-1:100', pend)
            await db.commit()
        upd, q = self.cb('yampendamt:3')
        await group_sync.pending_amount_preset(upd, self.ctx)
        self.assertEqual(await self.cards(), {})
        self.assertEqual(q.answer.call_args.args[0], group_sync.PENDING_AMOUNT_EXPIRED_TOAST)

    async def test_b_group_and_unauthorized_clicks_blocked(self):
        await self.reach_missing_amount()
        upd, q = self.cb("yampendamt:3", gid=group_sync.CARD_B_GROUP_ID)
        await group_sync.pending_amount_preset(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作')
        self.bot.get_chat_member.return_value = NS(status='member')
        try:
            upd, q = self.cb('yampendamt:3', uid=555)
            await group_sync.pending_amount_preset(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '仅限授权操作人。')
        finally:
            self.bot.get_chat_member.return_value = NS(status='administrator')
        self.assertEqual(await self.cards(), {})
        self.assertIsNotNone(await self.pending())

