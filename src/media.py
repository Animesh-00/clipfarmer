import os, glob, subprocess, time, requests, shutil, wave, array, math, random
from .config import CFG
from . import thirdparty, reframe

def _duration(path):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=30,
        )
        return float(r.stdout.strip() or 0)
    except Exception:
        return 0.0

def _has_audio(path):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        return "audio" in (r.stdout or "")
    except Exception:
        return False

def _proxy():
    return (os.environ.get("YT_PROXY") or CFG.get("proxy") or "").strip()

def _cookies_file():
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 0:
        return "cookies.txt"
    return None

def _cookies_report(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            raw = f.read()
    except Exception as e:
        return f"unreadable: {e}"
    rows = [l for l in raw.splitlines() if l.strip() and not l.startswith("#")]
    names = set()
    for l in rows:
        parts = l.split("\t")
        if len(parts) >= 7:
            names.add(parts[5])
    auth = [n for n in ("__Secure-1PSID", "__Secure-3PSID", "SID", "SAPISID", "LOGIN_INFO") if n in names]
    missing = [n for n in ("__Secure-1PSID", "__Secure-3PSID", "SAPISID", "LOGIN_INFO") if n not in names]
    text = f"{len(rows)} cookies; auth: {', '.join(auth) if auth else 'NONE'}"
    if missing:
        text += f"; missing: {', '.join(missing)}"
    return text


def _cookies_jar(path):
    jar = {}
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    jar[parts[5]] = parts[6]
    except Exception:
        return {}
    return jar


def _cookies_login_state(path):
    """Return True if YouTube says these cookies are signed in, False if not, None if unknown."""
    jar = _cookies_jar(path)
    if not jar:
        return False
    try:
        r = requests.get(
            "https://www.youtube.com/",
            cookies=jar,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
                     "Accept-Language": "en-US,en;q=0.9"},
            timeout=20,
        )
        if r.status_code != 200:
            return None
        return '"LOGGED_IN":true' in r.text
    except Exception:
        return None

def _run_streaming(cmd, timeout=1800, label="yt-dlp"):
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    tail = []
    last_pct = -1
    last_print = 0.0
    last_line_time = time.time()
    start = time.time()

    def emit_bar(pct, size, speed, eta):
        w = 28
        filled = int(w * pct / 100)
        bar = "█" * filled + "░" * (w - filled)
        print(f"[media] ⬇️  [{bar}] {pct:5.1f}% | {size} | {speed} | ETA {eta}", flush=True)

    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        tail.append(line)
        if len(tail) > 40:
            tail.pop(0)
        last_line_time = time.time()

        if time.time() - start > timeout:
            proc.kill()
            raise subprocess.TimeoutExpired(cmd, timeout)

        if line.startswith("[download]") and "%" in line and "of" in line:
            try:
                parts = line.replace("[download]", "").strip().split()
                pct = float(parts[0].replace("%", ""))
                size = parts[2]
                speed = parts[4] if len(parts) > 4 and parts[3] == "at" else "?"
                eta = parts[6] if len(parts) > 6 and parts[5] == "ETA" else "?"
                now = time.time()
                if pct - last_pct >= 5 or now - last_print >= 2.0:
                    emit_bar(pct, size, speed, eta)
                    last_pct = pct
                    last_print = now
            except Exception:
                pass
        elif line.startswith("[Merger]"):
            print(f"[media] 🔄 {line}", flush=True)
        elif line.startswith("ERROR"):
            print(f"[media] ❌ {line[:200]}", flush=True)
        elif line.startswith("WARNING"):
            print(f"[media] ⚠️ {line[:200]}", flush=True)

    while proc.poll() is None:
        time.sleep(2)
        if time.time() - start > timeout:
            proc.kill()
            raise subprocess.TimeoutExpired(cmd, timeout)
        if time.time() - last_line_time > 10:
            print(f"[media] … still working ({label}, {time.time() - start:.0f}s)", flush=True)
            last_line_time = time.time()

    return proc.returncode, "\n".join(tail), time.time() - start

