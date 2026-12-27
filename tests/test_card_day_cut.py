"""19:00 (UTC+7) card day cut: previous-day unclosed A/B card-face buttons become 🗓 已切日."""
import copy
import time
import unittest
from unittest.mock import AsyncMock

from config import config
from src.handlers import card_ux, group_sync, operator
from src.services.schedule_service import ScheduleService
from tests import test_card_collection as _tcc

A, B = -1, -2


class CardDayCutTests(unittest.IsolatedAsyncioTestCase):
    """Reuses the 当日排卡 fixtures without re-collecting their tests."""

    async def asyncSetUp(self):
        from src.models import database
        from src.services import identity
        self._saved = (database.AsyncSessionLocal, identity.AsyncSessionLocal,
                       config.SUPER_ADMIN_ID, operator.permission_bot)
        self.h = _tcc.DayPanelAndPresetTests('test_t28_list_rows_and_panel')
        await self.h.asyncSetUp()
        self._helper = self.h
        for name in ('sessions', 'bot', 'ctx', 'cb'):
            setattr(self, name, getattr(self.h, name))

    async def asyncTearDown(self):
        from src.models import database
        from src.services import identity
        self._helper.doCleanups()
        # Belt and braces: never leak the helper's in-memory DB / admin patches.
        (database.AsyncSessionLocal, identity.AsyncSessionLocal,
         config.SUPER_ADMIN_ID, operator.permission_bot) = self._saved

    async def _arranged_card(self):
        return await self.h._arranged_card()

    async def _set_remark(self, original_id, **fields):
        return await self.h._set_remark(original_id, **fields)

    async def _request_and_confirm(self, original_id, card):
        return await self.h._request_and_confirm(original_id, card)

    async def _age_card(self, original_id, days=1.5):
        async with self.sessions() as db:
            key = group_sync._key(900, 'card', A, original_id)
            stored = await group_sync._read(db, key)
            stored['arranged_at'] = time.time() - days * 86400
            await group_sync._write(db, key, stored)
            await db.commit()

    async def _stored(self, original_id):
        async with self.sessions() as db:
            return await group_sync._read(db, group_sync._key(900, 'card', A, original_id))

    async def _archive(self):
        async with self.sessions() as db:
            return copy.deepcopy(await group_sync._load_archive(db, 900, A))

    def _markup_edits(self):
        out = {}
        for c in self.bot.edit_message_reply_markup.call_args_list:
            out[(c.kwargs['chat_id'], c.kwargs['message_id'])] = [
                [b.text for b in row] for row in c.kwargs['reply_markup'].inline_keyboard]
        return out

    async def test_day_cut_marks_previous_day_a_and_b_cards(self):
        original_id, card = await self._arranged_card()
        await self._age_card(original_id)
        before = await self._stored(original_id)
        archive_before = await self._archive()
        self.assertEqual(archive_before[0]['金额'], '5万内')
        self.bot.edit_message_reply_markup.reset_mock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.edit_message_caption = AsyncMock()

        n = await group_sync.expire_all_previous_day_cards(self.bot)
        self.assertEqual(n, 1)

        edits = self._markup_edits()
        a_rows = edits[(A, before['notice'])]
        self.assertEqual(len(a_rows), 1)
        self.assertEqual(len(a_rows[0]), 1)
        self.assertTrue(a_rows[0][0].startswith('🗓 已切日'), a_rows)
        self.assertEqual(a_rows[0][0], '🗓 已切日 · 5万内')
        for mid in group_sync._b_note_ids(before):
            self.assertEqual(edits[(B, mid)], a_rows)
        # Only buttons change: the 4-line card body is never re-edited.
        self.bot.edit_message_text.assert_not_called()
        self.bot.edit_message_caption.assert_not_called()

        after = await self._stored(original_id)
        self.assertTrue(after.get('expired_cut'))
        self.assertEqual(after.get('data'), before.get('data'))
        # 卡资料 keeps its saved 几万内 amount.
        self.assertEqual(await self._archive(), archive_before)

        # Idempotent: a second run does not touch the card again.
        self.bot.edit_message_reply_markup.reset_mock()
        self.assertEqual(await group_sync.expire_all_previous_day_cards(self.bot), 0)
        self.bot.edit_message_reply_markup.assert_not_called()

    async def test_day_cut_button_includes_remark(self):
        original_id, card = await self._arranged_card()
        await self._set_remark(original_id, 备注='急用')
        await self._age_card(original_id)
        before = await self._stored(original_id)
        self.bot.edit_message_reply_markup.reset_mock()
        await group_sync.expire_all_previous_day_cards(self.bot)
        label = self._markup_edits()[(A, before['notice'])][0][0]
        self.assertTrue(label.startswith('🗓 已切日 · '), label)
        self.assertIn('急用', label)
        self.assertEqual(card_ux.card_expired_button_label({}), '🗓 已切日')

    async def test_today_card_is_not_expired(self):
        original_id, card = await self._arranged_card()
        self.bot.edit_message_reply_markup.reset_mock()
        self.assertEqual(await group_sync.expire_all_previous_day_cards(self.bot), 0)
        self.assertFalse((await self._stored(original_id)).get('expired_cut'))

    async def test_closed_previous_day_card_keeps_its_status(self):
        original_id, card = await self._arranged_card()
        await self._request_and_confirm(original_id, card)
        await self._age_card(original_id)
        self.assertEqual(await group_sync.expire_all_previous_day_cards(self.bot), 0)
        self.assertFalse((await self._stored(original_id)).get('expired_cut'))

    async def test_click_expired_card_shows_day_cut_toast_in_a_and_b(self):
        original_id, card = await self._arranged_card()
        await self._age_card(original_id)
        pid = card['id']
        # Before the scheduled refresh runs, the toast already reports the day cut.
        upd, q = self.cb(f"yamcardnote:{pid}:{original_id}", card['notice'])
        await group_sync.show_card_note(upd, self.ctx)
        self.assertEqual(q.answer.call_args.args[0], '该卡已过日切，如需继续请重新排卡')

        await group_sync.expire_all_previous_day_cards(self.bot)
        stored = await self._stored(original_id)
        for gid, mid in ((A, stored['notice']), (B, stored['note'])):
            upd, q = self.cb(f"yamcardnote:{pid}:{original_id}", mid, gid=gid)
            await group_sync.show_card_note(upd, self.ctx)
            self.assertEqual(q.answer.call_args.args[0], '该卡已过日切，如需继续请重新排卡')

    async def test_scheduler_registers_fixed_1900_card_day_cut(self):
        service = ScheduleService(self.bot)
        await service.start()
        try:
            job = service.scheduler.get_job('card_day_cut')
            self.assertIsNotNone(job)
            self.assertIn("hour='19'", str(job.trigger))
            self.assertIn('Asia/Phnom_Penh', str(job.trigger.timezone))
        finally:
            await service.stop()
