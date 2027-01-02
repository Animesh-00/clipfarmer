# ViralClipBot

A local-first CLI that **discovers** potentially viral YouTube videos with the official Data API v3, **filters them through a hard rights gate**, **transcribes** with free tools (youtube-transcript-api or local faster-whisper), **scores moments** with a local Ollama model (heuristic fallback), and **renders vertical clips** with FFmpeg (captions, on-screen text, loudness normalization, thumbnails, JSON manifest).

No paid APIs. No OpenAI calls. No auto-uploading. No cookie/login bypassing. No rate-limit or quota workarounds.

> **Legal / ToS warning — read before using**
> Only download and clip videos that **you own**, that are published under a **Creative Commons license**, or that you have **explicit permission** to reuse. `--i-have-rights` is a confirmation for *you* to make — never use it for content you do not have rights to. Do **not** re-upload copyrighted content, and follow YouTube's Terms of Service and the laws in your country. ViralClipBot never uploads or publishes anything; it only creates local files for you to review.

---

## Features

| Stage | What happens |
| --- | --- |
| **Discover** | `search.list` (100 quota units) + `videos.list` (1 unit per 50 ids). Filters Shorts, live/upcoming streams, private/age-restricted videos, and videos outside your duration range. Saves ranked `candidates.json`. |
| **Viral score** | `0.40 × velocity (views/hour, log-scaled) + 0.20 × engagement (like/comment ratios) + 0.25 × title hooks + 0.15 × duration fit`, scaled 0–100. |
| **Rights gate** | Hard blocks first (private, members-only, age-restricted, live/upcoming, unavailable). Then allows only Creative Commons, allowlisted channels, or explicit `--i-have-rights`. Everything else logs `Skipped: no download permission`. |
| **Download** | Plain `yt-dlp` invocation for permitted videos only. No cookies, no login, no bypasses. Reuses existing downloads. |
| **Transcribe** | `youtube-transcript-api` first; falls back to **faster-whisper** locally (word + segment timestamps saved as JSON). |
| **Score clips** | Ollama `/api/chat` with `format: "json"`. Responses are strictly validated (start < end, duration bounds, inside source, no overlaps). Heuristic fallback when Ollama is unavailable or returns junk. |
| **Render** | FFmpeg: 1080×1920, 30 fps, H.264 CRF 18, AAC 192k, center-crop to 9:16, burned captions in the safe zone, optional headline + on-screen text, loudness ≈ −14 LUFS, thumbnail. |
| **Manifest** | `output/<video_id>/manifest.json` with source metadata, rights decision, transcript info, clips, and errors. |
| **Doctor** | `doctor` checks Python, FFmpeg (libx264/aac), FFprobe, yt-dlp, API key, Ollama + model, faster-whisper + model, transcript API, and directories. |

### Quality rules baked in

- A clip's first 1–2 seconds carry the hook (LLM prompt enforces it; the manifest stores the hook and title text overlay).
- Captions wrap at 24 characters × 2 lines and are burned with a fixed 1080×1920 coordinate space, so text does not get clipped.
- Captions sit in the bottom safe zone (~16% from the bottom); headline margin is ~10% from the top.
- No background music is ever added by the pipeline. `clipper.render_clip(..., music_path=..., music_rights_confirmed=True)` exists for videos where *you* have confirmed music rights; otherwise music is ignored with a warning.
- Prompts explicitly forbid fabricated quotes, defamation, and misleading edits. Review every clip before using it.

---

## Requirements

- Python **3.11+**
- **FFmpeg** and **FFprobe** on `PATH` (with `libx264` and `aac`)
- **yt-dlp** (`pip install -U yt-dlp`, included in requirements)
- **Ollama** (optional but recommended) with a local model such as `llama3.1:8b`
- A free **YouTube Data API v3** key
- Disk/CPU for Whisper (the first transcription downloads the model, e.g. `small` ≈ 500 MB)

---

## Setup

```bash
# 1) Create an isolated environment and install
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[dev]"            # or: pip install -r requirements.txt

# 2) Configure
cp .env.example .env
# then edit .env (see below)

# 3) Verify
python -m viralclipbot doctor
```

### How to get a free YouTube Data API key

