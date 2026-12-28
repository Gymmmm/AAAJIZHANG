import unittest
from src.handlers import help_menu


class HelpNoRetiredSyncTest(unittest.TestCase):
    def test_help_pages_hide_retired_sync_wording(self):
        for page in ['home', *help_menu.PAGES]:
            body, _ = help_menu.render(page)
            for bad in ('同步', '删卡', 'A群', 'B群'):
                self.assertNotIn(bad, body, (page, bad))

    def test_start_billing_reply_has_no_sync_suffix(self):
        src = open('src/handlers/basic.py', encoding='utf-8').read()
        self.assertNotIn('群组同步独立运行', src)
        self.assertIn('✅ 记账已开启。入款默认人民币，下发默认 USDT。发送「账单」查看汇总。")', src)


if __name__ == '__main__':
    unittest.main()
