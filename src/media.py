import os, glob, subprocess, time
from .config import CFG

def _parse_bytes(s):
    s = s.strip()
    for unit, mult in [("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024), ("B", 1)]:
        if s.endswith(unit):
            return float(s[:-len(unit)].strip()) * mult
    return 0.0

def _download_with_progress(cmd, url, timeout=1800):
    """Run yt-dlp and print a clean, single updating-style progress bar."""
    full_cmd = cmd + [url]
    proc = subprocess.Popen(
        full_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    total_bytes = 0.0
    last_line = ""
    last_pct = -1
    last_print = 0.0
    tail = []

    def render(pct, size_str, speed, eta):
        width = 28
        filled = int(width * pct / 100)
        bar = "█" * filled + "░" * (width - filled)
        line = f"[media] ⬇️  [{bar}] {pct:5.1f}% | {size_str} | {speed} | ETA {eta}"
        print(line, flush=True)

    start = time.time()
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        last_line = line
        tail.append(line)
        if len(tail) > 40:
            tail.pop(0)

        # Parse yt-dlp --newline output:
        # [download]  42.3% of 123.45MiB at 5.12MiB/s ETA 00:12
        if line.startswith("[download]") and "%" in line and "of" in line:
            try:
                parts = line.replace("[download]", "").strip().split()
                pct = float(parts[0].replace("%", ""))
                total_bytes = _parse_bytes(parts[2])
                speed = parts[4] if len(parts) > 4 and parts[3] == "at" else "?"
                eta = parts[6] if len(parts) > 6 and parts[5] == "ETA" else "?"
                size_str = parts[2]

                now = time.time()
                # Update every 5% or every 2 seconds so logs stay clean
                if pct - last_pct >= 5 or (now - last_print) >= 2.0:
                    render(pct, size_str, speed, eta)
                    last_pct = pct
                    last_print = now
            except Exception:
                pass
        elif line.startswith("[Merger]") or line.startswith("[ExtractAudio]"):
            print(f"[media] 🔄 {line}", flush=True)

    proc.wait(timeout=timeout)
    if proc.returncode == 0 and last_pct < 100:
        render(100.0, f"{total_bytes/(1024**2):.1f}MiB" if total_bytes else "done", "done", "00:00")

    return proc.returncode, "\n".join(tail), time.time() - start

def download_video(url, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    tpl = os.path.join(out_dir, "source.%(ext)s")

    cmd = [
        "yt-dlp",
        "-f", "bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]",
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
        cmd += ["--cookies", "cookies.txt"]

    print(f"[media] ⬇️  Downloading source video...", flush=True)
    code, tail, elapsed = _download_with_progress(cmd, url)

    if code != 0:
        raise RuntimeError(f"yt-dlp failed: {tail[-500:]}")

    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            raise RuntimeError("yt-dlp finished but no source file was created")
        mp4 = candidates[0]

    size_mb = os.path.getsize(mp4) / (1024 * 1024)
    print(f"[media] ✅ Downloaded {size_mb:.1f} MB in {elapsed:.1f}s", flush=True)
    return mp4

def extract_audio(video_path, out_mp3):
    print("[media] 🎧 Extracting audio for Whisper...", flush=True)
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
         "-b:a", "32k", out_mp3],
        check=True, capture_output=True,
    )
    size_mb = os.path.getsize(out_mp3) / (1024 * 1024)
    print(f"[media] ✅ Audio ready ({size_mb:.2f} MB)", flush=True)
    return out_mp3

def _fmt(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", ",")

def _chunk(text, max_chars=24):
    words = text.split()
    out, cur = [], ""
    for w in words:
        if len(cur) + len(w) + 1 > max_chars and cur:
            out.append(cur.strip())
            cur = w
        else:
            cur += " " + w
    if cur.strip():
        out.append(cur.strip())
    return out or [text]

def write_srt(segments, clip_start, clip_end, path):
    lines, idx = [], 1
    for seg in segments:
        s, e = max(seg["start"], clip_start), min(seg["end"], clip_end)
        if e - s < 0.05:
            continue
        chunks = _chunk(seg["text"], max_chars=24)
        step = (e - s) / len(chunks)
        for i, ch in enumerate(chunks):
            cs, ce = s + i * step, s + (i + 1) * step
            lines.append(
                f"{idx}\n{_fmt(cs - clip_start)} --> {_fmt(ce - clip_start)}\n{ch}\n"
            )
            idx += 1
    with open(path, "w") as f:
        f.write("\n".join(lines))

def make_clip(src, start, end, out_path, srt_path=None):
    c = CFG["clip"]
    W, H = c["width"], c["height"]
    dur = end - start
    print(f"[media] 🎬 Rendering HQ vertical clip {start:.1f}s → {end:.1f}s ({dur:.1f}s)...", flush=True)
    t0 = time.time()

    fc = (
        f"[0:v]split[bg][fg];"
        f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,"
        f"crop={W}:{H},boxblur=30:10,eq=brightness=-0.08:saturation=0.85[bg];"
        f"[fg]scale={W}:-2:flags=lanczos,unsharp=5:5:0.8:3:3:0.4[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2"
    )
    if srt_path and c.get("burn_subtitles", True):
        safe = srt_path.replace(":", r"\:")
        fc += (
            f",subtitles={safe}:force_style="
            "'FontName=DejaVu Sans,FontSize=18,Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
            "BackColour=&H80000000,BorderStyle=3,Outline=1,Shadow=0,"
            "Alignment=2,MarginV=140'"
        )
    fc += "[outv]"

    # Run ffmpeg with progress output
    ff_cmd = [
        "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", src,
        "-t", f"{dur:.3f}",
        "-filter_complex", fc,
        "-map", "[outv]", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "slow", "-crf", "18",
        "-profile:v", "high", "-level", "4.2",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-progress", "pipe:1", "-nostats",
        out_path,
    ]
    proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    last_pct = -1
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_ms="):
            try:
                ms = int(line.split("=")[1])
                pct = min(100.0, (ms / 1_000_000) / dur * 100)
                if pct - last_pct >= 10:
                    width = 24
                    filled = int(width * pct / 100)
                    bar = "█" * filled + "░" * (width - filled)
                    print(f"[media] 🎬 [{bar}] {pct:5.1f}%", flush=True)
                    last_pct = pct
            except Exception:
                pass
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("ffmpeg clip rendering failed")

    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[media] ✅ Clip rendered ({size_mb:.1f} MB in {time.time() - t0:.1f}s)", flush=True)
    return out_path
