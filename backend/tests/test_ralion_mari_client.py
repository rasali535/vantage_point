import unittest
from unittest.mock import AsyncMock, patch

from agents.ralion_mari_client import RalionMariClient, RalionMariNotConfigured


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class RalionMariClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_sends_bearer_key_and_json_advisory_request(self):
        client = RalionMariClient()
        client.url = "https://example.test/intelligence"
        client.api_key = "test-secret"
        response = _Response({"success": True, "answer": '{"summary":"Volatility elevated"}'})
        post = AsyncMock(return_value=response)

        class FakeAsyncClient:
            def __init__(self, timeout):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, *args, **kwargs):
                return await post(*args, **kwargs)

        with patch("agents.ralion_mari_client.httpx.AsyncClient", FakeAsyncClient):
            result = await client.analyse(
                pair="XAU/USD", ticker={"last": 2000}, market={"summary": "market"},
                technical={"trend": "uptrend"}, risk={"warnings": []},
                deterministic_proposal={"action": "BUY", "confidence": 0.7},
                performance={"status": "insufficient_closed_history"},
            )

        self.assertEqual(result, '{"summary":"Volatility elevated"}')
        args, kwargs = post.await_args
        self.assertEqual(args[0], "https://example.test/intelligence")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-secret")
        self.assertEqual(kwargs["json"]["responseFormat"], "json")
        self.assertIn("Do not issue BUY, SELL, HOLD", kwargs["json"]["query"])

    async def test_client_rejects_unsuccessful_response(self):
        client = RalionMariClient()
        client.url = "https://example.test/intelligence"
        client.api_key = "test-secret"

        class FakeAsyncClient:
            def __init__(self, timeout): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, *args, **kwargs):
                return _Response({"success": False, "error": "unauthorized"})

        with patch("agents.ralion_mari_client.httpx.AsyncClient", FakeAsyncClient):
            with self.assertRaisesRegex(RuntimeError, "unsuccessful"):
                await client.analyse(
                    pair="XAU/USD", ticker={}, market={}, technical={}, risk={},
                    deterministic_proposal={}, performance={},
                )

    async def test_client_requires_server_side_credentials(self):
        client = RalionMariClient()
        client.url = ""
        client.api_key = ""
        with self.assertRaises(RalionMariNotConfigured):
            await client.analyse(
                pair="XAU/USD", ticker={}, market={}, technical={}, risk={},
                deterministic_proposal={}, performance={},
            )

    async def test_monthly_request_quota_error_opens_until_next_utc_month(self):
        import httpx
        from agents.ralion_mari_client import RalionMariHTTPError

        client = RalionMariClient()
        client.url = "https://example.test/intelligence"
        client.api_key = "test-secret"
        client.min_request_interval_seconds = 0

        class FakeAsyncClient:
            calls = 0
            def __init__(self, timeout): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, *args, **kwargs):
                type(self).calls += 1
                request = httpx.Request("POST", "https://example.test/intelligence")
                return httpx.Response(
                    429, json={"code": "MARI_API_REQUEST_LIMIT_REACHED"},
                    request=request,
                )

        with patch("agents.ralion_mari_client.httpx.AsyncClient", FakeAsyncClient):
            with self.assertRaises(RalionMariHTTPError) as first:
                await client.analyse(
                    pair="BTC/USD", ticker={}, market={}, technical={}, risk={},
                    deterministic_proposal={}, performance={},
                )
            with self.assertRaises(RalionMariHTTPError) as second:
                await client.analyse(
                    pair="ETH/USD", ticker={}, market={}, technical={}, risk={},
                    deterministic_proposal={}, performance={},
                )
        self.assertEqual(first.exception.error_code, "MARI_API_REQUEST_LIMIT_REACHED")
        self.assertEqual(second.exception.error_code, "MARI_API_REQUEST_LIMIT_REACHED")
        self.assertGreater(first.exception.retry_after_seconds, 0)
        self.assertEqual(FakeAsyncClient.calls, 1)

    async def test_monthly_quota_breaker_exposes_state_and_clears_after_reset(self):
        from datetime import datetime, timedelta, timezone

        client = RalionMariClient()
        client._quota_exhausted_code = "MARI_API_REQUEST_LIMIT_REACHED"
        client._quota_reset_at = datetime.now(timezone.utc) + timedelta(hours=1)

        self.assertTrue(client.quota_exhausted)
        self.assertIsNotNone(client.quota_reset_at)

        client._quota_reset_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.assertFalse(client.quota_exhausted)
        self.assertIsNone(client.quota_reset_at)
        self.assertIsNone(client._quota_exhausted_code)

    async def test_client_paces_requests_and_obeys_retry_after(self):
        import httpx
        from agents.ralion_mari_client import RalionMariHTTPError

        client = RalionMariClient()
        client.url = "https://example.test/intelligence"
        client.api_key = "test-secret"
        client.min_request_interval_seconds = 0

        class FakeAsyncClient:
            calls = 0
            def __init__(self, timeout): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, *args, **kwargs):
                type(self).calls += 1
                request = httpx.Request("POST", "https://example.test/intelligence")
                if type(self).calls == 1:
                    return httpx.Response(429, headers={"Retry-After": "1"}, request=request)
                return httpx.Response(200, json={"success": True, "answer": "advisory"}, request=request)

        with patch("agents.ralion_mari_client.httpx.AsyncClient", FakeAsyncClient):
            with self.assertRaises(RalionMariHTTPError) as raised:
                await client.analyse(
                    pair="BTC/USD", ticker={}, market={}, technical={}, risk={},
                    deterministic_proposal={}, performance={},
                )
            self.assertEqual(raised.exception.status_code, 429)
            self.assertEqual(raised.exception.retry_after_seconds, 1.0)
            answer = await client.analyse(
                pair="ETH/USD", ticker={}, market={}, technical={}, risk={},
                deterministic_proposal={}, performance={},
            )
        self.assertEqual(answer, "advisory")
        self.assertEqual(FakeAsyncClient.calls, 2)

    async def test_client_exposes_http_status_without_response_body(self):
        import httpx
        from agents.ralion_mari_client import RalionMariHTTPError

        client = RalionMariClient()
        client.url = "https://example.test/intelligence"
        client.api_key = "test-secret"

        class FakeAsyncClient:
            def __init__(self, timeout): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, *args, **kwargs):
                request = httpx.Request("POST", "https://example.test/intelligence")
                response = httpx.Response(401, request=request, text="sensitive response body")
                return response

        with patch("agents.ralion_mari_client.httpx.AsyncClient", FakeAsyncClient):
            with self.assertRaises(RalionMariHTTPError) as raised:
                await client.analyse(
                    pair="BTC/USD", ticker={}, market={}, technical={}, risk={},
                    deterministic_proposal={}, performance={},
                )
        self.assertEqual(raised.exception.status_code, 401)
        self.assertNotIn("sensitive", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