1. Go to <https://console.cloud.google.com/> and create (or select) a project.
2. **APIs & Services → Library** → search for **YouTube Data API v3** → **Enable**.
3. **APIs & Services → Credentials → Create credentials → API key**.
4. (Recommended) Restrict the key to **YouTube Data API v3**.
5. Put it in `.env` as `YOUTUBE_API_KEY=...`.

The free quota is **10,000 units/day**. A `discover` call uses 100 units for `search.list` plus 1 unit per 50 videos looked up. Results are cached in `./.cache/viralclipbot` for `CACHE_TTL_HOURS` (default 24). If you hit `quotaExceeded`, the tool stops and tells you — it does not try to work around the limit.

### How to install Ollama and pull a local model

```bash
# macOS / Linux
curl -fsSL https://ollama.com/install.sh | sh

# Windows: download the installer from https://ollama.com/download

# Start the server (it usually runs as a service after install)
ollama serve

# Pull a free local model and set OLLAMA_MODEL to match
ollama pull llama3.1:8b
```

Keep `OLLAMA_URL=http://localhost:11434` and `OLLAMA_MODEL=llama3.1:8b` in `.env` (or use a smaller model such as `llama3.2:3b` / `qwen2.5:7b`). If Ollama is down, scoring automatically falls back to the heuristic scorer — you can also force that with `--no-llm`.

### How to install FFmpeg

```bash
# Debian / Ubuntu
sudo apt-get update && sudo apt-get install -y ffmpeg

# macOS (Homebrew)
brew install ffmpeg

# Windows (winget)
winget install Gyan.FFmpeg
# or: choco install ffmpeg
```

Check with `ffmpeg -version` and `ffprobe -version`.

### Whisper model

`WHISPER_MODEL` defaults to `small` (good accuracy, reasonable CPU speed). `base` is faster, `medium` is more accurate. faster-whisper models are downloaded on first use and cached in `~/.cache/huggingface`. To avoid Whisper entirely for videos with available subtitles, set `USE_TRANSCRIPT_API=true` (default).

---

## Configuration (`.env`)

```dotenv
YOUTUBE_API_KEY=                 # free API key (YouTube Data API v3)
OLLAMA_URL=http://localhost:11434
OLLAMA_MODEL=llama3.1:8b
WHISPER_MODEL=small
DOWNLOAD_DIR=./downloads
OUTPUT_DIR=./output
CLIP_MIN_SEC=15
CLIP_MAX_SEC=60
MAX_CLIPS_PER_VIDEO=3
TARGET_WIDTH=1080
TARGET_HEIGHT=1920
TARGET_FPS=30
ALLOWED_CHANNEL_IDS=             # comma-separated channel IDs you own/may clip
ALLOW_CREATIVE_COMMONS=true
SEARCH_LICENSE=                   # creativeCommon | any | youtube (empty = auto)
SEARCH_DURATION=                  # short | medium | long | any (empty = auto)
```

Additional options (see `.env.example`): `WHISPER_DEVICE`, `WHISPER_COMPUTE_TYPE`, `USE_TRANSCRIPT_API`, `CACHE_DIR`, `CACHE_TTL_HOURS`, `OLLAMA_TIMEOUT_SEC`, `INCLUDE_SHORTS`, `MAX_SOURCE_DURATION_SEC`, `SEARCH_LICENSE`, `SEARCH_DURATION`, `FFMPEG_BIN`, `FFPROBE_BIN`, `YTDLP_BIN`.

---

## Commands

All commands work as `python -m viralclipbot <command>` or `viralclipbot <command>` after installation.

### `doctor`

```bash
python -m viralclipbot doctor
```

Checks Python version, config, directories, FFmpeg (+ libx264/aac encoders), FFprobe, yt-dlp, the YouTube API key, Ollama reachability and model, faster-whisper and the configured model, and youtube-transcript-api. Required failures exit with code 1.

### `discover`

```bash
python -m viralclipbot discover \
  --query "how to save money" \
  --max-videos 20 \
  --published-after 30d \
  --min-duration 60 \
  --max-duration 1200 \
  --order viewCount \
  --output candidates.json
```

