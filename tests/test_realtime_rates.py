import importlib.util
import pathlib
import unittest
from unittest.mock import patch

import httpx

# The price client is independent of Telegram and SQLAlchemy.
spec = importlib.util.spec_from_file_location(
    "yam_exchange_service", pathlib.Path(__file__).resolve().parents[1]
    / "src/services/exchange_service.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
ExchangeService = module.ExchangeService


class PriceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ExchangeService._price_cache.clear()
        self.addCleanup(ExchangeService._price_cache.clear)

    def mock_transport(self, handler):
        original_client = httpx.AsyncClient
        return patch.object(module.httpx, "AsyncClient",
                            side_effect=lambda **kwargs: original_client(
                                transport=httpx.MockTransport(handler), **kwargs))

    async def test_okx_index_and_cache(self):
        calls = []
        def respond(request):
            calls.append(request)
            self.assertEqual(request.url.host, "www.okx.com")
            self.assertEqual(request.url.path, "/api/v5/market/index-tickers")
            self.assertEqual(request.url.params["instId"], "USDT-CNY")
            return httpx.Response(200, json={"code":"0","data":[
                {"instId":"USDT-CNY","idxPx":"6.676"}]})
        with self.mock_transport(respond):
            self.assertEqual(await ExchangeService.get_okex_usdt_price(), 6.676)
            self.assertEqual(await ExchangeService.get_okex_usdt_price(), 6.676)
            self.assertEqual(len(calls), 1)
            ExchangeService._price_cache["okx"] = (float("-inf"), 6.676)
            self.assertEqual(await ExchangeService.get_okex_usdt_price(), 6.676)
            self.assertEqual(len(calls), 2)

    async def test_invalid_responses_not_cached(self):
        calls = []
        def respond(request):
            calls.append(request)
            return httpx.Response(200, json={"code":"0","data":[
                {"instId":"USDT-CNY","idxPx":"NaN"}]})
        with self.mock_transport(respond):
            self.assertIsNone(await ExchangeService.get_okex_usdt_price())
            self.assertIsNone(await ExchangeService.get_okex_usdt_price())
            self.assertEqual(len(calls), 2)

    async def test_wrong_pair_and_provider_error(self):
        with self.mock_transport(lambda _: httpx.Response(200, json={
            "code":"0","data":[{"instId":"BTC-USD","idxPx":"50000"}]})):
            self.assertIsNone(await ExchangeService.get_okex_usdt_price())
        with self.mock_transport(lambda _: httpx.Response(200, json={
            "status":"error","err-msg":"invalid symbol"})):
            self.assertIsNone(await ExchangeService.get_huobi_usdt_price())
        self.assertEqual(ExchangeService._price_cache, {})

    async def test_expired_price_is_never_reused_on_failure(self):
        ExchangeService._price_cache["okx"] = (float("-inf"), 6.676)
        with self.mock_transport(lambda _: httpx.Response(503)):
            self.assertIsNone(await ExchangeService.get_okex_usdt_price())


C2C_NAMES = ["龙飞小卖部", "三富币行", "大吉.大利", "星辰U商", "福运来商家",
             "见山是山商行", "法拉利商行", "信霖汇", "贝贝商贸", "好姐妹商行", "多余商行"]


class C2CTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ExchangeService._c2c_cache = None
        ExchangeService._price_cache.clear()
        self.addCleanup(ExchangeService._price_cache.clear)

    def mock_transport(self, handler):
        original_client = httpx.AsyncClient
        return patch.object(module.httpx, "AsyncClient",
                            side_effect=lambda **kwargs: original_client(
                                transport=httpx.MockTransport(handler), **kwargs))

    def books(self, prices=None, names=None):
        prices = prices or ["7.13"] * 11
        names = names or C2C_NAMES
        return {"code": 0, "data": {"sell": [
            {"price": p, "nickName": " " + n + " "} for p, n in zip(prices, names)]}}

    async def test_c2c_top10_parse_headers_and_cache(self):
        calls = []
        def respond(request):
            calls.append(request)
            self.assertEqual(request.url.host, "www.okx.com")
            self.assertEqual(request.url.path, "/v3/c2c/tradingOrders/books")
            self.assertEqual(request.url.params["side"], "sell")
            self.assertEqual(request.url.params["quoteCurrency"], "CNY")
            self.assertEqual(request.url.params["baseCurrency"], "USDT")
            self.assertIn("Mozilla", request.headers["user-agent"])
            self.assertEqual(request.headers["accept"], "application/json")
            return httpx.Response(200, json=self.books())
        with self.mock_transport(respond):
            top = await ExchangeService.get_okex_c2c_top10()
            self.assertEqual(len(top), 10)
            self.assertEqual(top[2], {"price": 7.13, "price_str": "7.13", "nick_name": "大吉.大利"})
            top.clear()  # caller mutation must not corrupt the cache
            self.assertEqual(len(await ExchangeService.get_okex_c2c_top10()), 10)
            self.assertEqual(len(calls), 1)
            ExchangeService._c2c_cache = (float("-inf"), ExchangeService._c2c_cache[1])
            await ExchangeService.get_okex_c2c_top10()
            self.assertEqual(len(calls), 2)

    async def test_c2c_errors_return_none_and_keep_index(self):
        for resp in (httpx.Response(503), httpx.Response(200, json={"code": 1}),
                     httpx.Response(200, json={"code": 0, "data": {"sell": []}}),
                     httpx.Response(200, json={"code": 0, "data": {"sell": [{"price": "NaN"}]}})):
            ExchangeService._c2c_cache = None
            with self.mock_transport(lambda _, r=resp: r):
                self.assertIsNone(await ExchangeService.get_okex_c2c_top10())
        with self.mock_transport(lambda _: httpx.Response(200, json={"code": "0", "data": [
                {"instId": "USDT-CNY", "idxPx": "6.676"}]})):
            self.assertEqual(await ExchangeService.get_okex_usdt_price(), 6.676)


def _load_query():
    import sys
    root = str(pathlib.Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from src.handlers import query
    return query


class ZFormatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.query = _load_query()
        except ImportError as exc:  # Telegram deps unavailable
            raise unittest.SkipTest(str(exc))

    def sample(self, n=10):
        return [{"price": 7.13, "price_str": "7.13", "nick_name": name}
                for name in C2C_NAMES[:n]]

    def test_regex_matches_amounts(self):
        rx = self.query.Z_AMOUNT_RE
        for text, amount in (("z0", "0"), ("Z0", "0"), ("/z0", "0"), ("z1000", "1000"),
                             ("Z500.5", "500.5"), (" /Z12.25 ", "12.25")):
            m = rx.match(text)
            self.assertIsNotNone(m, text)
            self.assertEqual(m.group(1), amount)
        for text in ("z", "h0", "z1.2.3", "za", "+1000", "z0 1"):
            self.assertIsNone(rx.match(text), text)

    def test_z0_exact_format(self):
        expected = "\n".join([
            "欧易 => 所有商家实时交易汇率Top10", "",
            "01)  7.13  龙飞小卖部",
            "02)  7.13  三富币行",
            "03)  7.13  大吉.大利    👈",
            "04)  7.13  星辰U商",
            "05)  7.13  福运来商家",
            "06)  7.13  见山是山商行",
            "07)  7.13  法拉利商行",
            "08)  7.13  信霖汇",
            "09)  7.13  贝贝商贸",
            "10)  7.13  好姐妹商行", "",
            "💰 0 / 7.13 = 0"])
        self.assertEqual(self.query.format_okex_c2c_top10(self.sample(), 0), expected)

    def test_amount_calculation(self):
        q = self.query
        self.assertTrue(q.format_okex_c2c_top10(self.sample(), 1000).endswith("💰 1000 / 7.13 = 140.25"))
        self.assertTrue(q.format_okex_c2c_top10(self.sample(), 500.5).endswith("💰 500.5 / 7.13 = 70.2")
                        or q.format_okex_c2c_top10(self.sample(), 500.5).endswith("💰 500.5 / 7.13 = 70.20"))
        self.assertTrue(q.format_okex_c2c_top10(self.sample(), 14.26).endswith("💰 14.26 / 7.13 = 2"))

    def test_short_list_uses_last_as_reference(self):
        text = self.query.format_okex_c2c_top10(self.sample(2), 0)
        self.assertIn("02)  7.13  三富币行    👈", text)
        self.assertNotIn("01)  7.13  龙飞小卖部    👈", text)


class ZHandlerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.query = _load_query()
        except ImportError as exc:
            raise unittest.SkipTest(str(exc))

    async def run_query(self, text, top10, index=None):
        from unittest.mock import AsyncMock, MagicMock
        update = MagicMock()
        update.message.text = text
        update.message.reply_text = AsyncMock()
        svc = self.query.ExchangeService
        with patch.object(svc, "get_okex_c2c_top10", AsyncMock(return_value=top10)), \
             patch.object(svc, "get_okex_usdt_price", AsyncMock(return_value=index)):
            await self.query.query_okex_price(update, MagicMock())
        return update.message.reply_text.call_args[0][0]

    async def test_handler_amount_and_fallback(self):
        top = [{"price": 7.13, "price_str": "7.13", "nick_name": n} for n in C2C_NAMES[:10]]
        self.assertTrue((await self.run_query("Z1000", top)).endswith("💰 1000 / 7.13 = 140.25"))
        self.assertTrue((await self.run_query("/z0", top)).endswith("💰 0 / 7.13 = 0"))
        self.assertIn("指数参考价", await self.run_query("z0", None, 6.676))
        self.assertEqual(await self.run_query("z0", None, None), "❌ 获取欧易价格失败")
