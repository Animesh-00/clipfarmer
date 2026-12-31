import json, subprocess, feedparser
from .state import mark_video

RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
CHANNEL_ID = "https://www.youtube.com/@{handle}"
VIDEOS_TAB = "https://www.youtube.com/@{handle}/videos"

def _channel_id(handle):
    r = subprocess.run(
        ["yt-dlp", "-J", "--no-warnings", "--flat-playlist", "--playlist-items", "1",
         CHANNEL_ID.format(handle=handle)],
        capture_output=True, text=True, timeout=180,
    )
    if r.returncode != 0:
        raise RuntimeError(f"channel lookup failed for {handle}: {r.stderr[-300:]}")
    return json.loads(r.stdout)["channel_id"]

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
    r = subprocess.run(
        ["yt-dlp", "-J", "--no-warnings", "--flat-playlist",
         "--playlist-end", str(limit), VIDEOS_TAB.format(handle=handle)],
        capture_output=True, text=True, timeout=180,
    )
    if r.returncode != 0:
        raise RuntimeError(f"videos tab failed for {handle}: {r.stderr[-300:]}")
    data = json.loads(r.stdout)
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

def new_videos(handle, state, backfill=False):
    cid = _channel_id(handle)
    feed = feedparser.parse(RSS.format(cid=cid))
    entries = feed.entries or []
    print(f"[monitor] {handle}: RSS returned {len(entries)} entries", flush=True)

    out = []
    for e in entries:
        vid = e.yt_videoid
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

    print(f"[monitor] {handle}: returning {len(out)} new long-form video(s)", flush=True)
    return out

def live_video_id(handle):
    url = f"https://www.youtube.com/@{handle}/live"
    r = subprocess.run(
        ["yt-dlp", "-J", "--no-warnings", url],
        capture_output=True, text=True, timeout=180,
    )
    if r.returncode != 0:
        return None
    try:
        d = json.loads(r.stdout)
    except Exception:
        return None
    return d.get("id") if d.get("is_live") else None
