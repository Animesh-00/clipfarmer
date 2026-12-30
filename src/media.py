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

    # Try different player clients to bypass datacenter IP bot checks
    last_err = ""
    for client in ["web", "android_vr", "ios", "tv"]:
        print(f"[media] yt-dlp client={client}", flush=True)
        r = _run(base + ["--extractor-args", f"youtube:player_client={client}", url])
        if r.returncode == 0:
            break
        last_err = r.stderr[-500:]
        print(f"[media] client={client} failed", flush=True)
    else:
        # Fallback: ytagent-cli auto-bootstraps a POT token provider
        print("[media] yt-dlp failed, trying ytagent fallback...", flush=True)
        r = _run(["ytagent", "download", url, "--out-dir", out_dir])
        if r.returncode != 0:
            raise RuntimeError(f"yt-dlp and ytagent failed: {last_err} | {r.stderr[-500:]}")
        candidates = glob.glob(os.path.join(out_dir, "*.mp4"))
        if not candidates:
            raise RuntimeError("ytagent finished but no mp4 found")
        return candidates[0]

    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            raise RuntimeError("no source file created")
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
    chunk_sec = 1200  # 20-minute chunks (~5 MB each)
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

# keep existing write_srt, make_clip, etc. below (unchanged from previous version)
