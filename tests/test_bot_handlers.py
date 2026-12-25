import asyncio
import inspect
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import Application, CallbackQueryHandler, MessageHandler

from src.bot import AccountingBot, answer_arranged_card
from src.handlers import billing


def _message_update(text):
    message = Message(
        message_id=1,
        date=datetime.now(timezone.utc),
        chat=Chat(-1, 'group'),
        from_user=User(2, 'test', False),
        text=text,
    )
    return Update(update_id=1, message=message)


def _callback_update(data):
    chat = Chat(-1, 'group')
    user = User(2, 'test', False)
    message = Message(message_id=1, date=datetime.now(timezone.utc), chat=chat, from_user=user, text='card')
    query = CallbackQuery(id='q1', from_user=user, chat_instance='ci', data=data, message=message)
    return Update(update_id=2, callback_query=query)


class BotHandlerFixTests(unittest.TestCase):
    def setUp(self):
        # Python 3.9 requires a current event loop to build an Application.
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.app = Application.builder().token('123:test').build()
        AccountingBot().setup_handlers(self.app)

    def tearDown(self):
        asyncio.set_event_loop(None)
        self.loop.close()

    def _correction_handler(self):
        found = [
            h for group in self.app.handlers.values() for h in group
            if isinstance(h, MessageHandler) and h.callback is billing.handle_correction
        ]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_correction_regex_matches_negative_amounts(self):
        handler = self._correction_handler()
        for text in ('-100', '-100.5', '下发-50'):
            self.assertTrue(handler.check_update(_message_update(text)), text)
        for text in ('-對', '下发-對', '100', '下发50', '+100', '账单', 'hello'):
            self.assertFalse(handler.check_update(_message_update(text)), text)

    def test_correction_routes_to_handle_correction(self):
        for text in ('-100', '-100.5', '下发-50'):
            update = _message_update(text)
            matched = None
            for group_id in sorted(self.app.handlers):
                for h in self.app.handlers[group_id]:
                    if h.check_update(update) and h.callback is billing.handle_correction:
                        matched = h.callback
                        break
                if matched:
                    break
            self.assertIs(matched, billing.handle_correction, text)

    def test_arranged_card_callback_is_async(self):
        found = [
            h for group in self.app.handlers.values() for h in group
            if isinstance(h, CallbackQueryHandler) and h.check_update(_callback_update('yamcardnoop'))
        ]
        self.assertEqual(len(found), 1)
        callback = found[0].callback
        self.assertIs(callback, answer_arranged_card)
        self.assertTrue(inspect.iscoroutinefunction(callback))


class ArrangedCardCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_arranged_card_callback_awaits_answer(self):
        query = NS(answer=AsyncMock())
        await answer_arranged_card(NS(callback_query=query), NS())
        query.answer.assert_awaited_once()

    async def test_arranged_card_callback_without_query(self):
        await answer_arranged_card(NS(callback_query=None), NS())


if __name__ == '__main__':
    unittest.main()