- `--published-after` accepts offsets (`7d`, `12h`, `90m`), an ISO timestamp, or `none`.
- `--order` accepts `viewCount`, `relevance`, `date`, `rating`.
- `--license` uses the official YouTube search `videoLicense` filter: `creativeCommon`, `any`, or `youtube`. By default the search asks YouTube for Creative Commons videos only (`creativeCommon`), because standard-license videos are blocked by the rights gate unless the channel is allowlisted or you pass `--i-have-rights`. When allowlisted channels or `--i-have-rights` are in play, the default becomes `any`. Set `SEARCH_LICENSE` in the environment / `.env` to change the default.
- `--video-duration` uses the official YouTube search `videoDuration` filter: `short` (<4 min), `medium` (4–20 min), `long` (>20 min), or `any`. By default the auto value matches the duration window — with the default 60 s–1200 s window that means `medium`, so Shorts and videos longer than 20 minutes are excluded by the search itself instead of wasting results. Set `SEARCH_DURATION` to change the default.
- `--include-shorts` includes videos ≤ 60 s (they get a low duration-fit score).
- `--json` prints the full ranked candidates JSON to stdout instead of a table.
- The search pool is up to 2× `--max-videos` (capped at 50) so filtering still leaves up to `--max-videos` candidates. Every skipped video is logged with a reason and stored in the payload's `skipped` list.

### `analyze`

```bash
python -m viralclipbot analyze --candidates candidates.json --clips-per-video 3
```

Processes candidates from a saved file: rights gate → download → transcript → clip scoring → FFmpeg render → manifest.

Useful flags:

```bash
# Only your own / allowlisted channels (plus Creative Commons if enabled)
python -m viralclipbot analyze --candidates candidates.json \
  --allowed-channel UC_your_channel_id --clips-per-video 2

# Explicit confirmation that you have permission for every candidate
python -m viralclipbot analyze --candidates candidates.json --i-have-rights

# Skip the local LLM (heuristic scoring), limit candidates, change platform
python -m viralclipbot analyze --candidates candidates.json --no-llm --limit 5 --platform tiktok
```

### `clip` (manual single clip)

```bash
python -m viralclipbot clip \
  --video-id dQw4w9WgXcQ \
  --start 12.5 \
  --end 42.0 \
  --platform shorts \
  --title "The part everyone misses" \
  --allowed-channel UC_your_channel_id
```

- Metadata is fetched (when the API key is configured) so the rights gate can see license, channel, privacy, and age restriction.
- If metadata cannot be fetched, the download is only allowed with `--allowed-channel` matching or `--i-have-rights`.
- Manual clips may be outside `CLIP_MIN_SEC`/`CLIP_MAX_SEC` (a warning is logged).
- Use `--no-captions` to skip burned captions (a transcript is still used for the SRT when available).

### `run` (discover + analyze)

```bash
python -m viralclipbot run \
  --query "startup founder stories" \
  --max-videos 10 \
  --clips-per-video 3 \
  --platform shorts \
  --published-after 14d
```

`run` first saves the ranked candidates to `--candidates-output` (default `candidates.json`), then processes only the permitted ones. For example, with no allowlist and no `--i-have-rights`, only Creative Commons candidates are downloaded.

`run` keeps trying until clips are actually rendered:

- `--min-clips` (default `1`): if the first batch produces fewer clips than this (downloads fail, rights gate skips, transcription errors…), `run` expands the search (5 → 10 → 20 → 50 results), skips candidates it already tried, and keeps processing until at least `--min-clips` clips are rendered. Processing stops as soon as the target is reached. Set to `0` to process only the first batch.
- `--max-candidates` (default `25`): upper limit on candidates tried while expanding.
- The candidates JSON is rewritten after each expansion so it reflects the last search.

### Platforms

`--platform` selects the target layout label (`shorts`, `tiktok`, `reels`). All three are vertical 9:16 using `TARGET_WIDTH` × `TARGET_HEIGHT` (default 1080×1920 at 30 fps). The platform name is recorded in the manifest.

---

## Rights gate

The gate runs **before any download** (and is checked again inside the downloader):

1. **Hard blocks — cannot be overridden:**
   - private or members-only videos
   - age-restricted videos (`contentRating.ytRating == ytAgeRestricted`)
   - live or upcoming streams
   - failed / rejected / deleted uploads
   - unavailable videos (`Private video`, `Deleted video`, missing `available`)
