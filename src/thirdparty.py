"""Third-party download sources (Piped instances, Cobalt API).

These fetch the video from someone else's server, so YouTube sees that
server's IP instead of the GitHub runner's datacenter IP and never asks
for a sign-in.
"""
import json
import os
import re
import subprocess
import time
from urllib.parse import parse_qs, urlparse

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


def _stream(url, dest, timeout=60, label="", headers_out=None):
    with requests.get(url, stream=True, headers=UA, timeout=(15, timeout)) as r:
        if headers_out is not None:
            try:
                headers_out.update(dict(r.headers or {}))
            except Exception:
                pass
        r.raise_for_status()
        try:
            total = int(r.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            total = 0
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


DEFAULT_COBALT_INSTANCES = [
    # Public relay over community instances: no auth, but rate limited
    # (RateLimit headers: 5 requests / 180 s). Sometimes routes to a backend
    # whose tunnel comes back empty, so retries matter.
    "https://api.cobalt.liubquanti.click",
    # These two answer without auth when Cloudflare is not challenging.
    "https://cobaltapi.cjs.nz",
    "https://rue-cobalt.xenon.zone",
]

COBALT_QUALITIES = ("1080", "720", "480", "360")


def _host(url):
    try:
        return (urlparse(str(url)).netloc or "").lower()
    except Exception:
        return ""


def _note_quota(quota, host, headers=None, status=None):
    """Remember when a host's Cobalt rate-limit window resets."""
    if not host:
        return
    headers = headers or {}
    try:
        rem = headers.get("RateLimit-Remaining")
        reset = headers.get("RateLimit-Reset")
        secs = int(reset) if reset is not None else 180
        if (rem is not None and int(rem) <= 0) or status == 429:
            until = time.time() + min(max(secs, 1), 300) + 3
            if until > quota.get(host, 0.0):
                quota[host] = until
    except (TypeError, ValueError):
        pass


def _wait_quota(quota, host, max_wait, label):
    """Sleep until the host accepts requests again.

    Returns seconds waited (0.0 if no wait needed), or None if the wait
    would exceed max_wait.
    """
    left = quota.get(host, 0.0) - time.time()
    if left <= 1.0:
        return 0.0
    if left > max_wait:
        return None
    print(f"[media] third-party: {label} rate limited — waiting {int(left) + 1}s "
          f"for the limit to reset...", flush=True)
    time.sleep(left + 0.5)
    return left + 0.5


def _tunnel_expired(stream_url, margin=10):
    try:
        exp = parse_qs(urlparse(stream_url).query).get("exp", [None])[0]
        if not exp:
            return False
        exp = float(exp)
        if exp > 1e12:
            exp /= 1000.0
        return exp - margin <= time.time()
    except Exception:
        return False


def _cobalt_request(api_url, url, quality, api_key="", timeout=20, meta=None):
    headers = {"Accept": "application/json", "Content-Type": "application/json", **UA}
    if api_key:
        headers["Authorization"] = f"Api-Key {api_key}"
    payload = {
        "url": url,
        "videoQuality": quality,
        "youtubeVideoCodec": "h264",
        "youtubeVideoContainer": "mp4",
        "downloadMode": "auto",
        "filenameStyle": "basic",
    }
    r = requests.post(api_url.rstrip("/") + "/", json=payload,
                      headers=headers, timeout=timeout)
    if meta is not None:
        meta["status"] = getattr(r, "status_code", None)
        try:
            meta["headers"] = dict(r.headers or {})
        except Exception:
            meta["headers"] = {}
    try:
        return r.json()
    except ValueError:
        r.raise_for_status()
        raise RuntimeError(f"cobalt: non-JSON response ({r.status_code})")


def _cobalt_error_text(data, status_code=None):
    err = data.get("error") or {}
    if isinstance(err, dict):
        code = err.get("code") or data.get("status") or status_code or "?"
        ctx = err.get("context")
        if isinstance(ctx, dict):
            attempts = ctx.get("attempts")
            ctx = ctx.get("message") or json.dumps(ctx)[:140]
            if attempts:
                ctx = f"{ctx} ({'; '.join(str(a) for a in attempts[:3])})"
        return f"{code}: {str(ctx)[:140]}" if ctx else str(code)
    return str(err)


def _cobalt_stream_url(data):
    status = data.get("status")
    stream_url = data.get("url") or data.get("tunnelUrl")
    if status in ("tunnel", "redirect", "local-processing") and stream_url:
        return stream_url
    if status == "picker" and data.get("picker"):
        items = data["picker"]
        item = next((i for i in items if i.get("type") == "video"), items[0])
        return item.get("url")
    return None


def download_cobalt(url, out_dir, api_url, api_key="", timeout=40):
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, "source.mp4")
    print(f"[media] third-party: asking Cobalt API {api_url} ...", flush=True)
    data = _cobalt_request(api_url, url, "720", api_key=api_key, timeout=timeout)
    stream_url = _cobalt_stream_url(data)
    if not stream_url:
        raise RuntimeError(f"cobalt error: {_cobalt_error_text(data)}")
    _stream(stream_url, dest, label="cobalt", timeout=120)
    print(f"[media] ✅ third-party (Cobalt) ready "
          f"({os.path.getsize(dest) / 1048576:.1f} MB)", flush=True)
    return dest


