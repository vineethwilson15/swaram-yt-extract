"""
Swaram YouTube Audio Extraction Microservice

Lightweight FastAPI service that extracts audio from YouTube videos using yt-dlp.
Designed to run on free platforms (Render, etc.) where youtube.com is accessible.

Authentication: Cookies are preferred when configured; PO Tokens (via bgutil HTTP
server on localhost:4416) provide the fallback for cloud IP extraction.

Called by the main chord-service on HF Spaces when Piped proxy fails.
"""

import os
import glob
import re
import asyncio
import shutil
import tempfile
import logging
import time
import base64
import urllib.request
import urllib.error
from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
VERSION = "3.0.0"
MAX_FILE_SIZE = 50 * 1024 * 1024       # 50 MB
MAX_DURATION_SEC = 600                   # 10 min
DOWNLOAD_TIMEOUT = 120                   # seconds (includes PO token generation)
MIN_AUDIO_BYTES = 10_000                 # 10 KB
MAX_AUDIO_BITRATE = 96                   # Compact audio that remains suitable for BTC chords (kbps)
MAX_CONCURRENT_EXTRACTIONS = max(1, int(os.getenv("MAX_CONCURRENT_EXTRACTIONS", "1")))
CONCURRENT_FRAGMENTS = max(1, int(os.getenv("YT_CONCURRENT_FRAGMENTS", "2")))
FORMAT_SORT = os.getenv("YT_FORMAT_SORT", "+size,+br,proto:https:m3u8_native:m3u8")
PRIMARY_PLAYER_CLIENT = os.getenv("YT_PRIMARY_CLIENT", "web_creator").strip()
SKIP_MANIFESTS = os.getenv("YT_SKIP_MANIFESTS", "1").strip().lower() not in {"0", "false", "no"}
CHECK_FORMATS = os.getenv("YT_CHECK_FORMATS", "1").strip().lower() in {"1", "true", "yes"}
EXTRACTOR_RETRIES = max(1, int(os.getenv("YT_EXTRACTOR_RETRIES", "1")))
YT_VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')

# API key shared with HF Spaces backend (required environment variable)
API_KEY = os.getenv("API_KEY", "").strip()
if not API_KEY:
    raise RuntimeError("API_KEY environment variable is required")

# yt-dlp cache directory — stores nsig cache, EJS solver, etc.
YTDLP_CACHE_DIR = "/app/.ytdlp-cache"

# YouTube cookies — preferred authentication for cloud IP extraction.
# PO tokens (via bgutil server on localhost:4416) are the fallback method.
# Set YT_COOKIES_B64 env var to base64-encoded Netscape cookies.txt content
# ONLY if PO tokens alone are insufficient (rare).
YT_COOKIES_FILE = None  # Set at startup if cookies are available

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("yt-extract")

# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(title="Swaram YT Extract", version=VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

# Track temp files for cleanup
_active_files: set[str] = set()
_extraction_slots = asyncio.Semaphore(MAX_CONCURRENT_EXTRACTIONS)
_inflight_downloads: dict[str, asyncio.Task[str]] = {}
_inflight_waiters: dict[str, int] = {}
_inflight_observed: dict[str, bool] = {}
_diagnostic_task: asyncio.Task | None = None


@app.on_event("startup")
def _init_cookies():
    """Decode YT_COOKIES_B64 env var to a cookies.txt file on startup (optional fallback)."""
    global YT_COOKIES_FILE
    cookies_b64 = os.getenv("YT_COOKIES_B64", "")
    if not cookies_b64:
        logger.info("YT_COOKIES_B64 not set — using PO tokens only")
        return
    try:
        cookies_bytes = base64.b64decode(cookies_b64)
        tmp = tempfile.NamedTemporaryFile(
            mode="wb", suffix=".txt", prefix="yt_cookies_", delete=False
        )
        tmp.write(cookies_bytes)
        tmp.close()
        YT_COOKIES_FILE = tmp.name
        logger.info(f"YouTube cookies loaded as fallback ({len(cookies_bytes)} bytes)")
    except Exception as e:
        logger.error(f"Failed to decode YT_COOKIES_B64: {e}")


BGUTIL_SERVER_URL = "http://127.0.0.1:4416"
BGUTIL_READY = False


def _bgutil_is_reachable() -> bool:
    try:
        req = urllib.request.Request(f"{BGUTIL_SERVER_URL}/ping", method="GET")
        with urllib.request.urlopen(req, timeout=1) as response:
            return response.status == 200
    except urllib.error.HTTPError:
        return False
    except Exception:
        return False


