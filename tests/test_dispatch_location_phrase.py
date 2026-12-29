"""Location-qualified / dual-region B dispatch replies, and the ✅ 已同步 receipt in B."""
import unittest

from src.handlers import card_dispatch, group_sync
from tests.test_b_group_auto_bill import A, B, BGroupAutoBillTests, reply_target


class LocationPhraseParserTests(unittest.TestCase):
    def test_qualified_and_dual_region_phrases(self):
        R = group_sync._relay_text
        self.assertEqual(R('山西 23800'), '<b>派单通知</b>\n\n地区：山西\n金额：<b>23800</b>')
        self.assertEqual(R('山西人在潮汕 65000'), '<b>派单通知</b>\n\n地区：山西人在潮汕\n金额：<b>65000</b>')
        self.assertEqual(R('ip广西  人在河北 50000'), '<b>派单通知</b>\n\n地区：IP广西 人在河北\n金额：<b>50000</b>')
        self.assertEqual(R('Ip广西 人在河北 50000'), '<b>派单通知</b>\n\n地区：IP广西 人在河北\n金额：<b>50000</b>')
        self.assertEqual(R('户籍广东 老家潮汕 30000'), '<b>派单通知</b>\n\n地区：户籍广东 老家潮汕\n金额：<b>30000</b>')

    def test_regional_area_names_are_regions(self):
        for area in card_dispatch._REGIONAL_AREAS:
            self.assertEqual(group_sync._relay_text(f'{area} 65000'),
                             f'<b>派单通知</b>\n\n地区：{area}\n金额：<b>65000</b>', area)

    def test_structured_slip_keeps_single_region(self):
        self.assertEqual(group_sync._relay_text('陈新文 20000 现金 吉林 工商 现金 1969'),
                         '<b>派单通知</b>\n\n地区：吉林\n金额：<b>20000</b>')

    def test_inquiry_phrases_stay_blocked(self):
        for text in ('68000要不要', '68000 接不接', '68000行不行', '山西 68000 要不要',
                     '山西人在潮汕 65000 接不接', 'ip广西 人在河北 50000？'):
            self.assertIsNone(group_sync._relay_text(text), text)
        for word in ('要不要', '接不接'):
            self.assertTrue(card_dispatch._DISPATCH_BLOCK_RE.search(word), word)

    def test_glue_words_without_region_or_chat_words_not_dispatched(self):
        for text in ('人在 65000', 'IP 50000', '收到 山西 20000', '山西 客户 20000', '明天 潮汕 20000'):
            self.assertIsNone(group_sync._relay_text(text), text)

    def test_short_numbers_ignored_in_dispatch(self):
        cases = (
            ('河北人在山西 29800 1965', '河北人在山西', '29800'),
            ('1965 河北人在山西 29800', '河北人在山西', '29800'),
            ('山西 23800 45', '山西', '23800'),
            ('山西 1 23800', '山西', '23800'),
            ('山西 23800 999', '山西', '23800'),
            ('山西 23800 9999', '山西', '23800'),
            ('45 山西 23800 1965', '山西', '23800'),
            ('1965河北人在山西29800', '河北人在山西', '29800'),
            ('河北人在山西（1965） 29800', '河北人在山西', '29800'),
            ('河北人在山西，45，人在北京 29800', '河北人在山西 人在北京', '29800'),
            ('山西人在潮汕 65000 1965', '山西人在潮汕', '65000'),
            ('1965 ip广西  人在河北 50000 45', 'IP广西 人在河北', '50000'),
            ('山西\n23800\n1965', '山西', '23800'),
            ('南京 2.5万 45', '南京', '2.5万'),
            ('1965 南京 2.50万', '南京', '2.5万'),
            ('襄阳市 10万 1965', '襄阳', '10万'),
            ('山西,29800,1965', '山西', '29800'),
            ('山西，29800，45', '山西', '29800'),
            ('山西/45/29800', '山西', '29800'),
            ('陈新文 20000 现金 吉林 工商 现金 1969', '吉林', '20000'),
            ('陈新文 20000 吉林 工商 1969', '吉林', '20000'),
        )
        for text, region, amount in cases:
            with self.subTest(text=text):
                self.assertEqual(group_sync._relay_text(text),
                                 f'<b>派单通知</b>\n\n地区：{region}\n金额：<b>{amount}</b>')
                self.assertEqual(card_dispatch._relay_region(text), region)
                self.assertEqual(card_dispatch._relay_amount(text), amount)
        self.assertEqual(group_sync._relay_text('29800 45'), '<b>派单通知</b>\n\n内容：<b>29800</b>')
        self.assertEqual(group_sync._relay_text('1965 3万内'), '<b>派单通知</b>\n\n内容：<b>3万内</b>')
        self.assertEqual(group_sync._relay_text('3万内'), '<b>派单通知</b>\n\n内容：<b>3万内</b>')

    def test_ambiguous_short_only_and_chat_still_blocked(self):
        for text in (
            '河北人在山西 29800 30000', '29800 30000 1965', '山西 29800，30000',
            '山西 29800/30000', '派单 山西 29800 30000', '山西 29800 100000',
            '山西 1965', '1965', '45 1965', '河北人在山西 9999',
            '68000要不要', '68000 接不接', '山西 68000 1965 要不要', '山西 68000 45？',
            '收到 山西 20000 1965', '今天吃饭 29800 45', '山西 客户 20000 45',
            '2-3万', '2~3万', '山西 29800.50', '山西 29800 29,800',
        ):
            with self.subTest(text=text):
                self.assertIsNone(group_sync._relay_text(text), text)

    def test_receipt_helper(self):
        from src.handlers import card_messages
        self.assertEqual(card_messages.dispatch_synced_receipt('山西', '23800'),
                         '✅ 已同步\n\n地区：山西\n金额：23800')
        self.assertEqual(card_messages.dispatch_synced_receipt(None, '35000'), '✅ 已同步\n\n金额：35000')
        self.assertEqual(card_messages.dispatch_synced_receipt(None, None), '✅ 已同步')