def download_cobalt_community(url, out_dir, instances=None,
                              qualities=COBALT_QUALITIES, rounds=6,
                              timeout=45, delay=1.5, max_wait=900):
    """Try public Cobalt relays/instances with retries and quality fallback.

    Public relays fail often: rate limits, upstream bot checks, and tunnels
    that come back empty. Each round makes ONE request per instance with the
    next quality (1080 -> 720 -> 480 -> 360) so a tight rate limit is not
    burned in one go. Cobalt reports its limit in RateLimit-* headers; when a
    host is exhausted we sleep until the window resets (tunnels expire after
    ~90 s, so a tunnel is never requested under an exhausted quota).
    Instances that demand auth are skipped after the first refusal.
    """
    instances = list(instances or DEFAULT_COBALT_INSTANCES)
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, "source.mp4")
    dead = {}
    fails = {}
    errors = []
    quota = {}      # host -> epoch when its rate-limit window resets
    waited = 0.0    # seconds spent waiting for rate limits so far
    qualities = list(qualities) or ["720"]
    for rnd in range(1, max(1, rounds) + 1):
        alive = [b for b in instances if b not in dead]
        if not alive:
            break
        print(f"[media] third-party: Cobalt community round {rnd}/{rounds} "
              f"({len(alive)} instances)", flush=True)
        for base in alive:
            host = _host(base)
            q = qualities[(rnd - 1) % len(qualities)]
            slept = _wait_quota(quota, host, max_wait - waited, base)
            if slept is None:
                left = int(quota.get(host, 0.0) - time.time())
                errors.append(f"{base}: rate limited for another {left}s")
                dead[base] = "rate limited"
                continue
            waited += slept
            meta = {}
            try:
                data = _cobalt_request(base, url, q, timeout=timeout, meta=meta)
            except Exception as e:
                msg = str(e)[:100]
                errors.append(f"{base} q={q}: {msg}")
                print(f"[media] ✖ Cobalt {base} q={q}: {msg}", flush=True)
                # blocked by Cloudflare (403) or gone (404/410) will not fix
                # itself in the next round — drop the host right away
                code = str(meta.get("status") or "")
                low = msg.lower()
                if code in ("403", "404", "410") or "forbidden" in low \
                        or "not found" in low or "cloudflare" in low:
                    dead[base] = code or msg
                continue
            _note_quota(quota, host, meta.get("headers"), meta.get("status"))
            stream_url = _cobalt_stream_url(data)
            if not stream_url:
                err = data.get("error") or {}
                code = str(err.get("code") if isinstance(err, dict) else err)
                msg = _cobalt_error_text(data, meta.get("status"))
                errors.append(f"{base} q={q}: {msg}")
                print(f"[media] ✖ Cobalt {base} q={q}: {msg[:140]}", flush=True)
                if "jwt" in code or "auth" in code or "turnstile" in code:
                    dead[base] = code
                continue
            thost = _host(stream_url)
            if thost == host:
                # fetching the tunnel goes through the same rate-limited host
                if _tunnel_expired(stream_url):
                    errors.append(f"{base} q={q}: tunnel link already expired")
                    continue
                slept = _wait_quota(quota, host, max_wait - waited, base)
                if slept is None or _tunnel_expired(stream_url):
                    errors.append(f"{base} q={q}: no rate-limit quota left for the tunnel download")
                    continue
                waited += slept
            print(f"[media] third-party: Cobalt {base} answered (q={q}), downloading...", flush=True)
            th = {}
            try:
                _stream(stream_url, dest, label="cobalt", timeout=150, headers_out=th)
            except Exception as e:
                if thost == host:
                    _note_quota(quota, host, th)
                msg = f"tunnel failed {str(e)[:110]}"
                errors.append(f"{base} q={q}: {msg}")
                print(f"[media] ✖ Cobalt {base} q={q}: {msg}", flush=True)
                # a relay whose tunnels come back empty/garbage twice is
                # broken upstream — stop burning rounds and rate-limit waits
                fails[base] = fails.get(base, 0) + 1
                if fails[base] >= 2:
                    dead[base] = "tunnel empty"
                try:
                    os.remove(dest)
                except OSError:
                    pass
                continue
            print(f"[media] ✅ third-party (Cobalt community) ready "
                  f"({os.path.getsize(dest) / 1048576:.1f} MB)", flush=True)
            return dest
        if rnd < rounds:
            time.sleep(delay)
    raise RuntimeError("cobalt community failed: " + "; ".join(errors[-8:]))
