import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from telegram import Chat, Message, Update, User
from telegram.ext import Application
from src.bot import AccountingBot
from src.handlers import help_menu, billing, query, settings
from src.utils.parser import CommandParser


class MenuTests(unittest.IsolatedAsyncioTestCase):
    def test_all_pages_copyable_and_bounded(self):
        for key in ['home', *help_menu.PAGES]:
            body, keyboard = help_menu.render(key, private=True, username='testbot')
            self.assertLess(len(body), 4000)
            self.assertIn('<code>',body)
            for row in keyboard.inline_keyboard:
                for button in row:
                    if button.callback_data:
                        self.assertIn(button.callback_data.removeprefix('yamhelp:'), ['home',*help_menu.PAGES])
        record,_=help_menu.render('record')
        self.assertIn('张三+1000/7.8*0.1',record)
        self.assertNotIn('+1000 张三*0.1',record)
        self.assertEqual(CommandParser.parse_deposit('张三+1000/7.8*0.1')['username'],'张三')
        self.assertEqual(float(CommandParser.parse_rate_setting('设置费率 -3')['value']),-3)
        self.assertEqual(float(CommandParser.parse_rate_setting('设置张三汇率 8.5')['value']),8.5)

    async def test_navigation_edits_message_not_accounts(self):
        q=NS(data='yamhelp:record', answer=AsyncMock(), edit_message_text=AsyncMock())
        await help_menu.choose_help(NS(callback_query=q,effective_chat=NS(type='group')),NS(bot=NS(username='testbot')))
        q.answer.assert_awaited_once()
        self.assertIn('记账操作',q.edit_message_text.call_args.args[0])

    async def test_bill_buttons_open_read_only_views(self):
        q=NS(data='yamledger:help',answer=AsyncMock(),message=NS(reply_text=AsyncMock()))
        u=NS(callback_query=q,effective_chat=NS(type='group'))
        ctx=NS(bot=NS(username='testbot'))
        await help_menu.bill_action(u,ctx)
        q.message.reply_text.assert_awaited_once()
        q.data='yamledger:report'
        with patch('src.handlers.reports.web_bills',new=AsyncMock()) as report:
            await help_menu.bill_action(u,ctx)
            report.assert_awaited_once_with(u,ctx)
        self.assertEqual([b.text for b in help_menu.bill_keyboard().inline_keyboard[0]],['完整账单','使用说明'])

    def test_specific_commands_route_before_general_amount_regex(self):
        app=Application.builder().token('123:test').build()
        AccountingBot().setup_handlers(app)
        for text, callback in [
            ('P+1000',billing.handle_storage),('p-100',billing.handle_storage),
            ('余额+1000',billing.handle_balance),('计算100+20',query.calculate_expression),
            ('+0',billing.show_bills),('张三+1000',billing.handle_deposit),
            ('设置张三费率-3',settings.set_fee_rate),('设置张三汇率 8.5',settings.set_exchange_rate),
        ]:
            message=Message(message_id=1,date=datetime.now(timezone.utc),chat=Chat(-1,'group'),from_user=User(2,'test',False),text=text)
            update=Update(update_id=1,message=message)
            matched=next((h.callback for h in app.handlers[0] if h.check_update(update)),None)
            self.assertIs(matched,callback,text)
