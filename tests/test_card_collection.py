"""Card collection requirements: 卡信息 + 身份证照片 + 金额, and ID photo reuse (isolated DB)."""
import re
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from src.models import Base, SystemConfig
from src.handlers import card_reminders
from src.handlers import group_sync, operator
from config import config

CARD = '姓名：张三\n银行：工商银行\n卡号：6222021234567890123\n开户行：北京分行'
CARD2 = '姓名：李四\n银行：建设银行\n卡号：6217001234567890123\n开户行：上海分行'


class CardCollectionTests(unittest.IsolatedAsyncioTestCase):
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
                                    ('排卡中' in b.text or '已排卡' in b.text) for row in mk.inline_keyboard for b in row):
                                markup = mk
                    found.append((text, markup))
        return found

    @staticmethod
    def photo(fid='PH1'):
        return (NS(file_id=fid + 's'), NS(file_id=fid))

    # --- missing pieces ---
    async def test_missing_photo_prompts_and_no_card(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD + '\n金额：50000')
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：身份证照片', self.last())
        self.assertNotIn('金额', self.last().split('，')[0])
        self.assertTrue(await self.pending())

    async def test_missing_amount_prompts_and_no_card(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        await self.call(group_sync.collect_card_info, None, photo=self.photo())
        self.assertEqual(self.card_notices(), [])
        self.assertEqual(self.last(), '请选择额度（或直接发数字）：')
        self.assertTrue(await self.pending())

    async def test_missing_card_info_prompts_and_no_card(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, '50000')
        await self.call(group_sync.collect_card_info, None, document=NS(file_id='DOC1'))
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：姓名、银行、卡号、开户行', self.last())
        self.assertTrue(await self.pending())

    async def test_unrelated_message_while_pending_is_ignored(self):
        await self.call(group_sync.start_collect_card, '排卡')
        before = len(self.notices)
        await self.call(group_sync.collect_card_info, '账单')
        self.assertEqual(len(self.notices), before)

    # --- multi-message flow ---
    async def test_multi_message_flow_creates_card(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        self.assertIn('身份证照片', self.last())
        await self.call(group_sync.collect_card_info, '50000')
        self.assertIn('还缺少：身份证照片', self.last())
        self.assertEqual(self.card_notices(), [])
        await self.call(group_sync.collect_card_info, None, photo=self.photo('PHX'))
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        text, kb = cards[0]
        self.assertEqual(text.splitlines(), ['姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        buttons = [[b.text for b in row] for row in kb.inline_keyboard]
        self.assertEqual(buttons, [['💳 立即排卡'], ['📑 仅录入', '🗑 作废重录']])
        self.assertIsNone(await self.pending())
        stored = list((await self.cards()).values())
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['photo_file_id'], 'PHX')
        self.assertEqual(stored[0]['data']['金额'], '50000')

    async def test_incremental_card_fields(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, '姓名：张三\n银行：工商银行')
        await self.call(group_sync.collect_card_info, '卡号：6222021234567890123\n开户行：北京分行')
        await self.call(group_sync.collect_card_info, '金额：5万')
        await self.call(group_sync.collect_card_info, None, document=NS(file_id='DOC9'))
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0][0].splitlines(), ['姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '💳 立即排卡')

    async def test_photo_caption_with_card_and_amount_creates_immediately(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n金额：50000', photo=self.photo())
        self.assertEqual(len(self.card_notices()), 1)
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD2 + '\n备注：5万',
                        document=NS(file_id='DOC2'))
        cards = self.card_notices()
        self.assertEqual(len(cards), 2)
        self.assertEqual(len(cards[1][0].splitlines()), 4)
        self.assertEqual(cards[1][1].inline_keyboard[0][0].text, '💳 立即排卡')

    async def test_bank_card_number_not_amount(self):
        self.assertIsNone(group_sync._parse_amount('6222021234567890123'))
        self.assertIsNone(group_sync._parse_amount('6222 0212 3456 7890'))
        self.assertEqual(group_sync._parse_amount('50000'), '50000')
        self.assertEqual(group_sync._parse_amount('50000.5'), '50000.5')
        self.assertEqual(group_sync._parse_amount('5万'), '5万')
        self.assertEqual(group_sync._parse_amount('5w'), '5w')
        self.assertEqual(group_sync._parse_amount('50,000'), '50,000')
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, '姓名：张三')
        await self.call(group_sync.collect_card_info, '6222021234567890123')
        p = await self.pending()
        self.assertIsNone(p.get('amount'))
        self.assertEqual(p['data']['卡号'], '6222021234567890123')

    # --- reply flows ---
    async def test_start_reply_to_photo_caption_complete(self):
        src = self.msg(caption=CARD + '\n金额：50000', photo=self.photo('PHR'))
        await self.call(group_sync.start_collect_card, '排卡', reply=src)
        self.assertEqual(len(self.card_notices()), 1)
        self.assertIsNone(await self.pending())

    async def test_start_reply_to_text_only_requires_rest(self):
        src = self.msg(text=CARD)
        await self.call(group_sync.start_collect_card, '排卡', reply=src)
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：身份证照片、额度', self.last())
        p = await self.pending()
        self.assertEqual(p['data']['卡号'], '6222021234567890123')
        await self.call(group_sync.collect_card_info, None, photo=self.photo())
        await self.call(group_sync.collect_card_info, '5w')
        self.assertEqual(len(self.card_notices()), 1)

    # --- ID photo reuse ---
    async def test_first_time_requires_photo_and_saves_file_id(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD + '\n金额：100')
        self.assertIn('身份证照片', self.last())
        self.assertEqual(self.card_notices(), [])
        await self.call(group_sync.collect_card_info, None, photo=self.photo('FIRST'))
        self.assertEqual(len(self.card_notices()), 1)
        saved = await self.rows('group_sync:900:id_photo:')
        self.assertEqual(saved['group_sync:900:id_photo:name:张三'], {'file_id': 'FIRST', 'type': 'photo'})
        self.assertEqual(saved['group_sync:900:id_photo:card:6222021234567890123'],
                         {'file_id': 'FIRST', 'type': 'photo'})

    async def _seed(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n金额：100',
                        document=NS(file_id='SAVED'))
        self.assertEqual(len(self.card_notices()), 1)
        self.notices.clear()

    async def test_second_time_same_name_reuses_photo(self):
        await self._seed()
        # same name, different card number, no photo
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info,
                        '姓名：张三\n卡号：6222029999999999999\n开户行：工商银行北京分行\n金额：200')
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0][0].splitlines()), 4)
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '💳 立即排卡')
        stored = [v for v in (await self.cards()).values() if v['data'].get('金额') == '200万内']
        self.assertEqual(stored[0]['photo_file_id'], 'SAVED')
        self.assertEqual(stored[0]['photo_type'], 'document')
        self.assertTrue(stored[0]['photo_reused'])

    async def test_second_time_same_card_reuses_photo_reply_flow(self):
        await self._seed()
        src = self.msg(text='姓名：张三丰\n卡号：6222 0212 3456 7890 123\n开户行：工商银行北京分行\n金额：300')
        await self.call(group_sync.start_collect_card, '排卡', reply=src)
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0][0].splitlines()), 4)
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '💳 立即排卡')
        self.assertIsNone(await self.pending())

    async def test_reuse_still_requires_amount(self):
        await self._seed()
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        self.assertEqual(self.card_notices(), [])
        self.assertEqual(self.last(), '请选择额度（或直接发数字）：')

    async def test_new_photo_updates_saved_file_id(self):
        await self._seed()
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n金额：400', photo=self.photo('NEW'))
        saved = await self.rows('group_sync:900:id_photo:')
        self.assertEqual(saved['group_sync:900:id_photo:name:张三'], {'file_id': 'NEW', 'type': 'photo'})

    async def test_different_person_still_prompts_photo(self):
        await self._seed()
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD2 + '\n金额：500')
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：身份证照片', self.last())

    # --- B group note keeps amount ---
    async def test_arrange_note_includes_amount(self):
        await self._seed()
        card = list((await self.cards()).values())[0]
        self.assertEqual(len(group_sync._card_text(card['data'], arranged=True).splitlines()), 4)
        self.assertEqual(group_sync._remark_label(card['data']), '⚪ 已排卡')


class AmountParsingTests(unittest.TestCase):
    CASES = {
        # relaxed labelled / standalone formats
        '金额 10万内': '10万内', '金额：10万': '10万', '金额:10万内': '10万内',
        '10万内': '10万内', '10万': '10万', '100000': '100000', '金额10万': '10万',
        '金额 10万': '10万', '备注 5w': '5w', '备注：5万': '5万', '5W': '5W', '10k': '10k',
        '10K': '10K', '500元': '500元', '5块': '5块', '10万以内': '10万以内', '10万左右': '10万左右',
        '50000.5': '50000.5', '50,000': '50,000', '1000': '1000',
        # bare 1–999 -> N万内
        '5': '5万内', '10': '10万内', '2': '2万内', '金额 5': '5万内', '金额：10': '10万内',
        '999': '999万内',
        # ranges -> X-Y万
        '2-3万': '2-3万', '2-3': '2-3万', '2~3万': '2-3万', '金额 2-3': '2-3万',
        '金额：2~3万': '2-3万', '2～3': '2-3万', '2 - 3 万': '2-3万',
        # multi-line card info + amount
        CARD + '\n金额 10万内': '10万内',
        CARD + '\n10万内': '10万内',
        CARD + '\n5': '5万内',
        CARD + '\n2-3': '2-3万',
        CARD + '\n金额：2~3万': '2-3万',
        # 「额度」 label is accepted exactly like 「金额」 (backward compatible)
        '额度 10万内': '10万内', '额度：10万': '10万', '额度:10万内': '10万内', '额度10万': '10万',
        '额度 5': '5万内', '额度：5万内': '5万内', '额度 2-3': '2-3万', '额度：2~3万': '2-3万',
        CARD + '\n额度 10万内': '10万内',
        CARD + '\n额度：5万内': '5万内',
    }
    NEGATIVE = (
        '6222021234567890123', '6222 0212 3456 7890', '6217001234567890',  # card numbers
        '13800138000', '139 0013 8000'.replace(' ', '') + '',               # phone
        '110101199003078515', '11010119900307851X',                         # ID numbers
        '姓名：张三', '银行：工商银行', '开户行：北京分行', '账单', 'hello', '排卡',
        CARD, CARD + '\n手机：13800138000', '卡号：6222021234567890123',
        '身份证：110101199003078515', '电话：13800138000',
    )

    def test_positive_formats(self):
        for text, expected in self.CASES.items():
            self.assertEqual(group_sync._parse_amount(text), expected, repr(text))

    def test_negative_cases(self):
        for text in self.NEGATIVE:
            self.assertIsNone(group_sync._parse_amount(text), repr(text))

    def test_quota_label_matches_amount_label(self):
        for text, expected in list(self.CASES.items()):
            if '金额' in text:
                quota = text.replace('金额', '额度')
                self.assertEqual(group_sync._parse_amount(quota), expected, repr(quota))
        self.assertEqual(group_sync._extra_remark_lines(CARD + '\n额度：5万内'), [])
        self.assertEqual(group_sync._extra_remark_lines(CARD + '\n额度 5万内'), [])


class AmountDisplayTests(CardCollectionTests):
    async def _complete_with(self, amount_text):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        await self.call(group_sync.collect_card_info, None, photo=self.photo('PHD'))
        await self.call(group_sync.collect_card_info, amount_text)
        cards = self.card_notices()
        self.assertEqual(len(cards), 1, amount_text)
        return cards[0]

    async def test_display_normalized_amounts_on_card(self):
        for sent, shown in (('金额 10万内', '10万内'), ('5', '5万内'), ('2-3', '2-3万'),
                            ('2~3万', '2-3万'), ('100000', '100000'), ('金额10万', '10万')):
            self.notices.clear()
            async with self.sessions() as db:
                from sqlalchemy import delete
                await db.execute(delete(SystemConfig))
                await db.commit()
            await self.pair()
            text, kb = await self._complete_with(sent)
            self.assertEqual(text.splitlines(), ['姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'], sent)
            self.assertEqual(kb.inline_keyboard[0][0].text, '💳 立即排卡', sent)
            stored = list((await self.cards()).values())
            self.assertEqual(stored[0]['data']['金额'], shown, sent)

    async def test_multiline_card_with_amount_line(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n金额 10万内', photo=self.photo())
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0][0].splitlines()), 4)
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '💳 立即排卡')

    async def test_b_group_note_shows_normalized_amount(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n2-3', photo=self.photo())
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        stored = list((await self.cards()).items())
        key, card = stored[0]
        original_id = int(key.rsplit(':', 1)[1])
        notice_msg = NS(message_id=card['notice'], text='card', reply_markup=None,
                        from_user=NS(id=900))
        query = NS(data=f"yamcardarr:{card['id']}:{original_id}", message=notice_msg,
                   answer=AsyncMock(), edit_message_text=AsyncMock(),
                   edit_message_reply_markup=AsyncMock())
        upd = NS(callback_query=query, effective_chat=NS(id=-1, type='supergroup', title='t'),
                 effective_user=NS(id=100, is_bot=False), effective_message=notice_msg)
        await group_sync.arrange_card(upd, self.ctx)
        sent = [c.kwargs.get('text') for c in self.bot.send_message.call_args_list]
        self.assertFalse(any(t and '备注：' in t for t in sent), sent)
        self.assertFalse(any(t and '金额：' in t for t in sent), sent)
        query.edit_message_text.assert_not_called()
        mk = query.edit_message_reply_markup.call_args.kwargs['reply_markup']
        self.assertEqual([[b.text for b in r] for r in mk.inline_keyboard],
                         [['⚪ 已排卡 · 2-3万']])


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(AmountDisplayTests, _n, None)


class CardFilterTests(unittest.TestCase):
    def test_collect_handler_accepts_photo_and_document(self):
        import asyncio
        from datetime import datetime, timezone
        from telegram import Chat, Message, Update, User, PhotoSize, Document
        from telegram.ext import MessageHandler
        from src.bot import AccountingBot
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            app = Application = __import__('telegram.ext', fromlist=['Application']).Application.builder().token('123:test').build()
            AccountingBot().setup_handlers(app)
        finally:
            asyncio.set_event_loop(None)
            loop.close()
        hs = [h for g in app.handlers.values() for h in g
              if isinstance(h, MessageHandler) and h.callback is group_sync.collect_card_info]
        self.assertEqual(len(hs), 1)
        chat, user = Chat(-1, 'supergroup'), User(2, 'u', False)
        base = dict(message_id=1, date=datetime.now(timezone.utc), chat=chat, from_user=user)
        photo = Message(photo=[PhotoSize('f', 'u', 10, 10)], **base)
        doc = Message(document=Document('d', 'du', 'id.jpg'), **base)
        text = Message(text='50000', **base)
        for m in (photo, doc, text):
            self.assertTrue(hs[0].check_update(Update(update_id=1, message=m)))


if __name__ == '__main__':
    unittest.main()


class PendingContinuationTests(CardCollectionTests):
    async def _expire(self, uid=100, ago=600):
        import json, time
        key = f'group_sync:900:card_pending:-1:{uid}'
        async with self.sessions() as db:
            row = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
            v = json.loads(row.value)
            v['expires'] = time.time() - ago
            row.value = json.dumps(v, ensure_ascii=False)
            await db.commit()

    async def _partial(self):
        # card info + photo, missing amount (the production state found in the DB)
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        await self.call(group_sync.collect_card_info, None, photo=self.photo('PHP'))
        self.assertEqual(self.last(), '请选择额度（或直接发数字）：')
        self.notices.clear()

    async def test_amount_after_expiry_resumes_and_creates_card(self):
        for amount_text, shown in (('金额 10万内', '10万内'), ('10', '10万内')):
            async with self.sessions() as db:
                from sqlalchemy import delete
                await db.execute(delete(SystemConfig))
                await db.commit()
            await self.pair()
            await self._partial()
            await self._expire(ago=600)
            self.notices.clear()
            await self.call(group_sync.collect_card_info, amount_text)
            cards = self.card_notices()
            self.assertEqual(len(cards), 1, amount_text)
            self.assertEqual(len(cards[0][0].splitlines()), 4)
            self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '💳 立即排卡')

    async def test_amount_from_other_member_continues_group_collection(self):
        await self._partial()
        await self.call(group_sync.collect_card_info, '金额 10万内', uid=555)
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0][0].splitlines()), 4)
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '💳 立即排卡')
        self.assertIsNone(await self.pending(100))

    async def test_partial_submission_refreshes_ttl(self):
        import time
        await self.call(group_sync.start_collect_card, '排卡')
        await self._expire(ago=-60)  # expires in 60s
        await self.call(group_sync.collect_card_info, CARD)
        p = await self.pending()
        self.assertGreater(p['expires'], time.time() + 1500)

    async def test_labeled_amount_without_collection_gets_hint(self):
        await self.call(group_sync.collect_card_info, '金额 10万内')
        self.assertIn('请先发送「排卡」', self.last())
        self.notices.clear()
        await self.call(group_sync.collect_card_info, '10')
        self.assertEqual(self.notices, [])

    async def test_very_old_expired_collection_not_resumed(self):
        await self._partial()
        await self._expire(ago=25 * 3600)
        await self.call(group_sync.collect_card_info, '金额 10万内')
        self.assertEqual(self.card_notices(), [])
        self.assertIn('已超时', self.last())


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(PendingContinuationTests, _n, None)


