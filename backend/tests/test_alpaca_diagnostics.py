import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from routes.alpaca import (
    AlpacaConfigurationError,
    AlpacaReadOnlyClient,
    _configuration_status,
    alpaca_connection_test,
    alpaca_status,
)


VALID_ENV = {
    "ALPACA_API_KEY": "paper-key-placeholder",
    "ALPACA_API_SECRET": "paper-secret-placeholder",
    "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
    "ALPACA_DATA_URL": "https://data.alpaca.markets",
    "ALPACA_PAPER_ONLY": "true",
    "ALPACA_LIVE_ENABLED": "false",
}


class AlpacaReadOnlyDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_reports_safe_configuration_without_secret_values(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            result = await alpaca_status()
        self.assertTrue(result["configured"])
        self.assertTrue(result["paper_endpoint_configured"])
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_orders_enabled"])
        self.assertNotIn("paper-key-placeholder", str(result))
        self.assertNotIn("paper-secret-placeholder", str(result))

    def test_client_refuses_live_endpoint_even_when_paper_flag_is_set(self):
        env = {**VALID_ENV, "ALPACA_BASE_URL": "https://api.alpaca.markets"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AlpacaConfigurationError):
                AlpacaReadOnlyClient()

    def test_client_requires_explicit_live_disabled_flag(self):
        env = {**VALID_ENV, "ALPACA_LIVE_ENABLED": "true"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AlpacaConfigurationError):
                AlpacaReadOnlyClient()

    def test_client_requires_paper_only_flag(self):
        env = {**VALID_ENV, "ALPACA_PAPER_ONLY": "false"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AlpacaConfigurationError):
                AlpacaReadOnlyClient()

    def test_client_exposes_no_order_mutation_methods(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            client = AlpacaReadOnlyClient()
        self.assertFalse(hasattr(client, "submit_order"))
        self.assertFalse(hasattr(client, "cancel_order"))
        self.assertFalse(hasattr(client, "replace_order"))
        self.assertFalse(hasattr(client, "transfer_funds"))

    async def test_connection_test_fails_closed_when_live_execution_flag_is_enabled(self):
        env = {**VALID_ENV, "ALPACA_LIVE_ENABLED": "true"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(HTTPException) as raised:
                await alpaca_connection_test()
        self.assertEqual(raised.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
