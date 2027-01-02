import json, os, random, subprocess, feedparser
from .state import mark_video

RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
CHANNEL_ID = "https://www.youtube.com/@{handle}"
VIDEOS_TAB = "https://www.youtube.com/@{handle}/videos"
POT_URL = "http://127.0.0.1:4416"


def _ytdlp_common():
    args = ["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_URL}"]
    proxy = (os.environ.get("YT_PROXY") or "").strip()
    if proxy:
        args += ["--proxy", proxy]
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 0:
        args += ["--cookies", "cookies.txt"]
    return args


def _ytdlp_json(extra, timeout=180):
    cmd = ["yt-dlp", "-J", "--no-warnings"] + _ytdlp_common() + extra
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "yt-dlp failed")[-300:])
    return json.loads(r.stdout)


def _channel_id(handle):
    try:
        data = _ytdlp_json([
            "--flat-playlist", "--playlist-items", "1",
            CHANNEL_ID.format(handle=handle),
        ])
    except Exception as e:
        raise RuntimeError(f"channel lookup failed for {handle}: {e}")
    cid = data.get("channel_id")
    if not cid:
        raise RuntimeError(f"channel lookup for {handle} returned no channel_id")
    return cid


def _is_short(link, title, duration=None):
    if "/shorts/" in (link or ""):
        return True
    if "#shorts" in (title or "").lower():
        return True
    if duration is not None and duration > 0 and duration < 90:
        return True
    return False


def _videos_tab_entries(handle, limit=10):
    """Fallback: yt-dlp on /@handle/videos gives long-form uploads directly (no Shorts tab)."""
    try:
        data = _ytdlp_json([
            "--flat-playlist", "--playlist-end", str(limit),
            VIDEOS_TAB.format(handle=handle),
        ])
    except Exception as e:
        raise RuntimeError(f"videos tab failed for {handle}: {e}")
    out = []
    for e in data.get("entries", []):
        vid = e.get("id")
        if not vid:
            continue
        dur = e.get("duration") or 0
        out.append({
            "id": vid,
            "title": e.get("title", ""),
            "url": f"https://www.youtube.com/watch?v={vid}",
            "channel": handle,
            "duration": dur,
        })
    return out


def random_long_video(handle, limit=30):
    """Pick one random long-form upload from the channel (content-farm mode)."""
    pool = [e for e in _videos_tab_entries(handle, limit=limit)
            if not _is_short(e["url"], e["title"], e.get("duration"))]
    if not pool:
        return None
    pick = random.choice(pool)
    print(f"[monitor] random pick from {handle}: {pick['title']} ({pick['id']})", flush=True)
    return pick


def new_videos(handle, state, backfill=False, randomize=False):
    cid = _channel_id(handle)
    feed = feedparser.parse(RSS.format(cid=cid))
    entries = feed.entries or []
    print(f"[monitor] {handle}: RSS returned {len(entries)} entries", flush=True)

    out = []
    for e in entries:
        vid = getattr(e, "yt_videoid", None)
        if not vid:
            continue
        link = getattr(e, "link", "") or ""
        title = getattr(e, "title", "") or ""

        if vid in state["seen_videos"]:
            continue

        if _is_short(link, title):
            print(f"[monitor] skipping short: {title}", flush=True)
            mark_video(state, vid)
            continue

        print(f"[monitor] QUEUED long video: {title} ({vid})", flush=True)
        out.append({
            "id": vid,
            "title": title,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "channel": handle,
        })

    if not out:
        print(f"[monitor] no new long-form videos from RSS, checking /videos tab fallback...", flush=True)
        try:
            for e in _videos_tab_entries(handle, limit=10):
                vid = e["id"]
                if vid in state["seen_videos"]:
                    continue
                if _is_short(e["url"], e["title"], e.get("duration")):
                    mark_video(state, vid)
                    continue
                print(f"[monitor] QUEUED from /videos tab: {e['title']} ({vid})", flush=True)
                out.append({
                    "id": vid,
                    "title": e["title"],
                    "url": e["url"],
                    "channel": handle,
                })
                if len(out) >= 3:
                    break
        except Exception as ex:
            print(f"[monitor] /videos tab fallback error: {ex}", flush=True)

    if out and not state.get("initialized") and not backfill:
        print(
            f"[monitor] {handle}: first run with first_run_backfill=false — "
            f"marking {len(out)} existing video(s) as seen without processing",
            flush=True,
        )
        for v in out:
            mark_video(state, v["id"])
        return []

    if randomize and len(out) > 1:
        random.shuffle(out)
    print(f"[monitor] {handle}: returning {len(out)} new long-form video(s)", flush=True)
    return out


def live_video_id(handle):
    url = f"https://www.youtube.com/@{handle}/live"
    try:
        d = _ytdlp_json([url])
    except Exception:
        return None
    return d.get("id") if d.get("is_live") else None