class ArchiveAndQuickSelectTests(CardCollectionTests):
    def cb(self, data, gid=-1, uid=100, message_id=700):
        message = NS(message_id=message_id, text='menu', reply_markup=None,
                     reply_text=AsyncMock(side_effect=self.reply), from_user=NS(id=900))
        query = NS(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
        upd = NS(callback_query=query, effective_chat=NS(id=gid, type='supergroup', title='t'),
                 effective_user=NS(id=uid, is_bot=False), effective_message=message)
        return upd, query

    async def call_in(self, handler, gid, text=None, uid=100, **kw):
        m = self.msg(text=text, uid=uid, **kw)
        await handler(self.update(m, gid=gid, uid=uid), self.ctx)
        return m

    async def make_card(self, card=CARD, amount='金额 10万内', photo='PH1', document=False):
        await self.call(group_sync.start_collect_card, '排卡')
        kw = {'document': NS(file_id=photo)} if document else {'photo': self.photo(photo)}
        await self.call(group_sync.collect_card_info, None, caption=card + '\n' + amount, **kw)
        self.notices.clear()

    async def archive(self):
        async with self.sessions() as db:
            return await group_sync._load_archive(db, 900, -1)

    # (b) 卡资料
    async def test_archive_saved_and_listed_and_detail(self):
        await self.make_card()
        items = await self.archive()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['金额'], '10万内')
        self.assertEqual(items[0]['photo_file_id'], 'PH1')
        for cmd in ('卡资料', '/卡资料', '查看卡资料'):
            self.notices.clear()
            m = await self.call(group_sync.show_card_archive, cmd)
            text, kb = self.notices[-1]
            self.assertIn('📚 卡资料', text)
            self.assertIn('张三', kb.inline_keyboard[0][0].text)
            self.assertEqual(kb.inline_keyboard[0][0].callback_data, 'yamcardview:0')
        upd, q = self.cb('yamcardview:0')
        await group_sync.view_card_archive(upd, self.ctx)
        detail = q.edit_message_text.call_args.args[0]
        for f in ('姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行',
                  '额度：10万内', '身份证：有'):
            self.assertIn(f, detail)

    async def test_archive_includes_legacy_card_without_photo(self):
        async with self.sessions() as db:
            await group_sync._write(db, 'group_sync:900:card:-1:650', {
                'id': 'x', 'peer': -2, 'notice': 651, 'arranged': False,
                'data': {'姓名': '杨麒麟', '银行': '工商银行', '卡号': '6217211804027637184', '开户行': '支行'}})
            await db.commit()
        items = await self.archive()
        self.assertEqual(items[0]['姓名'], '杨麒麟')
        self.assertIn('身份证：无', group_sync._identity_detail_text(items[0]))

    async def test_archive_dedup_updates_latest_amount(self):
        await self.make_card(amount='金额 10万内')
        await self.make_card(amount='金额 20万')
        items = await self.archive()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['金额'], '20万')

    async def test_archive_list_has_add_button_and_starts_collection(self):
        await self.call(group_sync.show_card_archive, '卡资料')
        text, kb = self.notices[-1]
        self.assertIn('共 0 条', text)
        self.assertEqual([b.text for row in kb.inline_keyboard for b in row], ['➕ 新增', '收起'])
        await self.make_card()
        self.notices.clear()
        await self.call(group_sync.show_card_archive, '卡资料')
        kb = self.notices[-1][1]
        self.assertEqual(kb.inline_keyboard[-1][0].text, '➕ 新增')
        self.assertEqual(kb.inline_keyboard[-1][0].callback_data, 'yamcardnew')
        upd, q = self.cb('yamcardnew')
        await group_sync.new_card_entry(upd, self.ctx)
        prompt = q.edit_message_text.call_args.args[0]
        self.assertIn('请发送卡信息', prompt)
        p = await self.pending()
        self.assertEqual(p['data'], {})
        self.assertGreater(p['expires'], __import__('time').time() + 1500)

    async def _detail_delete_button(self):
        upd, q = self.cb('yamcardview:0')
        await group_sync.view_card_archive(upd, self.ctx)
        kb = q.edit_message_text.call_args.kwargs['reply_markup']
        return [[b for b in row] for row in kb.inline_keyboard]

    async def test_archive_delete_confirmation_cancel_and_confirm(self):
        await self.make_card()
        rows = await self._detail_delete_button()
        self.assertEqual([[b.text for b in row] for row in rows], [['💳 立即排卡', '✏️ 修改'], ['🗑 删除', '‹ 返回列表']])
        del_cb = rows[1][0].callback_data
        self.assertLessEqual(len(del_cb.encode()), 64)
        upd, q = self.cb(del_cb)
        await group_sync.delete_archive_prompt(upd, self.ctx)
        self.assertEqual(q.edit_message_text.call_args.args[0], '<b>确认删除</b>\n\n确认删除「张三（工商银行）」的卡资料？')
        kb = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.text for b in kb.inline_keyboard[0]], ['✅ 确认', '❌ 取消'])
        self.assertEqual(len(await self.archive()), 1)
        ok_cb, no_cb = [b.callback_data for b in kb.inline_keyboard[0]]
        upd, q = self.cb(no_cb)
        await group_sync.cancel_archive_delete(upd, self.ctx)
        self.assertIn('姓名：张三', q.edit_message_text.call_args.args[0])
        self.assertEqual(len(await self.archive()), 1)
        upd, q = self.cb(ok_cb)
        await group_sync.confirm_archive_delete(upd, self.ctx)
        done = q.edit_message_text.call_args.args[0]
        self.assertTrue(done.startswith('<b>已删除「张三（工商银行）」的卡资料。</b>'), done)
        kb = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.text for row in kb.inline_keyboard for b in row], ['➕ 新增', '收起'])
        self.assertEqual(await self.archive(), [])
        async with self.sessions() as db:
            self.assertIsNone(await group_sync._lookup_id_photo(db, 900, {'姓名': '张三', '卡号': '6222021234567890123'}))
        self.notices.clear()
        await self.call(group_sync.show_card_archive, '卡资料')
        self.assertIn('共 0 条', self.notices[-1][0])
        self.notices.clear()
        await self.call(group_sync.start_collect_card, '排卡')
        kb = self.notices[-1][1]
        labels = [b.text for row in kb.inline_keyboard for b in row] if kb else []
        self.assertFalse(any('张三' in l for l in labels), labels)
        # historical card records are untouched
        self.assertEqual(len(await self.cards()), 1)

    async def test_archive_add_and_delete_blocked_in_b_group(self):
        await self.make_card()
        token = group_sync._archive_token((await self.archive())[0])
        for data, handler in (('yamcardnew', group_sync.new_card_entry),
                              (f'yamcarddel:0:{token}', group_sync.delete_archive_prompt),
                              (f'yamcarddelok:0:{token}', group_sync.confirm_archive_delete),
                              (f'yamcarddelno:0:{token}', group_sync.cancel_archive_delete),
                              ('yamcardlist', group_sync.show_archive_list)):
            upd, q = self.cb(data, gid=-5126602361)
            await handler(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作', data)
        self.assertEqual(len(await self.archive()), 1)
        m = self.msg(text='卡资料')
        await group_sync.show_card_archive(self.update(m, gid=-5126602361), self.ctx)
        self.assertEqual(self.last(), '当前群不支持此操作')

    # (c) 排卡 saved identity flow
    async def test_paika_lists_saved_names_and_new_card_button(self):
        await self.make_card()
        await self.call(group_sync.start_collect_card, '排卡')
        text, kb = self.notices[-1]
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertTrue(any('张三' in l for l in labels))
        self.assertIn('➕ 录入新卡', labels)
        self.assertTrue(await self.pending())  # typing new info still works

    async def test_paika_without_saved_identities_original_flow(self):
        await self.call(group_sync.start_collect_card, '排卡')
        text, kb = self.notices[-1]
        self.assertEqual([[(b.text, b.callback_data) for b in r] for r in kb.inline_keyboard], [[('取消', 'yamcardpickcancel')]])
        self.assertIn('请直接发送：', text)

    async def test_name_then_confirm_generates_card_with_last_amount(self):
        await self.make_card(amount='金额 10万内', photo='PHS')
        # Clicking a saved card on the 排卡 picker arranges it directly; the picker stays open.
        upd, q = self.cb('yamcardsel:0')
        await group_sync.select_saved_identity(upd, self.ctx)
        q.edit_message_text.assert_not_called()
        self.assertEqual(q.answer.call_args.args[0], '已排卡，等待派单')
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0][0].splitlines()), 4)
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '⚪ 已排卡 · 10万内')
        self.assertIn('卡号：6222021234567890123', cards[0][0])
        self.assertEqual([[b.text for b in row] for row in cards[0][1].inline_keyboard], [['⚪ 已排卡 · 10万内']])
        stored = list((await self.cards()).values())
        self.assertTrue(any(c.get('photo_file_id') == 'PHS' for c in stored))

    async def test_name_then_edit_amount_then_new_amount_generates_card(self):
        await self.make_card(amount='金额 10万内')
        upd, q = self.cb('yamcardedit:0')
        await group_sync.edit_saved_amount(upd, self.ctx)
        self.assertIn('请发送新的额度', q.edit_message_text.call_args.args[0])
        p = await self.pending()
        self.assertEqual(p['data']['卡号'], '6222021234567890123')
        self.assertTrue(p['has_photo'])
        self.assertIsNone(p['amount'])
        await self.call(group_sync.collect_card_info, '2-3')
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(cards[0][0].splitlines()), 4)
        self.assertEqual(cards[0][1].inline_keyboard[0][0].text, '⚪ 已排卡 · 2-3万')
        items = await self.archive()
        self.assertEqual(items[0]['金额'], '2-3万')

    async def test_new_card_button_starts_fresh_collection(self):
        await self.make_card()
        upd, q = self.cb('yamcardnew')
        await group_sync.new_card_entry(upd, self.ctx)
        self.assertIn('请发送卡信息', q.edit_message_text.call_args.args[0])
        p = await self.pending()
        self.assertEqual(p['data'], {})
        await self.call(group_sync.collect_card_info, None, caption=CARD2 + '\n金额：5000', photo=self.photo('P2'))
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertIn('姓名：李四', cards[0][0])

    async def test_typing_new_card_after_paika_list_still_works(self):
        await self.make_card()
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD2 + '\n金额：3000', photo=self.photo('P3'))
        self.assertEqual(len(self.card_notices()), 1)

    # A/B restriction
    async def test_b_group_paika_blocked_and_a_group_allowed(self):
        m = await self.call_in(group_sync.start_collect_card, -5126602361, '排卡')
        self.assertEqual(m.reply_text.call_args.args[0], '当前群不支持此操作')
        async with self.sessions() as db:
            self.assertIsNone(await group_sync._read(db, 'group_sync:900:card_pending:-5126602361:100'))
        # pair A group with B so A can issue
        u = await self.call_in(group_sync.manage_sync, -4901575022, '绑定群组')
        code = re.search(r'[0-9A-F]{12}', u.reply_text.call_args.args[0]).group()
        await self.call_in(group_sync.manage_sync, -5126602361, '绑定群组 ' + code)
        m = await self.call_in(group_sync.start_collect_card, -4901575022, '排卡')
        self.assertIn('请直接发送：', m.reply_text.call_args.args[0])
        async with self.sessions() as db:
            self.assertIsNotNone(await group_sync._read(db, 'group_sync:900:card_pending:-4901575022:100'))

    async def test_b_group_callbacks_blocked(self):
        for data, handler in (('yamcardsel:0', group_sync.select_saved_identity),
                              ('yamcardok:0', group_sync.confirm_saved_identity),
                              ('yamcardedit:0', group_sync.edit_saved_amount),
                              ('yamcardnew', group_sync.new_card_entry)):
            upd, q = self.cb(data, gid=-5126602361)
            await handler(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作', data)
        self.assertEqual(self.card_notices(), [])

    async def test_no_admin_dm_on_card_generation(self):
        self.bot.get_chat_administrators = AsyncMock(return_value=[])
        self.bot.send_photo = AsyncMock()
        await self.make_card()
        self.bot.get_chat_administrators.assert_not_called()
        self.bot.send_photo.assert_not_called()
        dm = [c for c in self.bot.send_message.call_args_list if (c.kwargs.get('chat_id') or 0) > 0]
        self.assertEqual(dm, [])


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(ArchiveAndQuickSelectTests, _n, None)


class PhotoCardLayoutTests(CardCollectionTests):
    def media_msg_setup(self):
        async def reply_media(caption=None, reply_markup=None, **kw):
            self.notices.append((caption, reply_markup))
            self.media_sent.append(kw)
            return NS(message_id=5000 + len(self.notices))
        self.media_sent = []
        orig = self.msg

        def msg(*a, **kw):
            m = orig(*a, **kw)
            m.reply_photo = AsyncMock(side_effect=reply_media)
            m.reply_document = AsyncMock(side_effect=reply_media)
            return m
        self.msg = msg
        self.bot.send_photo = AsyncMock(return_value=NS(message_id=901))
        self.bot.send_document = AsyncMock(return_value=NS(message_id=902))

    async def gen(self, card=CARD, document=False):
        await self.call(group_sync.start_collect_card, '排卡')
        kw = {'document': NS(file_id='DOCL')} if document else {'photo': self.photo('PHL')}
        m = await self.call(group_sync.collect_card_info, None, caption=card + '\n金额 5万内', **kw)
        return m

    async def card_record(self):
        items = list((await self.cards()).items())
        return items[-1]

    def cb(self, data, notice_id, media=True, gid=-1):
        message = NS(message_id=notice_id, text=None if media else 'card',
                     photo=(NS(file_id='PHL'),) if media else None, document=None,
                     reply_markup=None, from_user=NS(id=900),
                     reply_text=AsyncMock(side_effect=self.reply))
        query = NS(data=data, message=message, answer=AsyncMock(),
                   edit_message_text=AsyncMock(), edit_message_caption=AsyncMock(),
                   edit_message_reply_markup=AsyncMock())
        upd = NS(callback_query=query, effective_chat=NS(id=gid, type='supergroup', title='t'),
                 effective_user=NS(id=100, is_bot=False), effective_message=message)
        return upd, query

    async def test_photo_card_sent_as_photo_with_clean_caption(self):
        self.media_msg_setup()
        m = await self.gen()
        m.reply_photo.assert_awaited_once()
        self.assertEqual(m.reply_photo.call_args.kwargs['photo'], 'PHL')
        m.reply_text.assert_not_called()
        caption = m.reply_photo.call_args.kwargs['caption']
        self.assertTrue(caption.startswith('姓名：张三'))
        self.assertNotIn('身份资料待核实', caption)
        self.assertNotIn('银行：—', caption)
        self.assertIn('银行：工商银行', caption)
        self.assertIn('卡号：6222021234567890123', caption)
        self.assertEqual(caption.splitlines(), ['姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        kb = m.reply_photo.call_args.kwargs['reply_markup']
        self.assertEqual([[b.text for b in row] for row in kb.inline_keyboard], [['💳 立即排卡'], ['📑 仅录入', '🗑 作废重录']])
        _, card = await self.card_record()
        self.assertEqual(card['notice_media'], 'photo')

    async def test_document_card_sent_as_document(self):
        self.media_msg_setup()
        m = await self.gen(document=True)
        m.reply_document.assert_awaited_once()
        self.assertEqual(m.reply_document.call_args.kwargs['document'], 'DOCL')

    async def test_no_photo_falls_back_to_text(self):
        # legacy: card record without photo cannot happen in new flow, but text fallback exists
        self.media_msg_setup()
        msg = self.msg(text='x')
        pending = {'data': {'姓名': '张三', '卡号': '6222021234567890123'}, 'amount': '5万内'}
        async with self.sessions() as db:
            ok = await group_sync._finish_card(db, msg, 900, -1, 100, {'id': 'p', 'peer': -2}, pending, 77)
        self.assertTrue(ok)
        msg.reply_text.assert_awaited()
        msg.reply_photo.assert_not_awaited()

    def test_bank_extraction(self):
        cases = {
            '湖北农村信用社九集支行': '湖北农村信用社',
            '中国工商银行襄阳檀溪支行': '中国工商银行',
            '招商银行深圳高新园支行': '招商银行',
            '建设银行北京朝阳分行': '建设银行',
            '某某支行': '',
        }
        for src, want in cases.items():
            self.assertEqual(group_sync._bank_from_branch(src), want, src)
        text = group_sync._card_text({'姓名': '张自尧', '银行': '', '卡号': '6224 1212 5200 8405',
                                      '开户行': '湖北农村信用社九集支行', '金额': '5万内'})
        self.assertEqual(text, '姓名：张自尧\n银行：湖北农村信用社\n卡号：6224 1212 5200 8405\n'
                               '开户行：湖北农村信用社九集支行')
        text = group_sync._card_text({'姓名': '张三', '卡号': '1', '开户行': '某某支行'})
        self.assertIn('银行：—', text)
        self.assertEqual(len(text.splitlines()), 4)

    async def test_arrange_sends_photo_to_b_and_edits_caption(self):
        self.media_msg_setup()
        await self.gen()
        key, card = await self.card_record()
        original_id = int(key.rsplit(':', 1)[1])
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        self.bot.send_photo.assert_awaited_once()
        kw = self.bot.send_photo.call_args.kwargs
        self.assertEqual(kw['chat_id'], -2)
        self.assertEqual(kw['photo'], 'PHL')
        self.assertNotIn('备注\n已排', kw['caption'])
        self.assertFalse(kw['caption'].startswith('备注'))
        self.assertNotIn('已排', kw['caption'])
        self.assertTrue(kw['caption'].startswith('姓名：张三'))
        btns = kw['reply_markup'].inline_keyboard[0]
        self.assertEqual([b.text for b in btns], ['⚪ 已排卡 · 5万内'])
        self.assertEqual(btns[0].callback_data, f"yamcardnote:{card['id']}:{original_id}")
        self.assertGreaterEqual(q.edit_message_reply_markup.await_count, 1)
        q.edit_message_caption.assert_not_called()
        q.edit_message_text.assert_not_called()
        ek = q.edit_message_reply_markup.call_args.kwargs
        self.assertEqual([[b.text for b in r] for r in ek['reply_markup'].inline_keyboard],
                         [['⚪ 已排卡 · 5万内']])
        # 📝 备注 answers with summary
        upd2, q2 = self.cb(btns[0].callback_data, 901, gid=-2)
        await group_sync.show_card_note(upd2, self.ctx)
        self.assertEqual(q2.answer.call_args.args[0], '已标记接卡')

    async def test_cancel_edits_photo_caption(self):
        self.media_msg_setup()
        await self.gen()
        _, card = await self.card_record()
        upd, q = self.cb('yamcardcancel', card['notice'])
        await group_sync.cancel_card(upd, self.ctx)
        q.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        q.edit_message_caption.assert_not_called()
        q.edit_message_text.assert_not_called()
        self.assertEqual(q.answer.call_args.args[0], '已取消排卡')

    async def test_confirm_saved_identity_clears_buttons_and_blocks_double_click(self):
        self.media_msg_setup()
        await self.gen()
        self.notices.clear()
        upd, q = self.cb('yamcardok:0', 700, media=False)
        await group_sync.confirm_saved_identity(upd, self.ctx)
        q.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
        self.assertEqual(len(self.card_notices()), 1)
        upd2, q2 = self.cb('yamcardok:0', 700, media=False)
        await group_sync.confirm_saved_identity(upd2, self.ctx)
        self.assertEqual(len(self.card_notices()), 1)
        self.assertIn('重复', q2.answer.call_args.args[0])


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(PhotoCardLayoutTests, _n, None)


class LegacyBankExtractionTests(PhotoCardLayoutTests):
    LEGACY = {'姓名': '张自尧', '银行': '', '卡号': '6224 1212 5200 8405',
              '开户行': '湖北农村信用社九集支行', '金额': '5万内',
              'photo_file_id': 'PHZZY', 'photo_type': 'photo', 'ts': 1}

    async def seed_legacy(self):
        async with self.sessions() as db:
            await group_sync._write(db, 'group_sync:900:card_archive:-1', [dict(self.LEGACY)])
            await db.commit()

    def test_summary_and_detail_extract_bank(self):
        summary = group_sync._identity_summary_text(self.LEGACY)
        self.assertIn('银\u3000行\u3000湖北农村信用社', summary)
        self.assertIn('开户行\u3000湖北农村信用社九集支行', summary)
        self.assertNotIn('银行：—', summary)
        detail = group_sync._identity_detail_text(self.LEGACY)
        self.assertIn('银行：湖北农村信用社', detail)
        self.assertNotIn('银行：—', detail)
        no_bank = {'姓名': '甲', '银行': '', '卡号': '1', '开户行': '某某支行'}
        self.assertIn('银\u3000行\u3000—', group_sync._identity_summary_text(no_bank))
        self.assertIn('银行：—', group_sync._identity_detail_text(no_bank))

    async def test_click_name_shows_extracted_bank(self):
        await self.seed_legacy()
        upd, q = self.cb('yamcardsel:0', 700, media=False)
        await group_sync.select_saved_identity(upd, self.ctx)
        # Picker click arranges directly (no confirmation summary); card keeps the extracted bank.
        texts = [t for t, _ in self.notices if t]
        for c in self.bot.send_message.call_args_list:
            texts.append(c.kwargs.get('text') or '')
        if hasattr(self.bot, 'send_photo'):
            for c in self.bot.send_photo.call_args_list:
                texts.append(c.kwargs.get('caption') or '')
        self.assertIn('银行：湖北农村信用社', '\n'.join(texts))

    async def test_card_archive_detail_shows_extracted_bank(self):
        await self.seed_legacy()
        upd, q = self.cb('yamcardview:0', 700, media=False)
        await group_sync.view_card_archive(upd, self.ctx)
        detail = q.edit_message_text.call_args.args[0]
        self.assertIn('银行：湖北农村信用社', detail)
        self.assertNotIn('银行：—', detail)

    async def test_confirm_legacy_generates_photo_card_with_bank(self):
        self.media_msg_setup()
        await self.seed_legacy()
        upd, q = self.cb('yamcardok:0', 700, media=False)
        async def reply_media(caption=None, reply_markup=None, **kw):
            self.notices.append((caption, reply_markup))
            return NS(message_id=6001)
        q.message.reply_photo = AsyncMock(side_effect=reply_media)
        q.message.reply_document = AsyncMock(side_effect=reply_media)
        await group_sync.confirm_saved_identity(upd, self.ctx)
        q.message.reply_photo.assert_awaited_once()
        kw = q.message.reply_photo.call_args.kwargs
        self.assertEqual(kw['photo'], 'PHZZY')
        self.assertIn('银行：湖北农村信用社', kw['caption'])
        self.assertNotIn('银行：—', kw['caption'])
        self.assertEqual(kw['caption'].splitlines(), ['姓名：张自尧', '银行：湖北农村信用社', '卡号：6224 1212 5200 8405', '开户行：湖北农村信用社九集支行'])
        self.assertEqual(kw['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 5万内')
        stored = list((await self.cards()).values())
        self.assertEqual(stored[-1]['photo_file_id'], 'PHZZY')
        self.assertEqual(stored[-1]['data']['银行'], '湖北农村信用社')


for _n in dir(CardCollectionTests) + dir(PhotoCardLayoutTests):
    if _n.startswith('test_'):
        setattr(LegacyBankExtractionTests, _n, None)


class ClosedLoopTests(PhotoCardLayoutTests):
    async def test_missing_fields_block_and_are_named(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None,
                        caption='银行：工商银行\n卡号：6222021234567890123\n金额：5万内', photo=self.photo())
        self.assertEqual(self.card_notices(), [])
        self.assertIn('姓名', self.last().split('，')[0])
        self.assertIn('开户行', self.last().split('，')[0])
        await self.call(group_sync.collect_card_info, '姓名：张三')
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：开户行', self.last())
        await self.call(group_sync.collect_card_info, '开户行：工商银行襄阳檀溪支行')
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertIn('银行：工商银行', cards[0][0])

    async def test_missing_card_number_named(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None,
                        caption='姓名：张三\n开户行：建设银行北京朝阳分行\n金额：5万内', photo=self.photo())
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：卡号', self.last())

    async def test_bank_extracted_from_branch(self):
        for branch, bank in (('工商银行襄阳檀溪支行', '工商银行'), ('中国建设银行XX支行', '中国建设银行')):
            async with self.sessions() as db:
                from sqlalchemy import delete
                await db.execute(delete(SystemConfig))
                await db.commit()
            await self.pair()
            self.notices.clear()
            await self.call(group_sync.start_collect_card, '排卡')
            await self.call(group_sync.collect_card_info, None,
                            caption=f'姓名：张三\n卡号：6222021234567890123\n开户行：{branch}\n金额：5万内',
                            photo=self.photo())
            cards = self.card_notices()
            self.assertEqual(len(cards), 1, branch)
            self.assertIn('银行：' + bank, cards[0][0])
            stored = list((await self.cards()).values())
            self.assertEqual(stored[-1]['data']['银行'], bank)

    async def test_unrecognizable_branch_prompts_bank(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None,
                        caption='姓名：张三\n卡号：6222021234567890123\n开户行：某某支行\n金额：5万内',
                        photo=self.photo())
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：银行', self.last())
        await self.call(group_sync.collect_card_info, '银行：某某银行')
        self.assertEqual(len(self.card_notices()), 1)

    async def _gen(self):
        self.media_msg_setup()
        await self.gen()
        key, card = await self.card_record()
        return int(key.rsplit(':', 1)[1]), card

    async def test_amount_button_edit_updates_card_in_place(self):
        original_id, card = await self._gen()
        upd, q = self.cb(f"yamcardamt:{card['id']}:{original_id}", card['notice'])
        await group_sync.edit_card_amount(upd, self.ctx)
        sent = [c.kwargs.get('text') for c in self.bot.send_message.call_args_list]
        self.assertTrue(any(t and '发送新的额度（当前：5万内）' in t for t in sent), sent)
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        self.notices.clear()
        await self.call(group_sync.collect_card_info, '10')
        self.assertEqual(self.last(), '<b>已更新额度</b>\n10万内')
        self.bot.edit_message_caption.assert_not_called()
        self.bot.edit_message_reply_markup.assert_awaited_once()
        kw = self.bot.edit_message_reply_markup.call_args.kwargs
        self.assertEqual(kw['message_id'], card['notice'])
        rows = [[b.text for b in row] for row in kw['reply_markup'].inline_keyboard]
        self.assertEqual(rows, [['💳 立即排卡'], ['📑 仅录入', '🗑 作废重录']])
        _, updated = await self.card_record()
        self.assertEqual(updated['data']['金额'], '10万内')
        async with self.sessions() as db:
            items = await group_sync._load_archive(db, 900, -1)
        self.assertEqual(items[0]['金额'], '10万内')
        async with self.sessions() as db:
            self.assertIsNone(await group_sync._read(db, 'group_sync:900:card_amt_edit:-1:100'))
        # arrange still works afterwards
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        self.bot.send_photo.assert_awaited_once()
        bkw = self.bot.send_photo.call_args.kwargs
        self.assertNotIn('备注：', bkw['caption'])
        self.assertNotIn('金额：', bkw['caption'])
        self.assertEqual(bkw['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 10万内')

    async def test_record_only(self):
        original_id, card = await self._gen()
        upd, q = self.cb(f"yamcardonly:{card['id']}:{original_id}", card['notice'])
        await group_sync.record_card_only(upd, self.ctx)
        q.edit_message_caption.assert_not_called()
        self.assertEqual(q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard[0][0].text, '💳 立即排卡')
        self.assertEqual(q.answer.call_args.args[0], '已录入')
        self.bot.send_photo.assert_not_called()
        self.assertFalse(any(c.kwargs.get('chat_id', c.args[0] if c.args else None) == -2
                             for c in self.bot.send_message.call_args_list))
        _, stored = await self.card_record()
        self.assertTrue(stored['record_only'])
        self.assertFalse(stored.get('arranged'))
        async with self.sessions() as db:
            items = await group_sync._load_archive(db, 900, -1)
        self.assertEqual(items[0]['姓名'], '张三')
        async with self.sessions() as db:
            self.assertIsNotNone(await group_sync._lookup_id_photo(db, 900, {'姓名': '张三'}))
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        # 仅录入 keeps 💳 立即排卡, so arranging afterwards is allowed.
        self.bot.send_photo.assert_called()
        _, stored = await self.card_record()
        self.assertTrue(stored.get('arranged'))

    async def test_arrange_switches_buttons_and_clears_amount_edit(self):
        original_id, card = await self._gen()
        upd, q = self.cb(f"yamcardamt:{card['id']}:{original_id}", card['notice'])
        await group_sync.edit_card_amount(upd, self.ctx)
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        self.bot.send_photo.assert_awaited_once()
        q.edit_message_caption.assert_not_called()
        rows = [[b.text for b in row] for row in q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard]
        self.assertEqual(rows, [['⚪ 已排卡 · 5万内']])
        async with self.sessions() as db:
            self.assertIsNone(await group_sync._read(db, 'group_sync:900:card_amt_edit:-1:100'))

    async def test_amount_and_record_buttons_blocked_in_b_group(self):
        for data, handler in (('yamcardamt:' + 'a' * 24 + ':1', group_sync.edit_card_amount),
                              ('yamcardonly:' + 'a' * 24 + ':1', group_sync.record_card_only)):
            upd, q = self.cb(data, 700, gid=-5126602361)
            await handler(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作')


for _n in dir(CardCollectionTests) + dir(PhotoCardLayoutTests):
    if _n.startswith('test_'):
        setattr(ClosedLoopTests, _n, None)


class IdentityLabelBankTests(ArchiveAndQuickSelectTests):
    def test_identity_label_shows_bank_not_tail(self):
        L = group_sync._identity_label
        self.assertEqual(L({'姓名': '张自尧', '银行': '', '卡号': '6217...8405',
                            '开户行': '湖北农村信用社九集支行'}), '张自尧（湖北农村信用社）')
        self.assertEqual(L({'姓名': '杨麒麟', '银行': '工商银行', '卡号': '6217211804027637184'}),
                         '杨麒麟（工商银行）')
        self.assertEqual(L({'姓名': '张三', '开户行': '中国建设银行XX支行', '卡号': '6222021234567890123'}),
                         '张三（中国建设银行）')
        self.assertEqual(L({'姓名': '李四', '开户行': '某某支行', '卡号': '6222021234567890123'}), '李四')
        self.assertEqual(L({'银行': '工商银行', '卡号': '6222021234567890123'}), '工商银行')
        self.assertEqual(L({'卡号': '6222021234567890123'}), '未命名')
        self.assertEqual(L({}), '未命名')

    async def _seed_two(self):
        async with self.sessions() as db:
            await group_sync._write(db, group_sync._archive_key(900, -1), [
                {'姓名': '张自尧', '银行': '', '卡号': '6228480000000008405',
                 '开户行': '湖北农村信用社九集支行', '金额': '5万内', 'photo_file_id': 'P1', 'photo_type': 'photo'},
                {'姓名': '杨麒麟', '银行': '工商银行', '卡号': '6217211804027637184',
                 '开户行': '工商银行襄阳檀溪支行', '金额': '5万内', 'photo_file_id': 'P2', 'photo_type': 'photo'},
            ])
            await db.commit()

    async def test_paika_list_buttons_show_bank(self):
        await self._seed_two()
        await self.call(group_sync.start_collect_card, '排卡')
        labels = [b.text for row in self.notices[-1][1].inline_keyboard for b in row]
        self.assertEqual(labels, ['张自尧 · 湖北农信', '杨麒麟 · 工行', '➕ 录入新卡', '取消'])
        for l in labels:
            self.assertNotIn('8405', l)
            self.assertNotIn('7184', l)

    async def test_archive_list_buttons_show_bank(self):
        await self._seed_two()
        await self.call(group_sync.show_card_archive, '卡资料')
        labels = [b.text for row in self.notices[-1][1].inline_keyboard for b in row]
        self.assertEqual(labels, ['1. 张自尧（湖北农信）', '2. 杨麒麟（工行）', '➕ 新增', '收起'])
        for l in labels:
            self.assertNotIn('8405', l)
            self.assertNotIn('7184', l)


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(IdentityLabelBankTests, _n, None)


class BReplyRelayTests(ClosedLoopTests):
    async def _arranged(self):
        original_id, card = await self._gen()
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        _, card = await self.card_record()
        self.bot.send_message.reset_mock()
        return original_id, card

    async def _b_reply(self, text, reply_id):
        m = self.msg(text=text, reply=NS(message_id=reply_id))
        await group_sync.collect_card_info(self.update(m, gid=-2), self.ctx)
        return m

    def _relays(self):
        return [c.kwargs for c in self.bot.send_message.call_args_list
                if str(c.kwargs.get('text', '')).startswith('<b>派单通知</b>\n\n')]

    def test_relay_extraction(self):
        R = group_sync._relay_text
        self.assertEqual(R('崔素芬 20000 现金 工商 山西 1946'), '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(R('已派单 山西 20000'), '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(R('山西 20000'), '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(R('南京 2.5万'), '<b>派单通知</b>\n\n地区：南京\n金额：<b>2.5万</b>')
        self.assertEqual(R('襄阳市 10万'), '<b>派单通知</b>\n\n地区：襄阳\n金额：<b>10万</b>')
        self.assertIsNone(R('山西省 金额2万'))
        self.assertIsNone(R('已收 35000 现金 1946'))
        self.assertEqual(R('派单35000'), '<b>派单通知</b>\n\n内容：<b>35000</b>')
        for s in ('先别派 50000', '尾号 12345'):
            self.assertIsNone(R(s), s)
        self.assertEqual(R('3万内'), '<b>派单通知</b>\n\n内容：<b>3万内</b>')
        for s in ('收到 谢谢', '山西 1946', '6222021234567890123', '100000', '13800138000', '2000'):
            self.assertIsNone(R(s), s)
        self.assertIsNone(group_sync._relay_region('吉林银行 20000'))
        self.assertIsNone(group_sync._relay_region('朝阳 20000'))
        self.assertEqual(group_sync._relay_region('朝阳市 20000'), '朝阳')

    async def test_b_reply_relays_region_and_amount(self):
        original_id, card = await self._arranged()
        await self._b_reply('山西 20000', card['note'])
        relays = self._relays()
        self.assertEqual(len(relays), 1)
        self.assertEqual(relays[0]['chat_id'], -1)
        self.assertEqual(relays[0]['text'], '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(relays[0]['reply_to_message_id'], card['notice'])

    async def test_b_reply_wan_with_region(self):
        original_id, card = await self._arranged()
        for text, want in (('南京 2.5万', '<b>派单通知</b>\n\n地区：南京\n金额：<b>2.5万</b>'), ('襄阳市 10万', '<b>派单通知</b>\n\n地区：襄阳\n金额：<b>10万</b>')):
            self.bot.send_message.reset_mock()
            await self._b_reply(text, card['note'])
            self.assertEqual([r['text'] for r in self._relays()], [want])

    async def test_b_reply_amount_only(self):
        original_id, card = await self._arranged()
        await self._b_reply('派单35000', card['note'])
        self.assertEqual([r['text'] for r in self._relays()], ['<b>派单通知</b>\n\n内容：<b>35000</b>'])

    async def test_b_reply_without_amount_not_relayed(self):
        original_id, card = await self._arranged()
        for text in ('收到 谢谢', '山西 1946', '6222021234567890123'):
            await self._b_reply(text, card['note'])
        self.assertEqual(self._relays(), [])

    async def test_b_reply_to_non_card_not_relayed(self):
        await self._arranged()
        await self._b_reply('崔素芬 20000 现金 工商 山西 1946', 123456)
        self.assertEqual(self._relays(), [])

    async def test_a_group_reply_not_relayed(self):
        original_id, card = await self._arranged()
        m = self.msg(text='山西 20000', reply=NS(message_id=card['notice']))
        await group_sync.collect_card_info(self.update(m, gid=-1), self.ctx)
        self.assertEqual(self._relays(), [])

    async def test_new_button_labels_and_record_only_no_b_sync(self):
        original_id, card = await self._gen()
        rows = [[b.text for b in row] for row in self.card_notices()[-1][1].inline_keyboard]
        self.assertEqual(rows, [['💳 立即排卡'], ['📑 仅录入', '🗑 作废重录']])
        upd, q = self.cb(f"yamcardonly:{card['id']}:{original_id}", card['notice'])
        await group_sync.record_card_only(upd, self.ctx)
        self.bot.send_photo.assert_not_called()
        q.edit_message_caption.assert_not_called()
        self.assertEqual(q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard[0][0].text, '💳 立即排卡')
        _, stored = await self.card_record()
        self.assertTrue(stored['record_only'])

    async def test_b_group_card_shows_remark_label_for_amount(self):
        original_id, card = await self._arranged()
        kw = self.bot.send_photo.call_args.kwargs
        self.assertEqual(kw['chat_id'], -2)
        self.assertEqual(kw['caption'].splitlines(),
                         ['姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        self.assertNotIn('备注：', kw['caption'])
        self.assertNotIn('金额：', kw['caption'])
        self.assertEqual(kw['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 5万内')
        # A-group card body is the same 4 lines; amount lives on the remark button
        self.assertEqual(group_sync._card_text(card['data'], arranged=True).splitlines(), ['姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        self.assertEqual(group_sync._remark_label(card['data']), '⚪ 已排卡')
        self.assertEqual(group_sync._b_note_keyboard('a' * 24, 1, {}).inline_keyboard[0][0].text, '⚪ 已排卡')



for _n in dir(CardCollectionTests) + dir(PhotoCardLayoutTests) + dir(ClosedLoopTests):
    if _n.startswith('test_'):
        setattr(BReplyRelayTests, _n, None)


class WithdrawRemarkTests(BReplyRelayTests):
    async def _arranged_card(self, document=False):
        self.media_msg_setup()
        await self.gen(document=document)
        key, card = await self.card_record()
        original_id = int(key.rsplit(':', 1)[1])
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        _, card = await self.card_record()
        return original_id, card

    async def _request_and_confirm(self, original_id, card):
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=950)
        upd, q = self.cb(f"yampausereq:{card['id']}:{original_id}", card['notice'])
        await group_sync.request_pause_button(upd, self.ctx)
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        await self._b_confirm_pending()
        return q

    async def _pending_requests(self):
        async with self.sessions() as db:
            rows = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith('group_sync:900:pause:', autoescape=True)))).all()
            import json
            return [(r.key.rsplit(':', 1)[1], json.loads(r.value)) for r in rows if r.value and json.loads(r.value)]

    async def _b_confirm_pending(self):
        reqs = await self._pending_requests()
        ident, req = [x for x in reqs if not x[1].get('confirmed')][-1]
        upd, q = self.cb('yampause:' + ident, req['notice'], gid=-2)
        q.edit_message_text = AsyncMock()
        await group_sync.confirm_pause(upd, self.ctx)
        return q

    def _edits(self, mock):
        return [c.kwargs for c in mock.call_args_list]

    async def test_withdraw_confirm_updates_a_and_b_photo_cards(self):
        original_id, card = await self._arranged_card()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        await self._request_and_confirm(original_id, card)
        edits = self._edits(self.bot.edit_message_reply_markup)
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertTrue(a, edits)
        self.assertTrue(b, edits)
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard], [['🔴 已撤卡']])
        self.assertNotIn('caption', a[-1])
        self.assertNotIn('caption', b[-1])
        self.bot.edit_message_caption.assert_not_called()
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')
        _, stored = await self.card_record()
        self.assertTrue(stored['withdrawn'])
        # 📝 备注 popup reflects 🚫已下卡
        upd, q = self.cb(f"yamcardnote:{card['id']}:{original_id}", card['note'], gid=-2)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertIn('该卡已撤回，请勿派单', q.answer.call_args.args[0])

    async def test_withdraw_confirm_document_card(self):
        original_id, card = await self._arranged_card(document=True)
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        await self._request_and_confirm(original_id, card)
        edits = self._edits(self.bot.edit_message_reply_markup)
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertTrue(b, edits)
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')
        self.assertTrue(any(e['chat_id'] == -1 and e['message_id'] == card['notice']
                            and e['reply_markup'].inline_keyboard[0][0].text == '🔴 已撤卡'
                            for e in edits), edits)
        self.bot.edit_message_caption.assert_not_called()

    async def test_withdraw_requested_from_b_side(self):
        original_id, card = await self._arranged_card()
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=951)
        m = self.msg(text='撤卡', reply=NS(message_id=card['note']))
        await group_sync.request_pause(self.update(m, gid=-2), self.ctx)
        async with self.sessions() as db:
            rows = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith('group_sync:900:pause:', autoescape=True)))).all()
            import json
            reqs = [(r.key.rsplit(':', 1)[1], json.loads(r.value)) for r in rows if r.value and json.loads(r.value)]
        ident, req = [x for x in reqs if not x[1].get('confirmed')][-1]
        self.assertEqual(req['source'], -2)
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb('yampause:' + ident, req['notice'], gid=-1)
        q.edit_message_text = AsyncMock()
        await group_sync.confirm_pause(upd, self.ctx)
        edits = self._edits(self.bot.edit_message_reply_markup)
        self.assertTrue(any(e['chat_id'] == -1 and e['message_id'] == card['notice']
                            and e['reply_markup'].inline_keyboard[0][0].text == '🔴 已撤卡' for e in edits), edits)
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertTrue(b, edits)
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(WithdrawRemarkTests, _n, None)


class ArrangedTodayTests(WithdrawRemarkTests):
    def setUp(self):
        p = patch.object(config, 'TIMEZONE', 'Asia/Phnom_Penh')
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _local(y, mo, d, h, mi):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo('Asia/Phnom_Penh'))

    def test_business_window_boundaries(self):
        W = group_sync._business_window
        s, e = W(self._local(2026, 12, 25, 18, 59))
        self.assertEqual((s, e), (self._local(2026, 12, 24, 19, 0), self._local(2026, 12, 25, 19, 0)))
        s, e = W(self._local(2026, 12, 25, 19, 0))
        self.assertEqual((s, e), (self._local(2026, 12, 25, 19, 0), self._local(2026, 12, 26, 19, 0)))
        s, e = W(self._local(2026, 12, 25, 22, 30))
        self.assertEqual((s, e), (self._local(2026, 12, 25, 19, 0), self._local(2026, 12, 26, 19, 0)))
        s, e = W(self._local(2026, 12, 26, 2, 0))
        self.assertEqual((s, e), (self._local(2026, 12, 25, 19, 0), self._local(2026, 12, 26, 19, 0)))
        self.assertTrue(s <= self._local(2026, 12, 25, 20, 0) < e)
        self.assertFalse(s <= self._local(2026, 12, 25, 18, 30) < e)

    async def _today(self, now=None):
        async with self.sessions() as db:
            return await group_sync._arranged_today(db, 900, -1, now)

    async def test_arranged_card_listed_with_status(self):
        original_id, card = await self._arranged_card()
        _, stored = await self.card_record()
        self.assertTrue(stored.get('arranged_at'))
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertEqual(len(self.notices), 1)
        text, kb = self.notices[0]
        self.assertIn('排卡中 <b>1</b>　｜　已派单 <b>0</b>', text)
        self.assertIn('⚪  张三  ｜  工行  ｜  5万内', text)
        self.assertEqual([b.text for b in kb.inline_keyboard[0]], ['🌟 优先派单', '✏️ 修改额度'])
        self.assertTrue(kb.inline_keyboard[0][0].callback_data.startswith('yamdayact:'))

    async def test_withdrawn_card_shows_withdrawn_status(self):
        original_id, card = await self._arranged_card()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        await self._request_and_confirm(original_id, card)
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        text, kb = self.notices[-1]
        self.assertIn('\n<b>已下卡</b>\n', text)
        self.assertIn('🔴  张三  ｜  工行  ｜  5万内', text)
        self.assertEqual([b.text for b in kb.inline_keyboard[0]], ['🆕 继续排卡', '收起'])

    async def _b_request_and_a_confirm(self, card):
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=954)
        m = self.msg(text='撤卡', reply=NS(message_id=card['note']))
        await group_sync.request_pause(self.update(m, gid=-2), self.ctx)
        async with self.sessions() as db:
            rows = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith('group_sync:900:pause:', autoescape=True)))).all()
            import json
            reqs = [(r.key.rsplit(':', 1)[1], json.loads(r.value)) for r in rows if r.value and json.loads(r.value)]
        ident, req = [x for x in reqs if not x[1].get('confirmed')][-1]
        upd, q = self.cb('yampause:' + ident, req['notice'], gid=-1)
        q.edit_message_text = AsyncMock()
        await group_sync.confirm_pause(upd, self.ctx)

    async def test_legacy_withdrawn_card_detected_from_pause_record(self):
        original_id, card = await self._arranged_card()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        await self._b_request_and_a_confirm(card)
        async with self.sessions() as db:
            key, stored = await self.card_record()
            stored.pop('withdrawn', None)
            stored['data'].pop('withdrawn', None)
            stored.pop('arranged_at', None)
            await group_sync._write(db, key, stored)
            await db.commit()
        _, _, items = await self._today()
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]['withdrawn'])

    async def test_record_only_and_unarranged_not_listed(self):
        original_id, card = await self._gen()
        upd, q = self.cb(f"yamcardonly:{card['id']}:{original_id}", card['notice'])
        await group_sync.record_card_only(upd, self.ctx)
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertEqual(self.last(), '<b>当日排卡</b>\n\n今日暂无排卡记录')

    async def test_empty_state(self):
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertEqual(self.last(), '<b>当日排卡</b>\n\n今日暂无排卡记录')

    async def test_previous_window_excluded(self):
        from datetime import timedelta
        original_id, card = await self._arranged_card()
        _, _, items = await self._today()
        self.assertEqual(len(items), 1)
        start, end = group_sync._business_window()
        _, _, later = await self._today(end + timedelta(minutes=1))
        self.assertEqual(later, [])
        _, _, earlier = await self._today(start - timedelta(minutes=1))
        self.assertEqual(earlier, [])

    async def test_b_group_blocked(self):
        m = self.msg(text='当日排卡')
        await group_sync.show_arranged_today(self.update(m, gid=-5126602361), self.ctx)
        self.assertEqual(self.last(), '当前群不支持此操作')


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(ArrangedTodayTests, _n, None)


