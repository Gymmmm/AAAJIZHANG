import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace as Obj
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from telegram.ext import Application, ApplicationHandlerStop
from src.bot import AccountingBot
from src.handlers import basic,billing,operator,reports,settings,query
from src.services.exchange_service import ExchangeService
from src.models import Transaction, get_db
from sqlalchemy import select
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
        self.msg = Obj(reply_text=AsyncMock(return_value=Obj(message_id=52)),reply_document=AsyncMock(),photo=None,document=None,
                       message_id=0,reply_to_message=None)
        self.u = Obj(message=self.msg,effective_message=self.msg,effective_user=Obj(id=18,first_name='A',username='a',is_bot=False),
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
                self.assertIn('今日入款',await self.send(billing.handle_deposit,'+'+amt))
            self.assertIn('今日下发',await self.send(billing.handle_withdraw,'下发1000'))
            result=await self.send(billing.show_bills,'账单')
            for amount in ('应下发：17460 | 2425U','已下发：7200 | 1000U','未下发：10260 | 1425U'):
                self.assertIn(amount,result)
            self.assertIn('1425U',await self.send(billing.calendar_report,'本月账单'))
            await reports.export_bills(self.u,self.ctx)
            self.assertTrue(self.msg.reply_document.call_args.kwargs['document'].getvalue().startswith(b'PK'))
            self.assertIn('已保存',await self.send(billing.save_bills,'结账'))
            self.assertIn('总入款金额：0',await self.send(billing.show_bills,'账单'))
            self.assertIn('1425U',await self.send(billing.calendar_report,'今日账单'))
            self.u.effective_chat.id=-19
            self.assertIn('总入款金额：0',await self.send(billing.show_bills,'账单'))

    async def test_live_rate_failure_never_writes_at_fixed_rate(self):
        with patch.object(ExchangeService, 'get_okex_usdt_price', new=AsyncMock(return_value=None)):
            self.assertIn('未修改', await self.send(settings.set_real_time_rate, '设置实时汇率'))
        with patch.object(ExchangeService, 'get_okex_usdt_price', new=AsyncMock(return_value=6.676)), \
             patch.object(ExchangeService, 'get_okex_c2c_top10', new=AsyncMock(return_value=None)):
            self.assertIn('已开启', await self.send(settings.set_real_time_rate, '设置实时汇率'))
            self.assertIn('今日入款', await self.send(billing.handle_deposit, '+100'))
        with patch.object(ExchangeService, 'get_okex_usdt_price', new=AsyncMock(return_value=None)):
            self.assertIn('本次未记账', await self.send(billing.handle_deposit, '+200'))
            self.assertIn('今日入款', await self.send(billing.handle_deposit, '+200/7.3'))
        async for db in get_db():
            rows = (await db.execute(select(Transaction).where(Transaction.group_id == -19))).scalars().all()
            self.assertEqual(len(rows), 2)
            self.assertEqual(sorted(float(row.exchange_rate) for row in rows), [6.676, 7.3])

    async def test_huobi_fallback_is_clearly_labeled(self):
        with patch.object(ExchangeService, 'get_huobi_usdt_price', new=AsyncMock(return_value=None)), \
             patch.object(ExchangeService, 'get_okex_usdt_price', new=AsyncMock(return_value=6.676)), \
             patch.object(ExchangeService, 'get_okex_c2c_top10', new=AsyncMock(return_value=None)):
            self.assertIn('非火币报价', await self.send(query.query_huobi_price, 'h0'))
            self.assertIn('6.6760', await self.send(query.query_okex_price, 'z0'))

    async def test_requested_bill_and_auto_receipt(self):
        await self.send(settings.set_fee_rate, '设置费率0')
        await self.send(settings.set_exchange_rate, '设置汇率8.5')
        self.u.effective_user.first_name = '龙'
        deposit = await self.send(billing.handle_deposit, '+95000')
        self.assertIn('95000/8.5=11176.47   龙', deposit)
        self.assertNotIn('入款成功', deposit)
        self.u.effective_user.first_name = '此号不收款'
        final = await self.send(billing.handle_withdraw, '下发11176')
        self.assertIn('11176U(94996)   此号不收款', final)
        self.assertIn('未下发：4 | 0.47U', final)
        self.assertEqual(final, await self.send(billing.show_bills, '账单'))
        self.msg.reply_to_message = Obj(message_id=777, from_user=Obj(id=77, first_name='代记', full_name='代记对象', username='target', is_bot=False))
        result = await self.send(billing.handle_deposit, '+100 货款')
        self.assertIn('代记对象 备注：货款', result)
        self.msg.reply_to_message = None
        await self.send(settings.toggle_display_mode, '纯净模式')
        pure = await self.send(billing.show_bills, '账单')
        self.assertNotIn('代记对象', pure)
        self.assertIn('备注：货款', pure)
        await self.send(settings.toggle_display_mode, '显示入账人')
        self.assertIn('代记对象', await self.send(billing.show_bills, '账单'))

    async def test_private_z0_bypasses_menu(self):
        self.u.effective_chat.type = 'private'
        with patch.object(ExchangeService, 'get_okex_usdt_price', new=AsyncMock(return_value=6.676)), \
             patch.object(ExchangeService, 'get_okex_c2c_top10', new=AsyncMock(return_value=None)):
            with self.assertRaises(ApplicationHandlerStop):
                await self.send(basic.private_menu, ' Z0 ')
            self.assertIn('6.6760', self.msg.reply_text.call_args.args[0])

    async def test_non_operator(self):
        self.u.effective_user.id=1604211343
        self.assertIn('没有操作权限',await self.send(billing.handle_deposit,'+999'))

    async def test_private(self):
        self.u.effective_chat.type = 'private'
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
        await self.send(settings.set_fee_rate,'设置费率3')
        await self.send(settings.set_exchange_rate,'设置汇率7.3')
        await self.send(billing.toggle_carry,'开启结转')
        await self.send(billing.handle_deposit,'+730/7.3')
        await self.send(billing.handle_withdraw,'下发10')
        await self.send(billing.save_bills,'结账')
        self.assertIn('未下发：635.1 | 87U',await self.send(billing.show_bills,'账单'))
        await self.send(billing.toggle_carry,'关闭结转')
        self.assertIn('未下发：0 | 0U',await self.send(billing.show_bills,'账单'))
