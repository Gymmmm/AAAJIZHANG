"""Pause notifications are stop-only and do not copy data or change ledgers."""
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import TelegramError
from src.handlers import card_withdraw as sync


class PauseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.data = {}
        self.db = NS(commit=AsyncMock())
        self.bot = NS(id=9, send_message=AsyncMock(return_value=NS(message_id=70)),
                      copy_message=AsyncMock(), delete_message=AsyncMock(), edit_message_text=AsyncMock(),
                      get_chat_member=AsyncMock(return_value=NS(status='member')))
        self.ctx = NS(bot=self.bot)

        @asynccontextmanager
        async def database():
            yield self.db

        async def read(db, key):
            return self.data.get(key)

        async def write(db, key, value):
            self.data[key] = value

        async def pair(db, bot, gid):
            return {'id': 'pair', 'peer': -2 if gid == -1 else -1}

        self.enterContext(patch.object(sync, 'get_db', database.__wrapped__))
        self.enterContext(patch.object(sync, '_read', read))
        self.enterContext(patch.object(sync, '_write', write))
        self.enterContext(patch.object(sync, '_active_pair', pair))
        self.data[sync._key(9, 'msg', -1, 15)] = {'id': 'pair', 'peer': -2, 'message': 25}

    def request(self, original=15):
        msg = NS(reply_to_message=NS(message_id=original), reply_text=AsyncMock())
        return NS(effective_message=msg, effective_user=NS(id=3, is_bot=False),
                  effective_chat=NS(id=-1, type='supergroup'))

    def confirmation(self, ident, gid=-2, notice=70):
        msg = NS(message_id=notice)
        q = NS(message=msg, data='yampause:' + ident, answer=AsyncMock(), edit_message_text=AsyncMock())
        return NS(callback_query=q, effective_message=msg, effective_user=NS(id=4, is_bot=False),
                  effective_chat=NS(id=gid, type='supergroup'))

    async def start(self):
        await sync.request_pause(self.request(), self.ctx)
        return self.data[sync._key(9, 'pause_source', 'pair', -1, 15)]

    async def test_stop_only_no_copy_and_dedup(self):
        await self.start()
        await sync.request_pause(self.request(), self.ctx)
        self.bot.send_message.assert_awaited_once()
        args = self.bot.send_message.call_args.kwargs
        self.assertEqual(args['chat_id'], -2)
        self.assertEqual(args['reply_to_message_id'], 25)
        self.assertNotIn('卡号', args['text'])
        self.bot.copy_message.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()

    async def test_confirmation_validates_origin_and_once_only(self):
        ident = await self.start()
        await sync.confirm_pause(self.confirmation(ident, gid=-1), self.ctx)
        await sync.confirm_pause(self.confirmation(ident, notice=71), self.ctx)
        self.assertEqual(self.bot.send_message.await_count, 1)
        u = self.confirmation(ident)
        await sync.confirm_pause(u, self.ctx)
        await sync.confirm_pause(u, self.ctx)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertTrue(self.data[sync._key(9, 'pause', ident)]['confirmed'])
        self.assertEqual(self.bot.send_message.call_args.kwargs['chat_id'], -1)

    async def test_unlinked_and_nonmember_are_rejected(self):
        await sync.request_pause(self.request(original=99), self.ctx)
        self.bot.send_message.assert_not_awaited()
        ident = await self.start()
        self.bot.get_chat_member.return_value = NS(status='left')
        await sync.confirm_pause(self.confirmation(ident), self.ctx)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertFalse(self.data[sync._key(9, 'pause', ident)]['confirmed'])

    async def test_source_stop_button_updates_both_notices(self):
        msg = NS(message_id=90, from_user=NS(id=9))
        query = NS(message=msg, data='yampausereq:pair:15',
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        update = NS(callback_query=query, effective_message=msg,
                    effective_user=NS(id=3, is_bot=False),
                    effective_chat=NS(id=-1, type='supergroup'))
        await sync.request_pause_button(update, self.ctx)
        await sync.request_pause_button(update, self.ctx)
        self.bot.send_message.assert_awaited_once()
        query.edit_message_text.assert_awaited()
        ident = self.data[sync._key(9, 'pause_source', 'pair', -1, 15)]
        await sync.confirm_pause(self.confirmation(ident), self.ctx)
        self.bot.edit_message_text.assert_awaited_once_with(
            chat_id=-1, message_id=90, text='<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>')
        self.bot.copy_message.assert_not_awaited()

    async def test_stale_or_forged_source_stop_button(self):
        msg = NS(message_id=90, from_user=NS(id=9))
        query = NS(message=msg, data='yampausereq:old:15',
                   answer=AsyncMock(), edit_message_text=AsyncMock())
        update = NS(callback_query=query, effective_message=msg,
                    effective_user=NS(id=3, is_bot=False),
                    effective_chat=NS(id=-1, type='supergroup'))
        await sync.request_pause_button(update, self.ctx)
        query.data = 'yampausereq:pair:15'
        msg.from_user.id = 10
        await sync.request_pause_button(update, self.ctx)
        self.bot.send_message.assert_not_awaited()
        query.edit_message_text.assert_not_awaited()

    async def test_failed_feedback_not_marked_confirmed(self):
        ident = await self.start()
        self.bot.send_message.side_effect = TelegramError('unavailable')
        await sync.confirm_pause(self.confirmation(ident), self.ctx)
        self.assertFalse(self.data[sync._key(9, 'pause', ident)]['confirmed'])
        self.bot.send_message.side_effect = None
        await sync.confirm_pause(self.confirmation(ident), self.ctx)
        self.assertTrue(self.data[sync._key(9, 'pause', ident)]['confirmed'])


if __name__ == '__main__':
    unittest.main()
