import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("API_KEY", "test-api-key")

import app as service


class HealthCheckTests(unittest.TestCase):
    def test_cookie_fallback_is_healthy_when_po_token_server_is_unreachable(self):
        with patch.object(service, "_bgutil_is_reachable", return_value=False), patch.object(
            service, "YT_COOKIES_FILE", "configured-cookies.txt"
        ), patch.object(service.os.path, "isfile", return_value=True):
            response = asyncio.run(service.health())

        self.assertIsInstance(response, dict)
        payload = response
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(payload["po_token_server"], "unreachable")
        self.assertTrue(payload["cookies_loaded"])

    def test_health_is_unavailable_without_either_auth_method(self):
        with patch.object(service, "_bgutil_is_reachable", return_value=False), patch.object(
            service, "YT_COOKIES_FILE", None
        ):
            response = asyncio.run(service.health())

        self.assertEqual(response.status_code, 503)


class ExtractionFailureTests(unittest.TestCase):
    def test_ambiguous_unavailable_content_is_not_reported_as_missing(self):
        for error in (
            "ERROR: This content isn’t available.",
            "ERROR: This content isn't available.",
            "ERROR: Video unavailable. This content isn’t available.",
        ):
            with self.subTest(error=error), self.assertRaises(service.HTTPException) as caught:
                service._raise_for_ytdlp_failure(error, 1, error)

            self.assertEqual(caught.exception.status_code, 502)
            self.assertIn("from this server", caught.exception.detail)

    def test_explicitly_removed_and_private_videos_keep_specific_statuses(self):
        for error, status in (
            ("ERROR: Video unavailable. This video has been removed", 404),
            ("ERROR: Video unavailable. Private video", 403),
        ):
            with self.subTest(error=error), self.assertRaises(service.HTTPException) as caught:
                service._raise_for_ytdlp_failure(error, 1, error)

            self.assertEqual(caught.exception.status_code, status)


class YtdlpProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_unavailable_response_from_all_attempts_is_upstream_failure(self):
        proc = Mock(returncode=1)
        proc.communicate = AsyncMock(return_value=(
            b"", "ERROR: This content isn’t available.".encode()
        ))
        attempts = [(["yt-dlp"], "attempt one"), (["yt-dlp"], "attempt two")]
        with patch.object(
            service, "_build_ytdlp_attempts", return_value=attempts
        ), patch.object(
            asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)
        ):
            with self.assertRaises(service.HTTPException) as caught:
                await service._download_with_ytdlp_process("hBXaCoUnAbE")

        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(proc.communicate.await_count, 2)

    async def test_terminate_kills_and_reaps_running_process(self):
        proc = Mock(returncode=None)
        proc.communicate = AsyncMock(return_value=(b"", b""))

        await service._terminate_ytdlp_process(proc)

        proc.kill.assert_called_once_with()
        proc.communicate.assert_awaited_once_with()

    async def test_timeout_terminates_and_reaps_subprocess(self):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(proc.communicate(), timeout=0.05)

        await service._terminate_ytdlp_process(proc)

        self.assertIsNotNone(proc.returncode)


class InflightDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_handled_download_failure_is_not_logged_as_abandoned(self):
        video_id = "abcdefghijk"

        async def failed_download(_video_id):
            raise service.HTTPException(404, "Video not found or unavailable")

        with patch.object(
            service, "_download_with_ytdlp_limited", failed_download
        ), patch.object(service.logger, "exception") as log_exception:
            with self.assertRaises(service.HTTPException):
                await service._download_with_ytdlp(video_id)

        log_exception.assert_not_called()
        self.assertNotIn(video_id, service._inflight_downloads)
        self.assertNotIn(video_id, service._inflight_waiters)
        self.assertNotIn(video_id, service._inflight_observed)

    async def test_cancelled_last_waiter_cleans_up_completed_download(self):
        video_id = "abcdefghijk"
        release_download = asyncio.Event()
        source = tempfile.NamedTemporaryFile(delete=False)
        source_path = source.name
        source.close()

        async def controlled_download(_video_id):
            await release_download.wait()
            return source_path

        with patch.object(service, "_download_with_ytdlp_limited", controlled_download):
            caller = asyncio.create_task(service._download_with_ytdlp(video_id))
            await asyncio.sleep(0)
            underlying = service._inflight_downloads[video_id]

            caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller

            self.assertIn(video_id, service._inflight_downloads)
            release_download.set()
            await underlying
            await asyncio.sleep(0)

        self.assertFalse(os.path.exists(source_path))
        self.assertNotIn(video_id, service._inflight_downloads)
        self.assertNotIn(video_id, service._inflight_waiters)
        self.assertNotIn(video_id, service._inflight_observed)


if __name__ == "__main__":
    unittest.main()
