import os
import unittest
from unittest.mock import patch

from routes.mari import get_mari_status
from agents.ralion_mari_client import ralion_mari_client


class MariStatusRouteTests(unittest.TestCase):
    def test_disabled_status_does_not_query_database(self):
        with patch.dict(os.environ, {"RALION_MARI_ADVISORY_ENABLED": "false"}):
            with patch("routes.mari.get_database") as get_database:
                result = __import__("asyncio").run(get_mari_status())
        self.assertEqual(result["status"], "disabled")
        self.assertTrue(result["advisory_only"])
        self.assertFalse(result["decision_authority"])
        get_database.assert_not_called()

    def test_missing_credentials_are_reported_without_exposing_secrets(self):
        original_url, original_key = ralion_mari_client.url, ralion_mari_client.api_key
        try:
            ralion_mari_client.url = ""
            ralion_mari_client.api_key = ""
            with patch.dict(os.environ, {"RALION_MARI_ADVISORY_ENABLED": "true"}):
                result = __import__("asyncio").run(get_mari_status())
            self.assertEqual(result["status"], "missing_configuration")
            self.assertFalse(result["configured"])
            self.assertNotIn("api_key", result)
            self.assertNotIn("secret", str(result).lower())
        finally:
            ralion_mari_client.url, ralion_mari_client.api_key = original_url, original_key


if __name__ == "__main__":
    unittest.main()
