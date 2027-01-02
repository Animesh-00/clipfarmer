"""Third-party download sources (Piped instances, Cobalt API).

These fetch the video from someone else's server, so YouTube sees that
server's IP instead of the GitHub runner's datacenter IP and never asks
for a sign-in.
"""
import os
import re
import subprocess
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) ClipFarmer/1.0"}


def video_id(url):
    url = (url or "").strip()
    m = re.search(
        r"(?:v=|/shorts/|/live/|/embed/|youtu\.be/)([A-Za-z0-9_-]{11})", url
    )
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url):
        return url
    return None


def _stream(url, dest, timeout=60, label=""):
    with requests.get(url, stream=True, headers=UA, timeout=(15, timeout)) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = 0.0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last >= 3.0:
                    last = now
                    if total:
                        pct = done * 100.0 / total
                        print(
                            f"[media] ⬇️  {label} {pct:5.1f}% "
                            f"({done / 1048576:.1f}/{total / 1048576:.1f} MB)",
                            flush=True,
                        )
                    else:
                        print(f"[media] ⬇️  {label} {done / 1048576:.1f} MB", flush=True)
    size = os.path.getsize(dest)
    if size < 50_000:
        raise RuntimeError(f"download too small ({size} bytes)")
    return dest


def _mux(video_path, audio_path, dest):
    for audio_codec in ("copy", "aac"):
        r = subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-i", video_path, "-i", audio_path,
             "-c:v", "copy", "-c:a", audio_codec, "-shortest", dest],
            capture_output=True,
        )
        if r.returncode == 0 and os.path.exists(dest) and os.path.getsize(dest) > 50_000:
            return dest
    raise RuntimeError("ffmpeg could not merge Piped video + audio streams")


def _height(stream):
    m = re.match(r"(\d+)p", str(stream.get("quality") or ""))
    if m:
        return int(m.group(1))
    try:
        return int(stream.get("height") or 0)
    except (TypeError, ValueError):
        return 0


def pick_piped_stream(info, max_height=1080):
    """Pick (video_url, audio_url_or_None, label) from a Piped /streams reply."""
    streams = info.get("videoStreams") or []

    def usable(s):
        return (
            isinstance(s.get("itag"), int) and s["itag"] > 0
            and "mp4" in str(s.get("mimeType") or "")
            and bool(s.get("url"))
        )

    muxed = [s for s in streams if usable(s) and not s.get("videoOnly")]
    capped = [s for s in muxed if 0 < _height(s) <= max_height]
    muxed = capped or muxed
    if muxed:
        best = max(muxed, key=_height)
        return best["url"], None, f"{_height(best)}p muxed"

    vids = [s for s in streams if usable(s) and s.get("videoOnly")
            and 0 < _height(s) <= max_height]
    auds = [s for s in (info.get("audioStreams") or [])
            if s.get("url") and "mp4" in str(s.get("mimeType") or "")]
    if vids and auds:
        v = max(vids, key=_height)
        a = max(auds, key=lambda s: int(s.get("bitrate") or s.get("bit_rate") or 0))
        return v["url"], a["url"], f"{_height(v)}p adaptive + audio"
    return None


def download_piped(url, out_dir, instances, max_height=1080, proxy=None, timeout=20):
    vid = video_id(url)
    if not vid:
        raise RuntimeError(f"not a YouTube URL: {url}")
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, "source.mp4")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    errs = []
    for base in instances:
        base = base.rstrip("/")
        try:
            print(f"[media] third-party: asking Piped instance {base} ...", flush=True)
            r = requests.get(f"{base}/streams/{vid}", headers=UA,
                             timeout=timeout, proxies=proxies)
            r.raise_for_status()
            info = r.json()
            chosen = pick_piped_stream(info, max_height)
            if not chosen:
                errs.append(f"{base}: no downloadable streams")
                print(f"[media] ✖ Piped {base}: no downloadable streams", flush=True)
                continue
            vurl, aurl, label = chosen
            print(f"[media] third-party: Piped {base} offered {label}"
                  f" ({info.get('title', '?')[:60]})", flush=True)
            if aurl:
                vtmp = os.path.join(out_dir, "piped_video.mp4")
                atmp = os.path.join(out_dir, "piped_audio.mp4")
                try:
                    _stream(vurl, vtmp, label="piped video")
                    _stream(aurl, atmp, label="piped audio")
                    _mux(vtmp, atmp, dest)
                finally:
                    for p in (vtmp, atmp):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
            else:
                _stream(vurl, dest, label="piped")
            print(f"[media] ✅ third-party (Piped) ready "
                  f"({os.path.getsize(dest) / 1048576:.1f} MB)", flush=True)
            return dest
        except Exception as e:
            msg = str(e)[:160]
            errs.append(f"{base}: {msg}")
            print(f"[media] ✖ Piped {base} failed: {msg}", flush=True)
    raise RuntimeError("all Piped instances failed: " + "; ".join(errs))


def download_cobalt(url, out_dir, api_url, api_key="", timeout=40):
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, "source.mp4")
    headers = {"Accept": "application/json", "Content-Type": "application/json", **UA}
    if api_key:
        headers["Authorization"] = f"Api-Key {api_key}"
    payload = {"url": url, "videoQuality": "720", "downloadMode": "auto"}
    print(f"[media] third-party: asking Cobalt API {api_url} ...", flush=True)
    r = requests.post(api_url.rstrip("/") + "/", json=payload,
                      headers=headers, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        r.raise_for_status()
        raise RuntimeError(f"cobalt: non-JSON response ({r.status_code})")
    status = data.get("status")
    stream_url = data.get("url") or data.get("tunnelUrl")
    if status in ("tunnel", "redirect", "local-processing") and stream_url:
        _stream(stream_url, dest, label="cobalt")
    elif status == "picker" and data.get("picker"):
        items = data["picker"]
        item = next((i for i in items if i.get("type") == "video"), items[0])
        _stream(item["url"], dest, label="cobalt")
    else:
        err = data.get("error") or {}
        detail = " ".join(
            str(x) for x in (err.get("code"), err.get("context")) if x
        ) or str(status or r.status_code)
        raise RuntimeError(f"cobalt error: {detail}")
    print(f"[media] ✅ third-party (Cobalt) ready "
          f"({os.path.getsize(dest) / 1048576:.1f} MB)", flush=True)
    return dest
