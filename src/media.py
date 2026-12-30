import os, glob, subprocess, time
from .config import CFG

def _run(cmd, timeout=1800):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

def _duration(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True,
    )
    return float(r.stdout.strip() or 0)

def download_video(url, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    tpl = os.path.join(out_dir, "source.%(ext)s")

    height = CFG.get("download_height", 720)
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
        print(f"[media] yt-dlp client={client}", flush=True)
        try:
            r = _run(base + ["--extractor-args", f"youtube:player_client={client}", url])
        except subprocess.TimeoutExpired:
            print(f"[media] client={client} timed out", flush=True)
            continue

        if r.returncode == 0:
            break
        last_err = (r.stderr or "")[-500:]
        print(f"[media] client={client} failed: {last_err[:160]}", flush=True)
    else:
        raise RuntimeError(f"yt-dlp failed on all clients: {last_err}")

    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            raise RuntimeError("yt-dlp finished but no source file was created")
        mp4 = candidates[0]
    return mp4

def extract_audio_chunks(video_path, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    mp3 = os.path.join(out_dir, "audio.mp3")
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
    chunk_sec = 1200  # 20-minute chunks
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

    subprocess.run(
        ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", src,
         "-t", f"{dur:.3f}",
         "-filter_complex", fc,
         "-map", "[outv]", "-map", "0:a?",
         "-c:v", "libx264", "-preset", "slow", "-crf", "18",
         "-profile:v", "high", "-level", "4.2",
         "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         out_path],
        check=True, capture_output=True,
    )
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[media] ✅ Clip rendered ({size_mb:.1f} MB in {time.time() - t0:.1f}s)", flush=True)
    return out_path