def _ytagent_download(url, out_dir, method=None):
    if method:
        print(f"[media] third-party: trying ytagent method={method}...", flush=True)
    else:
        print("[media] ⚠️ yt-dlp blocked by bot check — switching to ytagent fallback...", flush=True)
    cmd = ["ytagent", "download", url, "--out-dir", out_dir]
    if method:
        cmd += ["--method", method, "--timeout", "600"]
    proxy = _proxy()
    if proxy:
        cmd += ["--proxy", proxy]
    try:
        code, tail, elapsed = _run_streaming(cmd, timeout=1800, label=f"ytagent:{method}" if method else "ytagent")
    except Exception as e:
        raise RuntimeError(f"ytagent invocation failed: {e}")

    if code != 0:
        raise RuntimeError(f"ytagent failed: {tail[-500:]}")

    mp4_candidates = glob.glob(os.path.join(out_dir, "*.mp4"))
    mp4_candidates = [p for p in mp4_candidates if os.path.basename(p) != "source.mp4"] or mp4_candidates
    if not mp4_candidates:
        raise RuntimeError("ytagent finished but no .mp4 was created")

    dest = os.path.join(out_dir, "source.mp4")
    if os.path.abspath(mp4_candidates[0]) != os.path.abspath(dest):
        shutil.copyfile(mp4_candidates[0], dest)
        for p in mp4_candidates:
            try:
                os.remove(p)
            except OSError:
                pass

    size_mb = os.path.getsize(dest) / (1024 * 1024)
    print(f"[media] ✅ ytagent{' (' + method + ')' if method else ' fallback'} ready ({size_mb:.1f} MB)", flush=True)
    return dest


def _thirdparty_settings():
    dl = CFG.get("download") or {}
    env_inst = os.environ.get("PIPED_INSTANCES", "").strip()
    instances = (
        [s.strip() for s in env_inst.split(",") if s.strip()]
        if env_inst
        else list(dl.get("piped_instances") or [])
    )
    env_cobalt = os.environ.get("COBALT_INSTANCES", "").strip()
    cobalt_instances = (
        [s.strip() for s in env_cobalt.split(",") if s.strip()]
        if env_cobalt
        else list(dl.get("cobalt_instances") or thirdparty.DEFAULT_COBALT_INSTANCES)
    )
    try:
        rounds = int(dl.get("cobalt_rounds", 3))
    except (TypeError, ValueError):
        rounds = 3
    return {
        "instances": instances,
        "cobalt_instances": cobalt_instances,
        "cobalt_rounds": max(1, rounds),
        "cobalt_url": (os.environ.get("COBALT_API_URL") or dl.get("cobalt_api_url") or "").strip(),
        "cobalt_key": (os.environ.get("COBALT_API_KEY") or dl.get("cobalt_api_key") or "").strip(),
    }


def _thirdparty_download(url, out_dir):
    """Try every third-party source in turn; return path to source.mp4."""
    s = _thirdparty_settings()
    height = CFG.get("download_height", 1080)
    errors = []
    if s["cobalt_url"]:
        try:
            return thirdparty.download_cobalt(url, out_dir, s["cobalt_url"], s["cobalt_key"])
        except Exception as e:
            errors.append(f"cobalt: {str(e)[:160]}")
            print(f"[media] ✖ Cobalt failed: {str(e)[:160]}", flush=True)
    if s["cobalt_instances"]:
        try:
            return thirdparty.download_cobalt_community(
                url, out_dir, s["cobalt_instances"], rounds=s["cobalt_rounds"])
        except Exception as e:
            errors.append(f"cobalt_community: {str(e)[:200]}")
            print(f"[media] ✖ Cobalt community failed: {str(e)[:200]}", flush=True)
    if s["instances"]:
        try:
            return thirdparty.download_piped(url, out_dir, s["instances"],
                                             max_height=height, proxy=_proxy())
        except Exception as e:
            errors.append(f"piped: {str(e)[:160]}")
            print(f"[media] ✖ Piped failed: {str(e)[:160]}", flush=True)
    raise RuntimeError("; ".join(errors) or "no third-party sources configured")


def _finish_source(out_dir):
    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            raise RuntimeError("download finished but no source.* file was created")
        mp4 = candidates[0]
    size_mb = os.path.getsize(mp4) / (1024 * 1024)
    print(f"[media] ✅ source ready ({size_mb:.1f} MB)", flush=True)
    return mp4


