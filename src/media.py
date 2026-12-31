import os, glob, subprocess, time, requests, shutil, wave, array, math
from .config import CFG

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

    while proc.poll() is None:
        time.sleep(2)
        if time.time() - last_line_time > 10:
            print(f"[media] … still working ({label}, {time.time() - start:.0f}s)", flush=True)
            last_line_time = time.time()

    return proc.returncode, "\n".join(tail), time.time() - start

def _ytagent_download(url, out_dir):
    """Fallback 3rd-party downloader using 13-tier bypass chain (Cobalt/Piped/Invidious/yt-dlp variants)."""
    print(f"[media] ⚠️ yt-dlp blocked by bot check — switching to ytagent fallback...", flush=True)
    cmd = ["ytagent", "download", url, "--out-dir", out_dir]
    try:
        code, tail, elapsed = _run_streaming(cmd, timeout=1800, label="ytagent")
    except Exception as e:
        raise RuntimeError(f"ytagent invocation failed: {e}")

    if code != 0:
        raise RuntimeError(f"ytagent failed: {tail[-500:]}")

    # ytagent saves files as <video_id>.mp4 or similar in out_dir
    mp4_candidates = glob.glob(os.path.join(out_dir, "*.mp4"))
    if not mp4_candidates:
        raise RuntimeError("ytagent finished but no .mp4 was created")

    # copy/move to standard source.mp4 path expected by the rest of the pipeline
    dest = os.path.join(out_dir, "source.mp4")
    if os.path.abspath(mp4_candidates[0]) != os.path.abspath(dest):
        shutil.copyfile(mp4_candidates[0], dest)

    size_mb = os.path.getsize(dest) / (1024 * 1024)
    print(f"[media] ✅ ytagent fallback ready ({size_mb:.1f} MB)", flush=True)
    return dest

def download_video(url, out_dir):
    os.makedirs(out_dir, exist_ok=True)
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
        "-o", tpl,
    ]
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 0:
        base += ["--cookies", "cookies.txt"]

    last_err = ""
    for client in ["web", "android_vr", "ios", "tv"]:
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
        # All yt-dlp clients blocked — use ytagent fallback
        return _ytagent_download(url, out_dir)

    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            # if yt-dlp succeeded but saved differently, try ytagent
            return _ytagent_download(url, out_dir)
        mp4 = candidates[0]

    size_mb = os.path.getsize(mp4) / (1024 * 1024)
    print(f"[media] ✅ source ready ({size_mb:.1f} MB)", flush=True)
    return mp4
