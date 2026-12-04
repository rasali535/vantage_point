import unittest
from unittest.mock import patch

from routes.trading import get_models_readiness


class ModelReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_readiness_reports_ralion_mari_and_deterministic_controls(self):
        with patch.dict(
            "os.environ",
            {
                "RALION_MARI_BASE_URL": "https://example.invalid/api/mari",
                "RALION_MARI_API_KEY": "test-only-key",
                "RALION_MARI_ADVISORY_ENABLED": "true",
            },
        ):
            result = await get_models_readiness()

        self.assertEqual(result["provider"], "ralion_mari")
        self.assertIsNone(result["chat_model"])
        self.assertFalse(result["chat_configured"])
        self.assertTrue(result["strategy_advisory_enabled"])
        self.assertEqual(result["decision_engine"], "deterministic")
        self.assertEqual(result["risk_engine"], "deterministic_and_authoritative")
        self.assertEqual(result["execution_mode"], "paper_only")

    async def test_readiness_fails_closed_without_mari_credentials(self):
        with patch.dict(
            "os.environ",
            {
                "RALION_MARI_BASE_URL": "",
                "RALION_MARI_API_KEY": "",
                "RALION_MARI_ADVISORY_ENABLED": "true",
            },
        ):
            result = await get_models_readiness()

        self.assertEqual(result["provider"], "not_configured")
        self.assertFalse(result["strategy_advisory_enabled"])


if __name__ == "__main__":
    unittest.main()
