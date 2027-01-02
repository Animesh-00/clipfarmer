# ClipFarmer

Automated pipeline that watches YouTube channels, finds highlight-worthy moments
in new long-form videos, renders them as vertical 9:16 Shorts (burned subtitles,
watermark, background music) and uploads them to YouTube. It runs on a schedule
through GitHub Actions, which also commits `state.json` back to the repo.

## Pipeline

```text
src/main.py      entry point: monitors channels, processes videos, tracks budget
src/monitor.py   RSS / yt-dlp channel polling, filters out Shorts, backfill logic
src/media.py     yt-dlp download (+ ytagent fallback), audio chunks, ffmpeg render
src/ai.py        Groq Whisper transcription, LLM highlight picking, local fallbacks
src/upload.py    YouTube resumable upload with OAuth refresh token
src/state.py     state.json load/save (seen videos + uploaded clips)
src/config.py    config.yaml + environment secrets
```

## Required secrets (GitHub repo → Settings → Secrets and variables → Actions)

| Secret | Required | Purpose |
| --- | --- | --- |
| `GROQ_API_KEY` | yes | Whisper transcription + LLM highlight selection |
| `OPENROUTER_API_KEY` | no | Fallback LLM when Groq is rate-limited (used if `llm.openrouter_models` is set or `llm.openrouter_auto: true`) |
| `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN` | yes | Uploading to YouTube |
| `YT_COOKIES` | no | Base64-encoded `cookies.txt` to reduce YouTube bot checks |
| `YT_PROXY` | no | HTTP/SOCKS proxy URL passed to `yt-dlp`, `ytagent` and monitor lookups |

Missing LLM/Whisper keys do not crash the run: transcription falls back to local
`faster-whisper` on a 30-second energy-picked window and highlight selection
falls back to a keyword heuristic.

## Configuration

All tuning lives in [`config.yaml`](config.yaml): channels, clip length and
render settings, LLM models, upload metadata, and run limits
(`max_videos_per_run`, `max_total_clips`, `first_run_backfill`). Set
`force_video_url` to process one specific video immediately.

## Local run

```bash
pip install -r requirements.txt
sudo apt-get install ffmpeg fonts-dejavu-core
export GROQ_API_KEY=... YT_CLIENT_ID=... YT_CLIENT_SECRET=... YT_REFRESH_TOKEN=...
python -m src.main
```

## Troubleshooting: YouTube bot check

Symptom in the Actions log:

```text
ERROR: [youtube] <id>: Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies for the authentication.
```

GitHub-hosted runners use datacenter IPs that YouTube flags. The PO token provider
(and `ytagent`) reduce the problem but do not bypass IP-based login checks, so on
GitHub's machines most player clients still fail. The download step now prints
diagnostics first: whether `cookies.txt` was found and which auth cookies it holds,
whether the POT provider is reachable, and whether `YT_PROXY` is set.

Ways to get downloads through, roughly best first:

1. **Fresh account cookies (`YT_COOKIES`)** — export `cookies.txt` in Netscape format
   from a signed-in YouTube session in a private window, then base64-encode it into
   the `YT_COOKIES` secret. Session cookies expire and rotate; re-export when the
   log says `auth: NONE` or downloads start failing again. Prefer a spare account:
   YouTube can suspend accounts whose cookies are used by automation.
2. **Residential proxy (`YT_PROXY`)** — set the secret to an HTTP/SOCKS proxy URL.
   It is passed to `yt-dlp`, `ytagent` and the monitor lookups, and changes the IP
   YouTube sees, which is usually the actual blocker.
3. **Self-hosted runner or home machine** — run `python -m src.main` from a home
   connection, on a schedule or as a self-hosted GitHub Actions runner.
4. **Third-party fetch API** — a plugin or service that downloads from its own
   infrastructure.

When every attempt fails the video is skipped for that run and retried next time;
`state.json` does not mark it as seen.

## Tests

The test suite mocks YouTube/Groq/upload and uses real `ffmpeg` to verify the
rendered clip:

```bash
python -m unittest discover -s tests -t . -v
```

`tests/test_units.py` covers SRT formatting, LLM JSON parsing, Whisper retry
handling, the local highlighter, upload request flow, cookie/proxy diagnostics and
monitor backfill. `tests/test_pipeline.py` runs `process_video` end to end and
asserts the uploaded file is an H.264 9:16 video with AAC audio of the requested
duration.