async def _wait_for_bgutil(timeout: float = 15.0) -> bool:
    global BGUTIL_READY
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await asyncio.to_thread(_bgutil_is_reachable):
            BGUTIL_READY = True
            return True
        await asyncio.sleep(0.5)
    BGUTIL_READY = False
    return False


@app.on_event("startup")
def _check_bgutil_server():
    """Wait briefly for bgutil before advertising the service as ready."""
    global BGUTIL_READY
    for _ in range(20):
        if _bgutil_is_reachable():
            BGUTIL_READY = True
            logger.info(f"bgutil PO token server reachable on {BGUTIL_SERVER_URL}")
            return
        time.sleep(0.5)
    logger.error(f"bgutil PO token server is unreachable on {BGUTIL_SERVER_URL}")


@app.on_event("startup")
async def _start_youtube_diagnostics():
    """Run guest metadata probes only when YT_DIAGNOSTIC_VIDEO_ID is configured."""
    global _diagnostic_task
    video_id = os.getenv("YT_DIAGNOSTIC_VIDEO_ID", "").strip()
    if not video_id:
        return
    if not YT_VIDEO_ID_RE.fullmatch(video_id):
        logger.error("YT_DIAGNOSTIC_VIDEO_ID must be an 11-character YouTube video ID")
        return
    _diagnostic_task = asyncio.create_task(_diagnose_youtube_access(video_id))


@app.on_event("shutdown")
async def _stop_youtube_diagnostics():
    if _diagnostic_task and not _diagnostic_task.done():
        _diagnostic_task.cancel()
        try:
            await _diagnostic_task
        except asyncio.CancelledError:
            pass


async def _diagnose_youtube_access(video_id: str):
    """Compare guest metadata access without logging raw yt-dlp output."""
    environment = _ytdlp_environment()
    environment.pop("API_KEY", None)
    environment.pop("YT_COOKIES_B64", None)
    for label, probe_id in (("requested", video_id), ("reference", "dQw4w9WgXcQ")):
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "yt-dlp", "--ignore-config", "--no-cache-dir", "--skip-download",
                "--no-playlist", "--no-warnings", "--socket-timeout", "10",
                "--retries", "0", "--extractor-retries", "0",
                "--js-runtimes", "node", "--remote-components", "ejs:github",
                "--print", "%(availability)s",
                f"https://www.youtube.com/watch?v={probe_id}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=45)
            if proc.returncode == 0:
                availability = stdout.decode(errors="replace").strip()
                if availability not in {
                    "public", "unlisted", "private", "needs_auth",
                    "subscriber_only", "premium_only", "unknown", "NA",
                }:
                    availability = "unknown"
                logger.info(
                    "[youtube-diagnostic] %s video: metadata accessible; availability=%s",
                    label, availability,
                )
            else:
                error = stderr.decode(errors="replace").casefold().replace("’", "'")
                if "isn't available" in error or "video unavailable" in error:
                    reason = "unavailable"
                elif "sign in" in error or "not a bot" in error:
                    reason = "authentication required"
                elif "429" in error or "too many requests" in error:
                    reason = "rate limited"
                elif "403" in error or "forbidden" in error:
                    reason = "HTTP 403"
                else:
                    reason = "other yt-dlp error"
                logger.warning(
                    "[youtube-diagnostic] %s video: metadata failed; reason=%s; exit=%s",
                    label, reason, proc.returncode,
                )
        except asyncio.TimeoutError:
            await _terminate_ytdlp_process(proc)
            logger.warning("[youtube-diagnostic] %s video: metadata timed out", label)
        except asyncio.CancelledError:
            await _terminate_ytdlp_process(proc)
            raise
        except OSError:
            logger.exception("[youtube-diagnostic] %s video: failed to start yt-dlp", label)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
async def verify_api_key(x_api_key: str = Header(None)):
    """Verify the required API key."""
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/")
@app.head("/")
async def root():
    return {"service": "Swaram YT Extract", "version": VERSION, "status": "ok"}


@app.get("/health")
@app.head("/health")
async def health():
    global BGUTIL_READY
    BGUTIL_READY = await asyncio.to_thread(_bgutil_is_reachable)
    cookies_available = bool(YT_COOKIES_FILE and os.path.isfile(YT_COOKIES_FILE))
    service_ready = BGUTIL_READY or cookies_available
    payload = {
        "status": "ok" if BGUTIL_READY else "degraded",
        "version": VERSION,
        "po_token_server": "ok" if BGUTIL_READY else "unreachable",
        "cookies_loaded": cookies_available,
    }
    if not service_ready:
        return JSONResponse(payload, status_code=503)
    return payload


