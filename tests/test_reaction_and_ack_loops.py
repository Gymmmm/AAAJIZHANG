"""B-side card reception (⚪ 已排卡 -> 🟢 排卡中) and A-side dispatch acknowledgement (reply '1' in B)."""
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from sqlalchemy import text as sql
from telegram import (Chat, Message, MessageReactionUpdated, ReactionTypeEmoji, Update, User)
from telegram.ext import MessageReactionHandler

from src.bot import AccountingBot
from src.handlers import card_ux, group_sync
from tests.test_b_group_auto_bill import A, B, BOT, PAIR, BGroupAutoBillTests, btn_texts, reply_target


def reaction_update(gid, mid, new, old=(), uid=3001, is_bot=False):
    chat = Chat(gid, 'supergroup', title='t')
    mr = MessageReactionUpdated(
        chat=chat, message_id=mid, date=datetime.now(timezone.utc),
        old_reaction=tuple(ReactionTypeEmoji(e) for e in old),
        new_reaction=tuple(ReactionTypeEmoji(e) for e in new),
        user=User(uid, 'u', is_bot))
    return Update(update_id=mid * 10 + uid, message_reaction=mr)


class ReactionAndAckLoopTests(BGroupAutoBillTests):
    def cb(self, data, gid, mid):
        q = NS(data=data, answer=AsyncMock(),
               message=NS(message_id=mid, chat=NS(id=gid, type='supergroup'), photo=None, document=None),
               edit_message_reply_markup=AsyncMock(), edit_message_text=AsyncMock(),
               edit_message_caption=AsyncMock())
        upd = NS(callback_query=q, effective_chat=NS(id=gid, type='supergroup'),
                 effective_user=NS(id=2001, is_bot=False, username='u', first_name='u'),
                 effective_message=q.message, message=None)
        return upd, q

    async def react(self, gid, mid, new, old=(), **kw):
        self.sent.clear()
        self.bot.edit_message_reply_markup.reset_mock()
        await self.dispatch(reaction_update(gid, mid, new, old, **kw))

    def markup_label(self, chat, mid):
        mk = self.last_markup(chat, mid)
        return btn_texts(mk)[0][0] if mk is not None else None

    def b_ones(self):
        return [s for s in self.sent if s.get('chat_id') == B and s.get('text') == '1']

    async def dispatch_rows(self):
        async with self.sessions() as db:
            await group_sync._ensure_dispatch_table(db)
            return (await db.execute(sql(
                'SELECT b_chat_id, b_message_id, card_id, a_chat_id, a_notice_message_id, acked '
                'FROM sync_dispatch_messages ORDER BY b_message_id'))).all()

    async def do_dispatch(self, b_card_mid, text, b_dispatch_mid):
        self.sent.clear()
        await self.dispatch(self.message(B, text, reply_to=b_card_mid, mid=b_dispatch_mid))
        notices = [s for s in self.sent if s.get('chat_id') == A and '派单通知' in (s.get('text') or '')]
        self.assertEqual(len(notices), 1, self.sent)
        # mock send returns increasing ids; find the notice id from the recorded row
        rows = [r for r in await self.dispatch_rows() if r[1] == b_dispatch_mid]
        self.assertEqual(len(rows), 1)
        return rows[0][4]

    # ---------- registration ----------
    def test_reaction_handler_registered_and_polling_allows_reactions(self):
        import inspect
        handlers = [h for hs in self.app.handlers.values() for h in hs]
        self.assertTrue(any(isinstance(h, MessageReactionHandler) for h in handlers))
        src = inspect.getsource(AccountingBot.run)
        self.assertIn('"message_reaction"', src)
        # A-side '1' acknowledgement is disabled: no handler relays '1' back to B.
        from telegram.ext import MessageHandler
        self.assertFalse(any(isinstance(h, MessageHandler) and h.callback is group_sync.handle_dispatch_ack_text
                             for h in handlers))

    # ---------- reception ----------
    async def test_new_card_is_unreceived_and_a_click_does_not_receive(self):
        await self.seed()
        card = await self.card()
        self.assertEqual(btn_texts(group_sync._card_keyboard(PAIR, 771, arranged=True, data=card['data'])),
                         [['⚪ 已排卡 · 5万内']])
        self.assertEqual(group_sync._b_note_keyboard(PAIR, 771, {}).inline_keyboard[0][0].text, '⚪ 已排卡')
        upd, q = self.cb(f'yamcardnote:{PAIR}:771', A, 771)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已排卡，等待接卡')
        self.assertFalse((await self.card()).get('received'))
        # A-side reaction on its own master card never marks reception.
        await self.react(A, 771, ['❤'])
        self.assertFalse((await self.card()).get('received'))

    async def test_b_reaction_marks_received_on_both_sides_once(self):
        for emoji in ('❤', '❤️', '👍', '👌'):
            await self.seed(oid=771, b_mid=901)
            async with self.sessions() as db:
                c = await group_sync._read(db, group_sync._key(BOT, 'card', A, 771))
                c.pop('received', None)
                c['data'].pop('received', None)
                await group_sync._write(db, group_sync._key(BOT, 'card', A, 771), c)
                await db.commit()
            await self.react(B, 901, [emoji])
            card = await self.card()
            self.assertTrue(card.get('received'), emoji)
            self.assertEqual(self.markup_label(A, 771), '🟢 排卡中 · 5万内', emoji)
            self.assertEqual(self.markup_label(B, 901), '🟢 排卡中 · 5万内', emoji)
            self.assertEqual(self.sent, [], 'reception is silent')
            # second reaction re-applies the 🟢 buttons (heals a failed earlier refresh), state unchanged
            await self.react(B, 901, ['👍'])
            self.assertEqual(self.markup_label(A, 771), '🟢 排卡中 · 5万内', emoji)
            self.assertEqual(self.markup_label(B, 901), '🟢 排卡中 · 5万内', emoji)
            await self.react(B, 901, [], old=['👍'])
            self.bot.edit_message_reply_markup.assert_not_called()
            await self.react(B, 901, [], old=['👍'])
            self.assertTrue((await self.card()).get('received'))

    async def test_reaction_removal_other_emoji_and_bots_ignored(self):
        await self.seed()
        await self.react(B, 901, [], old=['❤'])
        await self.react(B, 901, ['🔥'])
        await self.react(B, 901, ['❤'], is_bot=True)
        await self.react(B, 12345, ['❤'])
        self.assertFalse((await self.card()).get('received'))

    async def test_b_button_click_marks_received_then_status_toast(self):
        await self.seed()
        upd, q = self.cb(f'yamcardnote:{PAIR}:771', B, 901)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '已标记接卡')
        self.assertTrue((await self.card()).get('received'))
        self.assertEqual(self.markup_label(A, 771), '🟢 排卡中 · 5万内')
        self.assertEqual(self.markup_label(B, 901), '🟢 排卡中 · 5万内')
        upd, q = self.cb(f'yamcardnote:{PAIR}:771', B, 901)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '排卡中，等待派单')
        upd, q = self.cb(f'yamcardnote:{PAIR}:771', A, 771)
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '排卡中，等待派单')

    async def test_direct_dispatch_skips_reception(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        card = await self.card()
        self.assertTrue(card.get('dispatched'))
        self.assertFalse(card.get('received'))
        self.assertEqual(self.markup_label(A, 771), '🔵 已派单 · 5万内')
        self.assertEqual(self.markup_label(B, 901), '🔵 已派单 · 5万内')
        await self.react(B, 901, ['❤'])
        self.assertFalse((await self.card()).get('received'))

    async def test_day_list_icons_for_reception(self):
        await self.seed()
        async with self.sessions() as db:
            _, _, items = await group_sync._arranged_today(db, BOT, A)
        body = group_sync._arranged_today_text(*await self._window(items))
        self.assertIn('⚪  张自尧', body)
        self.assertIn('排卡中 <b>1</b>', body)
        await self.react(B, 901, ['❤'])
        async with self.sessions() as db:
            _, _, items = await group_sync._arranged_today(db, BOT, A)
        body = group_sync._arranged_today_text(*await self._window(items))
        self.assertIn('🟢  张自尧', body)
        self.assertIn('排卡中 <b>1</b>', body)

    async def _window(self, items):
        async with self.sessions() as db:
            start, end, _ = await group_sync._arranged_today(db, BOT, A)
        return start, end, items

    # ---------- acknowledgement ----------
    # ---------- acknowledgement disabled (B gets the ✅ 已同步 receipt instead) ----------
    async def test_bare_one_does_not_ack_dispatch(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        rows = await self.dispatch_rows()
        self.assertEqual(rows[0][3], str(A))
        self.assertIsNotNone(rows[0][4])
        self.assertEqual(rows[0][5], 0)
        await self.send(A, '1')
        await self.send(A, '1')
        self.assertEqual(self.b_ones(), [], self.sent)
        self.assertEqual((await self.dispatch_rows())[0][5], 0)
        await self.send(B, '1')
        self.assertEqual(self.b_ones(), [])

    async def test_bare_one_without_pending_dispatch_is_silent(self):
        await self.seed()
        await self.send(A, '1')
        self.assertEqual(self.sent, [])

    async def test_reply_one_does_not_ack_dispatch(self):
        await self.seed(oid=771, b_mid=901)
        await self.seed(oid=772, b_mid=902, name='李四')
        n1 = await self.do_dispatch(901, '广东 50000', 6001)
        n2 = await self.do_dispatch(902, '吉林 20000', 6002)
        self.assertNotEqual(n1, n2)
        await self.send(A, '1', reply_to=n1)
        await self.send(A, '1', reply_to=n2)
        await self.send(A, '1')
        self.assertEqual(self.b_ones(), [], self.sent)
        self.assertEqual([r[5] for r in await self.dispatch_rows()], [0, 0])

    async def test_reaction_on_dispatch_notice_does_not_ack(self):
        await self.seed()
        n1 = await self.do_dispatch(901, '山西 23800', 6001)
        for emoji in ('❤️', '👍', '👌'):
            await self.react(A, n1, [emoji])
            self.assertEqual(self.b_ones(), [], self.sent)
        await self.send(A, '1', reply_to=n1)
        self.assertEqual(self.b_ones(), [])
        self.assertEqual((await self.dispatch_rows())[0][5], 0)
        # Card itself is untouched by the A-side reaction.
        self.assertTrue((await self.card()).get('dispatched'))

    async def test_dispatch_receipt_is_synced_with_region_and_amount(self):
        await self.seed()
        await self.do_dispatch(901, '山西 23800', 6001)
        receipts = [s for s in self.sent if s.get('chat_id') == B]
        self.assertEqual([s['text'] for s in receipts], ['✅ 已同步\n\n地区：山西\n金额：23800'])
        self.assertEqual(reply_target(receipts[0]), 6001)

    async def test_closed_card_not_acked_by_bare_one(self):
        await self.seed()
        await self.do_dispatch(901, '广东 50000', 6001)
        async with self.sessions() as db:
            c = await group_sync._read(db, group_sync._key(BOT, 'card', A, 771))
            c['completed'] = True
            await group_sync._write(db, group_sync._key(BOT, 'card', A, 771), c)
            await db.commit()
        await self.send(A, '1')
        self.assertEqual(self.b_ones(), [])

    async def test_schema_migration_on_legacy_table(self):
        async with self.sessions() as db:
            await db.execute(sql(
                'CREATE TABLE sync_dispatch_messages ('
                'b_chat_id TEXT NOT NULL, b_message_id INTEGER NOT NULL, card_id INTEGER NOT NULL, '
                'created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (b_chat_id, b_message_id))'))
            await db.execute(sql(
                "INSERT INTO sync_dispatch_messages (b_chat_id, b_message_id, card_id) VALUES (:c, 6202, 771)"),
                {'c': str(B)})
            await db.commit()
            await group_sync._ensure_dispatch_table(db)
            await group_sync._ensure_dispatch_table(db)
            cols = {r[1] for r in (await db.execute(sql('PRAGMA table_info(sync_dispatch_messages)'))).all()}
            self.assertTrue({'a_chat_id', 'a_notice_message_id', 'acked'} <= cols)
            self.assertEqual(await group_sync._dispatch_message_card(db, B, 6202), 771)
            row = (await db.execute(sql('SELECT acked FROM sync_dispatch_messages'))).first()
            self.assertEqual(row[0], 0)
            await db.commit()

    async def test_plus_reply_to_dispatch_still_works_after_migration(self):
        await self.seed(dispatched=True)
        async with self.sessions() as db:
            await group_sync._record_dispatch_message(db, B, 6202, 771, a_chat_id=A, a_notice_message_id=6300)
            await db.commit()
        await self.send(B, '+23800', reply_to=6202)
        notices = [s for s in self.sent if s.get('chat_id') == A and '查账通知' in (s.get('text') or '')]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['text'],
                         '<b>查账通知</b>\n\n入账金额：<b>23800</b>\n<blockquote>请核实到账</blockquote>')
        self.assertNotIn('水单稍后补发', notices[0]['text'])

    def test_received_label_helpers(self):
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', 'received': True}), ['🟢 排卡中 · 5万内'])
        self.assertEqual(card_ux.card_status_button_row({'金额': '5万内', 'received': True, 'dispatched': True}),
                         ['🔵 已派单 · 5万内'])


if __name__ == '__main__':
    unittest.main()
