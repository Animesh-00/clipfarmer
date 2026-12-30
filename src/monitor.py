import json, subprocess, feedparser
from .state import mark_video

RSS = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
CHANNEL_ID = "https://www.youtube.com/@{handle}"

def _channel_id(handle):
    r = subprocess.run(
        ["yt-dlp", "-J", "--no-warnings", "--flat-playlist", "--playlist-items", "1",
         CHANNEL_ID.format(handle=handle)],
        capture_output=True, text=True, timeout=180,
    )
    if r.returncode != 0:
        raise RuntimeError(f"channel lookup failed for {handle}: {r.stderr[-300:]}")
    return json.loads(r.stdout)["channel_id"]

def new_videos(handle, state, backfill=False):
    cid = _channel_id(handle)
    feed = feedparser.parse(RSS.format(cid=cid))
    out = []
    entries = feed.entries or []
    if backfill and not state.get("initialized"):
        entries = entries[:1]
    for e in entries:
        vid = e.yt_videoid
        if vid in state["seen_videos"]:
            continue

        link = getattr(e, "link", "")
        title = getattr(e, "title", "")

        # Skip YouTube Shorts links or #shorts titles
        if "/shorts/" in link or "#shorts" in title.lower():
            print(f"[monitor] skipping short: {title}", flush=True)
            mark_video(state, vid)
            continue

        out.append({
            "id": vid,
            "title": title,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "channel": handle,
        })
        mark_video(state, vid)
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