@app.get("/extract", dependencies=[Depends(verify_api_key)])
async def extract_audio(video_id: str):
    """
    Extract audio from a YouTube video and return the file.

    Query params:
        video_id: 11-character YouTube video ID (SSRF-safe: no arbitrary URLs)

    Returns:
        Audio file (M4A/WebM) as streaming download

    Security:
        - Only accepts validated 11-char video IDs (no arbitrary URL injection)
        - Required API key auth via X-API-Key header
        - Max duration 10 min, max file size 50 MB
    """
    # Validate video ID (SSRF protection — only IDs, never URLs)
    if not video_id or not YT_VIDEO_ID_RE.match(video_id):
        raise HTTPException(400, "Invalid video_id — must be 11 alphanumeric chars")
    cookies_available = bool(YT_COOKIES_FILE and os.path.isfile(YT_COOKIES_FILE))
    if not cookies_available and not await _wait_for_bgutil():
        raise HTTPException(503, "PO token server is not ready")

    tmp_path = None
    try:
        tmp_path = await _download_with_ytdlp(video_id)

        # Determine media type from extension
        ext = os.path.splitext(tmp_path)[1].lower()
        media_types = {
            ".m4a": "audio/mp4",
            ".webm": "audio/webm",
            ".opus": "audio/opus",
            ".mp3": "audio/mpeg",
            ".ogg": "audio/ogg",
        }
        media_type = media_types.get(ext, "audio/mp4")

        _active_files.add(tmp_path)

        return FileResponse(
            path=tmp_path,
            media_type=media_type,
            filename=f"{video_id}{ext}",
            background=_cleanup_task(tmp_path),
        )
    except HTTPException:
        _safe_unlink(tmp_path)
        raise
    except Exception as e:
        _safe_unlink(tmp_path)
        logger.error(f"Extraction failed for {video_id}: {e}")
        raise HTTPException(502, f"YouTube extraction failed: {str(e)[:200]}")


# ---------------------------------------------------------------------------
# yt-dlp extraction
# ---------------------------------------------------------------------------
async def _download_with_ytdlp(video_id: str) -> str:
    """Coalesce concurrent requests, returning a private response file to each caller."""
    task = _inflight_downloads.get(video_id)
    if task is None:
        task = asyncio.create_task(_download_with_ytdlp_limited(video_id))
        _inflight_downloads[video_id] = task
        _inflight_waiters[video_id] = 0
        _inflight_observed[video_id] = False
        task.add_done_callback(
            lambda completed: _finish_inflight_download(video_id, completed)
        )
    else:
        logger.info(f"[yt-dlp] Joining in-flight extraction for {video_id}")

    _inflight_waiters[video_id] += 1
    try:
        try:
            source_path = await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            _inflight_observed[video_id] = True
            raise
        _inflight_observed[video_id] = True
        return _copy_for_response(source_path)
    finally:
        _inflight_waiters[video_id] -= 1
        if _inflight_waiters[video_id] == 0:
            _finish_inflight_download(video_id, task)


def _finish_inflight_download(video_id: str, task: asyncio.Task[str]):
    """Release completed downloads once no request still needs their source file."""
    if (
        _inflight_downloads.get(video_id) is not task
        or _inflight_waiters.get(video_id, 0) != 0
        or not task.done()
    ):
        return

    _inflight_downloads.pop(video_id, None)
    _inflight_waiters.pop(video_id, None)
    observed = _inflight_observed.pop(video_id, False)
    if task.cancelled():
        return
    try:
        source_path = task.result()
    except Exception:
        if not observed:
            logger.exception(
                f"[yt-dlp] Extraction failed after all waiters left for {video_id}"
            )
    else:
        _safe_unlink(source_path)


async def _download_with_ytdlp_limited(video_id: str) -> str:
    """Run one yt-dlp extraction while the caller holds an extraction slot."""
    wait_started = time.perf_counter()
    async with _extraction_slots:
        queue_time = time.perf_counter() - wait_started
        if queue_time >= 0.1:
            logger.info(
                f"[yt-dlp] {video_id} waited {queue_time:.2f}s for an extraction slot"
            )
        return await _download_with_ytdlp_process(video_id)


