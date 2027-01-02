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

## Tests

The test suite mocks YouTube/Groq/upload and uses real `ffmpeg` to verify the
rendered clip:

```bash
python -m unittest discover -s tests -t . -v
```

`tests/test_units.py` covers SRT formatting, LLM JSON parsing, Whisper retry
handling, the local highlighter, upload request flow and monitor backfill.
`tests/test_pipeline.py` runs `process_video` end to end and asserts the
uploaded file is an H.264 9:16 video with AAC audio of the requested duration.
