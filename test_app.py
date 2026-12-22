import asyncio
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("API_KEY", "test-api-key")

import app as service


class HealthCheckTests(unittest.TestCase):
    def test_cookies_keep_health_available_when_po_server_is_down(self):
        with patch.object(service, "_bgutil_is_reachable", return_value=False), patch.object(
            service, "YT_COOKIES_FILE", "cookies.txt"
        ):
            response = asyncio.run(service.health())

        self.assertEqual(response["status"], "degraded")
        self.assertEqual(response["po_token_server"], "unreachable")
        self.assertTrue(response["cookies_loaded"])

    def test_health_is_unavailable_without_cookies_or_po_server(self):
        with patch.object(service, "_bgutil_is_reachable", return_value=False), patch.object(
            service, "YT_COOKIES_FILE", None
        ):
            response = asyncio.run(service.health())

        self.assertEqual(response.status_code, 503)


class YtdlpAttemptsTests(unittest.TestCase):
    video_url = "https://www.youtube.com/watch?v=27YN8AExBqc"

    def build_attempts(self):
        return service._build_ytdlp_attempts(
            self.video_url, ["yt-dlp"], "audio.%(ext)s"
        )

    def test_cookie_attempt_precedes_default_guest_fallback(self):
        with tempfile.NamedTemporaryFile() as cookies, patch.multiple(
            service, YT_COOKIES_FILE=cookies.name, PRIMARY_PLAYER_CLIENT=""
        ):
            attempts = self.build_attempts()

        self.assertEqual(len(attempts), 2)
        cookie_command, cookie_label = attempts[0]
        guest_command, guest_label = attempts[1]
        self.assertEqual(cookie_label, "cookies")
        self.assertEqual(guest_label, "guest")
        self.assertEqual(cookie_command[cookie_command.index("--cookies") + 1], cookies.name)
        self.assertNotIn("--cookies", guest_command)
        self.assertNotIn("player_client=", " ".join(cookie_command))
        self.assertNotIn("player_skip=", " ".join(cookie_command))

    def test_custom_primary_is_limited_to_cookie_attempt(self):
        with tempfile.NamedTemporaryFile() as cookies, patch.multiple(
            service, YT_COOKIES_FILE=cookies.name, PRIMARY_PLAYER_CLIENT="tv"
        ):
            attempts = self.build_attempts()

        cookie_command = " ".join(attempts[0][0])
        guest_command = " ".join(attempts[1][0])
        self.assertIn("player_client=tv", cookie_command)
        self.assertNotIn("player_client=", guest_command)


if __name__ == "__main__":
    unittest.main()