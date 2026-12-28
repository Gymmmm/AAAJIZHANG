"""Comprehensive V4 UX tests: 当日排卡 layout & function-first picker, quick amount presets,
terminal button star-stripping, pending-withdraw card-face preservation, compact 2-line
withdraw/pause notices, and +amount non-auto-complete 查账通知 without '+'."""
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace as NS

from sqlalchemy import select

from src.handlers import card_ux, group_sync
from src.models import Group, Transaction
from src.models import database as db_mod
from tests.test_card_ux_v3 import CardUxV3Tests as _BaseV3, btn_texts, make_query

FORBIDDEN_WORDS = ('A群', 'A 群', 'B群', 'B 群', '同步')


def _assert_clean_copy(tc: unittest.TestCase, *texts: str):
    for t in texts:
        for bad in FORBIDDEN_WORDS:
            tc.assertNotIn(bad, t, f'Forbidden word {bad!r} leaked in: {t!r}')


class CardUxV4Tests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _BaseV3.asyncSetUp
    asyncTearDown = _BaseV3.asyncTearDown
    _seed_card = _BaseV3._seed_card

    async def test_v4_day_list_body_layout_and_hidden_buttons(self):
        # Empty state
        async with db_mod.AsyncSessionLocal() as db:
            start, end, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        empty_text = group_sync._arranged_today_text(start, end, items)
        empty_kb = group_sync._day_list_keyboard(self.pair_id, items, 0)
        self.assertEqual(empty_text, '<b>当日排卡</b>\n\n今日暂无排卡记录')
        self.assertEqual(btn_texts(empty_kb), [['🆕 继续排卡', '收起']])
        _assert_clean_copy(self, empty_text)

        # Populate active (priority with amount, priority without amount, dispatched, pending withdraw) + finished
        now = time.time()
        await self._seed_card(oid=701, name='张三', bank='中国工商银行', amount='5万内',
                              b_mid=801, arranged=True, priority=True, arranged_at=now - 500)
        await self._seed_card(oid=702, name='李四', bank='中国农业银行', amount='',
                              b_mid=802, arranged=True, priority=True, arranged_at=now - 400)
        await self._seed_card(oid=703, name='王五', bank='中国建设银行', amount='10万内',
                              b_mid=803, arranged=True, dispatched=True, arranged_at=now - 300)
        await self._seed_card(oid=704, name='赵六', bank='招商银行', amount='3万内',
                              b_mid=804, arranged=True, withdrawn=True, arranged_at=now - 200, closed_at=now - 100)
        await self._seed_card(oid=705, name='钱七', bank='中国银行', amount='5万内',
                              b_mid=805, arranged=True, completed=True, priority=True, arranged_at=now - 150, closed_at=now - 50)

        async with db_mod.AsyncSessionLocal() as db:
            start, end, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        body = group_sync._arranged_today_text(start, end, items, 0)
        kb = group_sync._day_list_keyboard(self.pair_id, items, 0)
        self.assertIn('<b>当日排卡</b>', body)
        self.assertIn(' 19:00 — ', body)
        self.assertIn('排卡中 <b>2</b>　｜　已派单 <b>1</b>', body)
        self.assertIn('⚪  张三  ｜  工行  ｜  ★ 5万内', body)
        self.assertIn('⚪  李四  ｜  农行  ｜  ★ 优先', body)
        self.assertIn('🔵  王五  ｜  建行  ｜  10万内', body)
        self.assertIn('\n<b>已下卡</b>\n', body)
        self.assertIn('🔴  赵六  ｜  招行  ｜  3万内', body)
        self.assertIn('🟣  钱七  ｜  中行  ｜  5万内', body)
        self.assertNotIn('🟣  钱七  ｜  中行  ｜  ★', body)  # finished card never shows 🌟
        self.assertEqual(btn_texts(kb), [
            ['🌟 优先派单', '✏️ 修改额度'], ['✅ 完成下卡', '📌 撤卡请求'], ['🆕 继续排卡', '收起'],
        ])
        _assert_clean_copy(self, body, *[b for row in btn_texts(kb) for b in row])

    async def test_v4_function_first_priority_toggle_and_amount_presets(self):
        await self._seed_card(oid=710, name='张三', bank='中国工商银行', amount='5万内',
                              b_mid=810, arranged=True)
        # Tap [🌟 优先派单] -> picker with ident line
        u_act, q_act = make_query(self.bot, self.a_gid, 6100, f'yamdayact:{self.pair_id}:prio')
        await group_sync.day_action_pick(u_act, self.ctx)
        self.assertEqual(btn_texts(q_act.edits[-1]['reply_markup'])[0], ['张三 · 工行 · 尾号 1234'])

        # Pick card -> directly toggles ON, toast 已设为优先派单, returns to list
        u_tog, q_tog = make_query(self.bot, self.a_gid, 6100, f'yamdaypick:{self.pair_id}:prio:710')
        await group_sync.day_priority_toggle(u_tog, self.ctx)
        self.assertEqual(q_tog.answers[-1][0], '已设为优先派单')
        self.assertIn('★ 5万内', q_tog.edits[-1]['text'])

        # Toggle OFF -> toast 已取消优先
        u_tog2, q_tog2 = make_query(self.bot, self.a_gid, 6100, f'yamdaypick:{self.pair_id}:prio:710')
        await group_sync.day_priority_toggle(u_tog2, self.ctx)
        self.assertEqual(q_tog2.answers[-1][0], '已取消优先')
        self.assertNotIn('★ 5万内', q_tog2.edits[-1]['text'])

        # Tap [✏️ 修改额度] -> picker -> select card -> 2x2 presets + [✏️ 自定义, ‹ 返回]
        u_amt_pick, q_amt_pick = make_query(self.bot, self.a_gid, 6100, f'yamdayact:{self.pair_id}:amt')
        await group_sync.day_action_pick(u_amt_pick, self.ctx)
        self.assertEqual(btn_texts(q_amt_pick.edits[-1]['reply_markup'])[0], ['张三 · 工行 · 尾号 1234'])

        u_amt, q_amt = make_query(self.bot, self.a_gid, 6100, f'yamdayamt:{self.pair_id}:710')
        await group_sync.day_amount_menu(u_amt, self.ctx)
        self.assertIn('<b>✏️ 修改额度</b>', q_amt.edits[-1]['text'])
        self.assertIn('张三 · 工行 · 尾号 1234', q_amt.edits[-1]['text'])
        self.assertIn('当前额度：5万内', q_amt.edits[-1]['text'])
        self.assertEqual(btn_texts(q_amt.edits[-1]['reply_markup']), [
            ['1万内', '3万内'],
            ['5万内', '10万内'],
            ['✏️ 自定义', '‹ 返回'],
        ])

        # Tap [3万内] -> updates both groups & returns directly to 当日排卡 list
        u_set, q_set = make_query(self.bot, self.a_gid, 6100, f'yamdayset:{self.pair_id}:710:3')
        await group_sync.day_amount_preset(u_set, self.ctx)
        self.assertEqual(q_set.answers[-1][0], '已改为 3万内')
        self.assertIn('<b>当日排卡</b>', q_set.edits[-1]['text'])
        self.assertIn('⚪  张三  ｜  工行  ｜  3万内', q_set.edits[-1]['text'])
        a_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 710]
        b_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 810]
        self.assertEqual(btn_texts(a_ed[-1]['reply_markup']), [['⚪ 已排卡 · 3万内']])
        self.assertEqual(btn_texts(b_ed[-1]['reply_markup']), [['⚪ 已排卡 · 3万内']])

    async def test_v4_manual_complete_flow_and_silent_terminal_buttons(self):
        await self._seed_card(oid=720, name='王五', bank='招商银行', amount='10万内',
                              b_mid=820, arranged=True, priority=True)
        u_pick, q_pick = make_query(self.bot, self.a_gid, 6200, f'yamdayact:{self.pair_id}:done')
        await group_sync.day_action_pick(u_pick, self.ctx)
        self.assertEqual(btn_texts(q_pick.edits[-1]['reply_markup'])[0], ['王五 · 招行 · 尾号 1234'])

        u_p, q_p = make_query(self.bot, self.a_gid, 6200, f'yamdaydone:{self.pair_id}:720')
        await group_sync.day_complete_prompt(u_p, self.ctx)
        self.assertIn('确认完成下卡？本次操作仅下卡。', q_p.edits[-1]['text'])
        self.assertEqual(btn_texts(q_p.edits[-1]['reply_markup']), [['确认下卡', '‹ 返回']])

        before_sent = len(self.bot.sent)
        u_ok, q_ok = make_query(self.bot, self.a_gid, 6200, f'yamdaydoneok:{self.pair_id}:720')
        await group_sync.confirm_day_complete(u_ok, self.ctx)
        self.assertEqual(q_ok.answers[-1][0], '已下卡')
        self.assertEqual(len(self.bot.sent), before_sent)  # completely silent
        a_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 720]
        b_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 820]
        self.assertEqual(btn_texts(a_ed[-1]['reply_markup']), [['🟣 已下卡']])  # star & amount stripped
        self.assertEqual(btn_texts(b_ed[-1]['reply_markup']), [['🟣 已下卡']])

    async def test_v4_dispatched_pause_two_step_and_card_face_state_and_toasts(self):
        await self._seed_card(oid=730, name='张自尧', bank='湖北农村信用社', amount='5万内',
                              b_mid=830, arranged=True, dispatched=True)

        # A confirm page for dispatched card -> 拉停确认
        u_p, q_p = make_query(self.bot, self.a_gid, 6300, f'yamdaywd:{self.pair_id}:730')
        await group_sync.day_withdraw_prompt(u_p, self.ctx)
        self.assertEqual(q_p.edits[-1]['text'],
                         '<b>🚨 拉停确认</b>\n\n张自尧 · 湖北农信 · 尾号 1234\n该卡已派单，确认通知拉停？')
        self.assertEqual(btn_texts(q_p.edits[-1]['reply_markup']), [['确认拉停', '取消']])

        # Confirm 拉停
        u_ok, q_ok = make_query(self.bot, self.a_gid, 6300, f'yamdaywdok:{self.pair_id}:730')
        await group_sync.confirm_day_withdraw(u_ok, self.ctx)

        # Peer gets compact 2-line 🚨 拉停通知 + [🟡 确认跟进]
        b_notice = [m for m in self.bot.sent if m['chat_id'] == self.b_gid][0]
        self.assertEqual(b_notice['text'], '<b>拉停通知</b>\n\n<blockquote>该卡已派单，请先确认跟进，拉停后再确认撤卡</blockquote>')
        self.assertEqual(btn_texts(b_notice['reply_markup']), [['🟡 确认跟进']])
        ident = b_notice['reply_markup'].inline_keyboard[0][0].callback_data.removeprefix('yamfollow:')

        # A receipt is compact 2-line + [🔔 再次提醒]
        a_receipt = [m for m in self.bot.sent if m['chat_id'] == self.a_gid][0]
        self.assertEqual(a_receipt['text'], '<b>拉停申请已发送</b>\n\n<blockquote>等待确认</blockquote>')
        self.assertEqual(btn_texts(a_receipt['reply_markup']), [['🔔 再次提醒']])

        # Card-face buttons RETAIN 🔵 已派单 · 5万内 (not overwritten with 🛑 撤卡待确认)
        a_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 730]
        b_ed = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 830]
        self.assertEqual(btn_texts(a_ed[-1]['reply_markup']), [['🔵 已派单 · 5万内']])
        self.assertEqual(btn_texts(b_ed[-1]['reply_markup']), [['🔵 已派单 · 5万内']])

        # Clicking card-face button before follow-up toasts 撤卡申请已发送，等待确认。
        u_t1, q_t1 = make_query(self.bot, self.a_gid, 730, f'yamcardnote:{self.pair_id}:730')
        await group_sync.show_card_note(u_t1, self.ctx)
        self.assertEqual(q_t1.answers[-1][0], '撤卡申请已发送，等待确认')

        # Peer clicks [🟡 确认跟进] -> edits peer notice in place to stage 2 AND updates A receipt in place
        u_fl, q_fl = make_query(self.bot, self.b_gid, b_notice['message_id'], f'yamfollow:{ident}')
        await group_sync.follow_pause(u_fl, self.ctx)
        self.assertEqual(q_fl.edits[-1]['text'], '<b>拉停跟进中</b>\n\n<blockquote>已确认跟进，拉停完成后请点击下方确认撤卡</blockquote>')
        self.assertEqual(btn_texts(q_fl.edits[-1]['reply_markup']), [['🔴 已拉停，确认撤卡']])
        a_edited = [e for e in self.bot.edited_texts
                    if e['chat_id'] == self.a_gid and e['message_id'] == a_receipt['message_id']]
        self.assertEqual(a_edited[-1]['text'], '<b>拉停跟进中</b>\n\n<blockquote>等待确认已拉停</blockquote>')
        self.assertEqual(btn_texts(a_edited[-1]['reply_markup']), [['🔔 再次提醒']])

        # Clicking card-face button after follow-up toasts 拉停已跟进，等待确认撤卡。
        u_t2, q_t2 = make_query(self.bot, self.a_gid, 730, f'yamcardnote:{self.pair_id}:730')
        await group_sync.show_card_note(u_t2, self.ctx)
        self.assertEqual(q_t2.answers[-1][0], '拉停已跟进，等待确认撤卡')

        # 当日排卡 shows （拉停跟进中） and [🔔 撤卡进度]
        async with db_mod.AsyncSessionLocal() as db:
            start, end, items = await group_sync._arranged_today(db, self.bot.id, self.a_gid)
        body = group_sync._arranged_today_text(start, end, items)
        self.assertIn('🔵  张自尧  ｜  湖北农信  ｜  5万内（拉停跟进中）', body)
        self.assertEqual(btn_texts(group_sync._day_list_keyboard(self.pair_id, items)),
                         [['🔔 撤卡进度', '🆕 继续排卡'], ['收起']])

        # Cross-day / stale manual complete is STILL strictly blocked
        u_blk, q_blk = make_query(self.bot, self.a_gid, 6300, f'yamdaydoneok:{self.pair_id}:730')
        await group_sync.confirm_day_complete(u_blk, self.ctx)
        self.assertEqual(q_blk.answers[-1][0], '撤卡确认中，暂不可手动下卡')

        # Final confirm [🔴 已拉停，确认撤卡] -> both groups 🔴 已撤卡, compact 2-line receipt
        u_cf, q_cf = make_query(self.bot, self.b_gid, b_notice['message_id'], f'yampause:{ident}')
        await group_sync.confirm_pause(u_cf, self.ctx)
        self.assertEqual(q_cf.edits[-1]['text'], '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>')
        a_done = [m for m in self.bot.sent if m['chat_id'] == self.a_gid and '已撤卡' in m.get('text', '')]
        self.assertEqual(a_done[-1]['text'], '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>')
        a_ed2 = [e for e in self.bot.edited_markups if e['chat_id'] == self.a_gid and e['message_id'] == 730]
        b_ed2 = [e for e in self.bot.edited_markups if e['chat_id'] == self.b_gid and e['message_id'] == 830]
        self.assertEqual(btn_texts(a_ed2[-1]['reply_markup']), [['🔴 已撤卡']])
        self.assertEqual(btn_texts(b_ed2[-1]['reply_markup']), [['🔴 已撤卡']])
        _assert_clean_copy(self, b_notice['text'], a_receipt['text'], q_fl.edits[-1]['text'],
                           a_edited[-1]['text'], q_cf.edits[-1]['text'], a_done[-1]['text'])

    async def test_v4_plus_amount_no_plus_sign_and_no_auto_complete(self):
        async with db_mod.AsyncSessionLocal() as db:
            db.add(Group(group_id=self.a_gid, group_name='测试1', is_active=True,
                         exchange_rate=Decimal('7.2'), fee_rate=Decimal('0')))
            await db.commit()
        await self._seed_card(oid=740, name='陈新文', bank='中国工商银行', amount='5万内',
                              b_mid=840, arranged=True, dispatched=True)

        replies = []
        async def fake_reply(text, **kw):
            replies.append(text)
            return NS(message_id=9999)

        msg = NS(message_id=9501, text='+20000', caption=None,
                 reply_to_message=NS(message_id=840), reply_text=fake_reply)
        upd = NS(effective_chat=NS(id=self.b_gid, type='supergroup'),
                 effective_message=msg,
                 effective_user=NS(id=501, username='op', first_name='Op', is_bot=False))
        await group_sync.relay_b_card_reply(upd, self.ctx)

        # Ledger recorded once in A, 0 in B
        async with db_mod.AsyncSessionLocal() as db:
            txs = (await db.scalars(select(Transaction).where(Transaction.group_id == self.a_gid))).all()
            b_txs = (await db.scalars(select(Transaction).where(Transaction.group_id == self.b_gid))).all()
            card = await group_sync._read(db, group_sync._key(self.bot.id, 'card', self.a_gid, 740))
        self.assertEqual(len(txs), 1)
        self.assertEqual(Decimal(str(txs[0].amount)), Decimal('20000'))
        self.assertEqual(len(b_txs), 0)
        # Card is NOT auto-completed
        self.assertFalse(card.get('completed'))
        self.assertFalse((card.get('data') or {}).get('completed'))

        # A-group 查账通知 has NO '+' sign
        check_msgs = [m for m in self.bot.sent if m['chat_id'] == self.a_gid and '查账通知' in m.get('text', '')]
        self.assertEqual(len(check_msgs), 1)
        self.assertEqual(check_msgs[0]['text'], '<b>查账通知</b>\n\n入账金额：<b>20000</b>\n<blockquote>请核实到账</blockquote>')
        self.assertNotIn('+', check_msgs[0]['text'])
        _assert_clean_copy(self, check_msgs[0]['text'])


