"""Comprehensive unit tests for finalized Yam A/B group card UX spec."""
import asyncio
import time
import unittest
from types import SimpleNamespace as NS

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from telegram.error import BadRequest

from src.models import database as db_mod
from src.models.database import Base
from src.handlers import card_ux, group_sync, operator
from src.bot import AccountingBot, _B_ALLOWED_TEXT


class FakeBot:
    def __init__(self, bot_id=8629283313):
        self.id = bot_id
        self.sent = []
        self.edited_markups = []
        self.edited_texts = []
        self.deleted = []
        self._next_id = 5000

    def _alloc(self):
        self._next_id += 1
        return self._next_id

    async def send_message(self, chat_id, text, **kw):
        mid = self._alloc()
        self.sent.append({'kind': 'text', 'chat_id': chat_id, 'message_id': mid, 'text': text, **kw})
        return NS(message_id=mid, chat_id=chat_id, text=text, reply_markup=kw.get('reply_markup'))

    async def send_photo(self, chat_id, photo, caption='', **kw):
        mid = self._alloc()
        self.sent.append({'kind': 'photo', 'chat_id': chat_id, 'message_id': mid, 'photo': photo, 'caption': caption, **kw})
        return NS(message_id=mid, chat_id=chat_id, photo=[NS(file_id=photo)], caption=caption, reply_markup=kw.get('reply_markup'))

    async def send_document(self, chat_id, document, caption='', **kw):
        mid = self._alloc()
        self.sent.append({'kind': 'doc', 'chat_id': chat_id, 'message_id': mid, 'document': document, 'caption': caption, **kw})
        return NS(message_id=mid, chat_id=chat_id, document=NS(file_id=document), caption=caption, reply_markup=kw.get('reply_markup'))

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.edited_markups.append({'chat_id': chat_id, 'message_id': message_id, 'reply_markup': reply_markup})
        return True

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        self.edited_texts.append({'chat_id': chat_id, 'message_id': message_id, 'text': text, **kw})
        return True

    async def delete_message(self, chat_id, message_id):
        self.deleted.append({'chat_id': chat_id, 'message_id': message_id})
        return True

    async def get_chat_member(self, chat_id, user_id):
        return NS(status='administrator', is_member=True)


def make_query(bot, chat_id, message_id, data, user_id=1001, chat_type='supergroup'):
    answers = []
    edits = []
    markup_edits = []

    async def answer(text=None, show_alert=False):
        answers.append((text, show_alert))

    async def edit_message_text(text, **kw):
        edits.append({'text': text, **kw})

    async def edit_message_reply_markup(reply_markup=None):
        markup_edits.append(reply_markup)

    msg = NS(
        message_id=message_id,
        chat_id=chat_id,
        from_user=NS(id=bot.id),
        photo=None,
        document=None,
    )
    q = NS(
        data=data,
        message=msg,
        answer=answer,
        edit_message_text=edit_message_text,
        edit_message_reply_markup=edit_message_reply_markup,
        answers=answers,
        edits=edits,
        markup_edits=markup_edits,
    )
    upd = NS(
        callback_query=q,
        effective_chat=NS(id=chat_id, type=chat_type),
        effective_user=NS(id=user_id, username='op', is_bot=False),
        effective_message=msg,
    )
    return upd, q


def btn_texts(markup):
    return [[b.text for b in row] for row in markup.inline_keyboard]