2. **Allowed if any of:**
   - `status.license == "creativeCommon"` and `ALLOW_CREATIVE_COMMONS=true`
   - the channel ID is in `ALLOWED_CHANNEL_IDS` (or passed via `--allowed-channel`)
   - `--i-have-rights` was given by the user
3. **Otherwise:** the video is skipped and the log shows `Skipped: no download permission`.

ViralClipBot never auto-uploads, never publishes, never passes cookies, and never uses login or token tricks.

---

## Output

```
candidates.json
output/
  <video_id>/
    manifest.json
    transcript.json
    clip_01.mp4        # 1080x1920, 30 fps, H.264 CRF 18, AAC 192k, ~ -14 LUFS
    clip_01.srt        # caption sidecar
    clip_01.jpg        # thumbnail
    clip_02.mp4
    clip_02.srt
    clip_02.jpg
downloads/
  <video_id>/
    source.mp4
    <video_id>.transcript.json
```

Manifest highlights:

```json
{
  "schema_version": 1,
  "status": "clipped",
  "video_id": "abc123",
  "source": {"title": "...", "channel_id": "UC...", "license": "creativeCommon", "viral_score": 72.4},
  "rights": {"allowed": true, "basis": "creative_commons", "reason": "Allowed: Creative Commons license"},
  "transcript": {"source": "youtube-transcript-api", "language": "en", "segments": 42, "file": "transcript.json"},
  "clips": [
    {"index": 1, "file": "clip_01.mp4", "srt": "clip_01.srt", "thumbnail": "clip_01.jpg",
     "start": 12.5, "end": 41.8, "duration": 29.3, "score": 0.87, "hook": "...",
     "caption": "...", "on_screen_text": "...", "scorer": "ollama", "captions_burned": true}
  ],
  "errors": [],
  "publish": {"auto_upload": false}
}
```

---

## Clip scoring details

**Ollama prompt** (sent to `POST /api/chat` with `format: "json"`, temperature 0.2):

- System: senior short-form editor; only use what is actually said; no fabricated quotes; no defamatory or misleading edits; no copyrighted music.
- User: source duration, requested clip count, `CLIP_MIN_SEC`–`CLIP_MAX_SEC`, non-overlap rule, strong hook in the first 1–2 s, strict JSON array of `{start, end, score, hook, reason, caption, on_screen_text}` (no prose), followed by the timestamped transcript (truncated at ~18k characters).

**Validation** (`scorer.normalize_clip`): numeric `start < end`, within `[0, duration]` (0.5 s rounding tolerance), duration within `[CLIP_MIN_SEC, CLIP_MAX_SEC]` (0.05 s tolerance), score clamped to 0–1, text fields normalised and length-limited. Invalid proposals are dropped with a log line.

**Selection**: highest score first, overlaps skipped unless `--allow-overlaps`, result sorted by start time and capped at `--clips-per-video`.

**Fallback**: if Ollama is unreachable, returns invalid JSON, or yields no valid clips, the heuristic scorer builds windows from consecutive transcript segments (15–60 s, aligned to segment boundaries) and ranks them by hook-keyword density, question/exclamation/number cues, and opening-line strength. Heuristic clips are only used to fill remaining slots after valid LLM clips.

---

## Tests

```bash
pip install -e ".[dev]"
pytest
```

The suite runs fully offline:

- `tests/test_rights.py` — Creative Commons, allowlist, `--i-have-rights`, hard blocks (private, members-only, age-restricted, live, upcoming, failed, unavailable), camelCase API fields, and the downloader never invoking yt-dlp for blocked videos.
- `tests/test_scoring.py` — LLM JSON parsing (fences, prose, wrapped objects), strict clip validation, overlap selection, heuristic fallback, Ollama failure/bad-JSON fallback.
- `tests/test_discovery.py` — metadata parsing, title hooks, duration/velocity/engagement scoring, viral-score math, filters, end-to-end `discover_videos` with a fake client, JSON round-trip, and `YouTubeClient` pagination, caching, transient retries with backoff, quota and rate-limit errors (not retried).
- `tests/test_clipper.py` — SRT timing/wrapping, ASS caption and title generation, escaping, bounded text lines.
- `tests/test_config.py` — env parsing, validation errors, `.env` reader, duration parsing.
- `tests/test_cli.py` — `run` keeps expanding the search until `--min-clips` are rendered, stops early once reached, respects `--max-candidates`, and stops immediately on a YouTube bot check.

