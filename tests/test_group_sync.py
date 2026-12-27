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

    async def test_independent_billing_and_retired_cross_group_commands(self):
        await self.call(basic.start_billing, -1, '开始')
        await self.pair()
        self.assertFalse(hasattr(group_sync, 'sync_message'))
        self.assertFalse(hasattr(group_sync, 'sync_card_reply'))
        from src import bot as bot_module
        import inspect
        src = inspect.getsource(bot_module)
        self.assertNotIn('group_sync.sync_message', src)
        self.assertNotIn('group_sync.sync_card_reply', src)
        async for db in get_db():
            self.assertTrue((await db.scalar(select(Group).where(Group.group_id == -1))).is_active)
            self.assertIsNone(await db.scalar(select(Group).where(Group.group_id == -2)))
            self.assertIsNone(await db.scalar(select(Transaction)))
        self.bot.copy_message.assert_not_awaited()

    async def test_pairing_management_still_available(self):
        await self.pair()
        u = await self.call(group_sync.manage_sync, -1, '同步状态')
        self.assertTrue(u.message.reply_text.await_count >= 1)
        await self.call(group_sync.manage_sync, -1, '解绑同步')
        self.bot.copy_message.assert_not_awaited()
        self.bot.delete_message.assert_not_awaited()

    async def test_permissions_and_protected_messages(self):
        self.bot.get_chat_member.return_value = NS(status='member')
        u = await self.call(group_sync.manage_sync, -1, '绑定群组', uid=222)
        self.assertIn('管理员', u.message.reply_text.call_args.args[0])
        self.bot.copy_message.assert_not_awaited()