class BCardButtonFormatTests(ArrangedTodayTests):
    async def _text_arranged(self):
        original_id, card = await self._arranged_card()
        async with self.sessions() as db:
            key, stored = await self.card_record()
            stored['notice_media'] = None
            stored['note_media'] = None
            await group_sync._write(db, key, stored)
            await db.commit()
        return original_id, stored

    async def test_text_card_withdraw_updates_b_button(self):
        original_id, card = await self._text_arranged()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        await self._request_and_confirm(original_id, card)
        edits = self._edits(self.bot.edit_message_reply_markup)
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertTrue(b, edits)
        self.assertNotIn('text', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        self.assertTrue(a, edits)
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard], [['🔴 已撤卡']])
        # Text edits are only allowed on the withdrawal notices, never on the card bodies.
        for c in self.bot.edit_message_text.call_args_list:
            self.assertNotIn(c.kwargs.get('message_id'), (card['notice'], card['note']), c.kwargs)

    async def test_b_initiated_document_withdraw_updates_b_button(self):
        original_id, card = await self._arranged_card(document=True)
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=952)
        m = self.msg(text='撤卡', reply=NS(message_id=card['note']))
        await group_sync.request_pause(self.update(m, gid=-2), self.ctx)
        async with self.sessions() as db:
            rows = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith('group_sync:900:pause:', autoescape=True)))).all()
            import json
            reqs = [(r.key.rsplit(':', 1)[1], json.loads(r.value)) for r in rows if r.value and json.loads(r.value)]
        ident, req = [x for x in reqs if not x[1].get('confirmed')][-1]
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb('yampause:' + ident, req['notice'], gid=-1)
        q.edit_message_text = AsyncMock()
        await group_sync.confirm_pause(upd, self.ctx)
        b = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list
             if c.kwargs['chat_id'] == -2 and c.kwargs['message_id'] == card['note']]
        self.assertTrue(b)
        self.assertNotIn('caption', b[-1])
        self.bot.edit_message_caption.assert_not_called()
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')

    async def test_b_button_popup_before_withdraw(self):
        original_id, card = await self._arranged_card()
        upd, q = self.cb(f"yamcardnote:{card['id']}:{original_id}", card['note'], gid=-2)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已标记接卡')


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(BCardButtonFormatTests, _n, None)