async def _download_with_ytdlp_process(video_id: str) -> str:
    """Run one yt-dlp subprocess and return its completed output path."""
    output_handle = tempfile.NamedTemporaryFile(prefix="yt_audio_", delete=False)
    output_base = output_handle.name
    output_handle.close()
    _safe_unlink(output_base)
    output_template = f"{output_base}.%(ext)s"
    proc = None

    try:
        logger.info(f"[yt-dlp] Extracting audio for {video_id}...")
        t0 = time.perf_counter()

        base_cmd = _base_ytdlp_command()
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        attempts = _build_ytdlp_attempts(video_url, base_cmd, output_template)

        full_err = ""
        for attempt_index, (cmd, auth_mode) in enumerate(attempts):
            attempt_started = time.perf_counter()
            for previous_output in glob.glob(f"{output_base}.*"):
                _safe_unlink(previous_output)
            logger.info(f"[yt-dlp] Trying {auth_mode} extraction")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_ytdlp_environment(),
            )

            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=DOWNLOAD_TIMEOUT
            )
            full_err = stderr.decode(errors="replace")
            attempt_elapsed = time.perf_counter() - attempt_started
            logger.info(
                f"[yt-dlp] {auth_mode} attempt {attempt_index + 1}/{len(attempts)} "
                f"finished in {attempt_elapsed:.2f}s (exit {proc.returncode})"
            )

            for line in full_err.split("\n"):
                if "[info]" in line and "format" in line.lower():
                    logger.info(f"[yt-dlp] {line.strip()}")

            if proc.returncode == 0:
                break

            err_lines = [l for l in full_err.split("\n")
                         if l.startswith("ERROR:") or l.startswith("WARNING:") or "Sign in" in l]
            err_msg = "\n".join(err_lines)[:1000] if err_lines else full_err[-500:]
            logger.warning(f"[yt-dlp] {auth_mode} attempt failed (exit {proc.returncode}): {err_msg}")
            if "HTTP Error 429" in full_err or "Too Many Requests" in full_err:
                raise HTTPException(
                    503,
                    "YouTube is temporarily rate-limiting this service; retry later",
                )
            if attempt_index < len(attempts) - 1:
                next_auth_mode = attempts[attempt_index + 1][1]
                logger.info(f"[yt-dlp] Retrying with {next_auth_mode}")
        else:
            _raise_for_ytdlp_failure(full_err, proc.returncode, err_msg)

        elapsed = time.perf_counter() - t0

        # Validate output file
        output_files = [path for path in glob.glob(f"{output_base}.*") if os.path.isfile(path)]
        if len(output_files) != 1:
            raise ValueError("Downloaded file not found")
        output_path = output_files[0]

        file_size = os.path.getsize(output_path)
        if file_size < MIN_AUDIO_BYTES:
            raise ValueError(f"File too small ({file_size} bytes)")
        if file_size > MAX_FILE_SIZE:
            raise ValueError(f"File too large ({file_size} bytes)")

        logger.info(f"[yt-dlp] Success: {file_size/1024/1024:.1f} MB in {elapsed:.1f}s")
        return output_path

    except asyncio.TimeoutError:
        logger.warning(f"[yt-dlp] Timed out after {DOWNLOAD_TIMEOUT}s")
        await _terminate_ytdlp_process(proc)
        for output_file in glob.glob(f"{output_base}.*"):
            _safe_unlink(output_file)
        raise HTTPException(504, "Download timed out — video may be too long")
    except asyncio.CancelledError:
        await _terminate_ytdlp_process(proc)
        for output_file in glob.glob(f"{output_base}.*"):
            _safe_unlink(output_file)
        raise
    except (HTTPException, ValueError):
        await _terminate_ytdlp_process(proc)
        for output_file in glob.glob(f"{output_base}.*"):
            _safe_unlink(output_file)
        raise
    except Exception as e:
        await _terminate_ytdlp_process(proc)
        for output_file in glob.glob(f"{output_base}.*"):
            _safe_unlink(output_file)
        raise ValueError(f"Unexpected error: {e}")


async def _terminate_ytdlp_process(proc):
    if proc is None:
        return
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    await proc.communicate()


