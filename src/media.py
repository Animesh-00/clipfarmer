import os, glob, subprocess
from .config import CFG

def _run_streaming(cmd, timeout=1800):
    """Run a command and stream its output live to GitHub Actions logs."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tail = []
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                print(line, flush=True)
                tail.append(line)
                if len(tail) > 40:
                    tail.pop(0)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd[:3])}")
    return proc.returncode, "\n".join(tail)

def download_video(url, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    tpl = os.path.join(out_dir, "source.%(ext)s")

    base = [
        "yt-dlp",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]",
        "--merge-output-format", "mp4",
        "--no-warnings",
        "--newline",
        "--force-ipv4",
        "--retries", "5",
        "--fragment-retries", "5",
        "--socket-timeout", "30",
        "--no-playlist",
        "-o", tpl,
    ]

    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 0:
        base += ["--cookies", "cookies.txt"]

    # Attempt 1: default client (or with cookies if present)
    print(f"[yt-dlp] downloading {url}", flush=True)
    code, tail = _run_streaming(base + [url], timeout=1800)

    if code != 0:
        print(f"[yt-dlp] first attempt failed, retrying with embedded/VR clients...", flush=True)
        retry = base + [
            "--extractor-args",
            "youtube:player_client=android_vr,web_embedded,tv"
        ] + [url]
        code, tail = _run_streaming(retry, timeout=1800)

    if code != 0:
        raise RuntimeError(f"yt-dlp failed: {tail[-500:]}")

    # Locate resulting file (handles .mp4 or other merged extension)
    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            raise RuntimeError("yt-dlp finished but no source file was created")
        mp4 = candidates[0]

    return mp4

def extract_audio(video_path, out_mp3):
    subprocess.run(
        ["ffmpeg", "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
         "-b:a", "32k", out_mp3],
        check=True, capture_output=True,
    )
    return out_mp3

def _fmt(t):
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", ",")

def _chunk(text, max_chars=42):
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
        chunks = _chunk(seg["text"])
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
    fc = (
        f"[0:v]split[bg][fg];"
        f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,"
        f"crop={W}:{H},boxblur={c['blur']}:5[bg];"
        f"[fg]scale={W}:-2[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2"
    )
    if srt_path and c.get("burn_subtitles", True):
        safe = srt_path.replace(":", r"\:")
        fc += (
            f",subtitles={safe}:force_style="
            "'FontName=DejaVu Sans,FontSize=14,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,"
            "Alignment=2,MarginV=100'"
        )
    fc += "[outv]"
    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", src,
         "-t", f"{end - start:.3f}",
         "-filter_complex", fc,
         "-map", "[outv]", "-map", "0:a?",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
         "-c:a", "aac", "-b:a", "128k", "-r", "30",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         out_path],
        check=True, capture_output=True,
    )
    return out_path