For a real end-to-end run you need FFmpeg, yt-dlp, an API key, and a video you are allowed to use (for example your own channel or a Creative Commons video).

---

## Project layout

```
viralclipbot/
├── README.md
├── pyproject.toml
├── requirements.txt
├── .env.example
├── src/viralclipbot/
│   ├── __init__.py
│   ├── __main__.py        # python -m viralclipbot
│   ├── cli.py             # discover / analyze / clip / run / doctor
│   ├── config.py          # env + .env settings, validation
│   ├── youtube_client.py  # Data API v3 wrapper: cache, backoff, quota errors
│   ├── discovery.py       # viral-score heuristic, filtering, candidates.json
│   ├── rights.py          # hard rights gate
│   ├── downloader.py      # permitted downloads via yt-dlp
│   ├── transcriber.py     # youtube-transcript-api -> faster-whisper
│   ├── scorer.py          # Ollama clip scoring + validation + heuristic fallback
│   ├── clipper.py         # FFmpeg rendering, SRT/ASS captions, thumbnails
│   ├── manifest.py        # manifest.json model + save/load
│   └── utils.py           # logging, subprocess, JSON, HTTP, durations
└── tests/
    ├── test_rights.py
    ├── test_scoring.py
    ├── test_discovery.py
    ├── test_clipper.py
    ├── test_config.py
    └── test_cli.py
```

---

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `YOUTUBE_API_KEY is not set` | Add the key to `.env` (see setup above). |
| `YouTube Data API quota exceeded` | Wait for the daily reset (midnight Pacific) or use cached results (`CACHE_TTL_HOURS`). The API key's project quota is 10,000 units/day. |
| `Ollama unavailable ... using heuristic scorer` | Start Ollama (`ollama serve`) and `ollama pull <model>`; or keep using `--no-llm`. |
| `yt-dlp failed ... sign-in or bot check` | Do not try to bypass it. YouTube often blocks downloads from GitHub-hosted runners and other datacenter IPs; run ViralClipBot on your own computer or a self-hosted runner. The tool deliberately does not use cookies or workarounds. |
| `faster-whisper produced no speech segments` | The video may have no speech; captions would be empty. Check the source. |
| FFmpeg missing encoders | Install a full FFmpeg build (`libx264`, `aac`). |
| Clip has no captions | The transcript API had no captions and Whisper found no speech, or `--no-captions` was used. |
| `face`/quality issues | This tool center-crops to 9:16 (safe framing). Review clips before posting. |

### Downloads blocked on GitHub-hosted runners (`Sign in to confirm you're not a bot`)

YouTube refuses downloads from GitHub's datacenter IPs. This is a network-level block, not a bug in ViralClipBot, and the tool will **not** bypass it with cookies, PO tokens, or other workarounds. `run` detects the bot check on the first download, stops immediately, and prints this explanation.

To get clips from the GitHub workflow, run it on a **self-hosted runner** on your own computer (a normal home internet connection is not blocked):

1. On your computer, install the runner: open your repo on GitHub → **Settings → Actions → Runners → New self-hosted runner**, then follow the download/configure commands shown there (Linux, macOS, or Windows). Install `ffmpeg` and `ollama` (`ollama pull llama3.2:3b`) on that machine.
2. In `.github/workflows/viralclipbot.yml`, change one line:
   ```yaml
   runs-on: self-hosted
   ```
   (instead of `runs-on: ubuntu-latest`) and commit.
3. Start the runner (`./run.sh` or `run.cmd`). Trigger the workflow with **Run workflow** — the clips will be in the `viralclipbot-clips-*` artifact as before.

Or skip GitHub entirely and run it directly on your computer:

```bash
python -m viralclipbot run --query "how to save money" --max-videos 5 --clips-per-video 3
```

Clips are written to `viralclipbot/output/<video_id>/` and are never uploaded or posted anywhere.
