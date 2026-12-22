# Swaram YouTube audio extraction service

This FastAPI service uses [yt-dlp](https://github.com/yt-dlp/yt-dlp) to
download audio for the chord service. The Docker image runs the service and
the bgutil PO-token provider.

## API

- `GET /` reports the service version.
- `GET /health` reports whether bgutil is reachable and whether a cookie file
  is configured. It does not check YouTube access or validate cookies.
- `GET /extract?video_id=<id>` requires the `X-API-Key` header and returns an
  audio file. Videos are limited to 10 minutes and output files to 50 MB.

## Configuration

`API_KEY` is required. `PORT` defaults to 8000 in Docker.
`YT_COOKIES_B64` optionally contains a base64-encoded Netscape cookie file.
Treat cookies and the API key as secrets.

The service uses yt-dlp's default YouTube clients. If cookies are configured,
it tries once with cookies and, on ordinary extraction failures, once without;
otherwise it makes one guest attempt. A rate-limit response stops retries.
`YT_PRIMARY_CLIENT` optionally selects a supported client for the cookie
attempt only. `YT_SKIP_MANIFESTS=0` allows HLS and DASH manifests.
`MAX_CONCURRENT_EXTRACTIONS`, `YT_CONCURRENT_FRAGMENTS`, `YT_FORMAT_SORT`,
`YT_CHECK_FORMATS`, and `YT_EXTRACTOR_RETRIES` configure extraction behavior.
Each attempt has a 120-second timeout.

For a temporary guest-access diagnostic, set `YT_DIAGNOSTIC_VIDEO_ID` to an
11-character video ID and check the `[youtube-diagnostic]` startup logs.
Remove the setting after use.

YouTube can reject or rate-limit requests based on the account or hosting
environment. A healthy service or reachable PO-token provider does not
guarantee that YouTube will supply audio from that host.
