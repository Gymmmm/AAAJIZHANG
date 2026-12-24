"""Isolated group pairing and reply synchronization tests (no Telegram or production data)."""
import re
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from telegram.error import BadRequest
from src.models import Base, Group, Transaction, get_db
from sqlalchemy import select
from src.handlers import basic, group_sync, operator
from config import config


class GroupSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite:///:memory:')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.enterContext(patch('src.models.database.AsyncSessionLocal', async_sessionmaker(engine,expire_on_commit=False)))
        self.enterContext(patch.object(config, 'SUPER_ADMIN_ID', 100))
        self.bot = NS(id=900, copy_message=AsyncMock(return_value=NS(message_id=801)),
                      send_message=AsyncMock(return_value=NS(message_id=802)),
                      delete_message=AsyncMock(), get_chat_member=AsyncMock(return_value=NS(status='administrator')))
        self.ctx = NS(bot=self.bot)
        self.enterContext(patch.object(operator, 'permission_bot', self.bot))
        self.seq = 1

    def update(self, gid, text, reply=None, uid=100):
        self.seq += 1
        msg = NS(text=text, message_id=self.seq, reply_to_message=NS(message_id=reply) if reply else None,
                 reply_text=AsyncMock())
        return NS(effective_chat=NS(id=gid,type='supergroup',title='test'), effective_user=NS(id=uid,is_bot=False),
                  effective_message=msg, message=msg)

    async def call(self, handler, gid, text, reply=None, uid=100):
        u = self.update(gid,text,reply,uid)
        await handler(u,self.ctx)
        return u

    async def pair(self):
        u = await self.call(group_sync.manage_sync,-1,'绑定群组')
        code = re.search(r'[0-9A-F]{12}',u.message.reply_text.call_args.args[0]).group()
        await self.call(group_sync.manage_sync,-2,'绑定群组 '+code)
        self.bot.send_message.reset_mock()

    async def test_independent_billing_and_explicit_bidirectional_sync(self):
        await self.call(basic.start_billing,-1,'开始')
        await self.pair()
        await self.call(group_sync.sync_message,-1,'同步',reply=55)
        self.bot.copy_message.assert_awaited_once_with(chat_id=-2,from_chat_id=-1,message_id=55)
        await self.call(group_sync.sync_card_reply,-2,'删卡',reply=801,uid=222)
        self.bot.send_message.assert_awaited_once_with(chat_id=-1,text='删卡',reply_to_message_id=55,allow_sending_without_reply=False)
        await self.call(group_sync.sync_card_reply,-1,'删卡',reply=55)
        self.bot.send_message.assert_awaited_with(chat_id=-2,text='删卡',reply_to_message_id=801,allow_sending_without_reply=False)
        self.bot.delete_message.assert_not_awaited()
        async for db in get_db():
            self.assertTrue((await db.scalar(select(Group).where(Group.group_id==-1))).is_active)
            self.assertIsNone(await db.scalar(select(Group).where(Group.group_id==-2)))
            self.assertIsNone(await db.scalar(select(Transaction)))
        await self.call(basic.stop_billing,-1,'停止')
        await self.call(group_sync.sync_card_reply,-2,'删卡',reply=801)
        self.assertEqual(self.bot.send_message.await_count,3)

    async def test_unlinked_replies_pause_and_dedup(self):
        await self.pair()
        await self.call(group_sync.sync_card_reply,-2,'删卡',reply=99)
        self.bot.send_message.assert_not_awaited()
        await self.call(group_sync.sync_message,-1,'同步',reply=55)
        await self.call(group_sync.sync_message,-1,'同步',reply=55)
        self.assertEqual(self.bot.copy_message.await_count,1)
        u = await self.call(group_sync.sync_card_reply,-2,'删卡',reply=801)
        await group_sync.sync_card_reply(u,self.ctx)
        self.assertEqual(self.bot.send_message.await_count,1)
        await self.call(group_sync.manage_sync,-1,'关闭同步')
        await self.call(group_sync.sync_card_reply,-2,'删卡',reply=801)
        self.assertEqual(self.bot.send_message.await_count,1)
        await self.call(group_sync.manage_sync,-1,'开启同步')
        await self.call(group_sync.sync_card_reply,-2,'删卡',reply=801)
        self.assertEqual(self.bot.send_message.await_count,2)
        await self.call(group_sync.manage_sync,-1,'解绑同步')
        await self.pair()
        await self.call(group_sync.sync_card_reply,-2,'删卡',reply=801)
        self.bot.send_message.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()

    async def test_permissions_and_protected_messages(self):
        self.bot.get_chat_member.return_value=NS(status='member')
        u=await self.call(group_sync.manage_sync,-1,'绑定群组',uid=222)
        self.assertIn('管理员',u.message.reply_text.call_args.args[0])
        await self.pair()
        await self.call(group_sync.sync_message,-1,'同步',reply=55,uid=222)
        self.bot.copy_message.assert_not_awaited()
        self.bot.copy_message.side_effect=BadRequest('protected')
        await self.call(group_sync.sync_message,-1,'同步',reply=55)
        await self.call(group_sync.sync_card_reply,-1,'删卡',reply=55)
        self.bot.send_message.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()