def download_video(url, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    dl = CFG.get("download") or {}
    thirdparty_first = dl.get("thirdparty_first", True)
    if "thirdparty_first" in os.environ:
        thirdparty_first = os.environ["thirdparty_first"].strip().lower() not in ("0", "false", "no")

    if thirdparty_first:
        try:
            print("[media] ▶ third-party download sources first (no YouTube sign-in needed)", flush=True)
            return _finish_source_after_thirdparty(url, out_dir)
        except Exception as e:
            print(f"[media] ⚠️ all third-party sources failed ({str(e)[:200]}) — trying yt-dlp", flush=True)

    return _ytdlp_download(url, out_dir, allow_thirdparty_fallback=not thirdparty_first)


def _finish_source_after_thirdparty(url, out_dir):
    _thirdparty_download(url, out_dir)
    return _finish_source(out_dir)


def _ytdlp_download(url, out_dir, allow_thirdparty_fallback=False):
    tpl = os.path.join(out_dir, "source.%(ext)s")

    height = CFG.get("download_height", 1080)
    fmt = (
        f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/b[height<={height}]"
    )

    base = [
        "yt-dlp",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "--no-warnings",
        "--newline",
        "--force-ipv4",
        "--retries", "5",
        "--fragment-retries", "5",
        "--socket-timeout", "30",
        "--no-playlist",
        "--js-runtimes", "deno",
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
        "-o", tpl,
    ]
    cookie_file = _cookies_file()
    if cookie_file:
        print(f"[media] cookies: {cookie_file} ({_cookies_report(cookie_file)})", flush=True)
        logged_in = _cookies_login_state(cookie_file)
        if logged_in is True:
            print("[media] cookie login check: signed in", flush=True)
        elif logged_in is False:
            print("[media] ⚠️ cookie login check: NOT signed in — cookies.txt is expired or incomplete "
                  "(missing LOGIN_INFO/SAPISID/__Secure-1PSID); re-export from a signed-in YouTube session", flush=True)
        else:
            print("[media] cookie login check: could not verify (network/blocked)", flush=True)
        base += ["--cookies", cookie_file]
    else:
        print("[media] no cookies.txt — using the PO token provider (no sign-in needed)", flush=True)

    proxy = _proxy()
    if proxy:
        print("[media] using proxy from YT_PROXY", flush=True)
        base += ["--proxy", proxy]

    try:
        requests.get("http://127.0.0.1:4416/ping", timeout=2).raise_for_status()
    except Exception as e:
        print(f"[media] ⚠️ POT provider unreachable at 127.0.0.1:4416 ({e})", flush=True)
    else:
        print("[media] POT provider reachable at 127.0.0.1:4416", flush=True)

    last_err = ""
    # web_safari/web use the local bgutil PO token provider and work without
    # account cookies; the rest are lighter clients tried afterwards
    for client in ["web_safari", "web", "tv", "android_vr", "ios"]:
        print(f"[media] ▶ trying yt-dlp client={client}", flush=True)
        try:
            code, tail, elapsed = _run_streaming(
                base + ["--extractor-args", f"youtube:player_client={client}", url],
                label=f"client={client}",
            )
        except subprocess.TimeoutExpired:
            print(f"[media] ⏱ client={client} timed out", flush=True)
            continue

        if code == 0:
            print(f"[media] ✅ client={client} succeeded in {elapsed:.1f}s", flush=True)
            break
        last_err = tail[-500:]
        print(f"[media] ✖ client={client} failed: {last_err[:200]}", flush=True)
    else:
        return _fallback_after_ytdlp(url, out_dir, allow_thirdparty_fallback)

    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            return _fallback_after_ytdlp(url, out_dir, allow_thirdparty_fallback)
        mp4 = candidates[0]

    size_mb = os.path.getsize(mp4) / (1024 * 1024)
    print(f"[media] ✅ source ready ({size_mb:.1f} MB)", flush=True)
    return mp4


def _fallback_after_ytdlp(url, out_dir, allow_thirdparty_fallback=False):
    # ytagent bootstraps its own PO token provider, so it can work without
    # cookies. Public relays are the last resort (they are usually dead).
    yt_err = None
    try:
        return _ytagent_download(url, out_dir)
    except Exception as e:
        yt_err = e
        print(f"[media] ⚠️ ytagent failed ({str(e)[:160]})", flush=True)
    if allow_thirdparty_fallback:
        try:
            print("[media] ▶ yt-dlp and ytagent failed — trying third-party download sources", flush=True)
            _thirdparty_download(url, out_dir)
            return _finish_source(out_dir)
        except Exception as e:
            print(f"[media] ⚠️ third-party sources failed too ({str(e)[:200]})", flush=True)
    raise yt_err

def extract_audio_chunks(video_path, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    mp3 = os.path.join(out_dir, "audio.mp3")
    print("[media] 🎧 Extracting audio...", flush=True)
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
         "-b:a", "32k", mp3],
        check=True, capture_output=True,
    )
    size_mb = os.path.getsize(mp3) / (1024 * 1024)
    print(f"[media] audio size: {size_mb:.2f} MB", flush=True)

    max_bytes = 24 * 1024 * 1024
    if os.path.getsize(mp3) <= max_bytes:
        return [{"path": mp3, "start": 0.0}]

    dur = _duration(mp3)
    chunk_sec = 1200
    chunks = []
    start = 0.0
    idx = 0
    while start < dur:
        out = os.path.join(out_dir, f"chunk_{idx}.mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-t", f"{chunk_sec:.3f}",
             "-i", mp3, "-ac", "1", "-ar", "16000", "-b:a", "32k", out],
            check=True, capture_output=True,
        )
        chunks.append({"path": out, "start": start})
        start += chunk_sec
        idx += 1
    print(f"[media] split audio into {len(chunks)} chunks", flush=True)
    return chunks

