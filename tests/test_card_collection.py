"""Card collection requirements: 卡信息 + 身份证照片 + 金额, and ID photo reuse (isolated DB)."""
import re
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


class CardCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        self.addAsyncCleanup(engine.dispose)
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
        self.bot = NS(id=900, send_message=AsyncMock(return_value=NS(message_id=802)),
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
        return [(t, k) for t, k in self.notices if t.startswith('身份资料待核实')]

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
        self.assertIn('还缺少：金额', self.last())
        self.assertTrue(await self.pending())

    async def test_missing_card_info_prompts_and_no_card(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, '50000')
        await self.call(group_sync.collect_card_info, None, document=NS(file_id='DOC1'))
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：卡信息', self.last())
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
        self.assertIn('卡号：6222021234567890123', text)
        self.assertIn('金额：50000', text)
        self.assertIn('姓名：张三', text)
        buttons = [b.text for b in kb.inline_keyboard[0]]
        self.assertEqual(buttons, ['排卡', '取消排卡'])
        self.assertIsNone(await self.pending())
        stored = list((await self.cards()).values())
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['photo_file_id'], 'PHX')
        self.assertEqual(stored[0]['data']['金额'], '50000')

    async def test_incremental_card_fields(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, '姓名：张三\n银行：工商银行')
        await self.call(group_sync.collect_card_info, '卡号：6222021234567890123')
        await self.call(group_sync.collect_card_info, '金额：5万')
        await self.call(group_sync.collect_card_info, None, document=NS(file_id='DOC9'))
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertIn('姓名：张三', cards[0][0])
        self.assertIn('金额：5万', cards[0][0])

    async def test_photo_caption_with_card_and_amount_creates_immediately(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n金额：50000', photo=self.photo())
        self.assertEqual(len(self.card_notices()), 1)
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD2 + '\n备注：5万',
                        document=NS(file_id='DOC2'))
        cards = self.card_notices()
        self.assertEqual(len(cards), 2)
        self.assertIn('金额：5万', cards[1][0])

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
        self.assertIn('还缺少：身份证照片、金额', self.last())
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
                        '姓名：张三\n卡号：6222029999999999999\n金额：200')
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertIn('金额：200', cards[0][0])
        stored = [v for v in (await self.cards()).values() if v['data'].get('金额') == '200万内']
        self.assertEqual(stored[0]['photo_file_id'], 'SAVED')
        self.assertEqual(stored[0]['photo_type'], 'document')
        self.assertTrue(stored[0]['photo_reused'])

    async def test_second_time_same_card_reuses_photo_reply_flow(self):
        await self._seed()
        src = self.msg(text='姓名：张三丰\n卡号：6222 0212 3456 7890 123\n金额：300')
        await self.call(group_sync.start_collect_card, '排卡', reply=src)
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertIn('金额：300', cards[0][0])
        self.assertIsNone(await self.pending())

    async def test_reuse_still_requires_amount(self):
        await self._seed()
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        self.assertEqual(self.card_notices(), [])
        self.assertIn('还缺少：金额', self.last())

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
        self.assertIn('金额：100', group_sync._card_text(card['data'], arranged=True))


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


class AmountDisplayTests(CardCollectionTests):
    async def _complete_with(self, amount_text):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        await self.call(group_sync.collect_card_info, None, photo=self.photo('PHD'))
        await self.call(group_sync.collect_card_info, amount_text)
        cards = self.card_notices()
        self.assertEqual(len(cards), 1, amount_text)
        return cards[0][0]

    async def test_display_normalized_amounts_on_card(self):
        for sent, shown in (('金额 10万内', '10万内'), ('5', '5万内'), ('2-3', '2-3万'),
                            ('2~3万', '2-3万'), ('100000', '100000'), ('金额10万', '10万')):
            self.notices.clear()
            async with self.sessions() as db:
                from sqlalchemy import delete
                await db.execute(delete(SystemConfig))
                await db.commit()
            await self.pair()
            text = await self._complete_with(sent)
            self.assertIn('金额：' + shown + '\n', text + '\n', sent)
            stored = list((await self.cards()).values())
            self.assertEqual(stored[0]['data']['金额'], shown, sent)

    async def test_multiline_card_with_amount_line(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None, caption=CARD + '\n金额 10万内', photo=self.photo())
        cards = self.card_notices()
        self.assertEqual(len(cards), 1)
        self.assertIn('金额：10万内', cards[0][0])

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
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        upd = NS(callback_query=query, effective_chat=NS(id=-1, type='supergroup', title='t'),
                 effective_user=NS(id=100, is_bot=False), effective_message=notice_msg)
        await group_sync.arrange_card(upd, self.ctx)
        sent = [c.kwargs.get('text') for c in self.bot.send_message.call_args_list]
        self.assertTrue(any(t and '金额：2-3万' in t for t in sent), sent)
        edited = query.edit_message_text.call_args.args[0]
        self.assertIn('金额：2-3万', edited)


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
