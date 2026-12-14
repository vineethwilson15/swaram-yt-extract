import os
import tempfile
import unittest
from unittest.mock import patch

with patch.dict(os.environ, {"API_KEY": "test-key"}):
    import app


class YtdlpAttemptsTests(unittest.TestCase):
    video_url = "https://www.youtube.com/watch?v=QeyfTY7gJrQ"

    def build_attempts(self):
        return app._build_ytdlp_attempts(
            self.video_url, ["yt-dlp"], "audio.%(ext)s"
        )

    def test_guest_uses_default_clients_and_watch_page(self):
        for skip_manifests in (False, True):
            with self.subTest(skip_manifests=skip_manifests), patch.multiple(
                app, YT_COOKIES_FILE=None, SKIP_MANIFESTS=skip_manifests
            ):
                attempts = self.build_attempts()
                self.assertEqual(len(attempts), 1)
                command, _ = attempts[0]
                self.assertNotIn("--cookies", command)
                self.assertNotIn("player_client=", " ".join(command))
                self.assertNotIn("player_skip=", " ".join(command))
                self.assertEqual(command[-3:], ["-o", "audio.%(ext)s", self.video_url])
                self.assertEqual("--extractor-args" in command, skip_manifests)

    def test_cookie_attempts_bootstrap_before_guest_fallback(self):
        with tempfile.NamedTemporaryFile() as cookies, patch.multiple(
            app, YT_COOKIES_FILE=cookies.name, PRIMARY_PLAYER_CLIENT="web_creator"
        ):
            attempts = self.build_attempts()
            self.assertEqual(len(attempts), 3)
            for (command, _), client in zip(attempts[:2], ("web_creator", "mweb")):
                self.assertIn(f"player_client={client}", " ".join(command))
                self.assertEqual(command[command.index("--cookies") + 1], cookies.name)
            self.assertNotIn("--cookies", attempts[-1][0])
            self.assertNotIn("player_client=", " ".join(attempts[-1][0]))
            for command, _ in attempts:
                self.assertNotIn("player_skip=", " ".join(command))

    def test_custom_primary_preserves_creator_fallback(self):
        with tempfile.NamedTemporaryFile() as cookies, patch.multiple(
            app, YT_COOKIES_FILE=cookies.name, PRIMARY_PLAYER_CLIENT="tv"
        ):
            commands = [" ".join(command) for command, _ in self.build_attempts()]
            self.assertEqual(len(commands), 4)
            for command, client in zip(commands, ("tv", "web_creator", "mweb")):
                self.assertIn(f"player_client={client}", command)
            self.assertNotIn("--cookies", commands[-1])


if __name__ == "__main__":
    unittest.main()