class CardUxV3Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self._orig_session = db_mod.AsyncSessionLocal
        db_mod.AsyncSessionLocal = async_sessionmaker(self.engine, expire_on_commit=False)
        self.bot = FakeBot()
        self._orig_perm_bot = operator.permission_bot
        operator.permission_bot = self.bot
        self.ctx = NS(bot=self.bot)
        self.a_gid = group_sync.CARD_A_GROUP_ID
        self.b_gid = group_sync.CARD_B_GROUP_ID
        self.pair_id = 'a1b2c3d4e5f6a1b2c3d4e5f6'
        async with db_mod.AsyncSessionLocal() as db:
            await group_sync._write(db, group_sync._key(self.bot.id, 'pair', self.a_gid), {
                'id': self.pair_id, 'peer': self.b_gid, 'enabled': True, 'role': 'A',
            })
            await group_sync._write(db, group_sync._key(self.bot.id, 'pair', self.b_gid), {
                'id': self.pair_id, 'peer': self.a_gid, 'enabled': True, 'role': 'B',
            })
            await db.commit()

    async def asyncTearDown(self):
        group_sync.stop_withdraw_reminders()
        operator.permission_bot = self._orig_perm_bot
        db_mod.AsyncSessionLocal = self._orig_session
        await self.engine.dispose()

    async def _seed_card(self, oid=771, *, name='张自尧', bank='湖北农村信用社',
                         amount='5万内', note='', arranged=True, dispatched=False,
                         completed=False, withdrawn=False, priority=False,
                         arranged_at=None, closed_at=None, b_mid=901):
        data = {
            '姓名': name, '银行': bank, '卡号': '6228480000000001234',
            '开户行': f'{bank}营业部', '金额': amount,
        }
        if note:
            data['备注'] = note
        if priority:
            data['优先'] = True
        if dispatched:
            data['dispatched'] = True
        if completed:
            data['completed'] = True
        if withdrawn:
            data['withdrawn'] = True
        now = time.time()
        card = {
            'id': self.pair_id,
            'peer': self.b_gid,
            'notice': oid,
            'data': data,
            'arranged': arranged,
            'arranged_at': arranged_at or now,
            'dispatched': dispatched,
            'completed': completed,
            'withdrawn': withdrawn,
            'closed_at': closed_at,
            'note': b_mid if arranged else None,
            'notes': [b_mid] if arranged else [],
            'photo_file_id': 'photo_123',
            'photo_type': 'photo',
        }
        async with db_mod.AsyncSessionLocal() as db:
            await group_sync._write(db, group_sync._key(self.bot.id, 'card', self.a_gid, oid), card)
            if arranged:
                await group_sync._write(db, group_sync._key(self.bot.id, 'msg', self.a_gid, oid), {
                    'id': self.pair_id, 'peer': self.b_gid, 'message': b_mid,
                })
                await group_sync._write(db, group_sync._key(self.bot.id, 'msg', self.b_gid, b_mid), {
                    'id': self.pair_id, 'peer': self.a_gid, 'message': oid,
                })
            await db.commit()
        return card

    def test_short_bank_names(self):
        self.assertEqual(card_ux.short_bank_name('中国工商银行'), '工行')
        self.assertEqual(card_ux.short_bank_name('工商银行'), '工行')
        self.assertEqual(card_ux.short_bank_name('中国建设银行'), '建行')
        self.assertEqual(card_ux.short_bank_name('湖北农村信用社'), '湖北农信')
        self.assertEqual(card_ux.short_bank_name('上海浦东发展银行'), '浦发')
        self.assertEqual(card_ux.short_bank_name('中国邮政储蓄银行'), '邮储')
        self.assertLessEqual(len(card_ux.short_bank_name('中国某个特别长的商业银行股份有限公司')), 4)

    def test_shared_card_button_labels(self):
        d = {'金额': '5万内'}
        self.assertEqual(card_ux.card_status_button_row(d), ['⚪ 已排卡 · 5万内'])
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', '备注': '🎀1'}), ['⚪ 已排卡 · 5万内 🎀1'])
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', '优先': True}), ['⚪ 已排卡 · 🌟5万内'])
        self.assertEqual(card_ux.card_status_button_row(d, dispatched=True), ['🔵 已派单 · 5万内'])
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', '备注': '🎀1', '优先': True}, dispatched=True),
                         ['🔵 已派单 · 🌟5万内 🎀1'])
        # Terminal states strip 🌟 and amount
        self.assertEqual(card_ux.card_status_button_row(d, completed=True), ['🟣 已完结'])
        self.assertEqual(card_ux.card_status_button_row(d, withdrawn=True), ['🔴 已撤卡'])
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', '优先': True}, completed=True), ['🟣 已完结'])
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', '优先': True}, withdrawn=True), ['🔴 已撤卡'])
        self.assertEqual(card_ux.card_status_button_row({}, completed=True), ['🟣 已完结'])
        self.assertEqual(card_ux.card_status_button_row({'优先': True}), ['🌟 ⚪ 已排卡'])
        # Pending withdraw retains underlying card state (⚪ 已排卡 / 🔵 已派单)
        self.assertEqual(card_ux.card_status_button_row(d, pending_withdraw=True), ['⚪ 已排卡 · 5万内'])
        self.assertEqual(card_ux.card_status_button_row(d, dispatched=True, pending_withdraw=True), ['🔵 已派单 · 5万内'])
        self.assertEqual(card_ux.card_status_button_row(d, voided=True), ['🚫 已作废'])
        # A and B keyboards have identical button text
        a_kb = group_sync._card_keyboard(self.pair_id, 771, arranged=True, data=d, dispatched=True)
        b_kb = group_sync._b_note_keyboard(self.pair_id, 771, d, dispatched=True)
        self.assertEqual(btn_texts(a_kb), btn_texts(b_kb))
        self.assertEqual(btn_texts(a_kb), [['🔵 已派单 · 5万内']])
        done_a = group_sync._card_keyboard(self.pair_id, 771, arranged=True, data=d, completed=True)
        done_b = group_sync._b_note_keyboard(self.pair_id, 771, d, completed=True)
        self.assertEqual(btn_texts(done_a), [['🟣 已完结']])
        self.assertEqual(btn_texts(done_b), [['🟣 已完结']])

    async def test_safe_answer_query_ignores_old_query(self):
        async def boom(*args, **kwargs):
            raise BadRequest('Query is too old and response timeout expired or query id is invalid')
        q = NS(answer=boom)
        self.assertIsNone(await group_sync._safe_answer_query(q, 'ok'))

    async def test_draft_card_confirm_arrange_plain_receipt_and_void(self):
        await self._seed_card(oid=701, arranged=False)
        draft_kb = group_sync._card_keyboard(self.pair_id, 701, arranged=False, data={'金额': '5万内'})
        self.assertEqual(btn_texts(draft_kb), [['💳 立即排卡'], ['📑 仅录入', '🗑 作废重录']])

        # Click [💳 立即排卡] -> in-place [✅ 确认排卡][❌ 取消] (no B群 wording)
        upd, q = make_query(self.bot, self.a_gid, 701, f'yamcardarrprompt:{self.pair_id}:701')
        await group_sync.arrange_card_prompt(upd, self.ctx)
        self.assertEqual(btn_texts(q.markup_edits[-1]), [['✅ 确认排卡', '❌ 取消']])

        # Confirm arrange -> transient ⚪ 已排卡, sync to B, A button 🟢 5万内, plain-text 📢 排卡通知
        upd2, q2 = make_query(self.bot, self.a_gid, 701, f'yamcardarr:{self.pair_id}:701')
        await group_sync.arrange_card(upd2, self.ctx)
        self.assertEqual(btn_texts(q2.markup_edits[0]), [['⌛ 排卡中']])
        self.assertEqual(btn_texts(q2.markup_edits[-1]), [['⚪ 已排卡 · 5万内']])
        receipts = [m for m in self.bot.sent if m['chat_id'] == self.a_gid and '排卡通知' in m.get('text', '')]
        self.assertEqual(receipts, [])  # no extra 📢 排卡通知 message under the card
        self.assertEqual(q2.answers[-1][0], '已排卡，等待派单')

        # Void draft card
        await self._seed_card(oid=702, arranged=False)
        u_vp, q_vp = make_query(self.bot, self.a_gid, 702, f'yamcardvoidprompt:{self.pair_id}:702')
        await group_sync.void_card_prompt(u_vp, self.ctx)
        self.assertEqual(btn_texts(q_vp.markup_edits[-1]), [['✅ 确认作废', '❌ 取消']])
        u_vo, q_vo = make_query(self.bot, self.a_gid, 702, f'yamcardvoidok:{self.pair_id}:702')
        await group_sync.confirm_void_card(u_vo, self.ctx)
        self.assertEqual(btn_texts(q_vo.markup_edits[-1]), [['🚫 已作废']])
        self.assertTrue(any(m.get('text') == '请重新发送图片和资料' for m in self.bot.sent))

    async def test_b_group_strict_dispatch_auto_transitions_and_blocks_chat_and_closed(self):
        await self._seed_card(oid=771, b_mid=901, arranged=True, dispatched=False)
        replies = []

        async def mk_reply(text, msg_id, reply_to_id=901):
            async def reply_text(t, **kw):
                replies.append(t)
            msg = NS(message_id=msg_id, text=text, caption=None,
                     reply_to_message=NS(message_id=reply_to_id), reply_text=reply_text)
            upd = NS(effective_chat=NS(id=self.b_gid, type='supergroup'),
                     effective_message=msg, effective_user=NS(id=2001, is_bot=False))
            await group_sync.relay_b_card_reply(upd, self.ctx)

        # 1. Casual chat without amount -> silently ignored, NOT forwarded!
        await mk_reply('收到，马上安排一下', 8001)
        self.assertEqual(len(self.bot.sent), 0)
        self.assertEqual(len(replies), 0)

        # 2. Valid fixed-format dispatch -> relayed to A AND auto-transitions to 🔵 已派单 on A & B
        await mk_reply('湖北 32000', 8002)
        a_msgs = [m for m in self.bot.sent if m['chat_id'] == self.a_gid]
        self.assertEqual(len(a_msgs), 1)
        self.assertEqual(a_msgs[0]['text'], '<b>派单通知</b>\n\n地区：湖北\n金额：<b>32000</b>')
        a_markup = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 771]
        b_markup = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 901]
        self.assertEqual(btn_texts(a_markup[-1]['reply_markup']), [['🔵 已派单 · 5万内']])
        self.assertEqual(btn_texts(b_markup[-1]['reply_markup']), [['🔵 已派单 · 5万内']])

        # 3. Complete card -> replying in B says '该卡已结束' and does NOT relay to A
        await self._seed_card(oid=772, b_mid=902, arranged=True, completed=True)
        before_sent = len(self.bot.sent)
        await mk_reply('湖北 30000', 8003, reply_to_id=902)
        self.assertEqual(len(self.bot.sent), before_sent)
        self.assertIn('该卡已完结', replies)

    async def test_day_panel_complete_and_emergency_withdraw_idempotent(self):
        await self._seed_card(oid=771, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=901, dispatched=True)
        await self._seed_card(oid=775, name='杨麒麟', bank='中国工商银行', amount='10万内', b_mid=905, dispatched=False)

        # Open panel for dispatched card -> clean 4-row layout (NO 改回待派, NO ×N)
        upd_p, q_p = make_query(self.bot, self.a_gid, 6001, f'yamdaycard:{self.pair_id}:771')
        await group_sync.open_day_card(upd_p, self.ctx)
        p_text = q_p.edits[-1]['text']
        p_btns = btn_texts(q_p.edits[-1]['reply_markup'])
        self.assertIn('张自尧 · 湖北农村信用社', p_text)
        self.assertIn('🔵 已派单 · 5万内', p_text)
        self.assertNotIn('×', p_text)
        self.assertEqual(p_btns, [
            ['✏️ 改额', '🔁 重发'],
            ['🟣 完结', '🚨 紧急撤卡'],
            ['‹ 返回', '收起'],
        ])

        # Complete 杨麒麟 via ✅ 完结 -> A & B buttons become ✅ 已完结, NO extra A receipt
        before_a_sent = len([m for m in self.bot.sent if m['chat_id'] == self.a_gid])
        u_d, q_d = make_query(self.bot, self.a_gid, 6001, f'yamdaydoneok:{self.pair_id}:775')
        await group_sync.confirm_day_complete(u_d, self.ctx)
        self.assertEqual(q_d.answers[-1][0], '已完结')
        after_a_sent = len([m for m in self.bot.sent if m['chat_id'] == self.a_gid])
        self.assertEqual(before_a_sent, after_a_sent)  # zero extra A receipt!
        a_done = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 775]
        b_done = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 905]
        self.assertEqual(a_done[-1]['reply_markup'].inline_keyboard[0][0].text, '🟣 已完结')
        self.assertEqual(b_done[-1]['reply_markup'].inline_keyboard[0][0].text, '🟣 已完结')

        # Emergency withdraw dispatched 张自尧 -> compact 2-line 🚨 拉停通知 in B
        u_w, q_w = make_query(self.bot, self.a_gid, 6001, f'yamdaywdok:{self.pair_id}:771')
        await group_sync.confirm_day_withdraw(u_w, self.ctx)
        b_notices = [m for m in self.bot.sent if m['chat_id'] == self.b_gid and '拉停' in m.get('text', '')]
        self.assertEqual(len(b_notices), 1)
        self.assertIn('<b>拉停通知</b>', b_notices[0]['text'])
        self.assertIn('<blockquote>', b_notices[0]['text'])
        self.assertIn('该卡已派单，请先确认跟进，拉停后再确认撤卡', b_notices[0]['text'])
        ident = b_notices[0]['reply_markup'].inline_keyboard[0][0].callback_data.split(':', 1)[1]

        # While pending withdraw, backend STRICTLY blocks 完结!
        u_blk, q_blk = make_query(self.bot, self.a_gid, 6001, f'yamdaydoneok:{self.pair_id}:771')
        await group_sync.confirm_day_complete(u_blk, self.ctx)
        self.assertEqual(q_blk.answers[-1][0], '撤卡确认中，暂不可手动完结')

        # [🔔 再次提醒] sends a second B reminder and NEVER deletes the first!
        u_rem, q_rem = make_query(self.bot, self.a_gid, 6001, f'yamdayremind:{self.pair_id}:771')
        await group_sync.day_remind_withdraw(u_rem, self.ctx)
        b_notices2 = [m for m in self.bot.sent if m['chat_id'] == self.b_gid and '拉停' in m.get('text', '')]
        self.assertEqual(len(b_notices2), 2)
        self.assertEqual(len(self.bot.deleted), 0)

        # B clicks [✅ 确认撤卡] on 2nd reminder -> updates ALL reminders & A/B cards to 🔴 已撤卡, 1 A receipt
        u_cf, q_cf = make_query(self.bot, self.b_gid, b_notices2[1]['message_id'], f'yampause:{ident}')
        await group_sync.confirm_pause(u_cf, self.ctx)
        a_wd_receipts = [m for m in self.bot.sent if m['chat_id'] == self.a_gid and '已撤卡' in m.get('text', '')]
        self.assertEqual(len(a_wd_receipts), 1)
        self.assertEqual(a_wd_receipts[0]['text'], '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>')
        for b_msg in b_notices2:
            edits = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == b_msg['message_id']]
            self.assertEqual(edits[-1]['reply_markup'].inline_keyboard[0][0].text, '🔴 已撤卡')

        # Clicking 1st reminder again is idempotent -> NO duplicate A receipt!
        u_cf2, q_cf2 = make_query(self.bot, self.b_gid, b_notices2[0]['message_id'], f'yampause:{ident}')
        await group_sync.confirm_pause(u_cf2, self.ctx)
        a_wd_receipts2 = [m for m in self.bot.sent if m['chat_id'] == self.a_gid and '已撤卡' in m.get('text', '')]
        self.assertEqual(len(a_wd_receipts2), 1)


    async def test_finished_list_rearrange_and_amount_other_cancel(self):
        await self._seed_card(oid=780, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=980, completed=True, closed_at=time.time())
        await self._seed_card(oid=781, name='杨麒麟', bank='中国工商银行', amount='10万内', b_mid=981, arranged=True)

        # Open 📁 已结束 list
        u_fin, q_fin = make_query(self.bot, self.a_gid, 6100, f'yamdayfin:{self.pair_id}:0')
        await group_sync.day_finished_list(u_fin, self.ctx)
        self.assertIn('📋 当日排卡', q_fin.edits[-1]['text'])
        self.assertNotIn('📁 已结束', q_fin.edits[-1]['text'])
        self.assertEqual(btn_texts(q_fin.edits[-1]['reply_markup']), [
            ['🌟 优先派单', '✏️ 修改额度'],
            ['📩 重新发送', '📄 入金完成'],
            ['📌 撤卡请求'],
            ['🔄 重新排卡', '收起'],
        ])

        # Open closed card panel -> [📤 重新排卡]
        u_fc, q_fc = make_query(self.bot, self.a_gid, 6100, f'yamdayfincard:{self.pair_id}:780')
        await group_sync.open_day_finished_card(u_fc, self.ctx)
        self.assertEqual(btn_texts(q_fc.edits[-1]['reply_markup']), [['📤 重新排卡'], ['‹ 返回', '收起']])

        # Confirm [📤 重新排卡] -> creates brand-new A master card + B copy while old stays closed
        u_ro, q_ro = make_query(self.bot, self.a_gid, 6100, f'yamdayrearrok:{self.pair_id}:780')
        await group_sync.confirm_day_rearrange(u_ro, self.ctx)
        self.assertEqual(q_ro.answers[-1][0], '已排卡，等待派单')
        async with db_mod.AsyncSessionLocal() as db:
            old_card = await group_sync._read(db, group_sync._key(self.bot.id, 'card', self.a_gid, 780))
            self.assertTrue(old_card['completed'])

        # ✏️ 改额 -> 其他 sends inline [❌ 取消], tapping deletes prompt
        u_ao, q_ao = make_query(self.bot, self.a_gid, 6100, f'yamdayset:{self.pair_id}:781:other')
        await group_sync.day_amount_preset(u_ao, self.ctx)
        prompt_msgs = [m for m in self.bot.sent if '✏️ 自定义额度' in m.get('text', '')]
        self.assertEqual(len(prompt_msgs), 1)
        self.assertEqual(btn_texts(prompt_msgs[0]['reply_markup']), [['‹ 返回', '取消']])
        u_ac, q_ac = make_query(self.bot, self.a_gid, prompt_msgs[0]['message_id'], f'yamdayamtcancel:{self.pair_id}:781')
        await group_sync.day_amount_cancel(u_ac, self.ctx)
        self.assertTrue(any(d['message_id'] == prompt_msgs[0]['message_id'] for d in self.bot.deleted))

    async def test_archive_online_dots_and_detail_guard(self):
        await self._seed_card(oid=790, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=990, dispatched=True)
        async with db_mod.AsyncSessionLocal() as db:
            await group_sync._archive_card(db, self.bot.id, self.a_gid, {
                '姓名': '张自尧', '银行': '湖北农村信用社', '卡号': '6228480000000001234',
                '开户行': '湖北农村信用社营业部', '金额': '5万内',
            }, {'photo_file_id': 'photo_123', 'photo_type': 'photo'})
            items = await group_sync._load_archive(db, self.bot.id, self.a_gid)
            smap = await group_sync._archive_online_status_map(db, self.bot.id, self.a_gid, items)
        kb = group_sync._archive_list_keyboard(items, status_map=smap, page=0)
        self.assertEqual(kb.inline_keyboard[0][0].text, '1. 张自尧（湖北农信） 🔵')
        self.assertEqual([b.text for b in kb.inline_keyboard[-1]], ['➕ 新增', '收起'])
        # Detail in A group shows ⚠️ 在线中，请先完结或撤卡 and only [‹ 返回列表]
        u_v, q_v = make_query(self.bot, self.a_gid, 6200, 'yamcardview:0')
        await group_sync.view_card_archive(u_v, self.ctx)
        self.assertIn('⚠️ 在线中，请先完结或撤卡', q_v.edits[-1]['text'])
        self.assertEqual(btn_texts(q_v.edits[-1]['reply_markup']), [['‹ 返回列表']])


    async def test_sort_order_19h_clean_cutoff_and_zero_count_omission(self):
        now = time.time()
        # 全部切: online card arranged 30 hours ago (before the 19:00 cutoff) must NOT carry over.
        await self._seed_card(oid=810, name='旧在线', bank='中国农业银行', amount='5万内', b_mid=910,
                              arranged=True, dispatched=True, arranged_at=now - 30 * 3600)
        # Old finished card from 30 hours ago MUST NOT appear in today's finished list
        await self._seed_card(oid=811, name='旧已结', bank='中国银行', amount='5万内', b_mid=911,
                              arranged=True, completed=True, arranged_at=now - 30 * 3600, closed_at=now - 30 * 3600)
        # Today's arranged card with priority
        await self._seed_card(oid=812, name='优先卡', bank='招商银行', amount='10万内', b_mid=912,
                              arranged=True, priority=True, arranged_at=now - 60)
        # Today's normal arranged card
        await self._seed_card(oid=813, name='普通卡', bank='交通银行', amount='3万内', b_mid=913,
                              arranged=True, arranged_at=now - 120)
        async with db_mod.AsyncSessionLocal() as db:
            start, end, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        active, finished = group_sync._split_day_items(items)
        self.assertEqual([x['data']['姓名'] for x in active], ['优先卡', '普通卡'])
        self.assertEqual(len(finished), 0)
        hdr = group_sync._arranged_today_text(start, end, items)
        self.assertIn('⏳ 排卡中 2　🔵 已派单 0', hdr)
        self.assertNotIn('旧在线', hdr)
        self.assertNotIn('已结束', hdr)

    async def test_amount_preset_and_plain_number_other_and_record_only_then_arrange(self):
        await self._seed_card(oid=820, name='测试卡', bank='中国建设银行', amount='5万内', b_mid=920, arranged=True)
        u_p, q_p = make_query(self.bot, self.a_gid, 6300, f'yamdayset:{self.pair_id}:820:3')
        await group_sync.day_amount_preset(u_p, self.ctx)
        self.assertEqual(q_p.answers[-1][0], '已改为 3万内')
        a_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 820]
        b_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 920]
        self.assertEqual(btn_texts(a_ed[-1]['reply_markup']), [['⚪ 已排卡 · 3万内']])
        self.assertEqual(btn_texts(b_ed[-1]['reply_markup']), [['⚪ 已排卡 · 3万内']])

        # Plain number "8" in 改额 -> 其他 converts to "8万内"
        u_o, _ = make_query(self.bot, self.a_gid, 6300, f'yamdayset:{self.pair_id}:820:other')
        await group_sync.day_amount_preset(u_o, self.ctx)
        replied_texts = []
        async def reply_text(t, **kw):
            replied_texts.append(t)
        msg = NS(message_id=9999, text='8', caption=None, reply_text=reply_text)
        async with db_mod.AsyncSessionLocal() as db:
            k = group_sync._day_note_key(self.bot.id, self.a_gid, 1001)
            ed = await group_sync._read(db, k)
            ok = await group_sync._apply_day_remark(db, self.ctx, msg, self.bot.id, self.a_gid, 1001, k, ed)
        self.assertTrue(ok)
        self.assertIn('已改为 8万内', replied_texts)

        # 📑 仅录入 switches button to [💳 立即排卡] and allows arranging later
        await self._seed_card(oid=821, name='仅录入卡', bank='平安银行', amount='5万内', arranged=False)
        u_ro, q_ro = make_query(self.bot, self.a_gid, 821, f'yamcardonly:{self.pair_id}:821')
        await group_sync.record_card_only(u_ro, self.ctx)
        self.assertEqual(q_ro.answers[-1][0], '已录入')
        self.assertEqual(btn_texts(q_ro.markup_edits[-1]), [['💳 立即排卡']])
        u_ar, q_ar = make_query(self.bot, self.a_gid, 821, f'yamcardarr:{self.pair_id}:821')
        await group_sync.arrange_card(u_ar, self.ctx)
        self.assertEqual(q_ar.answers[-1][0], '已排卡，等待派单')


    async def test_completed_latest_card_does_not_resurrect_older_duplicate(self):
        """Live bug: older never-closed 张自尧 record (746) resurfaced as 🟢已排 after the
        latest 张自尧 card (770) was dispatched and then ✅ 完结."""
        now = time.time()
        # Older duplicate, never marked closed (legacy record)
        await self._seed_card(oid=746, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=748,
                              arranged=True, arranged_at=now - 5400)
        # Latest record: dispatched, then completed by A
        await self._seed_card(oid=770, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=826,
                              arranged=True, dispatched=True, completed=True,
                              arranged_at=now - 600, closed_at=now - 60)
        # Legacy older record without arranged_at, never closed
        await self._seed_card(oid=730, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=732,
                              arranged=True, arranged_at=now - 7000)
        await self._seed_card(oid=774, name='杨麒麟', bank='工商银行', amount='10万内', b_mid=827,
                              arranged=True, arranged_at=now - 500)
        async with db_mod.AsyncSessionLocal() as db:
            start, end, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        active, finished = group_sync._split_day_items(items)
        self.assertEqual([(x['original'], x['status']) for x in active], [(774, 'arranged')])
        self.assertIn(770, [x['original'] for x in finished])
        header = group_sync._arranged_today_text(start, end, items)
        self.assertIn('⏳ 排卡中 1　🔵 已派单 0', header)
        self.assertNotIn('张自尧', ''.join(group_sync._day_row_label(i, x) for i, x in enumerate(active, 1)))

    async def test_latest_dispatched_duplicate_shows_dispatched_only(self):
        now = time.time()
        await self._seed_card(oid=746, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=748,
                              arranged=True, arranged_at=now - 5400)
        await self._seed_card(oid=770, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=826,
                              arranged=True, dispatched=True, arranged_at=now - 600)
        async with db_mod.AsyncSessionLocal() as db:
            _, _, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        active, _ = group_sync._split_day_items(items)
        self.assertEqual([(x['original'], x['status']) for x in active], [(770, 'dispatched')])

    async def test_finished_folder_hides_superseded_rounds_of_same_two_cards(self):
        """Live data: 已结束 listed 770 ✅ plus older rounds 760/717 张自尧 and 742 杨麒麟.
        Only two real cards exist today, so 已结束 must keep only 张自尧 770 ✅."""
        now = time.time()
        await self._seed_card(oid=717, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=719,
                              arranged=True, withdrawn=True, arranged_at=now - 12000, closed_at=now - 11900)
        await self._seed_card(oid=746, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=748,
                              arranged=True, arranged_at=now - 9000)
        await self._seed_card(oid=742, name='杨麒麟', bank='工商银行', amount='10万内', b_mid=744,
                              arranged=True, withdrawn=True, arranged_at=now - 8800, closed_at=now - 8000)
        await self._seed_card(oid=760, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=762,
                              arranged=True, withdrawn=True, arranged_at=now - 7000, closed_at=now - 6900)
        await self._seed_card(oid=770, name='张自尧', bank='湖北农村信用社', amount='5万内', b_mid=826,
                              arranged=True, dispatched=True, completed=True,
                              arranged_at=now - 600, closed_at=now - 60)
        await self._seed_card(oid=774, name='杨麒麟', bank='工商银行', amount='10万内', b_mid=827,
                              arranged=True, arranged_at=now - 500)
        async with db_mod.AsyncSessionLocal() as db:
            start, end, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        active, finished = group_sync._split_day_items(items)
        self.assertEqual([(x['original'], x['status']) for x in active], [(774, 'arranged')])
        self.assertEqual([(x['original'], x['status']) for x in finished], [(770, 'completed')])
        kb = group_sync._day_list_keyboard(self.pair_id, items, 0)
        self.assertEqual(btn_texts(kb), [
            ['🌟 优先派单', '✏️ 修改额度'],
            ['📩 重新发送', '📄 入金完成'],
            ['📌 撤卡请求'],
            ['🔄 重新排卡', '收起'],
        ])
        body = group_sync._arranged_today_text(start, end, items)
        self.assertIn('⚪ 杨麒麟 · 工行 · 10万内', body)
        self.assertIn('已结束　1', body)
        self.assertIn('🟣 张自尧 · 湖北农信 · 5万内', body)
        self.assertFalse(any('📁' in b.text for row in kb.inline_keyboard for b in row))

    def test_correct_command_removed_from_bot(self):
        self.assertFalse(any(p.search('纠错') for p in _B_ALLOWED_TEXT))


