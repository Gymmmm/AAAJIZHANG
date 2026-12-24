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
