import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace as Obj
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from telegram.ext import Application, ApplicationHandlerStop
from src.bot import AccountingBot
from src.handlers import basic,billing,operator,reports
from src.models import Base
from src.utils.parser import CommandParser
from config import config


class Ledger(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.enterContext(patch("src.models.database.AsyncSessionLocal", async_sessionmaker(engine,expire_on_commit=False)))
        self.enterContext(patch.object(config,'SUPER_ADMIN_ID',18))
        self.msg = Obj(reply_text=AsyncMock(return_value=Obj(message_id=52)),reply_document=AsyncMock(),
                       message_id=0,reply_to_message=None)
        self.u = Obj(message=self.msg,effective_user=Obj(id=18,first_name='A',username='a'),
                     effective_chat=Obj(id=-19,title='Ledger',type='group'))
        self.ctx = Obj(bot=Obj(id=10,username='example_bot'))
        await basic.start_billing(self.u,self.ctx)

    async def send(self,handler,text):
        self.msg.message_id+=1
        self.msg.text=text
        await handler(self.u,self.ctx)
        return self.msg.reply_text.call_args.args[0]

    async def test_totals(self):
        with patch.object(config,'DEFAULT_EXCHANGE_RATE',7.2),patch.object(config,'DEFAULT_FEE_RATE',3):
            self.u.effective_chat.id=-20
            await basic.start_billing(self.u,self.ctx)
            for amt in ('11000','5000','2000'):
                self.assertIn('成功',await self.send(billing.handle_deposit,'+'+amt))
            self.assertIn('成功',await self.send(billing.handle_withdraw,'下发1000'))
            result=await self.send(billing.show_bills,'账单')
            for amount in ('应下发：2425 USDT','已下发：1000 USDT','未下发：1425 USDT'):
                self.assertIn(amount,result)
            self.assertIn('1425 USDT',await self.send(billing.calendar_report,'本月账单'))
            await reports.export_bills(self.u,self.ctx)
            self.assertTrue(self.msg.reply_document.call_args.kwargs['document'].getvalue().startswith(b'PK'))
            self.assertIn('已保存',await self.send(billing.save_bills,'结账'))
            self.assertIn('总入款：0',await self.send(billing.show_bills,'账单'))
            self.assertIn('1425 USDT',await self.send(billing.calendar_report,'今日账单'))
            self.u.effective_chat.id=-19
            self.assertIn('总入款：0',await self.send(billing.show_bills,'账单'))

    async def test_non_operator(self):
        self.u.effective_user.id=1604211343
        self.assertIn('没有操作权限',await self.send(billing.handle_deposit,'+999'))

    async def test_private(self):
        with self.assertRaises(ApplicationHandlerStop):
            await self.send(basic.private_menu,'/start')
        self.assertIn('添加到群组',self.msg.reply_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0].text)

    def test_currency(self):
        self.assertEqual(CommandParser.parse_withdraw('下发50')['currency'],'USDT')
        self.assertEqual(CommandParser.parse_withdraw('下发50r')['currency'],'CNY')
        self.assertEqual(CommandParser.parse_deposit('+50')['currency'],'CNY')
        self.assertEqual(CommandParser.parse_correction('下发-50')['currency'],'USDT')

    def test_handlers(self):
        app=Application.builder().token('123:test').build()
        AccountingBot().setup_handlers(app)
        names={h.callback.__name__ for h in app.handlers[0]}
        self.assertFalse(any('trc20' in key or 'withdraw_address' in key for key in names))
        self.assertIn('calendar_report',names)

    async def test_group_carry_over(self):
        await self.send(billing.toggle_carry,'开启结转')
        await self.send(billing.handle_deposit,'+730/7.3')
        await self.send(billing.handle_withdraw,'下发10')
        await self.send(billing.save_bills,'结账')
        self.assertIn('未下发：87 USDT',await self.send(billing.show_bills,'账单'))
        await self.send(billing.toggle_carry,'关闭结转')
        self.assertIn('未下发：0 USDT',await self.send(billing.show_bills,'账单'))