class WithdrawConfirmPromptTests(BCardButtonFormatTests):
    def _q_edit(self, q):
        calls = q.edit_message_reply_markup.call_args_list
        return calls[-1].kwargs if calls else None

    async def test_withdraw_button_shows_confirmation_without_touching_b(self):
        original_id, card = await self._arranged_card()
        self.bot.send_message.reset_mock()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yampausereq:{card['id']}:{original_id}", card['notice'])
        await group_sync.request_pause_button(upd, self.ctx)
        kw = self._q_edit(q)
        self.assertEqual(q.answer.call_args.args[0], '确认撤卡？')
        q.edit_message_caption.assert_not_called()
        self.assertEqual([[b.text for b in r] for r in kw['reply_markup'].inline_keyboard], [['✅ 确认', '❌ 取消']])
        self.bot.send_message.assert_not_called()
        self.bot.edit_message_caption.assert_not_called()
        _, stored = await self.card_record()
        self.assertFalse(stored.get('withdrawn'))

    async def test_cancel_restores_arranged_card(self):
        original_id, card = await self._arranged_card()
        upd, q = self.cb(f"yampausereq:{card['id']}:{original_id}", card['notice'])
        await group_sync.request_pause_button(upd, self.ctx)
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamcardwdno:{card['id']}:{original_id}", card['notice'])
        await group_sync.cancel_withdraw_card(upd, self.ctx)
        kw = self._q_edit(q)
        q.edit_message_caption.assert_not_called()
        self.assertEqual([[b.text for b in r] for r in kw['reply_markup'].inline_keyboard],
                         [['⚪ 已排卡 · 5万内']])
        self.bot.send_message.assert_not_called()
        _, stored = await self.card_record()
        self.assertFalse(stored.get('withdrawn'))

    async def test_confirm_withdraw_updates_a_b_and_daily_list(self):
        original_id, card = await self._arranged_card()
        self.bot.send_message.reset_mock()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        await self._b_confirm_pending()
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertTrue(a, edits)
        self.assertTrue(b, edits)
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard], [['🔴 已撤卡']])
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')
        _, stored = await self.card_record()
        self.assertTrue(stored['withdrawn'])
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertIn('🔴  张三  ｜  工行  ｜  5万内', self.notices[-1][0])

    async def test_b_initiated_withdraw_still_confirms(self):
        original_id, card = await self._arranged_card()
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=953)
        m = self.msg(text='撤卡', reply=NS(message_id=card['note']))
        await group_sync.request_pause(self.update(m, gid=-2), self.ctx)
        async with self.sessions() as db:
            rows = (await db.scalars(select(SystemConfig).where(
                SystemConfig.key.startswith('group_sync:900:pause:', autoescape=True)))).all()
            import json
            reqs = [(r.key.rsplit(':', 1)[1], json.loads(r.value)) for r in rows if r.value and json.loads(r.value)]
        ident, req = [x for x in reqs if not x[1].get('confirmed')][-1]
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb('yampause:' + ident, req['notice'], gid=-1)
        q.edit_message_text = AsyncMock()
        await group_sync.confirm_pause(upd, self.ctx)
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard], [['🔴 已撤卡']])
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(WithdrawConfirmPromptTests, _n, None)


class DailyCardInteractiveTests(WithdrawConfirmPromptTests):
    async def _show_day(self):
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        async with self.sessions() as db:
            ids = await group_sync._read(db, group_sync._day_lists_key(900, -1))
        last = ids[-1]
        return last["id"] if isinstance(last, dict) else last

    async def _start_edit(self, card, original_id, day_id):
        upd, q = self.cb(f"yamdaynote:{card['id']}:{original_id}", day_id)
        self.bot.send_message.reset_mock()
        await group_sync.edit_day_remark(upd, self.ctx)
        return [c.kwargs.get('text') or '' for c in self.bot.send_message.call_args_list]

    async def test_day_list_remark_amount_edit_updates_db_list_a_and_b(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        sent = await self._start_edit(card, original_id, day_id)
        self.assertTrue(any('发送新的额度' in s for s in sent), sent)
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        await self.call(group_sync.collect_card_info, '10')
        self.assertEqual(self.last(), '已改为 10万内')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '10万内')
        day = [c.kwargs for c in self.bot.edit_message_text.call_args_list
               if c.kwargs['chat_id'] == -1 and c.kwargs['message_id'] == day_id]
        self.assertTrue(day)
        self.assertIn('⚪  张三  ｜  工行  ｜  10万内', day[-1]['text'])
        caps = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in caps if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in caps if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertTrue(a, caps)
        self.assertEqual(a[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 10万内')
        self.assertTrue(b, caps)
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 10万内')

    async def test_day_list_remark_amount_formats(self):
        for raw, want in (('5万内', '5万内'), ('10万内', '10万内'), ('3万内', '3万内'), ('2.5万内', '2.5万内'),
                          ('5万', '5万内'), ('5', '5万内')):
            async with self.sessions() as db:
                from sqlalchemy import delete
                await db.execute(delete(SystemConfig))
                await db.commit()
            await self.pair()
            original_id, card = await self._arranged_card()
            day_id = await self._show_day()
            await self._start_edit(card, original_id, day_id)
            await self.call(group_sync.collect_card_info, raw)
            _, stored = await self.card_record()
            self.assertEqual(stored['data']['金额'], want, raw)

    async def test_day_list_remark_rejects_non_amount_and_keeps_waiting(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        await self._start_edit(card, original_id, day_id)
        async with self.sessions() as db:
            prompt_id = (await group_sync._read(db, group_sync._day_note_key(900, -1, 100)) or {}).get('prompt_msg_id')
        # Ordinary chat that is not a reply to the prompt is ignored (no hijack).
        await self.call(group_sync.collect_card_info, '今晚见')
        self.assertNotIn('额度格式不正确', self.last())
        for bad in ('暂停', '优先派单', '收到谢谢', '20000', '100000', '2-3万'):
            await self.call(group_sync.collect_card_info, bad, reply=NS(message_id=prompt_id))
            self.assertEqual(self.last(), '<b>⚠️ 额度格式不正确</b>\n请直接输入数字（如 8）或「X万内」（如 5万内）。', bad)
            _, stored = await self.card_record()
            self.assertEqual(stored['data']['金额'], '5万内', bad)
        await self.call(group_sync.collect_card_info, '3万内')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '3万内')

    def test_parse_remark_amount_unit(self):
        P = group_sync._parse_remark_amount
        for raw, want in (('5万内', '5万内'), ('10万内', '10万内'), ('3万内', '3万内'), ('2.5万内', '2.5万内'),
                          ('5万', '5万内'), ('5', '5万内'), ('备注：5万内', '5万内'),
                          ('金额：5万内', '5万内'), ('额度：5万内', '5万内'), ('额度 10万内', '10万内')):
            self.assertEqual(P(raw)[0], want, raw)
        for bad in ('20000', '100000', '2-3万', '优先派单', 'abc', ''):
            self.assertIsNone(P(bad)[0], bad)
        self.assertEqual(P('5万内 麻烦优先排单🔅'), ('5万内', True))
        self.assertEqual(P('5万内 麻烦优先排单'), ('5万内', True))
        self.assertEqual(P('📝 5万内'), ('5万内', False))
        self.assertEqual(P('🌟备注：3万内 麻烦优先排单'), ('3万内', True))

    async def test_day_list_priority_button(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yamdayprio:{card['id']}:{original_id}", day_id)
        await group_sync.day_priority(upd, self.ctx)
        _, stored = await self.card_record()
        self.assertFalse(stored['data'].get('优先'))  # not applied before confirmation
        prompt = q.edit_message_text.call_args
        pkw = dict(prompt.kwargs)
        if prompt.args:
            pkw['text'] = prompt.args[0]
        self.assertIn('确认设为优先派单？', pkw['text'])
        self.assertEqual([[b.text for b in r] for r in pkw['reply_markup'].inline_keyboard][-1], ['确认优先', '‹ 返回'])
        upd, q = self.cb(f"yamdaypriook:{card['id']}:{original_id}", day_id)
        await group_sync.day_priority_confirm(upd, self.ctx)
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '5万内')
        self.assertTrue(stored['data']['优先'])
        day = [c.kwargs for c in self.bot.edit_message_text.call_args_list if c.kwargs['message_id'] == day_id]
        self.assertIn('★ 5万内', day[-1]['text'])
        caps = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in caps if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in caps if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertEqual(a[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 🌟5万内')
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 🌟5万内')

    async def test_day_list_withdraw_confirmation_flow(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        upd, q = self.cb(f"yamdaywd:{card['id']}:{original_id}", day_id)
        await group_sync.day_withdraw_prompt(upd, self.ctx)
        c = q.edit_message_text.call_args
        kw = dict(c.kwargs)
        if c.args:
            kw['text'] = c.args[0]
        self.assertIn('确认撤回这张卡？', kw['text'])
        self.assertTrue(kw['text'].startswith('<b>🛑 撤卡确认</b>'))
        self.assertEqual([[b.text for b in r] for r in kw['reply_markup'].inline_keyboard], [['确认撤卡', '取消']])
        _, stored = await self.card_record()
        self.assertFalse(stored.get('withdrawn'))
        upd, q = self.cb(f"yamdaywdno:{card['id']}:{original_id}", day_id)
        await group_sync.cancel_day_withdraw(upd, self.ctx)
        _, stored = await self.card_record()
        self.assertFalse(stored.get('withdrawn'))
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yamdaywdok:{card['id']}:{original_id}", day_id)
        await group_sync.confirm_day_withdraw(upd, self.ctx)
        await self._b_confirm_pending()
        _, stored = await self.card_record()
        self.assertTrue(stored['withdrawn'])
        day = [c.kwargs for c in self.bot.edit_message_text.call_args_list if c.kwargs['message_id'] == day_id]
        self.assertIn('🔴  张三  ｜  工行  ｜  5万内', day[-1]['text'])
        caps = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in caps if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in caps if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard], [['🔴 已撤卡']])
        self.assertNotIn('caption', b[-1])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')


    async def test_unified_priority_typed_and_withdrawn_row_noop(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        await self._start_edit(card, original_id, day_id)
        await self.call(group_sync.collect_card_info, '优先')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '5万内')
        self.assertTrue(stored['data']['优先'])
        self.assertEqual(group_sync._remark_label(stored['data']), '⚪ 已排卡')
        await self._start_edit(card, original_id, day_id)
        await self.call(group_sync.collect_card_info, '3万内 优先')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '3万内')
        upd, q = self.cb(f"yamdaywd:{card['id']}:{original_id}", day_id)
        await group_sync.day_withdraw_prompt(upd, self.ctx)
        upd, q = self.cb(f"yamdaywdok:{card['id']}:{original_id}", day_id)
        await group_sync.confirm_day_withdraw(upd, self.ctx)
        await self._b_confirm_pending()
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        text, kb = self.notices[-1]
        self.assertIn('\n<b>已下卡</b>\n', text)
        self.assertIn('🔴  张三  ｜  工行  ｜  3万内', text)
        btn = kb.inline_keyboard[0][0]
        self.assertEqual([b.text for b in kb.inline_keyboard[0]], ['🆕 继续排卡', '收起'])
        self.assertTrue(btn.callback_data.startswith('yamday'))
        # Legacy withdrawn-row button still answers the toast.
        upd, q = self.cb(f'yamdaydown:{card["id"]}:{original_id}', day_id)
        await group_sync.day_withdrawn_noop(upd, self.ctx)
        self.assertIn('该卡已撤卡', q.answer.call_args.args[0])
        # V4 重新排卡 button opens the finished-card picker with [‹ 返回, 收起].
        upd, q = self.cb(f'yamdayact:{btn.callback_data.split(":")[1]}:rearr', day_id, media=False)
        await group_sync.day_action_pick(upd, self.ctx)
        self.assertIn('张三 · 工行', q.edit_message_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].text)


    async def _arrange_named(self, name, amount='5万内'):
        self.media_msg_setup()
        card_text = f'姓名：{name}\n银行：工商银行\n卡号：6222021234567890123\n开户行：北京分行'
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=card_text + '\n金额 ' + amount, photo=self.photo('PHL'))
        async with self.sessions() as db:
            rows = list((await self.cards()).items())
        key, card = max(rows, key=lambda kv: int(kv[0].rsplit(':', 1)[1]))
        original_id = int(key.rsplit(':', 1)[1])
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        return original_id, card

    async def test_day_list_dedupes_same_name_keeping_latest(self):
        await self._arrange_named('张三', '5万内')
        await self._arrange_named('李四', '3万内')
        latest_id, _ = await self._arrange_named('张 三', '10万内')
        _, _, items = await self._today()
        # Same 姓名+银行 still unclosed cannot be arranged again; the first card stays.
        self.assertEqual(sorted(i['data']['姓名'] for i in items), ['张三', '李四'])
        self.assertNotIn(latest_id, [i['original'] for i in items])
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertEqual(self.notices[-1][0].count('张三  ｜  工行'), 1)
        self.assertEqual(self.notices[-1][0].count('李四  ｜  工行'), 1)

    async def test_day_list_pagination_five_per_page(self):
        for n in range(1, 7):
            await self._arrange_named(f'客户{n}')
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        text, kb = self.notices[-1]
        self.assertEqual(text.splitlines()[0], '<b>当日排卡</b>')
        self.assertEqual(text.splitlines()[1], '12-28 19:00 — 12-29 19:00')
        self.assertIn('⚪  客户1  ｜  工行  ｜  5万内', text)
        self.assertNotIn('客户6', text)
        self.assertEqual([b.text for b in kb.inline_keyboard[0]], ['‹ 上页', '1/2', '下页 ›'])
        async with self.sessions() as db:
            ids = await group_sync._read(db, group_sync._day_lists_key(900, -1))
        day_id = ids[-1]['id']
        pair_id = kb.inline_keyboard[-1][0].callback_data.split(':')[1]
        upd, q = self.cb(f'yamdaypage:{pair_id}:1', day_id)
        await group_sync.day_page(upd, self.ctx)
        c = q.edit_message_text.call_args
        kw = dict(c.kwargs)
        if c.args:
            kw['text'] = c.args[0]
        self.assertIn('排卡中 <b>6</b>　｜　已派单 <b>0</b>', kw['text'])
        self.assertIn('⚪  客户6  ｜  工行  ｜  5万内', kw['text'])
        self.assertEqual([b.text for b in kw['reply_markup'].inline_keyboard[0]], ['‹ 上页', '2/2', '下页 ›'])

    async def test_edit_amount_prompts_use_force_reply(self):
        from telegram import ForceReply
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamdaynote:{card['id']}:{original_id}", day_id)
        await group_sync.edit_day_remark(upd, self.ctx)
        fr = [c.kwargs.get('reply_markup') for c in self.bot.send_message.call_args_list]
        self.assertTrue(any(isinstance(m, ForceReply) and m.selective for m in fr), fr)
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamcardrmk:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_remark_edit(upd, self.ctx)
        sent = [c.kwargs for c in self.bot.send_message.call_args_list]
        self.assertTrue(any(isinstance(c.get('reply_markup'), ForceReply) and c['reply_markup'].selective
                            for c in sent), sent)
        async with self.sessions() as db:
            prompt_id = (await group_sync._read(db, group_sync._day_note_key(900, -1, 100)) or {}).get('prompt_msg_id')
        await self.call(group_sync.collect_card_info, '20000', reply=NS(message_id=prompt_id))
        self.assertEqual(self.last(), '<b>⚠️ 额度格式不正确</b>\n请直接输入数字（如 8）或「X万内」（如 5万内）。')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '5万内')
        self.bot.edit_message_reply_markup = AsyncMock()
        await self.call(group_sync.collect_card_info, '10万内')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '10万内')
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 10万内')

    async def test_master_priority_confirmation(self):
        original_id, card = await self._arranged_card()
        upd, q = self.cb(f"yamcardprio:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_priority_prompt(upd, self.ctx)
        rows = [[b.text for b in r] for r in q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard]
        self.assertEqual(rows, [['✅ 确认', '取消']])
        q.edit_message_caption.assert_not_called()
        _, stored = await self.card_record()
        self.assertFalse(stored['data'].get('优先'))
        upd, q = self.cb(f"yamcardpriono:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_priority_cancel(upd, self.ctx)
        rows = [[b.text for b in r] for r in q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard]
        self.assertEqual(rows, [['⚪ 已排卡 · 5万内']])
        _, stored = await self.card_record()
        self.assertFalse(stored['data'].get('优先'))
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yamcardpriook:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_priority_confirm(upd, self.ctx)
        _, stored = await self.card_record()
        self.assertTrue(stored['data']['优先'])
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertEqual(a[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 🌟5万内')
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard],
                         [['⚪ 已排卡 · 🌟5万内']])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 🌟5万内')

    async def test_day_priority_cancel_restores_list(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        upd, q = self.cb(f"yamdayprio:{card['id']}:{original_id}", day_id)
        await group_sync.day_priority(upd, self.ctx)
        upd, q = self.cb(f"yamdaypriono:{card['id']}:{original_id}", day_id)
        await group_sync.day_priority_cancel(upd, self.ctx)
        c = q.edit_message_text.call_args
        kw = dict(c.kwargs)
        if c.args:
            kw['text'] = c.args[0]
        self.assertTrue(kw['text'].startswith('<b>当日排卡</b>'))
        self.assertEqual([b.text for b in kw['reply_markup'].inline_keyboard[0]],
                         ['🌟 优先派单', '✏️ 修改额度'])
        _, stored = await self.card_record()
        self.assertFalse(stored['data'].get('优先'))

    async def test_master_withdrawn_button_answers_toast(self):
        original_id, card = await self._arranged_card()
        self.assertEqual(group_sync._card_keyboard(card['id'], original_id, arranged=True,
                                                   data=card['data']).inline_keyboard[0][0].callback_data,
                         'yamcardnote:' + card['id'] + ':' + str(original_id))
        self.assertEqual(len(group_sync._card_keyboard(card['id'], original_id, arranged=True,
                                                      data=card['data']).inline_keyboard), 1)
        kb = group_sync._card_keyboard(card['id'], original_id, arranged=True, data=card['data'], withdrawn=True)
        self.assertEqual([[b.text for b in r] for r in kb.inline_keyboard], [['🔴 已撤卡']])
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, 'yamcarddown')
        upd, q = self.cb('yamcarddown', card['notice'])
        await group_sync.card_withdrawn_noop(upd, self.ctx)
        self.assertIn('该卡已撤回，请勿派单', q.answer.call_args.args[0])

    async def test_relay_is_two_lines_under_master_card(self):
        original_id, card = await self._arranged_card()
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=990)
        m = self.msg(text='山西 20000')
        m.reply_to_message = NS(message_id=card['note'])
        await group_sync.relay_b_card_reply(self.update(m, gid=-2), self.ctx)
        sent = [c.kwargs for c in self.bot.send_message.call_args_list if c.kwargs.get('chat_id') == -1]
        self.assertEqual(len(sent), 1, sent)
        self.assertEqual(sent[0]['text'], '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(sent[0]['reply_to_message_id'], card['notice'])

    def _b_notices(self):
        return [c.kwargs for c in self.bot.send_message.call_args_list
                if c.kwargs.get('chat_id') == -2 and '撤卡通知' in str(c.kwargs.get('text', ''))]

    async def _assert_still_active(self, card):
        _, stored = await self.card_record()
        self.assertFalse(stored.get('withdrawn'))
        self.assertFalse((stored.get('data') or {}).get('withdrawn'))
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        for e in edits:
            labels = [b.text for row in e['reply_markup'].inline_keyboard for b in row]
            self.assertNotIn('🔴 已撤卡', labels, e)
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertFalse(self.notices[-1][1].inline_keyboard[0][0].text.startswith('1｜🚫'))

    async def _assert_withdrawn_everywhere(self, card):
        _, stored = await self.card_record()
        self.assertTrue(stored['withdrawn'])
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
        self.assertEqual([[x.text for x in r] for r in a[-1]['reply_markup'].inline_keyboard], [['🔴 已撤卡']])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')
        self.assertNotIn('caption', a[-1])
        self.assertNotIn('caption', b[-1])
        self.bot.edit_message_caption.assert_not_called()
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertIn('🔴  张三  ｜  工行  ｜  5万内', self.notices[-1][0])

    async def test_master_withdraw_request_waits_for_b_confirmation(self):
        original_id, card = await self._arranged_card()
        upd, q = self.cb(f"yampausereq:{card['id']}:{original_id}", card['notice'])
        await group_sync.request_pause_button(upd, self.ctx)
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=960)
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        notices = self._b_notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]['reply_to_message_id'], card['note'])
        self.assertEqual(notices[0]['text'], '<b>撤卡通知</b>\n\n<blockquote>请求撤卡，请核实后点击下方确认</blockquote>')
        a_notices = [c.kwargs for c in self.bot.send_message.call_args_list
                     if c.kwargs.get('chat_id') == -1 and c.kwargs.get('text') == '<b>撤卡申请已发送</b>\n\n<blockquote>等待确认</blockquote>']
        self.assertEqual(len(a_notices), 1, self.bot.send_message.call_args_list)
        self.assertEqual(a_notices[0]['reply_to_message_id'], card['notice'])
        btn = notices[0]['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(btn.text, '✅ 确认撤卡')
        self.assertEqual(q.answer.call_args.args[0], '撤卡申请已发送，等待确认')
        restored = [[b.text for b in r] for r in q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard]
        self.assertEqual(restored, [['⚪ 已排卡 · 5万内']])
        await self._assert_still_active(card)
        # repeated confirmation does not spam B
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        self.assertEqual(self._b_notices(), [])
        self.assertEqual(len([x for x in await self._pending_requests() if not x[1].get('confirmed')]), 1)
        # B confirms
        self.bot.edit_message_reply_markup = AsyncMock()
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        bq = await self._b_confirm_pending()
        bq.edit_message_text.assert_awaited()
        bc = bq.edit_message_text.call_args
        self.assertEqual(bc.args[0] if bc.args else bc.kwargs.get('text'), '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>')
        self.assertEqual(bc.kwargs['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')
        feedback = [c.kwargs for c in self.bot.send_message.call_args_list
                    if c.kwargs.get('chat_id') == -1 and c.kwargs.get('text') == '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>']
        feedback += [c.kwargs for c in self.bot.send_message.call_args_list
                     if c.kwargs.get('chat_id') == -1 and c.kwargs.get('text') == '🔴 张三 · 工商银行 已撤卡']
        self.assertTrue(feedback, (self.bot.edit_message_text.call_args_list, self.bot.send_message.call_args_list))
        await self._assert_withdrawn_everywhere(card)

    async def test_day_list_withdraw_request_waits_for_b_confirmation(self):
        original_id, card = await self._arranged_card()
        day_id = await self._show_day()
        upd, q = self.cb(f"yamdaywd:{card['id']}:{original_id}", day_id)
        await group_sync.day_withdraw_prompt(upd, self.ctx)
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = NS(message_id=961)
        self.bot.edit_message_caption = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_reply_markup = AsyncMock()
        upd, q = self.cb(f"yamdaywdok:{card['id']}:{original_id}", day_id)
        await group_sync.confirm_day_withdraw(upd, self.ctx)
        notices = self._b_notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]['reply_to_message_id'], card['note'])
        self.assertEqual(notices[0]['text'], '<b>撤卡通知</b>\n\n<blockquote>请求撤卡，请核实后点击下方确认</blockquote>')
        a_notices = [c.kwargs for c in self.bot.send_message.call_args_list
                     if c.kwargs.get('chat_id') == -1 and c.kwargs.get('text') == '<b>撤卡申请已发送</b>\n\n<blockquote>等待确认</blockquote>']
        self.assertEqual(len(a_notices), 1, self.bot.send_message.call_args_list)
        self.assertEqual(a_notices[0]['reply_to_message_id'], card['notice'])
        self.assertEqual(notices[0]['reply_markup'].inline_keyboard[0][0].text, '✅ 确认撤卡')
        self.assertEqual(q.answer.call_args.args[0], '撤卡申请已发送，等待确认')
        c = q.edit_message_text.call_args
        kw = dict(c.kwargs)
        if c.args:
            kw['text'] = c.args[0]
        self.assertTrue(kw['text'].startswith('<b>当日排卡</b>'))
        self.assertIn('（撤卡待确认）', kw['text'])
        self.assertEqual([b.text for b in kw['reply_markup'].inline_keyboard[0]], ['🔔 撤卡进度', '🆕 继续排卡'])
        await self._assert_still_active(card)
        self.bot.edit_message_reply_markup = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        await self._b_confirm_pending()
        await self._assert_withdrawn_everywhere(card)

