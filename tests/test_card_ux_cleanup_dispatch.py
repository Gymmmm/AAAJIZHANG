
"""Card UX cleanup (额度 prompt, prompt deletion, no 排卡通知), continuous 排卡 picker,
and B-group fixed-format dispatch slips such as 陈新文 20000 现金 吉林 工商 现金 1969."""
import unittest
from unittest.mock import AsyncMock

from src.handlers import group_sync
from tests.test_pending_amount_presets import PendingAmountPresetTests, CARD, A, B
from tests.test_card_collection import BReplyRelayTests


SLIP = '陈新文 20000 现金 吉林 工商 现金 1969'


class DispatchSlipParserTests(unittest.TestCase):
    def test_reported_slip_and_variants(self):
        R = group_sync._relay_text
        want = '<b>派单通知</b>\n\n地区：吉林\n金额：<b>20000</b>'
        for text in (SLIP, '陈新文，20000，现金，吉林，工商，现金，1969', '陈新文 20000 现金 吉林 工商',
                     '陈新文 20000 吉林 工商 1969', '20000 现金 吉林 工商 现金 1969'):
            self.assertEqual(R(text), want, text)
        self.assertEqual(R('崔素芬 20000 现金 工商 山西 1946'), '<b>派单通知</b>\n\n地区：山西\n金额：<b>20000</b>')
        self.assertEqual(R('陈新文 2万 现金 吉林 工商 1969'), '<b>派单通知</b>\n\n地区：吉林\n金额：<b>2万</b>')
        # Relay carries only 地区 + 金额, never the original free text.
        out = R(SLIP)
        for leak in ('陈新文', '现金', '工商', '1969', 'A群', 'B群', '同步'):
            self.assertNotIn(leak, out)

    def test_casual_chat_not_dispatched(self):
        R = group_sync._relay_text
        for text in ('收到 谢谢', '收到 20000 现金', '已收 35000 现金 1946', '明天 20000 现金 吉林',
                     '先别派 陈新文 20000 现金 吉林 1969', '陈新文 20000 现金 吉林 1969 吗',
                     SLIP + ' 明天再说', '陈新文 现金 吉林 工商 1969', '尾号 1969 吉林',
                     '6222021234567890123', '山西 1946'):
            self.assertIsNone(R(text), text)


class BSlipRelayFlowTests(BReplyRelayTests):
    async def test_b_reply_with_reported_slip_relays_structured_notice(self):
        original_id, card = await self._arranged()
        await self._b_reply(SLIP, card['note'])
        relays = self._relays()
        self.assertEqual(len(relays), 1)
        self.assertEqual(relays[0]['chat_id'], -1)
        self.assertEqual(relays[0]['text'], '<b>派单通知</b>\n\n地区：吉林\n金额：<b>20000</b>')
        self.assertEqual(relays[0]['reply_to_message_id'], card['notice'])
        _, card = await self.card_record()
        self.assertTrue(card.get('dispatched'))

    async def test_b_reply_casual_chat_with_amount_not_relayed(self):
        original_id, card = await self._arranged()
        await self._b_reply('收到 20000 现金', card['note'])
        self.assertEqual(self._relays(), [])


class PromptCleanupTests(PendingAmountPresetTests):
    def _setup_bot(self):
        self.bot.delete_message = AsyncMock()
        self.ids = iter(range(900, 999))

        async def send(**kw):
            from types import SimpleNamespace as NS
            self.notices.append((kw.get('caption') or kw.get('text'), kw.get('reply_markup')))
            self.standalone.append(kw)
            return NS(message_id=next(self.ids))
        self.standalone = []
        self.bot.send_message = AsyncMock(side_effect=send)
        self.bot.send_photo = AsyncMock(side_effect=send)
        self.bot.send_document = AsyncMock(side_effect=send)

    async def test_preset_click_deletes_prompt_and_sends_card_without_quote(self):
        self._setup_bot()
        await self.reach_missing_amount()
        self.assertEqual(self.last(), '请选择额度（或直接发数字）：')
        prompt_id = 5000 + len(self.notices)
        upd, q = self.cb('yampendamt:5', message_id=prompt_id)
        await group_sync.pending_amount_preset(upd, self.ctx)
        self.bot.delete_message.assert_any_await(chat_id=A, message_id=prompt_id)
        cards = [kw for kw in self.standalone if (kw.get('caption') or kw.get('text') or '').startswith('姓名：')]
        self.assertEqual(len(cards), 1)
        self.assertNotIn('reply_to_message_id', cards[0])
        q.message.reply_text.assert_not_called()

    async def test_typed_amount_deletes_prompt(self):
        self._setup_bot()
        await self.reach_missing_amount()
        prompt_id = 5000 + len(self.notices)
        await self.call(group_sync.collect_card_info, '5万内')
        self.bot.delete_message.assert_any_await(chat_id=A, message_id=prompt_id)
        self.assertEqual(len(await self.cards()), 1)

    async def test_delete_failure_does_not_block_card(self):
        self._setup_bot()
        self.bot.delete_message = AsyncMock(side_effect=RuntimeError('cannot delete'))
        await self.reach_missing_amount()
        upd, q = self.cb('yampendamt:3', message_id=5000 + len(self.notices))
        await group_sync.pending_amount_preset(upd, self.ctx)
        self.assertEqual(len(await self.cards()), 1)

    async def test_missing_other_fields_keeps_short_missing_list(self):
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, CARD)
        self.assertTrue(self.last().startswith('<b>还缺少：'))
        self.assertIn('身份证照片', self.last())
        self.assertNotIn('30 分钟内有效', self.last())


