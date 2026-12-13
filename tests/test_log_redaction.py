import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.logger import RedactingFormatter, sanitize_secrets
from app.providers.base import ChatTurn
from app.providers.gemini import GeminiProvider


class SecretRedactionTests(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_secrets_masks_patterns_and_configured_values(self):
        with patch("app.core.logger.settings") as mock_settings:
            mock_settings.BOT_TOKEN = "999999:AAABBBCCCDDDEEEFFF"
            mock_settings.OPENROUTER_API_KEY = "sk-or-v1-secretkey1234567890"
            mock_settings.GEMINI_API_KEY = "AIzaSyDummySecretKey1234567890"
            mock_settings.AI_HORDE_API_KEY = "0000000000"
            mock_settings.DB_PASSWORD = "super_db_password_42"

            sample = (
                "Authorization: Bearer abcdefgh12345678 | "
                "https://api.telegram.org/bot123456:XYZ_1234567890abcdef/getUpdates | "
                "https://generativelanguage.googleapis.com/v1beta/models/x?key=AIzaSyDummySecretKey1234567890 | "
                "postgresql+asyncpg://tg_ai_user:super_db_password_42@tg_ai_postgres:5432/tg_ai_bot | "
                "key=sk-or-v1-secretkey1234567890 | "
                "raw=999999:AAABBBCCCDDDEEEFFF"
            )
            cleaned = sanitize_secrets(sample)

            for leaked in (
                "abcdefgh12345678",
                "XYZ_1234567890abcdef",
                "AIzaSyDummySecretKey1234567890",
                "super_db_password_42",
                "sk-or-v1-secretkey1234567890",
                "999999:AAABBBCCCDDDEEEFFF",
            ):
                self.assertNotIn(leaked, cleaned)
            self.assertIn("[REDACTED]", cleaned)

    def test_redacting_formatter_masks_exception_tracebacks(self):
        formatter = RedactingFormatter("%(levelname)s %(message)s")
        try:
            raise RuntimeError("Upstream failed with Bearer secret_token_987654321 and ?key=secret_query_val")
        except RuntimeError:
            import sys
            record = logging.LogRecord(
                name="test",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="Provider error",
                args=(),
                exc_info=sys.exc_info(),
            )
        rendered = formatter.format(record)
        self.assertNotIn("secret_token_987654321", rendered)
        self.assertNotIn("secret_query_val", rendered)
        self.assertIn("[REDACTED]", rendered)

    async def test_gemini_sends_api_key_in_header_not_url(self):
        provider = GeminiProvider(api_key="AIzaSyTestHeaderOnlyKey123456789")
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
        }
        mock_client = AsyncMock()
        mock_client.post.return_value = fake_resp
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_client
        mock_cm.__aexit__.return_value = False

        with patch("app.providers.gemini.httpx.AsyncClient", return_value=mock_cm):
            text = await provider.generate_response(
                model_id="gemini-1.5-flash",
                messages=[ChatTurn(role="user", content="hello")],
            )

        self.assertEqual(text, "ok")
        called_url = mock_client.post.call_args.args[0]
        called_headers = mock_client.post.call_args.kwargs["headers"]
        self.assertNotIn("AIzaSyTestHeaderOnlyKey123456789", called_url)
        self.assertNotIn("?key=", called_url)
        self.assertEqual(called_headers["x-goog-api-key"], "AIzaSyTestHeaderOnlyKey123456789")


if __name__ == "__main__":
    unittest.main()