def _raise_for_ytdlp_failure(full_err: str, returncode: int, err_msg: str):
    if "HTTP Error 429" in full_err or "Too Many Requests" in full_err:
        raise HTTPException(
            503,
            "YouTube is temporarily rate-limiting this service; retry later",
        )
    if "HTTP Error 403" in full_err or "403: Forbidden" in full_err:
        raise HTTPException(
            503,
            "YouTube rejected this request (HTTP 403). Refresh YT_COOKIES_B64 if the cookies are expired; otherwise this hosting IP may be blocked. Retrying from the same host may continue to fail.",
        )
    if "Sign in to confirm" in full_err or "confirm you're not a bot" in full_err.lower():
        raise HTTPException(503, "YouTube requires login — try again later")
    normalized_error = full_err.casefold().replace("’", "'")
    if "private video" in normalized_error:
        raise HTTPException(403, "This video is private")
    if (
        "video has been removed" in normalized_error
        or "this video does not exist" in normalized_error
    ):
        raise HTTPException(404, "Video not found or removed")
    if (
        "video unavailable" in normalized_error
        or "isn't available" in normalized_error
        or "is not available" in normalized_error
    ):
        raise HTTPException(
            502,
            "YouTube reported this video unavailable from this server; "
            "it may be restricted or inaccessible from the server's location",
        )
    raise ValueError(f"yt-dlp exit {returncode}: {err_msg[:500]}")


def _base_ytdlp_command() -> list[str]:
    command = [
        "yt-dlp",
        "--no-playlist",
        "--no-progress",
        "-f", f"ba[abr<={MAX_AUDIO_BITRATE}]/ba",
        "--match-filter", f"duration <= {MAX_DURATION_SEC}",
        "-S", FORMAT_SORT,
        "--concurrent-fragments", str(CONCURRENT_FRAGMENTS),
        "--cache-dir", YTDLP_CACHE_DIR,
        "--js-runtimes", "node",
        "--remote-components", "ejs:github",
        "--socket-timeout", "15",
        "--retries", "2",
        "--fragment-retries", "1",
        "--extractor-retries", str(EXTRACTOR_RETRIES),
        "--force-ipv4",
        "--force-overwrites",
    ]
    if not CHECK_FORMATS:
        command.append("--no-check-formats")
    return command


def _ytdlp_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment["YT_DLP_POT_PROVIDER_URL"] = BGUTIL_SERVER_URL
    return environment


def _build_ytdlp_attempts(
    video_url: str,
    base_cmd: list[str],
    output_template: str,
) -> list[tuple[list[str], str]]:
    supported_clients = {
        "tv", "web_embedded", "web_creator", "android_vr",
        "tv_downgraded", "mweb", "web_safari",
    }
    primary_client = (
        PRIMARY_PLAYER_CLIENT
        if PRIMARY_PLAYER_CLIENT in supported_clients
        else "web_creator"
    )
    attempts: list[tuple[list[str], str]] = []

    def add_attempt(client_spec: str | None, label: str, cookies: bool = False):
        command = base_cmd.copy()
        extractor_args = []
        if client_spec:
            extractor_args.append(f"player_client={client_spec}")
        if SKIP_MANIFESTS:
            extractor_args.append("skip=hls,dash,translated_subs")
        if extractor_args:
            command.extend(["--extractor-args", "youtube:" + ";".join(extractor_args)])
        if cookies and YT_COOKIES_FILE and os.path.exists(YT_COOKIES_FILE):
            command.extend(["--cookies", YT_COOKIES_FILE])
        command.extend(["-o", output_template])
        command.append(video_url)
        attempts.append((command, label))

    if YT_COOKIES_FILE and os.path.exists(YT_COOKIES_FILE):
        add_attempt(primary_client, f"cookies ({primary_client} client)", cookies=True)
        if primary_client != "web_creator":
            add_attempt("web_creator", "cookies (web_creator client)", cookies=True)
        add_attempt("mweb", "cookies + PO tokens (mweb client)", cookies=True)
    add_attempt(None, "PO tokens (default clients)")
    return attempts


def _copy_for_response(source_path: str) -> str:
    """Create a response-owned link so each caller can clean up independently."""
    extension = os.path.splitext(source_path)[1]
    response_handle = tempfile.NamedTemporaryFile(
        prefix="yt_response_", suffix=extension, delete=False
    )
    response_path = response_handle.name
    response_handle.close()
    _safe_unlink(response_path)
    try:
        os.link(source_path, response_path)
    except OSError:
        shutil.copyfile(source_path, response_path)
    return response_path


# ---------------------------------------------------------------------------
# Cleanup helpers
# ---------------------------------------------------------------------------
def _safe_unlink(path: str | None):
    if path:
        try:
            os.unlink(path)
            _active_files.discard(path)
        except OSError:
            pass


class _cleanup_task:
    """Starlette BackgroundTask-compatible callable for file cleanup."""
    def __init__(self, path: str):
        self.path = path

    async def __call__(self):
        _safe_unlink(self.path)
