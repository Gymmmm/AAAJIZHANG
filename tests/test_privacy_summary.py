"""Privacy summaries expose field-presence only and never relay or authorize."""
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from src.handlers import privacy_summary as privacy


class PrivacyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'YAM_PRIVACY_SUMMARY_CHAT_IDS': '-10'}))
        self.data = {}
        db = NS(commit=AsyncMock())
        async def database():
            yield db
        async def read(db, key):
            return self.data.get(key)
        async def write(db, key, val):
            self.data[key] = val
        self.enterContext(patch.object(privacy, 'get_db', database))
        self.enterContext(patch.object(privacy, '_read', read))
        self.enterContext(patch.object(privacy, '_write', write))
        self.operator = self.enterContext(patch.object(privacy, 'is_operator', AsyncMock(return_value=True)))
        self.bot = NS(id=1, edit_message_text=AsyncMock(), send_message=AsyncMock(),
                      copy_message=AsyncMock())
        self.ctx = NS(bot=self.bot)

    def update(self, number=1, edited=False, gid=-10, message_id=3, text='姓名：模拟姓名\n卡号：模拟编号'):
        msg = NS(message_id=message_id, text=text, caption=None,
                 reply_text=AsyncMock(return_value=NS(message_id=5)))
        return NS(effective_chat=NS(id=gid, type='supergroup'),
                  effective_user=NS(id=2, is_bot=False), effective_message=msg,
                  edited_message=msg if edited else None, update_id=number)

    def test_no_sensitive_values_or_notes(self):
        result = privacy.hidden_summary('姓名：模拟姓名\n卡号：模拟编号\n开户行：模拟地址\n备注：模拟备注')
        self.assertIn('已隐藏', result)
        for item in ['模拟姓名', '模拟编号', '模拟地址', '模拟备注']:
            self.assertNotIn(item, result)
        self.assertIsNone(privacy.hidden_summary('普通群聊'))

    async def test_same_group_only_and_dedup(self):
        u = self.update()
        await privacy.summarize(u, self.ctx)
        await privacy.summarize(u, self.ctx)
        u.effective_message.reply_text.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.bot.copy_message.assert_not_awaited()
        self.assertNotIn('模拟', str(self.data))
        other = self.update(gid=-11)
        await privacy.summarize(other, self.ctx)
        other.effective_message.reply_text.assert_not_awaited()

    async def test_edit_updates_original_notice_without_second_reply(self):
        await privacy.summarize(self.update(), self.ctx)
        edited = self.update(number=2, edited=True)
        await privacy.summarize(edited, self.ctx)
        await privacy.summarize(edited, self.ctx)
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_text.call_args.kwargs['chat_id'], -10)
        self.assertEqual(self.bot.edit_message_text.call_args.kwargs['message_id'], 5)
        edited.effective_message.reply_text.assert_not_awaited()

    async def test_review_only_for_authorized_member(self):
        u = self.update()
        await privacy.summarize(u, self.ctx)
        qmsg = NS(message_id=5, from_user=NS(id=1))
        q = NS(message=qmsg, data='yamprivacy:3', answer=AsyncMock(),
               edit_message_reply_markup=AsyncMock())
        u.callback_query = q
        u.effective_message = qmsg
        self.operator.return_value = False
        await privacy.mark_reviewed(u, self.ctx)
        q.edit_message_reply_markup.assert_not_awaited()
        self.operator.return_value = True
        await privacy.mark_reviewed(u, self.ctx)
        await privacy.mark_reviewed(u, self.ctx)
        q.edit_message_reply_markup.assert_awaited_once()
        self.bot.copy_message.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