def pick_audio_window(video_path, work_dir, min_s=20, max_s=42):
    print("[media] 🔍 scanning audio energy to pick high-energy clip window...", flush=True)
    wav = os.path.join(work_dir, "scan.wav")
    subprocess.run([
        "ffmpeg", "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "8000",
        "-c:a", "pcm_s16le", wav
    ], check=True, capture_output=True)

    with wave.open(wav, "rb") as wf:
        sr = wf.getframerate()
        nframes = wf.getnframes()
        data = array.array("h")
        data.frombytes(wf.readframes(nframes))

    total_dur = len(data) / sr
    win_s = min(max_s, max(min_s + 4, 30))
    if total_dur <= win_s:
        return 0.0, min(total_dur, win_s)

    rms = []
    for i in range(0, len(data), sr):
        chunk = data[i:i + sr]
        if not chunk:
            break
        energy = sum(x * x for x in chunk) / len(chunk)
        rms.append(math.sqrt(energy))

    start_min = min(12, int(total_dur * 0.1))
    start_max = max(start_min, int(total_dur) - win_s - 12)
    if start_max <= start_min:
        start = max(0.0, min(float(start_min), total_dur - win_s))
        return start, start + win_s

    best_score = -1.0
    best_start = start_min
    for b in range(start_min, min(len(rms) - win_s, start_max) + 1):
        seg = rms[b:b + win_s]
        if not seg:
            continue
        mean = sum(seg) / len(seg)
        var = sum((x - mean) ** 2 for x in seg) / len(seg)
        score = mean + math.sqrt(var) * 0.6
        if score > best_score:
            best_score = score
            best_start = b

    print(f"[media] picked high-energy window {best_start:.1f}s → {best_start + win_s:.1f}s", flush=True)
    return float(best_start), float(best_start + win_s)