for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(DailyCardInteractiveTests, _n, None)



class YamV3Tests(DailyCardInteractiveTests):
    """Comprehensive tests for Yam V3 workflow requirements."""

    async def archive(self):
        async with self.sessions() as db:
            return await group_sync._load_archive(db, 900, -1)

    async def make_card(self, card=CARD, amount='金额 10万内', photo='PH1'):
        self.bot.send_photo = AsyncMock(return_value=NS(message_id=700 + self.seq))
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, card + '\n' + amount)
        await self.call(group_sync.collect_card_info, None, photo=self.photo(photo))

    async def _arrange_card_data(self, name, bank, card_num, branch, amount='5万内', photo='PH1'):
        self.notices.clear()
        self.bot.send_photo = AsyncMock(return_value=NS(message_id=900 + self.seq))
        self.bot.send_message.return_value = NS(message_id=800 + self.seq)
        lines = [f'姓名：{name}']
        if bank:
            lines.append(f'银行：{bank}')
        lines += [f'卡号：{card_num}', f'开户行：{branch}', f'金额：{amount}']
        text = '\n'.join(lines)
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, text)
        await self.call(group_sync.collect_card_info, None, photo=self.photo(photo))
        cards = await self.cards()
        latest_k = max(cards.keys(), key=lambda k: int(k.rsplit(':', 1)[1]))
        original_id = int(latest_k.rsplit(':', 1)[1])
        card = cards[latest_k]
        upd, _ = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        cards = await self.cards()
        return original_id, cards[latest_k]

    # 1. Deduplication by 姓名 + 银行
    async def test_v3_dedupe_by_name_and_bank(self):
        # Same person + TWO different banks -> BOTH kept in 当日排卡 and 卡资料
        await self._arrange_card_data('张三', '工商银行', '6222021234567890001', '北京工商银行分行', '5万内', 'PH1')
        await self._arrange_card_data('张三', '建设银行', '6217001234567890002', '上海建设银行分行', '8万内', 'PH2')
        # Same person + SAME bank (with spaces, bank auto-extracted from 开户行) -> keeps ONLY latest
        await self._arrange_card_data('张 三', '', '6222021234567890003', '工商银行广州支行', '12万内', 'PH3')
        async with self.sessions() as db:
            _, _, items = await group_sync._arranged_today(db, 900, -1)
            arch = await group_sync._load_archive(db, 900, -1)
        self.assertEqual(len(items), 2, items)
        banks_day = {group_sync._card_bank(x['data']): x['data']['金额'] for x in items}
        # Duplicate active 姓名+银行 is blocked, so the arranged 5万内 card stays.
        self.assertEqual(banks_day, {'建设银行': '8万内', '工商银行': '5万内'})
        self.assertEqual(len(arch), 2, arch)
        banks_arch = {group_sync._card_bank(x): x['金额'] for x in arch}
        self.assertEqual(banks_arch['建设银行'], '8万内')
        self.assertIn(banks_arch['工商银行'], ('5万内', '12万内'))

    def _watch_reminder(self):
        """Signal only after the real reminder operation has persisted its result."""
        import asyncio

        finished = asyncio.Event()
        send = card_reminders._send_one_withdraw_reminder

        async def observe(*args, **kwargs):
            result = await send(*args, **kwargs)
            finished.set()
            return result

        self.enterContext(patch.object(card_reminders, '_send_one_withdraw_reminder', observe))
        return finished

    # 2. 2-minute B-group withdrawal reminder loop + confirm from reminder + stop immediately
    async def test_v3_withdraw_reminder_loop_and_confirm_from_reminder(self):
        import asyncio
        original_id, card = await self._arranged_card()
        rem_seq = [970]

        async def _send_msg(**kw):
            rem_seq[0] += 1
            return NS(message_id=rem_seq[0])

        self.bot.send_message = AsyncMock(side_effect=_send_msg)
        self.bot.edit_message_reply_markup = AsyncMock()
        self.bot.edit_message_text = AsyncMock()
        finished = self._watch_reminder()
        with patch.object(card_reminders, 'WITHDRAW_REMIND_INTERVAL', 0.05):
            upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
            await group_sync.confirm_withdraw_card(upd, self.ctx)
            # Wait for at least 1 reminder to fire
            await asyncio.wait_for(finished.wait(), timeout=3)
            reminders = [c.kwargs for c in self.bot.send_message.call_args_list
                         if c.kwargs.get('chat_id') == -2 and '撤卡通知' in (c.kwargs.get('text') or '') and c.kwargs.get('reply_to_message_id') == 901]
            self.assertGreaterEqual(len(reminders), 1, self.bot.send_message.call_args_list)
            self.assertEqual(reminders[0]['reply_markup'].inline_keyboard[0][0].text, '✅ 确认撤卡')
            # Confirm directly on the reminder message!
            pauses = await self.rows('group_sync:900:pause:')
            key, req = next(iter(pauses.items()))
            ident = key.rsplit(':', 1)[1]
            rem_msg_id = req['reminder_msg_ids'][0]
            upd, q = self.cb('yampause:' + ident, rem_msg_id, gid=-2)
            await group_sync.confirm_pause(upd, self.ctx)
            count_after_confirm = len([c for c in self.bot.send_message.call_args_list
                                       if c.kwargs.get('chat_id') == -2 and '撤卡通知' in (c.kwargs.get('text') or '') and c.kwargs.get('reply_to_message_id') == 901])
            await asyncio.sleep(0.12)
            count_later = len([c for c in self.bot.send_message.call_args_list
                               if c.kwargs.get('chat_id') == -2 and '撤卡通知' in (c.kwargs.get('text') or '') and c.kwargs.get('reply_to_message_id') == 901])
            self.assertEqual(count_after_confirm, count_later, 'Reminders must stop immediately after B confirms')
            await self._assert_withdrawn_everywhere(card)
            # Original B notice buttons should be cleared
            cleared = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list
                       if c.kwargs.get('chat_id') == -2 and c.kwargs.get('message_id') == req['notice']
                       and c.kwargs.get('reply_markup') is not None
                       and c.kwargs['reply_markup'].inline_keyboard[0][0].text.startswith('🔴 已撤卡')]
            self.assertTrue(cleared, self.bot.edit_message_reply_markup.call_args_list)

    # 3. Restart recovery of unconfirmed pending withdrawals
    async def test_v3_withdraw_reminder_restart_recovery(self):
        import asyncio
        import time
        original_id, card = await self._arranged_card()
        async with self.sessions() as db:
            await group_sync._write(db, 'group_sync:900:pause:deadbeef0000000000000001', {
                'pair': card['id'], 'pair_id': card['id'],
                'source': -1, 'original': original_id,
                'peer': -2, 'notice': 980, 'confirmed': False,
                'a_chat_id': -1, 'a_msg_id': card['notice'],
                'b_chat_id': -2, 'b_msg_id': card['note'],
                'requested_at': time.time() - 300,
                'last_reminded_at': time.time() - 200,
                'remind_count': 1, 'reminder_msg_ids': [],
                'pending_correction': False,
            })
            await db.commit()
        self.bot.send_message = AsyncMock(return_value=NS(message_id=985))
        finished = self._watch_reminder()
        with patch.object(card_reminders, 'WITHDRAW_REMIND_INTERVAL', 0.05):
            recovered = await group_sync.recover_withdraw_reminders(self.bot)
            self.assertEqual(recovered, 1)
            await asyncio.wait_for(finished.wait(), timeout=3)
            reminders = [c.kwargs for c in self.bot.send_message.call_args_list
                         if c.kwargs.get('chat_id') == -2 and '撤卡通知' in (c.kwargs.get('text') or '')]
            self.assertGreaterEqual(len(reminders), 1, self.bot.send_message.call_args_list)

    # 4. 卡资料: 💳 立即排卡 & ✏️ 修改
    async def test_v3_archive_arrange_now_and_edit(self):
        await self.make_card()
        # Open detail page
        upd, q = self.cb('yamcardview:0', 5001)
        await group_sync.view_card_archive(upd, self.ctx)
        kb = q.edit_message_text.call_args.kwargs['reply_markup']
        arr_cb = kb.inline_keyboard[0][0].callback_data
        mod_cb = kb.inline_keyboard[0][1].callback_data
        self.assertLessEqual(len(arr_cb.encode()), 64)
        self.assertLessEqual(len(mod_cb.encode()), 64)

        # Click 💳 立即排卡 -> shows confirmation with 确认排卡 / 修改金额
        upd, q = self.cb(arr_cb, 5001)
        await group_sync.arrange_archive_now(upd, self.ctx)
        summary = q.edit_message_text.call_args.args[0]
        self.assertIn('💳 确认排卡', summary)
        ckb = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.text for b in ckb.inline_keyboard[0]], ['✅ 确认排卡', '❌ 取消'])

        # Click ✏️ 修改 -> sends ForceReply prompt; user replies with updated 开户行 + 金额
        self.bot.send_message.reset_mock()
        upd, q = self.cb(mod_cb, 5001)
        await group_sync.edit_archive_prompt(upd, self.ctx)
        prompt_kw = self.bot.send_message.call_args.kwargs
        self.assertIn('修改卡资料', prompt_kw['text'])
        self.assertTrue(any('取消' in b.text for row in prompt_kw['reply_markup'].inline_keyboard for b in row))
        self.notices.clear()
        await self.call(group_sync.collect_card_info, '开户行：建设银行深圳支行\n金额：20万内')
        self.assertIn('卡资料已更新', self.last())
        self.assertIn('银行：建设银行', self.last())
        self.assertIn('额度：20万内', self.last())
        arch = await self.archive()
        self.assertEqual(len(arch), 1, arch)  # old key tombstoned, no duplicate
        self.assertEqual(arch[0]['银行'], '建设银行')
        self.assertEqual(arch[0]['金额'], '20万内')

        # Update ID photo via ✏️ 修改
        token = group_sync._archive_token(arch[0])
        upd, q = self.cb(f'yamcardmod:0:{token}', 5001)
        await group_sync.edit_archive_prompt(upd, self.ctx)
        self.notices.clear()
        await self.call(group_sync.collect_card_info, None, photo=self.photo('PH_NEW'))
        self.assertIn('卡资料已更新', self.last())
        arch = await self.archive()
        self.assertEqual(arch[0]['photo_file_id'], 'PH_NEW')

    # 5. 纠错: unarranged card voids & re-enters
    # 7. 当日排卡 displays ⏳撤卡待确认 while withdrawal is pending and clears to 🚫 已下卡 after B confirms
    async def test_v3_day_list_shows_pending_withdraw_and_clears_on_confirm(self):
        original_id, card = await self._arranged_card()
        self.bot.send_message = AsyncMock(return_value=NS(message_id=991))
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertIn('（撤卡待确认）', self.notices[-1][0])
        self.assertEqual(self.notices[-1][1].inline_keyboard[0][0].text, '🔔 撤卡进度')
        await self._assert_still_active(card)
        # B confirms -> 当日排卡 shows 🔴 in 已结束 instead of 撤卡待确认
        await self._b_confirm_pending()
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        self.assertNotIn('（撤卡待确认）', self.notices[-1][0])
        self.assertIn('🔴  张三  ｜  工行  ｜  5万内', self.notices[-1][0])



    # 8. Active arranged card CANNOT be modified in 卡资料; allowed only after B confirms withdrawal; never edits card body
    async def test_v3_arranged_card_cannot_be_modified_and_body_never_edited(self):
        original_id, card = await self._arranged_card()
        arch = await self.archive()
        token = group_sync._archive_token(arch[0])
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_caption = AsyncMock()
        # Clicking ✏️ 修改 while arranged & active is blocked
        upd, q = self.cb(f'yamcardmod:0:{token}', 5001)
        await group_sync.edit_archive_prompt(upd, self.ctx)
        self.assertIn('该卡在线中，请先下卡或撤卡后再修改', q.answer.call_args.args[0])
        self.assertTrue(q.answer.call_args.kwargs.get('show_alert'))
        self.assertFalse(self.bot.send_message.called)
        # Non-correction operations (优先 / 改额 / 撤卡 / B确认) never edit A or B card text/caption
        upd, _ = self.cb(f"yamcardpriook:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_priority_confirm(upd, self.ctx)
        upd, _ = self.cb(f"yamcardrmk:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_remark_edit(upd, self.ctx)
        await self.call(group_sync.collect_card_info, '8万内')
        self.bot.send_message = AsyncMock(return_value=NS(message_id=995))
        upd, _ = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        # Still blocked while withdrawal is pending (not yet confirmed by B)
        upd, q = self.cb(f'yamcardmod:0:{token}', 5001)
        await group_sync.edit_archive_prompt(upd, self.ctx)
        self.assertIn('该卡在线中，请先下卡或撤卡后再修改', q.answer.call_args.args[0])
        # B confirms withdrawal
        await self._b_confirm_pending()
        # Verify NO edit_message_text or edit_message_caption ever targeted A or B card messages
        card_msg_ids = {card['notice'], card['note']}
        for call in self.bot.edit_message_text.call_args_list + self.bot.edit_message_caption.call_args_list:
            self.assertNotIn(call.kwargs.get('message_id'), card_msg_ids, call)
        # Now that the card is confirmed withdrawn, ✏️ 修改 in 卡资料 IS allowed (and still never edits issued cards)
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        self.bot.edit_message_caption.reset_mock()
        upd, q = self.cb(f'yamcardmod:0:{token}', 5001)
        await group_sync.edit_archive_prompt(upd, self.ctx)
        self.assertTrue(self.bot.send_message.called)
        self.notices.clear()
        await self.call(group_sync.collect_card_info, '金额：15万内')
        self.assertIn('卡资料已更新', self.last())
        self.assertEqual((await self.archive())[0]['金额'], '15万内')
        for call in self.bot.edit_message_text.call_args_list + self.bot.edit_message_caption.call_args_list:
            self.assertNotIn(call.kwargs.get('message_id'), card_msg_ids, call)


for _n in dir(DailyCardInteractiveTests):
    if _n.startswith('test_') and not _n.startswith('test_v3_'):
        setattr(YamV3Tests, _n, None)



class PrivateArchiveTests(ArchiveAndQuickSelectTests):
    ADMIN = 100
    OTHER = 555

    def pm(self, text=None, uid=ADMIN, **kw):
        m = self.msg(text=text, uid=uid, **kw)
        return m, NS(effective_chat=NS(id=uid, type='private', title=None),
                     effective_user=NS(id=uid, is_bot=False), effective_message=m, message=m)

    async def pcall(self, text=None, uid=ADMIN, **kw):
        from src.handlers import basic
        from telegram.ext import ApplicationHandlerStop
        m, upd = self.pm(text, uid, **kw)
        try:
            await basic.private_menu(upd, self.ctx)
        except ApplicationHandlerStop:
            pass
        return m

    def pcb(self, data, uid=ADMIN, message_id=700):
        message = NS(message_id=message_id, text='menu', reply_markup=None,
                     reply_text=AsyncMock(side_effect=self.reply), from_user=NS(id=900))
        query = NS(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
        upd = NS(callback_query=query, effective_chat=NS(id=uid, type='private', title=None),
                 effective_user=NS(id=uid, is_bot=False), effective_message=message)
        return upd, query

    async def a_archive(self):
        async with self.sessions() as db:
            return await group_sync._load_archive(db, 900, -1)

    async def test_admin_private_lists_shared_archive_and_adds(self):
        await self.make_card()
        self.notices.clear()
        await self.pcall('卡资料')
        text, kb = self.notices[-1]
        self.assertIn('📚 卡资料', text)
        self.assertIn('张三', kb.inline_keyboard[0][0].text)
        self.assertEqual(kb.inline_keyboard[-1][0].text, '➕ 新增')
        upd, q = self.pcb('yamcardnew')
        await group_sync.new_card_entry(upd, self.ctx)
        self.assertIn('新增卡资料', q.edit_message_text.call_args.args[0])
        self.notices.clear()
        await self.pcall(CARD2)
        self.assertIn('还缺少：身份证照片', self.last())
        await self.pcall(None, photo=self.photo('PH2'))
        self.assertIn('已保存到卡资料', self.last())
        names = [x['姓名'] for x in await self.a_archive()]
        self.assertIn('李四', names)
        self.assertIn('张三', names)
        # A group sees it in 卡资料 and 排卡
        self.notices.clear()
        await self.call(group_sync.show_card_archive, '卡资料')
        labels = [b.text for row in self.notices[-1][1].inline_keyboard for b in row]
        self.assertTrue(any('李四' in l for l in labels), labels)
        self.notices.clear()
        await self.call(group_sync.start_collect_card, '排卡')
        labels = [b.text for row in self.notices[-1][1].inline_keyboard for b in row]
        self.assertTrue(any('李四' in l for l in labels), labels)
        # no card generated by private entry
        self.assertEqual(len(await self.cards()), 1)

    async def test_admin_private_detail_has_no_arrange_and_edit_delete(self):
        await self.make_card()
        upd, q = self.pcb('yamcardview:0')
        await group_sync.view_card_archive(upd, self.ctx)
        kb = q.edit_message_text.call_args.kwargs['reply_markup']
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertEqual(labels, ['✏️ 修改', '🗑 删除', '‹ 返回列表'])
        mod_cb = kb.inline_keyboard[0][0].callback_data
        del_cb = kb.inline_keyboard[1][0].callback_data
        token = mod_cb.split(':')[2]
        upd, q = self.pcb(f'yamcardarrnow:0:{token}')
        await group_sync.arrange_archive_now(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '请在排卡群操作')
        # edit
        self.bot.send_message.reset_mock()
        upd, q = self.pcb(mod_cb)
        await group_sync.edit_archive_prompt(upd, self.ctx)
        self.assertEqual(self.bot.send_message.call_args.kwargs['chat_id'], self.ADMIN)
        self.notices.clear()
        await self.pcall('金额：20万内')
        self.assertIn('卡资料已更新', self.last())
        self.assertEqual((await self.a_archive())[0]['金额'], '20万内')
        # delete with confirmation
        upd, q = self.pcb(del_cb)
        await group_sync.delete_archive_prompt(upd, self.ctx)
        self.assertIn('确认删除', q.edit_message_text.call_args.args[0])
        self.assertEqual(len(await self.a_archive()), 1)
        ok_cb = q.edit_message_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        upd, q = self.pcb(ok_cb)
        await group_sync.confirm_archive_delete(upd, self.ctx)
        self.assertEqual(await self.a_archive(), [])

    async def test_admin_private_edit_blocked_for_active_arranged_card(self):
        self.bot.send_photo = AsyncMock(return_value=NS(message_id=701))
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD + '\n金额：5万内')
        await self.call(group_sync.collect_card_info, None, photo=self.photo())
        cards = await self.cards()
        k, card = next(iter(cards.items()))
        oid = int(k.rsplit(':', 1)[1])
        upd, _ = self.cb(f"yamcardarr:{card['id']}:{oid}", message_id=card['notice'])
        upd.callback_query.edit_message_reply_markup = AsyncMock()
        await group_sync.arrange_card(upd, self.ctx)
        token = group_sync._archive_token((await self.a_archive())[0])
        self.bot.send_message.reset_mock()
        upd, q = self.pcb(f'yamcardmod:0:{token}')
        await group_sync.edit_archive_prompt(upd, self.ctx)
        self.assertIn('该卡在线中，请先下卡或撤卡后再修改', q.answer.call_args.args[0])
        self.assertFalse(self.bot.send_message.called)

    async def test_non_admin_private_denied_without_leaking(self):
        await self.make_card()
        self.notices.clear()
        await self.pcall('卡资料', uid=self.OTHER)
        self.assertEqual(self.last(), '仅限管理员操作')
        for text, kb in self.notices:
            self.assertNotIn('张三', text)
            self.assertIsNone(kb)
        token = group_sync._archive_token((await self.a_archive())[0])
        for data, handler in (('yamcardview:0', group_sync.view_card_archive),
                              ('yamcardnew', group_sync.new_card_entry),
                              ('yamcardlist', group_sync.show_archive_list),
                              (f'yamcarddel:0:{token}', group_sync.delete_archive_prompt),
                              (f'yamcarddelok:0:{token}', group_sync.confirm_archive_delete),
                              (f'yamcardmod:0:{token}', group_sync.edit_archive_prompt),
                              (f'yamcardarrnow:0:{token}', group_sync.arrange_archive_now)):
            upd, q = self.pcb(data, uid=self.OTHER)
            await handler(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '仅限管理员操作', data)
            self.assertFalse(q.edit_message_text.called, data)
        self.assertEqual(len(await self.a_archive()), 1)

    async def test_private_other_commands_and_groups_unchanged(self):
        from src.handlers import basic
        # z0 in private still goes to price query even for admin
        self.notices.clear()
        await self.pcall('帮助')
        self.assertTrue(self.notices, 'help should still answer in private')
        # B group still blocked
        m = self.msg(text='卡资料')
        await group_sync.show_card_archive(self.update(m, gid=-5126602361), self.ctx)
        self.assertEqual(self.last(), '当前群不支持此操作')
        # A group detail still shows 立即排卡
        await self.make_card()
        upd, q = self.cb('yamcardview:0')
        await group_sync.view_card_archive(upd, self.ctx)
        kb = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual(kb.inline_keyboard[0][0].text, '💳 立即排卡')


for _n in dir(CardCollectionTests):
    if _n.startswith('test_'):
        setattr(PrivateArchiveTests, _n, None)


class SpaceSeparatedAndPrivateListTests(PrivateArchiveTests):
    SAMPLE = '🎀1\n姓名 李见邦\n开户行 襄城胜利街支行\n卡号 6212261804007121126\n银行 中国工商银行\n5内'

    def test_space_separated_fields_parse(self):
        for text in (self.SAMPLE, self.SAMPLE.split('\n', 1)[1]):
            d = group_sync._parse_card_fields(text)
            self.assertEqual(d.get('姓名'), '李见邦')
            self.assertEqual(d.get('开户行'), '襄城胜利街支行')
            self.assertEqual(d.get('卡号'), '6212261804007121126')
            self.assertEqual(d.get('银行'), '中国工商银行')
        d = group_sync._parse_card_fields(CARD)
        self.assertEqual(d.get('银行'), '工商银行')
        self.assertEqual(d.get('姓名'), '张三')

    def test_short_nei_amount_normalized(self):
        for text, want in (('5内', '5万内'), ('10内', '10万内'), ('3.5内', '3.5万内'),
                           ('5万内', '5万内'), ('金额 5万内', '5万内'), ('金额：10万内', '10万内'),
                           (self.SAMPLE, '5万内')):
            self.assertEqual(group_sync._parse_amount(text), want, text)
        self.assertIsNone(group_sync._parse_amount('🎀1'))
        self.assertIsNone(group_sync._parse_amount('卡号 6212261804007121126'))

    async def test_private_add_accepts_screenshot_format(self):
        upd, q = self.pcb('yamcardnew')
        await group_sync.new_card_entry(upd, self.ctx)
        self.notices.clear()
        await self.pcall(self.SAMPLE)
        self.assertIn('还缺少：身份证照片', self.last())
        self.assertNotIn('姓名', self.last())
        await self.pcall(None, photo=self.photo('PHLJ'))
        self.assertIn('已保存到卡资料', self.last())
        items = await self.a_archive()
        item = next(x for x in items if x['姓名'] == '李见邦')
        self.assertEqual(item['银行'], '中国工商银行')
        self.assertEqual(item['金额'], '5万内')

    async def test_private_archive_reads_production_layout(self):
        # Production layout: bot 900, A group -1 paired with B -2, archive key card_archive:<A>.
        async with self.sessions() as db:
            await group_sync._write(db, 'group_sync:900:card_archive:-1', [
                {'姓名': '杨麒麟', '银行': '工商银行', '卡号': '6217211804027637184', '开户行': '支行',
                 '金额': '10万内', 'photo_file_id': 'PH1', 'photo_type': 'photo', 'ts': 2},
                {'姓名': '张自尧', '银行': '湖北农村信用社', '卡号': '6217211804027638405', '开户行': '支行',
                 '金额': '5万内', 'photo_file_id': 'PH2', 'photo_type': 'photo', 'ts': 1},
            ])
            await db.commit()
            self.assertEqual(await group_sync._resolve_a_group_id(db, 900), -1)
        self.notices.clear()
        await self.pcall('卡资料')
        text, kb = self.notices[-1]
        self.assertIn('共 2 条', text)
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertEqual(labels, ['1. 杨麒麟（工行）', '2. 张自尧（湖北农信）', '➕ 新增', '收起'])


for _n in dir(PrivateArchiveTests):
    if _n.startswith('test_'):
        setattr(SpaceSeparatedAndPrivateListTests, _n, None)


class RemarkTagTests(PrivateArchiveTests):
    SAMPLE = '🎀1\n姓名 李见邦\n开户行 襄城胜利街支行\n卡号 6212261804007121126\n银行 中国工商银行\n5内'

    async def _make_tagged(self):
        self.bot.send_photo = AsyncMock(side_effect=lambda **kw: NS(message_id=700 + self.seq))
        self.bot.send_message = AsyncMock(side_effect=lambda **kw: NS(message_id=800 + self.seq))
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, self.SAMPLE)
        self.bot.send_photo.reset_mock()
        await self.call(group_sync.collect_card_info, None, photo=self.photo('PHL'))
        cards = await self.cards()
        k = max(cards, key=lambda k: int(k.rsplit(':', 1)[1]))
        return int(k.rsplit(':', 1)[1]), cards[k]

    def _card(self, cards, oid):
        return cards[[k for k in cards if k.endswith(f':{oid}')][0]]

    async def test_tag_line_saved_as_remark_and_shown_on_buttons(self):
        oid, card = await self._make_tagged()
        data = card['data']
        self.assertEqual(data['金额'], '5万内')
        self.assertEqual(data['备注'], '🎀1')
        self.assertEqual(data['姓名'], '李见邦')
        cards_sent = [(t, k) for t, k in self.notices if t.startswith('姓名：')]
        self.assertTrue(cards_sent, self.notices)
        body, kb = cards_sent[-1]
        self.assertNotIn('🎀1', body)
        self.assertEqual(kb.inline_keyboard[0][0].text, '💳 立即排卡')
        arch = next(x for x in await self.archive() if x['姓名'] == '李见邦')
        self.assertEqual(arch['备注'], '🎀1')
        self.assertEqual(arch['金额'], '5万内')
        self.assertIn('备注：🎀1', group_sync._identity_detail_text(arch))
        self.bot.send_photo.reset_mock()
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamcardarr:{card['id']}:{oid}", message_id=card['notice'])
        upd.callback_query.edit_message_reply_markup = AsyncMock()
        await group_sync.arrange_card(upd, self.ctx)
        b_calls = self.bot.send_photo.call_args_list + self.bot.send_message.call_args_list
        b = [c.kwargs for c in b_calls if c.kwargs.get('chat_id') == -2][-1]
        self.assertEqual(b['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 5万内 🎀1')
        self.assertNotIn('🎀1', b.get('caption') or b.get('text') or '')
        card = self._card(await self.cards(), oid)
        self.bot.edit_message_reply_markup.reset_mock()
        upd, q = self.cb(f"yamcardpriook:{card['id']}:{oid}", message_id=card['notice'])
        await group_sync.master_priority_confirm(upd, self.ctx)
        card = self._card(await self.cards(), oid)
        self.assertEqual(card['data'].get('备注'), '🎀1')
        mk = [c.kwargs['reply_markup'] for c in self.bot.edit_message_reply_markup.call_args_list
              if c.kwargs.get('message_id') == card['notice']]
        self.assertTrue(mk)
        self.assertEqual(mk[-1].inline_keyboard[0][0].text, '⚪ 已排卡 · 🌟5万内 🎀1')
        upd, q = self.cb(f"yamcardrmk:{card['id']}:{oid}", message_id=card['notice'])
        await group_sync.master_remark_edit(upd, self.ctx)
        await self.call(group_sync.collect_card_info, '8万内')
        card = self._card(await self.cards(), oid)
        self.assertEqual(card['data'].get('备注'), '🎀1')
        self.assertEqual(card['data'].get('金额'), '8万内')
        self.assertEqual(group_sync._remark_label(card['data']), '⚪ 已排卡')

    async def test_private_archive_add_keeps_tag_remark(self):
        upd, q = self.pcb('yamcardnew')
        await group_sync.new_card_entry(upd, self.ctx)
        await self.pcall(self.SAMPLE)
        await self.pcall(None, photo=self.photo('PHLJ'))
        arch = next(x for x in await self.a_archive() if x['姓名'] == '李见邦')
        self.assertEqual(arch['备注'], '🎀1')
        self.assertEqual(arch['金额'], '5万内')

    async def test_plain_card_remark_unchanged(self):
        self.assertEqual(group_sync._remark_label({'金额': '5万内'}), '⚪ 已排卡')
        self.assertEqual(group_sync._remark_label({'金额': '5万内', '优先': True}), '⚪ 已排卡')
        self.assertEqual(group_sync._extra_remark_lines(CARD + '\n金额：5万内'), [])


for _n in dir(YamV3Tests):
    if _n.startswith('test_'):
        setattr(RemarkTagTests, _n, None)


class DailyListNameBankAmountTests(unittest.TestCase):
    def test_daily_rows_show_name_bank_amount(self):
        items = [
            {'original': 1, 'ts': 1, 'withdrawn': False, 'data': {'姓名': '张三', '银行': '工商银行', '金额': '5万内'}},
            {'original': 2, 'ts': 2, 'withdrawn': False, 'pending_withdraw': True,
             'data': {'姓名': '李四', '银行': '', '开户行': '建设银行深圳支行', '金额': '3万内'}},
            {'original': 3, 'ts': 3, 'withdrawn': False, 'data': {'姓名': '王五', '银行': '农业银行', '金额': '', '优先': True}},
            {'original': 4, 'ts': 4, 'withdrawn': True, 'data': {'姓名': '赵六', '银行': '中国银行', '金额': '8万内'}},
        ]
        text = group_sync._arranged_today_text(None, None, items)
        self.assertEqual(text.splitlines()[0], '<b>当日排卡</b>')
        self.assertIn('⚪  王五  ｜  农行  ｜  ★ 优先', text)
        self.assertIn('⚪  张三  ｜  工行  ｜  5万内', text)
        self.assertIn('⚪  李四  ｜  建行  ｜  3万内（撤卡待确认）', text)
        self.assertIn('\n<b>已下卡</b>\n', text)
        self.assertIn('🔴  赵六  ｜  中行  ｜  8万内', text)
        kb = group_sync._day_list_keyboard('a' * 24, items)
        self.assertEqual([[b.text for b in r] for r in kb.inline_keyboard], [
            
            ['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🔔 撤卡进度', '🆕 继续排卡'], ['收起'],
        ])
        joined = text + ''.join(r[0].text for r in kb.inline_keyboard)
        for bad in ('卡号', '开户行', '6222'):
            self.assertNotIn(bad, joined)


class HtmlTypographyEscapeTests(unittest.TestCase):
    """Dynamic fields with < > & must be escaped for parse_mode=HTML."""

    def test_special_characters_are_escaped_in_polished_texts(self):
        item = {
            '姓名': '张<三>&',
            '银行': '工商>银行',
            '卡号': '6222<01>&',
            '开户行': '北京&分行',
            '金额': '5<万内',
            '备注': '🎀1 <b>&',
            'photo_file_id': 'p',
        }
        detail = group_sync._identity_detail_text(item)
        summary = group_sync._identity_summary_text(item)
        for text in (detail, summary):
            self.assertNotIn('<三>', text)
            self.assertNotIn('<b>&', text)
            self.assertIn('&lt;', text)
            self.assertIn('&gt;', text)
            self.assertIn('&amp;', text)
        self.assertIn('<b>📚 卡资料详情</b>', detail)
        self.assertIn('6222&lt;01&gt;&amp;', detail)

        items = [{
            'original': 1, 'ts': 1, 'withdrawn': False,
            'data': {'姓名': '张<三>&', '银行': '工商>银行', '金额': '5<万内'},
        }]
        day = group_sync._arranged_today_text(None, None, items)
        self.assertIn('<b>当日排卡</b>', day)
        self.assertIn('张&lt;三&gt;&amp;', day)
        self.assertNotIn('张<三>', day)

        relay = group_sync._relay_text('山西 20000')
        escaped = group_sync._h('<b>&')
        self.assertEqual(relay, '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(escaped, '&lt;b&gt;&amp;')

    def test_card_body_stays_plain_four_lines(self):
        body = group_sync._card_text({'姓名': '张<三>', '银行': '工商银行', '卡号': '6222021234567890123', '开户行': '北京分行'})
        self.assertEqual(body.splitlines(), [
            '姓名：张<三>',
            '银行：工商银行',
            '卡号：6222021234567890123',
            '开户行：北京分行',
        ])
        self.assertNotIn('<b>', body)


class ResendAndMultiCopyRelayTests(WithdrawRemarkTests):
    def _next_b_ids(self, start=910):
        seq = {'n': start}

        def _send(**kw):
            seq['n'] += 1
            return NS(message_id=seq['n'])
        self.bot.send_photo = AsyncMock(side_effect=_send)
        self.bot.send_document = AsyncMock(side_effect=_send)
        self.bot.send_message = AsyncMock(side_effect=_send)

    async def _mapping(self, gid, mid):
        async with self.sessions() as db:
            return await group_sync._read(db, group_sync._key(900, 'msg', gid, mid))

    async def test_resend_prompt_cancel_and_confirm_keeps_body(self):
        original_id, card = await self._arranged_card()
        rows = [[b.text for b in row] for row in group_sync._card_keyboard(
            card['id'], original_id, arranged=True, data=card['data']).inline_keyboard]
        self.assertEqual(rows, [['⚪ 已排卡 · 5万内']])
        day_rows = [[b.text for b in row] for row in group_sync._day_list_keyboard(
            card['id'], [{'original': original_id, 'withdrawn': False, 'data': card['data']}], 0).inline_keyboard]
        self.assertEqual(day_rows, [['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🆕 继续排卡', '收起']])

        upd, q = self.cb(f"yamcardresend:{card['id']}:{original_id}", card['notice'])
        await group_sync.resend_card_prompt(upd, self.ctx)
        kb = q.edit_message_reply_markup.call_args.kwargs['reply_markup']
        self.assertEqual([[b.text for b in row] for row in kb.inline_keyboard],
                         [['✅ 确认重发', '取消']])
        q.edit_message_text.assert_not_called()
        q.edit_message_caption.assert_not_called()

        upd, q = self.cb(f"yamcardresendno:{card['id']}:{original_id}", card['notice'])
        await group_sync.cancel_resend_card(upd, self.ctx)
        restored = [[b.text for b in row] for row in
                    q.edit_message_reply_markup.call_args.kwargs['reply_markup'].inline_keyboard]
        self.assertEqual(restored, [['⚪ 已排卡 · 5万内']])
        self.assertEqual(q.answer.call_args.args[0], '已取消')
        q.edit_message_text.assert_not_called()
        q.edit_message_caption.assert_not_called()

        old_note = card['note']
        self._next_b_ids()
        upd, q = self.cb(f"yamcardresendok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_resend_card(upd, self.ctx)
        self.assertIn('已重发', q.answer.call_args.args[0])
        q.edit_message_text.assert_not_called()
        q.edit_message_caption.assert_not_called()
        sent = self.bot.send_photo.call_args.kwargs
        self.assertEqual(sent['chat_id'], -2)
        self.assertEqual(sent['caption'].splitlines(), [
            '姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        _, card = await self.card_record()
        self.assertNotEqual(card['note'], old_note)
        self.assertEqual(card['notes'], [old_note, card['note']])
        self.assertEqual((await self._mapping(-2, old_note))['message'], original_id)
        self.assertEqual((await self._mapping(-2, card['note']))['message'], original_id)
        self.assertEqual((await self._mapping(-1, original_id))['message'], card['note'])

    async def test_replies_under_old_and_new_b_copies_both_relay(self):
        original_id, card = await self._arranged_card()
        old_note = card['note']
        self._next_b_ids()
        upd, q = self.cb(f"yamcardresendok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_resend_card(upd, self.ctx)
        _, card = await self.card_record()
        new_note = card['note']
        self.bot.send_message.reset_mock()
        await self._b_reply_on('山西 20000', old_note)
        await self._b_reply_on('南京 2.5万', new_note)
        relays = [c.kwargs for c in self.bot.send_message.call_args_list
                  if str(c.kwargs.get('text', '')).startswith('<b>派单通知</b>\n\n')]
        self.assertEqual([r['text'] for r in relays],
                         ['<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>', '<b>派单通知</b>\n\n地区：南京\n金额：<b>2.5万</b>'])
        self.assertTrue(all(r['chat_id'] == -1 and r['reply_to_message_id'] == card['notice'] for r in relays))

    async def _b_reply_on(self, text, reply_id):
        m = self.msg(text=text, reply=NS(message_id=reply_id))
        await group_sync.collect_card_info(self.update(m, gid=-2), self.ctx)
        return m

    async def test_amount_priority_and_withdraw_refresh_all_b_copies(self):
        original_id, card = await self._arranged_card()
        old_note = card['note']
        self._next_b_ids()
        upd, q = self.cb(f"yamcardresendok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_resend_card(upd, self.ctx)
        _, card = await self.card_record()
        new_note = card['note']

        async def fail_old(**kw):
            if kw.get('message_id') == old_note:
                raise group_sync.TelegramError('message to edit not found')
            return True
        self.bot.edit_message_reply_markup = AsyncMock(side_effect=fail_old)

        async with self.sessions() as db:
            _, stored = await self.card_record()
            await group_sync._set_card_remark(db, self.ctx, 900, -1, original_id, stored, '8万内')
        edited = [c.kwargs['message_id'] for c in self.bot.edit_message_reply_markup.call_args_list
                  if c.kwargs.get('chat_id') == -2]
        self.assertIn(old_note, edited)
        self.assertIn(new_note, edited)

        self.bot.edit_message_reply_markup.reset_mock()
        upd, q = self.cb(f"yamcardpriook:{card['id']}:{original_id}", card['notice'])
        await group_sync.master_priority_confirm(upd, self.ctx)
        edited = [c.kwargs['message_id'] for c in self.bot.edit_message_reply_markup.call_args_list
                  if c.kwargs.get('chat_id') == -2]
        self.assertIn(new_note, edited)
        labels = [c.kwargs['reply_markup'].inline_keyboard[0][0].text
                  for c in self.bot.edit_message_reply_markup.call_args_list
                  if c.kwargs.get('chat_id') == -2 and c.kwargs.get('message_id') == new_note]
        self.assertTrue(any('🌟' in (t or '') for t in labels), labels)

        self.bot.edit_message_reply_markup.reset_mock()
        self.bot.send_message = AsyncMock(return_value=NS(message_id=980))
        upd, q = self.cb(f"yampausereq:{card['id']}:{original_id}", card['notice'])
        await group_sync.request_pause_button(upd, self.ctx)
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        await self._b_confirm_pending()
        edited = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list
                  if c.kwargs.get('chat_id') == -2]
        ids = [e['message_id'] for e in edited]
        self.assertIn(new_note, ids)
        new_labels = [e['reply_markup'].inline_keyboard[0][0].text for e in edited if e['message_id'] == new_note]
        self.assertTrue(any((t or '').startswith('🔴 已撤卡') for t in new_labels), new_labels)

    async def test_withdrawn_card_cannot_resend(self):
        original_id, card = await self._arranged_card()
        await self._request_and_confirm(original_id, card)
        self.bot.send_photo.reset_mock()
        upd, q = self.cb(f"yamcardresend:{card['id']}:{original_id}", card['notice'])
        await group_sync.resend_card_prompt(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '该卡已撤卡')
        self.assertTrue(q.answer.call_args.kwargs.get('show_alert'))
        upd, q = self.cb(f"yamcardresendok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_resend_card(upd, self.ctx)
        self.assertIn('该卡已撤卡', q.answer.call_args.args[0])
        self.bot.send_photo.assert_not_called()


class DailyResendTests(ResendAndMultiCopyRelayTests):
    async def _day_list(self):
        self.notices.clear()
        await self.call(group_sync.show_arranged_today, '当日排卡')
        return self.notices[-1]

    async def test_daily_list_shows_resend_only_for_active_cards(self):
        original_id, card = await self._arranged_card()
        text, kb = await self._day_list()
        self.assertEqual([b.text for b in kb.inline_keyboard[0]],
                         ['🌟 优先派单', '✏️ 修改额度'])

        upd, q = self.cb(f"yampausereq:{card['id']}:{original_id}", card['notice'])
        await group_sync.request_pause_button(upd, self.ctx)
        upd, q = self.cb(f"yamcardwdok:{card['id']}:{original_id}", card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        text, kb = await self._day_list()
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertNotIn('重发', labels)

        await self._b_confirm_pending()
        text, kb = await self._day_list()
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertNotIn('📩 重新发送', labels)
        self.assertIn('🔴  张三  ｜  工行  ｜  5万内', text)

    async def test_daily_resend_confirm_cancel_and_mappings(self):
        original_id, card = await self._arranged_card()
        old_note = card['note']
        text, kb = await self._day_list()
        async with self.sessions() as db:
            ids = await group_sync._read(db, group_sync._day_lists_key(900, -1))
        day_id = ids[-1]['id']

        upd, q = self.cb(f"yamdayresend:{card['id']}:{original_id}", day_id)
        await group_sync.day_resend_prompt(upd, self.ctx)
        shown = q.edit_message_text.call_args.kwargs.get('text') or q.edit_message_text.call_args.args[0]
        self.assertIn('确认重新发送', shown)
        self.assertIn('张三', shown)
        confirm_kb = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.text for b in confirm_kb.inline_keyboard[0]], ['确认发送', '‹ 返回'])

        self.bot.send_photo.reset_mock()
        upd, q = self.cb(f"yamdayresendno:{card['id']}:{original_id}", day_id)
        await group_sync.cancel_day_resend(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已取消')
        self.bot.send_photo.assert_not_called()
        restored = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.text for b in restored.inline_keyboard[0]],
                         ['🌟 优先派单', '✏️ 修改额度'])

        self._next_b_ids(930)
        upd, q = self.cb(f"yamdayresendok:{card['id']}:{original_id}", day_id)
        await group_sync.confirm_day_resend(upd, self.ctx)
        self.assertIn('已重新发送', q.answer.call_args.args[0])
        sent = self.bot.send_photo.call_args.kwargs
        self.assertEqual(sent['chat_id'], -2)
        self.assertEqual(sent['caption'].splitlines(), [
            '姓名：张三', '银行：工商银行', '卡号：6222021234567890123', '开户行：北京分行'])
        restored = q.edit_message_text.call_args.kwargs['reply_markup']
        self.assertEqual([b.text for b in restored.inline_keyboard[0]],
                         ['🌟 优先派单', '✏️ 修改额度'])
        _, card = await self.card_record()
        self.assertNotEqual(card['note'], old_note)
        self.assertEqual(card['notes'], [old_note, card['note']])
        self.assertEqual((await self._mapping(-2, old_note))['message'], original_id)
        self.assertEqual((await self._mapping(-2, card['note']))['message'], original_id)
        self.assertEqual((await self._mapping(-1, original_id))['message'], card['note'])

    async def test_daily_resend_blocked_in_b_group(self):
        original_id, card = await self._arranged_card()
        upd, q = self.cb(f"yamdayresend:{card['id']}:{original_id}", card['notice'], gid=-5126602361)
        await group_sync.day_resend_prompt(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作')


class UnifiedCardActionsTests(DailyResendTests):
    NOTICE = '📢 排卡通知\n\n已发出卡信息，请等待派单'

    def _arrange_notices(self):
        return [c.kwargs for c in self.bot.send_message.call_args_list
                if c.kwargs.get('text') == self.NOTICE]

    async def _day_id(self):
        async with self.sessions() as db:
            ids = await group_sync._read(db, group_sync._day_lists_key(900, -1))
        return ids[-1]['id']

    @staticmethod
    def _rows(markup):
        return [[b.text for b in row] for row in markup.inline_keyboard]

    async def test_arranged_master_card_has_single_remark_row(self):
        original_id, card = await self._arranged_card()
        kb = group_sync._card_keyboard(card['id'], original_id, arranged=True, data=card['data'])
        self.assertEqual(self._rows(kb), [['⚪ 已排卡 · 5万内']])
        kb = group_sync._card_keyboard(card['id'], original_id, arranged=True,
                                       data=dict(card['data'], 优先=True))
        self.assertEqual(self._rows(kb), [['⚪ 已排卡 · 🌟5万内']])
        kb = group_sync._card_keyboard(card['id'], original_id, arranged=True,
                                       data=dict(card['data'], 备注='🎀1'))
        self.assertEqual(self._rows(kb), [['⚪ 已排卡 · 5万内 🎀1']])
        kb = group_sync._card_keyboard(card['id'], original_id, arranged=True, data=card['data'], withdrawn=True)
        self.assertEqual(self._rows(kb), [['🔴 已撤卡']])
        # Unarranged cards keep 排卡 / 仅录入.
        kb = group_sync._card_keyboard(card['id'], original_id, arranged=False, data=card['data'])
        self.assertEqual(self._rows(kb), [['💳 立即排卡'], ['📑 仅录入', '🗑 作废重录']])

    async def test_arrange_from_card_sends_notice_under_master_card(self):
        self.media_msg_setup()
        await self.gen()
        key, card = await self.card_record()
        original_id = int(key.rsplit(':', 1)[1])
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        notices = self._arrange_notices()
        self.assertEqual(len(notices), 0, self.bot.send_message.call_args_list)
        self.assertEqual(q.answer.call_args.args[0], '已排卡，等待派单')
        # Mappings unchanged: A original -> B copy, B copy -> A original.
        _, card = await self.card_record()
        self.assertEqual((await self._mapping(-1, original_id))['message'], card['note'])
        self.assertEqual((await self._mapping(-2, card['note']))['message'], original_id)

    async def test_arrange_from_archive_immediate_arrange_sends_notice(self):
        self.media_msg_setup()
        await self.gen()
        key, card = await self.card_record()
        upd, q = self.cb(f"yamcardonly:{card['id']}:{int(key.rsplit(':', 1)[1])}", card['notice'])
        await group_sync.record_card_only(upd, self.ctx)
        # 卡资料 -> 💳 立即排卡 -> 确认排卡 generates a new master card.
        upd, q = self.cb('yamcardview:0', 5001, media=False)
        await group_sync.view_card_archive(upd, self.ctx)
        arr_cb = q.edit_message_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        self.assertTrue(arr_cb.startswith('yamcardarrnow:'))
        upd, q = self.cb(arr_cb, 5001, media=False)
        await group_sync.arrange_archive_now(upd, self.ctx)
        self.bot.send_message.reset_mock()
        upd, q = self.cb('yamcardok:0', 5001, media=False)
        await group_sync.confirm_saved_identity(upd, self.ctx)
        key, new_card = await self.card_record()
        # One confirmation arranges directly.
        self.assertTrue(new_card.get('arranged'))
        notices = self._arrange_notices()
        self.assertEqual(len(notices), 0, self.bot.send_message.call_args_list)
        _, new_card = await self.card_record()
        self.assertTrue(new_card.get('arranged'))

    async def test_arrange_notice_not_sent_when_b_sync_fails(self):
        self.media_msg_setup()
        await self.gen()
        key, card = await self.card_record()
        original_id = int(key.rsplit(':', 1)[1])
        self.bot.send_photo = AsyncMock(side_effect=RuntimeError('fail'))
        self.bot.send_document = AsyncMock(side_effect=RuntimeError('fail'))

        async def fail_b(**kw):
            if kw.get('chat_id') == -2:
                raise group_sync.TelegramError('fail')
            return NS(message_id=803)
        self.bot.send_message = AsyncMock(side_effect=fail_b)
        upd, q = self.cb(f"yamcardarr:{card['id']}:{original_id}", card['notice'])
        await group_sync.arrange_card(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '排卡发送失败，请稍后重试')
        self.assertEqual(self._arrange_notices(), [])
        _, card = await self.card_record()
        self.assertFalse(card.get('arranged'))

    async def test_daily_list_compact_buttons_and_cancel_priority_round_trip(self):
        original_id, card = await self._arranged_card()
        async with self.sessions() as db:
            stored = await group_sync._read(db, group_sync._key(900, 'card', -1, original_id))
            stored['data'] = dict(stored['data'], 备注='🎀1')
            await group_sync._write(db, group_sync._key(900, 'card', -1, original_id), stored)
            await db.commit()
        text, kb = await self._day_list()
        self.assertEqual(self._rows(kb), [['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🆕 继续排卡', '收起']])
        day_id = await self._day_id()
        pid = card['id']

        def last_a_b():
            edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
            a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
            b = [e for e in edits if e['chat_id'] == -2 and e['message_id'] == card['note']]
            return a, b

        # 优先 -> confirm
        upd, q = self.cb(f"yamdayprio:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_priority(upd, self.ctx)
        upd, q = self.cb(f"yamdaypriook:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_priority_confirm(upd, self.ctx)
        a, b = last_a_b()
        self.assertEqual(self._rows(a[-1]['reply_markup']), [['⚪ 已排卡 · 🌟5万内 🎀1']])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 🌟5万内 🎀1')
        restored_text = q.edit_message_text.call_args.kwargs.get('text') or q.edit_message_text.call_args.args[0]
        self.assertEqual(self._rows(q.edit_message_text.call_args.kwargs['reply_markup']),
                         [['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🆕 继续排卡', '收起']])
        text, kb = await self._day_list()
        self.assertEqual(self._rows(kb), [['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🆕 继续排卡', '收起']])

        # 取消优先 -> prompt -> 取消 keeps priority
        upd, q = self.cb(f"yamdayunprio:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_unpriority_prompt(upd, self.ctx)
        shown = q.edit_message_text.call_args.kwargs.get('text') or q.edit_message_text.call_args.args[0]
        self.assertIn('确认取消', shown)
        self.assertEqual(self._rows(q.edit_message_text.call_args.kwargs['reply_markup']), [['确认取消', '‹ 返回']])
        upd, q = self.cb(f"yamdayunpriono:{pid}:{original_id}", day_id, media=False)
        await group_sync.cancel_day_unpriority(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已取消')
        _, stored = await self.card_record()
        self.assertTrue(stored['data'].get('优先'))

        # 取消优先 -> confirm
        upd, q = self.cb(f"yamdayunpriook:{pid}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_unpriority(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已取消优先')
        a, b = last_a_b()
        self.assertEqual(self._rows(a[-1]['reply_markup']), [['⚪ 已排卡 · 5万内 🎀1']])
        self.assertEqual(b[-1]['reply_markup'].inline_keyboard[0][0].text, '⚪ 已排卡 · 5万内 🎀1')
        restored_text = q.edit_message_text.call_args.kwargs.get('text') or q.edit_message_text.call_args.args[0]
        self.assertEqual(self._rows(q.edit_message_text.call_args.kwargs['reply_markup']),
                         [['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🆕 继续排卡', '收起']])
        _, stored = await self.card_record()
        self.assertFalse(stored['data'].get('优先'))
        self.assertEqual(stored['data'].get('备注'), '🎀1')
        self.assertEqual(stored['data'].get('金额'), '5万内')
        self.bot.edit_message_caption.assert_not_called()

    async def test_cancel_priority_updates_all_b_copies(self):
        original_id, card = await self._arranged_card()
        old_note = card['note']
        self._next_b_ids(940)
        await self._day_list()
        day_id = await self._day_id()
        pid = card['id']
        upd, q = self.cb(f"yamdayresendok:{pid}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_resend(upd, self.ctx)
        _, card = await self.card_record()
        new_note = card['note']
        self.assertNotEqual(new_note, old_note)
        upd, q = self.cb(f"yamdaypriook:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_priority_confirm(upd, self.ctx)
        self.bot.edit_message_reply_markup.reset_mock()
        upd, q = self.cb(f"yamdayunpriook:{pid}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_unpriority(upd, self.ctx)
        edits = {c.kwargs['message_id']: c.kwargs['reply_markup'].inline_keyboard[0][0].text
                 for c in self.bot.edit_message_reply_markup.call_args_list if c.kwargs['chat_id'] == -2}
        self.assertEqual(edits.get(old_note), '⚪ 已排卡 · 5万内')
        self.assertEqual(edits.get(new_note), '⚪ 已排卡 · 5万内')

    async def test_daily_resend_relays_from_old_and_new_copies(self):
        original_id, card = await self._arranged_card()
        old_note = card['note']
        await self._day_list()
        day_id = await self._day_id()
        self._next_b_ids(950)
        upd, q = self.cb(f"yamdayresendok:{card['id']}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_resend(upd, self.ctx)
        _, card = await self.card_record()
        for note in (old_note, card['note']):
            self.bot.send_message.reset_mock()
            m = self.msg(text='山西 20000')
            m.reply_to_message = NS(message_id=note)
            await group_sync.relay_b_card_reply(self.update(m, gid=-2), self.ctx)
            sent = [c.kwargs for c in self.bot.send_message.call_args_list if c.kwargs.get('chat_id') == -1]
            self.assertEqual(len(sent), 1, (note, sent))
            self.assertEqual(sent[0]['text'], '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
            self.assertEqual(sent[0]['reply_to_message_id'], card['notice'])

    async def test_new_day_callbacks_blocked_in_b_group(self):
        original_id, card = await self._arranged_card()
        for prefix, handler in (
            ('yamdayunprio', group_sync.day_unpriority_prompt),
            ('yamdayunpriook', group_sync.confirm_day_unpriority),
            ('yamdayunpriono', group_sync.cancel_day_unpriority),
            ('yamdayprio', group_sync.day_priority),
            ('yamdaynote', group_sync.edit_day_remark),
            ('yamdayresend', group_sync.day_resend_prompt),
            ('yamdayresendok', group_sync.confirm_day_resend),
            ('yamdaywd', group_sync.day_withdraw_prompt),
        ):
            upd, q = self.cb(f"{prefix}:{card['id']}:{original_id}", card['notice'], gid=-5126602361)
            await handler(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作', prefix)


class DayPanelAndPresetTests(UnifiedCardActionsTests):
    @staticmethod
    def _kw(q):
        c = q.edit_message_text.call_args
        kw = dict(c.kwargs)
        if c.args:
            kw['text'] = c.args[0]
        return kw

    def _rows_of(self, q):
        return self._rows(self._kw(q)['reply_markup'])

    async def _open(self, card, original_id, day_id):
        upd, q = self.cb(f"yamdaycard:{card['id']}:{original_id}", day_id, media=False)
        await group_sync.open_day_card(upd, self.ctx)
        return q

    async def _set_remark(self, original_id, **fields):
        async with self.sessions() as db:
            key = group_sync._key(900, 'card', -1, original_id)
            stored = await group_sync._read(db, key)
            stored['data'] = dict(stored['data'], **fields)
            await group_sync._write(db, key, stored)
            await db.commit()

    def _ab_labels(self, card):
        edits = [c.kwargs for c in self.bot.edit_message_reply_markup.call_args_list]
        a = [e for e in edits if e['chat_id'] == -1 and e['message_id'] == card['notice']]
        b = [e['reply_markup'].inline_keyboard[0][0].text for e in edits if e['chat_id'] == -2]
        return (a[-1]['reply_markup'].inline_keyboard[0][0].text if a else None), b

    async def test_t28_list_rows_and_panel(self):
        z_id, z_card = await DailyCardInteractiveTests._arrange_named(self, '张自尧', '5万内')
        y_id, y_card = await DailyCardInteractiveTests._arrange_named(self, '杨麒麟', '10万内')
        p_id, p_card = await DailyCardInteractiveTests._arrange_named(self, '李四', '3万内')
        await self._set_remark(z_id, 优先=True)
        self.bot.send_message = AsyncMock(return_value=NS(message_id=991))
        upd, q = self.cb(f"yamcardwdok:{p_card['id']}:{p_id}", p_card['notice'])
        await group_sync.confirm_withdraw_card(upd, self.ctx)
        text, kb = await self._day_list()
        self.assertEqual(self._rows(kb), [
            
            ['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🔔 撤卡进度', '🆕 继续排卡'], ['收起'],
        ])
        self.assertIn('⚪  李四  ｜  工行  ｜  3万内（撤卡待确认）', text)
        self.assertIn('⚪  张自尧  ｜  工行  ｜  ★ 5万内', text)
        self.assertIn('⚪  杨麒麟  ｜  工行  ｜  10万内', text)
        self.assertTrue(text.startswith('<b>当日排卡</b>'))
        day_id = await self._day_id()

        q = await self._open(z_card, z_id, day_id)
        kw = self._kw(q)
        self.assertEqual(kw['text'], '<b>张自尧 · 工商银行</b>\n\n<blockquote>⌛ 排卡中 · 5万内 · 🌟优先</blockquote>')
        self.assertEqual(self._rows_of(q), [['🌟 取消优先', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])
        q = await self._open(y_card, y_id, day_id)
        self.assertEqual(self._kw(q)['text'], '<b>杨麒麟 · 工商银行</b>\n\n<blockquote>⌛ 排卡中 · 10万内</blockquote>')
        self.assertEqual(self._rows_of(q), [['🌟 优先派单', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])
        q = await self._open(p_card, p_id, day_id)
        self.assertIn('撤卡待确认', self._kw(q)['text'])
        self.assertEqual(self._rows_of(q), [['🔔 再次提醒', '返回']])

    async def test_t28_back_same_page_and_close_deletes(self):
        for n in range(1, 7):
            await DailyCardInteractiveTests._arrange_named(self, f'客户{n}')
        text, kb = await self._day_list()
        day_id = await self._day_id()
        pair_id = kb.inline_keyboard[0][0].callback_data.split(':')[1]
        upd, q = self.cb(f'yamdaypage:{pair_id}:1', day_id, media=False)
        await group_sync.day_page(upd, self.ctx)
        sixth = kb  # noqa
        async with self.sessions() as db:
            _, _, items = await group_sync._arranged_today(db, 900, -1)
        oid = items[5]['original']
        upd, q = self.cb(f'yamdaycard:{pair_id}:{oid}', day_id, media=False)
        await group_sync.open_day_card(upd, self.ctx)
        self.assertIn('<b>客户6 · 工商银行</b>', self._kw(q)['text'])
        upd, q = self.cb(f'yamdayback:{pair_id}', day_id, media=False)
        await group_sync.back_day_list(upd, self.ctx)
        kw = self._kw(q)
        self.assertIn('排卡中 <b>6</b>　｜　已派单 <b>0</b>', kw['text'])
        self.assertIn('⚪  客户6  ｜  工行  ｜  5万内', kw['text'])

        self.bot.delete_message = AsyncMock()
        upd, q = self.cb(f'yamdayclose:{pair_id}', day_id, media=False)
        await group_sync.close_day_list(upd, self.ctx)
        self.bot.delete_message.assert_awaited_once_with(chat_id=-1, message_id=day_id)
        q.answer.assert_awaited()
        async with self.sessions() as db:
            ids = group_sync._day_entries(await group_sync._read(db, group_sync._day_lists_key(900, -1)))
        self.assertNotIn(day_id, [e['id'] for e in ids])

    async def test_t28_amount_menu_preset_updates_all_copies_keeps_body(self):
        original_id, card = await self._arranged_card()
        await self._set_remark(original_id, 备注='🎀1', 优先=True)
        old_note = card['note']
        await self._day_list()
        day_id = await self._day_id()
        self._next_b_ids(940)
        upd, q = self.cb(f"yamdayresendok:{card['id']}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_resend(upd, self.ctx)
        _, card = await self.card_record()
        new_note = card['note']
        self.assertNotEqual(new_note, old_note)
        pid = card['id']

        await self._open(card, original_id, day_id)
        upd, q = self.cb(f"yamdayamt:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_amount_menu(upd, self.ctx)
        kw = self._kw(q)
        self.assertEqual(kw['text'], '<b>✏️ 修改额度</b>\n\n张三 · 工行 · 尾号 0123\n当前额度：5万内')
        self.assertEqual(self._rows_of(q), [['1万内', '3万内'], ['5万内', '10万内'], ['✏️ 自定义', '‹ 返回']])

        self.bot.edit_message_reply_markup.reset_mock()
        self.bot.edit_message_caption = AsyncMock()
        upd, q = self.cb(f"yamdayset:{pid}:{original_id}:3", day_id, media=False)
        await group_sync.day_amount_preset(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已改为 3万内')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '3万内')
        self.assertEqual(stored['data']['备注'], '🎀1')
        self.assertTrue(stored['data']['优先'])
        a, b = self._ab_labels(card)
        self.assertEqual(a, '⚪ 已排卡 · 🌟3万内 🎀1')
        edits = {c.kwargs['message_id']: c.kwargs['reply_markup'].inline_keyboard[0][0].text
                 for c in self.bot.edit_message_reply_markup.call_args_list if c.kwargs['chat_id'] == -2}
        self.assertEqual(edits.get(old_note), '⚪ 已排卡 · 🌟3万内 🎀1')
        self.assertEqual(edits.get(new_note), '⚪ 已排卡 · 🌟3万内 🎀1')
        self.bot.edit_message_caption.assert_not_called()
        kw = self._kw(q)
        self.assertEqual(kw['text'], '<b>张三 · 工商银行</b>\n\n<blockquote>⌛ 排卡中 · 🎀1 3万内 · 🌟优先</blockquote>')
        self.assertEqual(self._rows_of(q), [['🌟 取消优先', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])

    async def test_t28_amount_other_force_reply_and_back_clears_edit(self):
        from telegram import ForceReply
        original_id, card = await self._arranged_card()
        await self._day_list()
        day_id = await self._day_id()
        pid = card['id']
        await self._open(card, original_id, day_id)
        upd, q = self.cb(f"yamdayamt:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_amount_menu(upd, self.ctx)
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamdayset:{pid}:{original_id}:other", day_id, media=False)
        await group_sync.day_amount_preset(upd, self.ctx)
        sent = [c.kwargs for c in self.bot.send_message.call_args_list]
        self.assertTrue(any('新额度' in c.get('text', '')
                            for c in sent), sent)
        async with self.sessions() as db:
            edit = await group_sync._read(db, group_sync._day_note_key(900, -1, 100))
        self.assertEqual(edit['original'], original_id)

        # ‹ 返回 from the preset screen goes back to the card panel and clears the pending custom edit.
        upd, q = self.cb(f"yamdaypanel:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_amount_back(upd, self.ctx)
        self.assertEqual(self._rows_of(q), [['🌟 优先派单', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])
        async with self.sessions() as db:
            edit = await group_sync._read(db, group_sync._day_note_key(900, -1, 100))
        self.assertFalse(edit)

        # Custom input after 其他 updates the amount and returns the message to the card panel.
        upd, q = self.cb(f"yamdayamt:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_amount_menu(upd, self.ctx)
        upd, q = self.cb(f"yamdayset:{pid}:{original_id}:other", day_id, media=False)
        await group_sync.day_amount_preset(upd, self.ctx)
        self.bot.edit_message_text.reset_mock()
        await self.call(group_sync.collect_card_info, '8万内')
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '8万内')
        day = [c.kwargs for c in self.bot.edit_message_text.call_args_list if c.kwargs.get('message_id') == day_id]
        self.assertTrue(day)
        self.assertEqual(day[-1]['text'], '<b>张三 · 工商银行</b>\n\n<blockquote>⌛ 排卡中 · 8万内</blockquote>')

    async def test_t28_panel_priority_resend_withdraw_round_trip(self):
        original_id, card = await self._arranged_card()
        await self._day_list()
        day_id = await self._day_id()
        pid = card['id']
        await self._open(card, original_id, day_id)

        # 优先 -> light confirm on panel -> confirm returns to panel with 取消优先
        upd, q = self.cb(f"yamdayprio:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_priority(upd, self.ctx)
        self.assertIn('确认设为优先派单？', self._kw(q)['text'])
        self.assertEqual(self._rows_of(q), [['确认优先', '‹ 返回']])
        upd, q = self.cb(f"yamdaypriook:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_priority_confirm(upd, self.ctx)
        self.assertEqual(self._rows_of(q), [['🌟 取消优先', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])
        _, stored = await self.card_record()
        self.assertTrue(stored['data']['优先'])

        # 取消优先 -> cancel keeps priority and panel
        upd, q = self.cb(f"yamdayunprio:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_unpriority_prompt(upd, self.ctx)
        self.assertIn('确认取消优先派单？', self._kw(q)['text'])
        upd, q = self.cb(f"yamdayunpriono:{pid}:{original_id}", day_id, media=False)
        await group_sync.cancel_day_unpriority(upd, self.ctx)
        self.assertEqual(self._rows_of(q)[0], ['🌟 取消优先', '✏️ 修改额度'])
        # 取消优先 -> confirm
        upd, q = self.cb(f"yamdayunprio:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_unpriority_prompt(upd, self.ctx)
        upd, q = self.cb(f"yamdayunpriook:{pid}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_unpriority(upd, self.ctx)
        self.assertEqual(self._rows_of(q)[0], ['🌟 优先派单', '✏️ 修改额度'])

        # 重发 -> confirm returns to panel and adds a B copy
        old_note = card['note']
        self._next_b_ids(950)
        upd, q = self.cb(f"yamdayresend:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_resend_prompt(upd, self.ctx)
        self.assertIn('确认重新发送这张卡？', self._kw(q)['text'])
        upd, q = self.cb(f"yamdayresendok:{pid}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_resend(upd, self.ctx)
        self.assertIn('已重新发送', q.answer.call_args.args[0])
        self.assertEqual(self._rows_of(q), [['🌟 优先派单', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])
        _, stored = await self.card_record()
        self.assertIn(old_note, stored.get('notes') or [])
        self.assertNotEqual(stored['note'], old_note)

        # 撤卡 -> cancel returns to panel
        upd, q = self.cb(f"yamdaywd:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_withdraw_prompt(upd, self.ctx)
        self.assertIn('撤卡确认', self._kw(q)['text'])
        upd, q = self.cb(f"yamdaywdno:{pid}:{original_id}", day_id, media=False)
        await group_sync.cancel_day_withdraw(upd, self.ctx)
        self.assertEqual(self._rows_of(q), [['🌟 优先派单', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])

        # 撤卡 -> confirm starts B closed loop and returns to list showing ⏳
        self.bot.send_message.reset_mock()
        upd, q = self.cb(f"yamdaywd:{pid}:{original_id}", day_id, media=False)
        await group_sync.day_withdraw_prompt(upd, self.ctx)
        upd, q = self.cb(f"yamdaywdok:{pid}:{original_id}", day_id, media=False)
        await group_sync.confirm_day_withdraw(upd, self.ctx)
        kw = self._kw(q)
        self.assertTrue(kw['text'].startswith('<b>当日排卡</b>'))
        self.assertEqual(self._rows(kw['reply_markup']), [['🔔 撤卡进度', '🆕 继续排卡'], ['收起']])
        notices = [c.kwargs for c in self.bot.send_message.call_args_list
                   if c.kwargs.get('chat_id') == -2 and '撤卡通知' in str(c.kwargs.get('text', ''))]
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]['reply_markup'].inline_keyboard[0][0].text, '✅ 确认撤卡')
        # Pending card panel only offers navigation.
        q = await self._open(card, original_id, day_id)
        self.assertEqual(self._rows_of(q), [['🔔 再次提醒', '返回']])
        self.bot.edit_message_caption.assert_not_called()

    async def test_t28_other_panel_refreshes_when_card_changes(self):
        original_id, card = await self._arranged_card()
        ids = iter([7101, 7102])
        async def reply(text, reply_markup=None, **kw):
            self.notices.append((text, reply_markup))
            return NS(message_id=next(ids))
        for _ in range(2):
            m = self.msg(text='当日排卡')
            m.reply_text = AsyncMock(side_effect=reply)
            await group_sync.show_arranged_today(self.update(m), self.ctx)
        first, second = 7101, 7102
        self.assertNotEqual(first, second)
        await self._open(card, original_id, second)
        self.bot.edit_message_text.reset_mock()
        upd, q = self.cb(f"yamdayprio:{card['id']}:{original_id}", first, media=False)
        await group_sync.day_priority(upd, self.ctx)
        upd, q = self.cb(f"yamdaypriook:{card['id']}:{original_id}", first, media=False)
        await group_sync.day_priority_confirm(upd, self.ctx)
        edits = {c.kwargs['message_id']: c.kwargs for c in self.bot.edit_message_text.call_args_list}
        self.assertIn('⚪  张三  ｜  工行  ｜  ★ 5万内', edits[first]['text'])
        self.assertEqual(edits[second]['text'], '<b>张三 · 工商银行</b>\n\n<blockquote>⌛ 排卡中 · 5万内 · 🌟优先</blockquote>')
        self.assertEqual(self._rows(edits[second]['reply_markup']),
                         [['🌟 取消优先', '✏️ 修改额度'], ['📩 重新发送', '✅ 完成下卡'], ['📌 撤卡请求', '返回']])

    async def test_t28_new_callbacks_blocked_in_b_group(self):
        original_id, card = await self._arranged_card()
        pid = card['id']
        for data, handler in (
            (f'yamdaycard:{pid}:{original_id}', group_sync.open_day_card),
            (f'yamdayback:{pid}', group_sync.back_day_list),
            (f'yamdayclose:{pid}', group_sync.close_day_list),
            (f'yamdayamt:{pid}:{original_id}', group_sync.day_amount_menu),
            (f'yamdaypanel:{pid}:{original_id}', group_sync.day_amount_back),
            (f'yamdayset:{pid}:{original_id}:3', group_sync.day_amount_preset),
            (f'yamdayset:{pid}:{original_id}:other', group_sync.day_amount_preset),
        ):
            self.bot.delete_message = AsyncMock()
            upd, q = self.cb(data, card['notice'], gid=-5126602361)
            await handler(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '当前群不支持此操作', data)
            self.bot.delete_message.assert_not_called()
        _, stored = await self.card_record()
        self.assertEqual(stored['data']['金额'], '5万内')


for _n in dir(UnifiedCardActionsTests):
    if _n.startswith('test_'):
        setattr(DayPanelAndPresetTests, _n, None)