if __name__ == '__main__':
    unittest.main()


def test_dispatched_card_face_toast_says_waiting_deposit():
    from src.handlers import card_ux
    assert card_ux.CARD_STATUS_TOASTS[card_ux.STATUS_DISPATCHED] == '已派单，等待入账'
    assert card_ux.card_status_toast({'arranged': True, 'dispatched': True, 'data': {}}) == '已派单，等待入账'


def test_notification_titles_separated_by_blank_line():
    from src.handlers import card_ux, group_sync
    assert group_sync._relay_text('山西 23800') == '<b>派单通知</b>\n\n地区：山西\n金额：<b>23800</b>'
    assert card_ux.withdraw_notice_html() == '<b>撤卡通知</b>\n\n<blockquote>请求撤卡，请核实后点击下方确认</blockquote>'
    assert card_ux.withdraw_notice_html(dispatched=True) == '<b>拉停通知</b>\n\n<blockquote>该卡已派单，请先确认跟进，拉停后再确认撤卡</blockquote>'
    assert card_ux.withdraw_notice_html(dispatched=True, followed_up=True) == '<b>拉停跟进中</b>\n\n<blockquote>已确认跟进，拉停完成后请点击下方确认撤卡</blockquote>'
    assert card_ux.withdraw_done_html() == '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>'