def _fmt(t):
    ms = int(round(max(t, 0.0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def _chunk_words(text, words_per_cue=3):
    words = text.split()
    out, cur = [], []
    for w in words:
        cur.append(w)
        if len(cur) >= words_per_cue:
            out.append(" ".join(cur))
            cur = []
    if cur:
        out.append(" ".join(cur))
    return out or [text]

def write_srt(segments, clip_start, clip_end, path):
    lines, idx = [], 1
    for seg in segments:
        s, e = max(seg["start"], clip_start), min(seg["end"], clip_end)
        if e - s < 0.05 or not (seg.get("text") or "").strip():
            continue
        chunks = _chunk_words(seg["text"], words_per_cue=3)
        step = (e - s) / len(chunks)
        for i, ch in enumerate(chunks):
            cs, ce = s + i * step, s + (i + 1) * step
            lines.append(
                f"{idx}\n{_fmt(cs - clip_start)} --> {_fmt(ce - clip_start)}\n{ch.upper()}\n"
            )
            idx += 1
    with open(path, "w") as f:
        f.write("\n".join(lines))

def _ass_time(t):
    t = max(0.0, float(t))
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _ass_color(hex_color, default="&H0000E5FF&"):
    """'#RRGGBB' -> ASS '&HAABBGGRR&' (yellow default)."""
    c = str(hex_color or "").strip().lstrip("#")
    if len(c) != 6:
        return default
    try:
        r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except ValueError:
        return default
    return f"&H00{b:02X}{g:02X}{r:02X}&"


def _wrap_text(text, width):
    words = str(text or "").split()
    lines, cur = [], ""
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _caption_cues(segments, clip_start, clip_end, words_per_cue=3):
    """Turn transcript segments into short timed cues with a key word."""
    cues = []
    for seg in segments or []:
        try:
            s = max(float(seg.get("start", 0)), float(clip_start))
            e = min(float(seg.get("end", 0)), float(clip_end))
        except (TypeError, ValueError):
            continue
        text = (seg.get("text") or "").strip()
        if not text or e - s < 0.08:
            continue
        words = text.split()
        groups, cur = [], []
        for w in words:
            cur.append(w)
            if len(cur) >= words_per_cue:
                groups.append(cur)
                cur = []
        if cur:
            groups.append(cur)
        weights = [sum(len(w) + 1.5 for w in g) for g in groups]
        total = sum(weights) or 1.0
        t = s
        for g, wt in zip(groups, weights):
            dur = (e - s) * wt / total
            key = max(range(len(g)), key=lambda i: len(g[i].strip(".,!?\"'()")))
            cues.append({"start": t, "end": min(t + dur, e), "words": g, "key": key})
            t += dur
    return cues


def _hook_rows(hook, width=16, max_rows=3, max_chars=64):
    text = " ".join(str(hook or "").upper().split())[:max_chars]
    if not text:
        return []
    return _wrap_text(text, width)[:max_rows]


def write_ass(segments, clip_start, clip_end, path, font_size=84,
              highlight="#FFE600", margin_v=330, play=(1080, 1920),
              hook="", hook_font_size=72, hook_margin_v=420, progress_bar=False):
    """Viral-style captions: 1-3 uppercase words per cue, pop animation and a
    highlighted key word. Rendered by ffmpeg's `ass` filter.

    If `hook` is given, a big headline is shown at the top for the first
    ~2.8 seconds to grab attention in the feed.
    """
    hi = _ass_color(highlight)
    white = "&H00FFFFFF&"
    head = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {play[0]}\nPlayResY: {play[1]}\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Pop,DejaVu Sans,{int(font_size)},{white},{white},"
        f"&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,3,2,70,70,{int(margin_v)},1\n"
        f"Style: Hook,DejaVu Sans,{int(hook_font_size)},{hi},{hi},"
        f"&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,10,0,8,80,80,{int(hook_margin_v)},1\n"
        f"Style: Bar,DejaVu Sans,20,{hi},{hi},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text\n"
    )
    lines = []
    if progress_bar:
        total = max(0.2, float(clip_end) - float(clip_start))
        ms = int(total * 1000)
        # a thin bar at the very top that fills left-to-right with the clip
        bar_text = (f"{{\\an7\\pos(0,0)\\p1\\c{hi}\\fscx0\\t(0,{ms},\\fscx100)}}"
                    f"m 0 0 l {int(play[0])} 0 {int(play[0])} 14 0 14{{\\p0}}")
        lines.append(
            f"Dialogue: 2,{_ass_time(0)},{_ass_time(total)},Bar,,0,0,0,,{bar_text}"
        )
    rows = _hook_rows(hook)
    if rows:
        hook_dur = max(0.5, min(2.8, float(clip_end) - float(clip_start)))
        hook_text = "\\N".join(rows)
        hook_text = ("{\\fscx72\\fscy72\\t(0,110,\\fscx108\\fscy108)"
                     "\\t(110,190,\\fscx100\\fscy100)\\fad(120,280)}") + hook_text
        lines.append(
            f"Dialogue: 1,{_ass_time(0)},{_ass_time(hook_dur)},Hook,,0,0,0,,{hook_text}"
        )
    for cue in _caption_cues(segments, clip_start, clip_end):
        rows, cur, cur_len = [], [], 0
        for i, w in enumerate(cue["words"]):
            add = len(w) + (1 if cur else 0)
            if cur and cur_len + add > 16:
                rows.append(cur)
                cur, cur_len = [], 0
                add = len(w)
            cur.append(i)
            cur_len += add
        if cur:
            rows.append(cur)
        row_texts = []
        for row in rows:
            parts = []
            for i in row:
                up = cue["words"][i].upper()
                if i == cue["key"]:
                    parts.append(f"{{\\c{hi}}}{up}{{\\c{white}}}")
                else:
                    parts.append(up)
            row_texts.append(" ".join(parts))
        text = "\\N".join(row_texts)
        text = ("{\\fscx78\\fscy78\\t(0,90,\\fscx106\\fscy106)"
                "\\t(90,170,\\fscx100\\fscy100)}") + text
        lines.append(
            f"Dialogue: 0,{_ass_time(cue['start'] - clip_start)},"
            f"{_ass_time(cue['end'] - clip_start)},Pop,,0,0,0,,{text}"
        )
    with open(path, "w", encoding="utf-8") as f:
        f.write(head + "\n".join(lines) + "\n")


def _brand(brand):
    b = brand or {}
    return {
        "name": (b.get("name") or "").strip() or "ClipFarmer",
        "handle": (b.get("handle") or "").strip(),
        "logo": (b.get("logo") or "").strip(),
    }


def _logo_path(path):
    if path and os.path.exists(path) and os.path.getsize(path) > 0:
        return os.path.abspath(path)
    return None


def pick_tweet_caption(cfg):
    captions = [str(x).strip() for x in (cfg.get("tweet_captions") or []) if str(x).strip()]
    return random.choice(captions) if captions else ""


def _make_phonk_bed(out_wav, dur):
    # Dark trap/phonk-flavoured bed synthesised by ffmpeg (no music files or
    # licences needed): 132 BPM half-time feel with a sliding 808 sub, a punchy
    # kick on every beat, a snare on beats 2 and 4, 8th-note hats and a sparse
    # cowbell melody. The mix ducks it under the speaker's voice.
    dur = max(0.5, float(dur))
    b = 0.4545  # one beat at 132 BPM
    expr = (
        "0.55*sin(2*PI*55*t)*(0.6+0.4*sin(2*PI*0.5*t))"                       # 808 sub
        f"+0.70*sin(2*PI*(50*mod(t,{b})+3*(1-exp(-30*mod(t,{b})))))*exp(-14*mod(t,{b}))"  # kick
        f"+if(eq(mod(floor(t/{b}),2),1),0.45*(random(0)-0.5)*exp(-25*mod(t,{b})),0)"       # snare 2 & 4
        f"+0.10*(random(1)-0.5)*exp(-70*mod(t,{b / 2:.5f}))"                   # hats
        f"+0.10*sin(2*PI*587*t)*exp(-11*mod(t,{b * 4}))"                       # cowbell D5
        f"+0.08*sin(2*PI*440*t)*exp(-11*mod(t+{b * 2}, {b * 4}))"              # cowbell A4
    )
    subprocess.run([
        "ffmpeg", "-nostdin", "-y", "-f", "lavfi",
        "-i", f"aevalsrc='{expr}':s=44100:d={dur:.2f}",
        "-af", "alimiter=limit=0.8",
        "-c:a", "pcm_s16le", out_wav
    ], check=True, capture_output=True)

def make_clip(src, start, end, out_path, srt_path=None, segments=None, hook=""):
    c = CFG["clip"]
    brand = _brand(CFG.get("brand"))
    logo = _logo_path(brand["logo"])
    W, H = c["width"], c["height"]
    dur = end - start
    print(f"[media] 🎬 Rendering AURA clip {start:.1f}s → {end:.1f}s ({dur:.1f}s)...", flush=True)
    t0 = time.time()
    work_dir = os.path.dirname(out_path)
    os.makedirs(work_dir, exist_ok=True)

    k = W / 1080.0

    def S(v):
        return max(1, int(round(v * k)))

    font_regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    font_bold = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    if not os.path.exists(font_bold):
        font_bold = font_regular if os.path.exists(font_regular) else ""
    if not os.path.exists(font_regular):
        font_regular = font_bold

    def drawtext(textfile, x, y, size, color, bold=False):
        ff = font_bold if bold else font_regular
        parts = []
        if ff:
            parts.append(f"fontfile={ff}")
        parts += [f"textfile={textfile}", f"fontsize={S(size)}",
                  f"fontcolor={color}", f"x={S(x)}", f"y={S(y)}"]
        return "drawtext=" + ":".join(parts)

    ass_name = None
    srt_name = None
    if c.get("burn_subtitles", True):
        if segments is not None:
            write_ass(segments, start, end, os.path.join(work_dir, "subs.ass"),
                      font_size=c.get("caption_font_size", 84),
                      highlight=c.get("caption_highlight", "#FFE600"),
                      margin_v=c.get("caption_margin_v", 330),
                      hook=(hook if c.get("hook_card", True) else ""),
                      hook_font_size=c.get("hook_font_size", 72),
                      hook_margin_v=c.get("hook_margin_v", 420),
                      progress_bar=c.get("progress_bar", True))
            ass_name = "subs.ass"
        elif srt_path and os.path.exists(srt_path):
            shutil.copyfile(srt_path, os.path.join(work_dir, "subs.srt"))
            srt_name = "subs.srt"

    # ---- X/Twitter-style caption card: brand name, handle, logo, random post ----
    card_filters, avatar = [], None
    tweet = pick_tweet_caption(c) if c.get("tweet_card", True) else ""
    if tweet:
        lines = _wrap_text(tweet, 40)[:3]
        card_x, card_y, card_w = 56, 84, 968
        avatar_size = 96
        avatar = (88, card_y + 28, avatar_size)
        text_x = 88 + avatar_size + 24
        line_h = 46
        card_h = 142 + len(lines) * line_h + 22
        card_filters.append(
            f"drawbox=x={S(card_x + 6)}:y={S(card_y + 8)}:w={S(card_w)}:h={S(card_h)}"
            ":color=black@0.35:t=fill")
        card_filters.append(
            f"drawbox=x={S(card_x)}:y={S(card_y)}:w={S(card_w)}:h={S(card_h)}"
            ":color=white@0.95:t=fill")
        with open(os.path.join(work_dir, "cf_name.txt"), "w", encoding="utf-8") as f:
            f.write(brand["name"])
        card_filters.append(drawtext("cf_name.txt", text_x, card_y + 24, 34, "black", bold=True))
        if brand["handle"]:
            with open(os.path.join(work_dir, "cf_handle.txt"), "w", encoding="utf-8") as f:
                f.write(brand["handle"])
            card_filters.append(drawtext("cf_handle.txt", text_x, card_y + 66, 25, "0x536471"))
        if not logo:
            bx, by, bs = avatar
            card_filters.append(
                f"drawbox=x={S(bx)}:y={S(by)}:w={S(bs)}:h={S(bs)}:color=0x1DA1F2:t=fill")
            with open(os.path.join(work_dir, "cf_init.txt"), "w", encoding="utf-8") as f:
                f.write((brand["name"][:1] or "C").upper())
            card_filters.append(
                "drawtext="
                + ("fontfile=%s:" % font_bold if font_bold else "")
                + "textfile=cf_init.txt:"
                + f"fontsize={S(52)}:fontcolor=white:"
                + f"x={S(bx + bs / 2)}-text_w/2:y={S(by + bs / 2)}-text_h/2")
        for i, line in enumerate(lines):
            fn = f"cf_line{i}.txt"
            with open(os.path.join(work_dir, fn), "w", encoding="utf-8") as f:
                f.write(line)
            card_filters.append(drawtext(fn, 88, card_y + 142 + i * line_h, 32, "black"))
        print(f"[media] 🐦 tweet card: {tweet}", flush=True)

    margin_v = c.get("subtitle_margin_v", 130)
    font_size = c.get("subtitle_font_size", 18)
    wm_text = c.get("watermark_text", "")
    wm_margin_v = c.get("watermark_margin_v", 54)
    wm_font_size = c.get("watermark_font_size", 13)

    # ---- video filter chain: auto-reframe on the speaker, else centred ----
    chain = []
    zoom_effect = c.get("zoom_effect", True)
    follow = None
    if c.get("face_follow", True) and zoom_effect:
        try:
            follow = reframe.plan(src, start, end, W, H)
        except Exception as e:
            print(f"[media] face-follow skipped ({str(e)[:110]}) — centred crop", flush=True)
            follow = None
    if follow:
        big_w, big_h = follow["scale"]
        chain += [
            f"scale={big_w}:{big_h}:flags=lanczos",
            f"crop={W}:{H}:x='{follow['x_expr']}':y='{follow['y_expr']}'",
        ]
        print(f"[media] 🎯 following the speaker (zoom ×{follow['zoom']:.2f}, "
              f"{follow['faces']} face samples)", flush=True)
    elif zoom_effect:
        sw = int(round(W * 1.10)) // 2 * 2
        sh = int(round(H * 1.10)) // 2 * 2
        chain += [
            f"scale={sw}:{sh}:force_original_aspect_ratio=increase",
            f"crop={sw}:{sh}",
            f"crop={W}:{H}:x='(iw-ow)/2+(iw-ow)/2*sin(t*0.45)':"
            "y='(ih-oh)/2+(ih-oh)/2*sin(t*0.30+1)'",
        ]
    else:
        chain += [f"scale={W}:{H}:force_original_aspect_ratio=increase", f"crop={W}:{H}"]
    chain += [
        "eq=contrast=1.12:saturation=1.32:brightness=0.02",
        "colorbalance=rs=0.03:gs=-0.01:bs=0.06",
        "unsharp=5:5:1.0:3:3:0.5",
    ]
    if c.get("vignette", True):
        chain.append("vignette=PI/5")
    if c.get("film_grain", True):
        chain.append("noise=alls=5:allf=t+u")
    if ass_name:
        chain.append(f"ass={ass_name}")
    elif srt_name:
        chain.append(
            "subtitles=subs.srt:force_style="
            f"'FontName=DejaVu Sans,FontSize={font_size},Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
            "BorderStyle=1,Outline=3,Shadow=0,"
            f"Alignment=2,MarginV={margin_v}'"
        )
    chain += card_filters
    if wm_text and not logo:
        safe_wm = wm_text.replace(":", r"\:").replace("'", "")
        if os.path.exists(font_regular):
            chain.append(
                f"drawtext=fontfile={font_regular}:text='{safe_wm}':"
                f"fontcolor=white@0.82:fontsize={wm_font_size}:"
                "shadowcolor=black@0.85:shadowx=1:shadowy=1:"
                f"x=(w-text_w)/2:y=h-{wm_margin_v}"
            )
        else:
            chain.append(
                f"drawtext=text='{safe_wm}':"
                f"fontcolor=white@0.82:fontsize={wm_font_size}:"
                f"x=(w-text_w)/2:y=h-{wm_margin_v}"
            )

    has_audio = _has_audio(src)
    bg_music = None
    for ext in [".mp3", ".m4a", ".wav"]:
        p = os.path.join(".", f"bg_music{ext}")
        if os.path.exists(p):
            bg_music = p
            break

    n_inputs = 1
    cmd = ["ffmpeg", "-nostdin", "-y", "-ss", f"{start:.3f}", "-i", src]
    vol = c.get("bg_music_volume", 0.18)
    audio_in = None
    if bg_music:
        cmd += ["-stream_loop", "-1", "-i", bg_music]
        audio_in = n_inputs
        n_inputs += 1
    elif c.get("auto_phonk_bed", True):
        bed = os.path.join(work_dir, "phonk_bed.wav")
        try:
            _make_phonk_bed(bed, dur)
            cmd += ["-i", bed]
            audio_in = n_inputs
            n_inputs += 1
        except Exception as e:
            print(f"[media] ⚠️ music bed failed ({str(e)[:120]}) — voice only", flush=True)
    logo_idx = None
    if logo:
        cmd += ["-i", logo]
        logo_idx = n_inputs
        n_inputs += 1

    # video graph: base chain -> avatar overlay -> watermark logo -> fade
    fc = [f"[0:v]{','.join(chain)}[vbase]"]
    vlabel = "vbase"
    if logo and avatar:
        ax, ay, asz = avatar
        fc.append(f"[{logo_idx}:v]split=2[lga][lgb]")
        fc.append(
            f"[lga]scale={S(asz)}:{S(asz)}:force_original_aspect_ratio=increase,"
            f"crop={S(asz)}:{S(asz)}[av]")
        fc.append(f"[{vlabel}][av]overlay=x={S(ax)}:y={S(ay)}[v1]")
        vlabel = "v1"
        fc.append(f"[lgb]scale=-1:{S(120)}[wm]")
    elif logo:
        fc.append(f"[{logo_idx}:v]scale=-1:{S(120)}[wm]")
    if logo:
        fc.append(f"[{vlabel}][wm]overlay=x=(W-w)/2:y=H-h-{S(48)}[v2]")
        vlabel = "v2"
    out_start = max(0.0, dur - 0.3)
    fc.append(
        f"[{vlabel}]fade=t=in:st=0:d=0.12:color=white,"
        f"fade=t=out:st={out_start:.2f}:d=0.3[vout]")

    if audio_in is not None:
        if has_audio:
            # Voice is normalised to YouTube's -14 LUFS; the music bed is
            # side-chain ducked under speech so the speaker stays clear.
            fc.append(
                "[0:a]aformat=sample_fmts=fltp:channel_layouts=stereo,"
                "asplit=2[voice][vkey]")
            fc.append(
                f"[{audio_in}:a]volume={vol},atrim=0:{dur:.3f},"
                "aformat=sample_fmts=fltp:channel_layouts=stereo[music]")
            fc.append(
                "[music][vkey]sidechaincompress=threshold=0.04:ratio=8:"
                "attack=20:release=300[duck]")
            fc.append(
                "[voice][duck]amix=inputs=2:duration=first:dropout_transition=2,"
                "loudnorm=I=-14:TP=-1.5:LRA=11,alimiter=limit=0.95,"
                f"afade=t=out:st={out_start:.3f}:d=0.3[aout]")
        else:
            fc.append(
                f"[{audio_in}:a]volume={vol},atrim=0:{dur:.3f},"
                "loudnorm=I=-14:TP=-1.5:LRA=11,alimiter=limit=0.95,"
                f"afade=t=out:st={out_start:.3f}:d=0.3[aout]")
        maps = ["-map", "[vout]", "-map", "[aout]"]
    else:
        maps = ["-map", "[vout]", "-map", "0:a?"]

    cmd += ["-t", f"{dur:.3f}", "-filter_complex", ";".join(fc)] + maps + [
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-profile:v", "high", "-level", "4.2",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        out_path,
    ]

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1, cwd=work_dir,
    )

    last_pct = -1
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_ms="):
            try:
                ms = int(line.split("=")[1])
                pct = min(100.0, (ms / 1_000_000) / dur * 100)
                if pct - last_pct >= 10:
                    w = 24
                    filled = int(w * pct / 100)
                    bar = "█" * filled + "░" * (w - filled)
                    print(f"[media] 🎬 [{bar}] {pct:5.1f}%", flush=True)
                    last_pct = pct
            except Exception:
                pass

    stderr = proc.stderr.read()
    proc.wait()
    proc.stdout.close()
    proc.stderr.close()
    if proc.returncode != 0:
        print("[media] ⚠️ main render failed, using simple guaranteed fallback...", flush=True)
        print(f"[media] stderr tail:\n{stderr[-1200:]}", flush=True)

        simple_vf = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
        if srt_path and c.get("burn_subtitles", True) and os.path.exists(os.path.join(work_dir, "subs.srt")):
            simple_vf += (
                ",subtitles=subs.srt:force_style="
                f"'FontName=DejaVu Sans,FontSize={font_size},Bold=1,"
                "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                f"BorderStyle=1,Outline=3,Alignment=2,MarginV={margin_v}'"
            )

        simple_cmd = [
            "ffmpeg", "-nostdin", "-y", "-ss", f"{start:.3f}", "-i", src,
            "-t", f"{dur:.3f}",
            "-vf", simple_vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out_path,
        ]
        r2 = subprocess.run(simple_cmd, capture_output=True, text=True, cwd=work_dir)
        if r2.returncode != 0:
            print(f"[media] fallback stderr:\n{r2.stderr[-1200:]}", flush=True)
            raise RuntimeError("ffmpeg clip rendering failed (both main and fallback)")

    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[media] ✅ AURA clip rendered ({size_mb:.1f} MB in {time.time() - t0:.1f}s)", flush=True)
    return out_path