class LocationPhraseFlowTests(BGroupAutoBillTests):
    async def _receipts(self, b_mid):
        return [s['text'] for s in self.sent if s.get('chat_id') == B and reply_target(s) == b_mid]

    async def test_dual_region_dispatch_notice_and_receipt(self):
        await self.seed()
        await self.send(B, '山西人在潮汕 65000', reply_to=901, mid=6001)
        self.assertIn('<b>派单通知</b>\n\n地区：山西人在潮汕\n金额：<b>65000</b>', self.a_texts())
        self.assertEqual(await self._receipts(6001), ['✅ 已同步\n\n地区：山西人在潮汕\n金额：65000'])
        self.assertTrue((await self.card()).get('dispatched'))

    async def test_ip_dual_region_dispatch_notice_and_receipt(self):
        await self.seed()
        await self.send(B, 'ip广西  人在河北 50000', reply_to=901, mid=6002)
        self.assertIn('<b>派单通知</b>\n\n地区：IP广西 人在河北\n金额：<b>50000</b>', self.a_texts())
        self.assertEqual(await self._receipts(6002), ['✅ 已同步\n\n地区：IP广西 人在河北\n金额：50000'])

    async def test_inquiry_not_relayed_and_no_receipt(self):
        await self.seed()
        for i, text in enumerate(('68000要不要', '68000 接不接')):
            self.sent.clear()
            await self.send(B, text, reply_to=901, mid=6100 + i)
            self.assertEqual(self.sent, [], text)
        self.assertFalse((await self.card()).get('dispatched'))

    async def test_plus_reply_to_dual_region_dispatch_still_bills(self):
        await self.seed()
        await self.send(B, '山西人在潮汕 65000', reply_to=901, mid=6201)
        self.sent.clear()
        await self.send(B, '+65000', reply_to=6201, mid=6202)
        notices = [s for s in self.sent if s.get('chat_id') == A and '查账通知' in (s.get('text') or '')]
        self.assertEqual(len(notices), 1, self.sent)


    async def test_short_numbers_omitted_from_notice_and_receipt(self):
        cases = (
            ('河北人在山西 29800 1965', '河北人在山西', '29800'),
            ('1965 河北人在山西 29800', '河北人在山西', '29800'),
            ('山西 23800 45', '山西', '23800'),
        )
        for i, (text, region, amount) in enumerate(cases):
            with self.subTest(text=text):
                await self.seed()
                mid = 6300 + i
                await self.send(B, text, reply_to=901, mid=mid)
                self.assertIn(f'<b>派单通知</b>\n\n地区：{region}\n金额：<b>{amount}</b>', self.a_texts())
                self.assertEqual(await self._receipts(mid), [f'✅ 已同步\n\n地区：{region}\n金额：{amount}'])
                for sent in self.sent:
                    body = sent.get('text') or ''
                    if '派单通知' in body or '已同步' in body:
                        self.assertNotIn('1965', body)
                        if text.endswith(' 45'):
                            self.assertNotIn('45', body)

    async def test_ambiguous_and_short_only_flows_not_relayed(self):
        await self.seed()
        for i, text in enumerate(('河北人在山西 29800 30000', '山西 1965', '45', '山西 68000 1965 接不接')):
            await self.send(B, text, reply_to=901, mid=6400 + i)
            self.assertEqual(self.sent, [], text)
        self.assertFalse((await self.card()).get('dispatched'))

    async def test_short_number_dispatch_then_small_plus_billing(self):
        await self.seed()
        await self.send(B, '河北人在山西 29800 1965', reply_to=901, mid=6500)
        await self.send(B, '+500', reply_to=6500, mid=6501)
        notices = [s for s in self.sent if s.get('chat_id') == A and '查账通知' in (s.get('text') or '')]
        self.assertEqual(len(notices), 1, self.sent)
        rows = [t for t in await self.deposits() if t.group_id == A]
        self.assertEqual(len(rows), 1)
        self.assertEqual(int(rows[0].amount), 500)

if __name__ == '__main__':
    unittest.main()