if __name__ == '__main__':
    unittest.main()


class CardCleanCutoffTests(CardUxV3Tests):
    """全部切: cards arranged before the latest 19:00 leave 当日排卡 and stop locking 卡资料."""

    async def _archive(self, name, bank, number='6228480000000001234'):
        async with db_mod.AsyncSessionLocal() as db:
            await group_sync._archive_card(db, self.bot.id, self.a_gid, {
                '姓名': name, '银行': bank, '卡号': number,
                '开户行': f'{bank}营业部', '金额': '5万内',
            }, {'photo_file_id': 'photo_123', 'photo_type': 'photo'})

    async def test_previous_window_online_card_not_listed_and_not_locking_archive(self):
        now = time.time()
        start, _ = group_sync._business_window()
        before = start.timestamp() - 3600  # arranged before the latest 19:00 cutoff, never closed
        await self._seed_card(oid=830, name='昨日在线', bank='中国农业银行', amount='5万内', b_mid=930,
                              arranged=True, arranged_at=before)
        await self._seed_card(oid=831, name='今日在线', bank='交通银行', amount='3万内', b_mid=931,
                              arranged=True, arranged_at=now - 60)
        async with db_mod.AsyncSessionLocal() as db:
            k = group_sync._key(self.bot.id, 'card', self.a_gid, 831)
            c = await group_sync._read(db, k)
            c['data']['卡号'] = '6228480000000009999'
            await group_sync._write(db, k, c)
            await db.commit()
        await self._archive('昨日在线', '中国农业银行')
        await self._archive('今日在线', '交通银行', '6228480000000009999')
        async with db_mod.AsyncSessionLocal() as db:
            _, _, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
            archive = await group_sync._load_archive(db, self.bot.id, self.a_gid)
            smap = await group_sync._archive_online_status_map(db, self.bot.id, self.a_gid, archive)
            by_name = {a['姓名']: i for i, a in enumerate(archive)}
            old_locked = await group_sync._has_active_arranged_card(
                db, self.bot.id, self.a_gid, archive[by_name['昨日在线']])
            today_locked = await group_sync._has_active_arranged_card(
                db, self.bot.id, self.a_gid, archive[by_name['今日在线']])
            # Historical record is kept in SQLite.
            kept = await group_sync._read(db, group_sync._key(self.bot.id, 'card', self.a_gid, 830))
        self.assertEqual([x['data']['姓名'] for x in items], ['今日在线'])
        self.assertNotIn(by_name['昨日在线'], smap)
        self.assertIn(by_name['今日在线'], smap)
        self.assertFalse(old_locked)
        self.assertTrue(today_locked)
        self.assertTrue(kept and kept.get('arranged'))

    async def test_previous_window_card_closed_today_not_listed(self):
        start, _ = group_sync._business_window()
        await self._seed_card(oid=840, name='昨日完结', bank='中国银行', amount='5万内', b_mid=940,
                              arranged=True, completed=True,
                              arranged_at=start.timestamp() - 7200, closed_at=start.timestamp() + 60)
        async with db_mod.AsyncSessionLocal() as db:
            _, _, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        self.assertEqual(items, [])
