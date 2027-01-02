# ClipFarmer

Automated pipeline that watches YouTube channels, finds highlight-worthy moments
in new long-form videos, renders them as vertical 9:16 Shorts (burned subtitles,
watermark, background music) and uploads them to YouTube. It runs on a schedule
through GitHub Actions, which also commits `state.json` back to the repo.

## Pipeline

```text
src/main.py       entry point: monitors channels, processes videos, tracks budget
src/monitor.py    RSS / yt-dlp channel polling, filters out Shorts, backfill logic
src/media.py      download orchestration (third-party first, then yt-dlp/ytagent), audio chunks, ffmpeg render
src/thirdparty.py Piped and Cobalt clients used to fetch videos without YouTube sign-in
src/ai.py         Groq Whisper transcription, LLM highlight picking, local fallbacks
src/upload.py     YouTube resumable upload with OAuth refresh token
src/state.py      state.json load/save (seen videos + uploaded clips)
src/config.py     config.yaml + environment secrets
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

## Third-party downloads (no YouTube sign-in)

By default the download step now asks a third-party server for the video instead
of asking YouTube from the GitHub runner's datacenter IP, so no cookies or
sign-in are needed:

```text
download_video(url)
  ├─ 1. Cobalt API            (if download.cobalt_api_url / COBALT_API_URL is set)
  ├─ 2. Cobalt community      (public relays/instances, retried, quality fallback)
  ├─ 3. Piped instances       (download.piped_instances in config.yaml)
  └─ 4. yt-dlp + ytagent      (old path, uses cookies / PO token / YT_PROXY)
```

- Public Cobalt instances usually serve the best quality (720p muxed); Piped
  instances currently serve 360p. Both are full videos with audio, which is
  what the clip renderer and transcription need.
- The Cobalt community step is built to cope with flaky public relays: it tries
  each instance up to 3 times (`download.cobalt_rounds`) and falls back through
  720p → 480p → 360p on each round. Instances that ask for a JWT/token are
  skipped after the first refusal. On a fresh MrBeast upload the relay
  `api.cobalt.liubquanti.click` often answers only after a few attempts.
- Cobalt instances are listed in `config.yaml` under `download.cobalt_instances`;
  override locally with `COBALT_INSTANCES=https://a,https://b`.
- Piped instances are set in `config.yaml` under `download.piped_instances`
  (currently `api.piped.private.coffee` and `pipedapi.ducks.party`); override
  locally with `PIPED_INSTANCES=https://a,https://b`.
- A self-hosted Cobalt server can be used via `COBALT_API_URL` (and
  `COBALT_API_KEY` if it needs one); put the values in `config.yaml` or export
  them as environment variables.
- Set `download.thirdparty_first: false` to go back to yt-dlp first.
- Third-party instances are free public services and can be down, slow, or
  rate-limited; when every one fails the code falls through to yt-dlp/ytagent
  with your cookies and proxy as before, and the video is retried next run.

## Troubleshooting: YouTube bot check

Symptom in the Actions log:

```text
ERROR: [youtube] <id>: Sign in to confirm you're not a bot. Use --cookies-from-browser or --cookies for the authentication.
```

GitHub-hosted runners use datacenter IPs that YouTube flags. The PO token provider
(and `ytagent`) reduce the problem but do not bypass IP-based login checks, so on
GitHub's machines most player clients still fail. The download step now prints
diagnostics first: whether `cookies.txt` was found, which auth cookies it holds
and which login cookies are missing, a live `cookie login check: signed in` /
`NOT signed in` line, whether the POT provider is reachable, and whether
`YT_PROXY` is set.

Ways to get downloads through, roughly best first:

1. **Third-party sources (default)** — see the section above; this is what the
   pipeline now tries first.
2. **Fresh account cookies (`YT_COOKIES`)** — export `cookies.txt` in Netscape format
   from a signed-in YouTube session in a private window (include HttpOnly cookies),
   then base64-encode it into the `YT_COOKIES` secret. A complete signed-in jar
   contains `__Secure-1PSID`, `__Secure-3PSID`, `SAPISID` and `LOGIN_INFO`; if the
   log shows `missing: ...` or `cookie login check: NOT signed in`, re-export.
   Session cookies expire and rotate; prefer a spare account: YouTube can suspend
   accounts whose cookies are used by automation.
3. **Residential proxy (`YT_PROXY`)** — set the secret to an HTTP/SOCKS proxy URL.
   It is passed to `yt-dlp`, `ytagent` and the monitor lookups, and changes the IP
   YouTube sees, which is usually the actual blocker.
4. **Self-hosted runner or home machine** — run `python -m src.main` from a home
   connection, on a schedule or as a self-hosted GitHub Actions runner.

When every attempt fails the video is skipped for that run and retried next time;
`state.json` does not mark it as seen.

## Edit style & branding

Every clip is rendered to look like a Shorts/Reels edit, configured under
`brand:` and `clip:` in `config.yaml`:

- **Viral captions** — the transcript is split into 1–3 uppercase words per cue
  with a pop-in animation and the key word highlighted yellow (ASS subtitles via
  ffmpeg's `ass` filter). Tune with `clip.caption_font_size`,
  `clip.caption_highlight` and `clip.caption_margin_v`.
- **Motion & grade** — subtle zoom/drift (`clip.zoom_effect`), punchier colour,
  sharpening, vignette (`clip.vignette`) and light film grain (`clip.film_grain`).
- **Tweet-style caption card** — a random line from `clip.tweet_captions` appears
  at the top in a white X/Twitter-style post card showing your brand name
  (`brand.name`) and handle (`brand.handle`), with your logo as the avatar.
  Disable with `clip.tweet_card: false`.
- **Logo watermark** — put your logo (PNG, transparent background works best) at
  `assets/logo.png` or change `brand.logo`. It is shown both as the card avatar
  and as a watermark near the bottom of the clip. If the file is missing, the
  render falls back to a blue initial badge and the `clip.watermark_text` line.

Remember to commit `assets/logo.png` to the repo so the GitHub Actions workflow
can use it.

## Tests

The test suite mocks YouTube/Groq/upload and uses real `ffmpeg` to verify the
rendered clip:

```bash
python -m unittest discover -s tests -t . -v
```

`tests/test_units.py` covers SRT formatting, LLM JSON parsing, Whisper retry
handling, the local highlighter, upload request flow, cookie/proxy diagnostics and
monitor backfill. `tests/test_thirdparty.py` covers Piped/Cobalt stream picking,
downloads and the third-party-first fallback order. `tests/test_pipeline.py` runs
`process_video` end to end and asserts the uploaded file is an H.264 9:16 video
with AAC audio of the requested duration.