class ContinuousPickerTests(BReplyRelayTests):
    async def _picker(self):
        self.media_msg_setup()
        self.bot.delete_message = AsyncMock()
        ids = iter(range(9000, 9999))
        from types import SimpleNamespace as NS

        async def uniq(**kw):
            return NS(message_id=next(ids))
        self.bot.send_photo = AsyncMock(side_effect=uniq)
        self.bot.send_message = AsyncMock(side_effect=uniq)
        self.bot.send_document = AsyncMock(side_effect=uniq)
        await self.gen()
        key, card = await self.card_record()
        oid = int(key.rsplit(':', 1)[1])
        upd, q = self.cb(f"yamcardonly:{card['id']}:{oid}", card['notice'])
        await group_sync.record_card_only(upd, self.ctx)
        # second saved card
        await self.call(group_sync.start_collect_card, '排卡')
        await self.call(group_sync.collect_card_info, None,
                        caption='姓名：李四\n银行：建设银行\n卡号：6217001234567890123\n开户行：上海分行\n金额 3万内',
                        photo=self.photo('PH2'))
        key2, card2 = await self.card_record_latest()
        return oid

    async def card_record_latest(self):
        cards = await self.cards()
        key = sorted(cards, key=lambda k: int(k.rsplit(':', 1)[1]))[-1]
        return key, cards[key]

    def _panel_labels(self):
        edits = [c.kwargs.get('reply_markup') for c in self.bot.edit_message_reply_markup.call_args_list
                 if c.kwargs.get('reply_markup') is not None]
        return [[b.text for row in edits[-1].inline_keyboard for b in row]] if edits else None

    async def test_picker_click_arranges_and_keeps_panel_with_check_and_done(self):
        await self._picker()
        async with self.sessions() as db:
            items = await group_sync._load_archive(db, 900, -1)
        self.assertGreaterEqual(len(items), 2)
        m = await self.call(group_sync.start_collect_card, '排卡')
        panel_id = 5000 + len(self.notices)
        before = len(await self.cards())
        upd, q = self.cb('yamcardsel:0', panel_id, media=False)
        await group_sync.select_saved_identity(upd, self.ctx)
        self.assertEqual(len(await self.cards()), before + 1)
        q.edit_message_text.assert_not_called()
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(q.answer.call_args.args[0], '已排卡，等待派单')
        labels = self._panel_labels()[0]
        self.assertTrue(any(l.startswith('✅ ') for l in labels), labels)
        self.assertIn('完成', labels)
        self.assertIn('➕ 录入新卡', labels)
        arranged = [c for c in (await self.cards()).values() if c.get('arranged')]
        self.assertTrue(arranged)
        self.assertFalse(any('排卡通知' in (c.kwargs.get('text') or '') for c in self.bot.send_message.call_args_list))

        # Clicking the same card again: toast only, no duplicate card.
        count = len(await self.cards())
        upd, q = self.cb('yamcardsel:0', panel_id, media=False)
        await group_sync.select_saved_identity(upd, self.ctx)
        self.assertEqual(len(await self.cards()), count)
        self.assertEqual(q.answer.call_args.args[0], '该卡今日已在排卡中，无需重复排卡')

        # Second saved card from the same panel.
        def a_cards_sent():
            return [c for c in self.bot.send_photo.call_args_list + self.bot.send_message.call_args_list
                    if c.kwargs.get('chat_id') == -1
                    and (c.kwargs.get('caption') or c.kwargs.get('text') or '').startswith('姓名：')]
        sent_before = len(a_cards_sent())
        upd, q = self.cb('yamcardsel:1', panel_id, media=False)
        await group_sync.select_saved_identity(upd, self.ctx)
        self.assertEqual(len(a_cards_sent()), sent_before + 1)
        self.assertEqual(q.answer.call_args.args[0], '已排卡，等待派单')
        labels = self._panel_labels()[0]
        self.assertEqual(sum(l.startswith('✅ ') for l in labels), 2, labels)

        # 完成 deletes the panel.
        upd, q = self.cb('yamcardpickcancel', panel_id, media=False)
        await group_sync.cancel_paika_entry(upd, self.ctx)
        self.bot.delete_message.assert_any_await(chat_id=-1, message_id=panel_id)
