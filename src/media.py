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

def _cobalt_fallback(url, out_dir):
    mp4 = os.path.join(out_dir, "source.mp4")
    for api in ["https://api.cobalt.tools/api/json", "https://co.wuk.sh/api/json"]:
        try:
            print(f"[media] ⚠️ trying Cobalt fallback {api}...", flush=True)
            r = requests.post(api, json={"url": url, "vQuality": "1080"}, timeout=60,
                              headers={"Accept": "application/json", "Content-Type": "application/json"})
            if r.ok and "url" in r.json():
                mp4_url = r.json()["url"]
                with requests.get(mp4_url, stream=True, timeout=300) as dl:
                    with open(mp4, "wb") as f:
                        for chunk in dl.iter_content(1024 * 64):
                            f.write(chunk)
                print("[media] ✅ Cobalt fallback succeeded", flush=True)
                return mp4
        except Exception as e:
            print(f"[media] Cobalt error: {e}", flush=True)
    return None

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
        "--extractor-args", "youtube:fetch_pot=always",
        "-o", tpl,
    ]
    if os.path.exists("cookies.txt") and os.path.getsize("cookies.txt") > 0:
        base += ["--cookies", "cookies.txt"]

    last_err = ""
    for client in ["web", "android_vr", "ios", "tv"]:
        print(f"[media] ▶ trying client={client}", flush=True)
        try:
            code, tail, elapsed = _run_streaming(
                base + ["--extractor-args", f"youtube:player_client={client};fetch_pot=always", url],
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
        mp4 = _cobalt_fallback(url, out_dir)
        if mp4 and os.path.exists(mp4):
            return mp4
        raise RuntimeError(f"yt-dlp + Cobalt failed: {last_err}")

    mp4 = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(mp4):
        candidates = glob.glob(os.path.join(out_dir, "source.*"))
        if not candidates:
            raise RuntimeError("yt-dlp finished but no source file was created")
        mp4 = candidates[0]

    size_mb = os.path.getsize(mp4) / (1024 * 1024)
    print(f"[media] ✅ source ready ({size_mb:.1f} MB)", flush=True)
    return mp4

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
    """Find the most energetic/dynamic 20-40s window via RMS scan (no API needed)."""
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
        return start_min, start_min + win_s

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
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", ",")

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
        if e - s < 0.05:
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

def _make_phonk_bed(out_wav, dur):
    subprocess.run([
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", f"sine=frequency=55:duration={dur:.2f}",
        "-af", "volume=0.35,tremolo=f=2.0:d=0.85",
        "-c:a", "pcm_s16le", out_wav
    ], check=True, capture_output=True)

def make_clip(src, start, end, out_path, srt_path=None):
    c = CFG["clip"]
    W, H = c["width"], c["height"]
    dur = end - start
    print(f"[media] 🎬 Rendering AURA clip {start:.1f}s → {end:.1f}s ({dur:.1f}s)...", flush=True)
    t0 = time.time()
    work_dir = os.path.dirname(out_path)

    if srt_path and c.get("burn_subtitles", True):
        shutil.copyfile(srt_path, os.path.join(work_dir, "subs.srt"))

    margin_v = c.get("subtitle_margin_v", 130)
    font_size = c.get("subtitle_font_size", 18)
    wm_text = c.get("watermark_text", "")
    wm_margin_v = c.get("watermark_margin_v", 54)
    wm_font_size = c.get("watermark_font_size", 12)

    font_regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    has_font = os.path.exists(font_regular)

    has_audio = _has_audio(src)

    # 1) Aura vertical filter:
    # Full vertical fill (never empty bars): scale to cover 1080x1920 then crop center.
    # Glow bloom via blurred screen blend + color grade + hook flash + bottom subtitles + bottom watermark.
    fc_parts = [
        f"[0:v]split=2[base][glow]",
        (f"[base]scale={W}:{H}:force_original_aspect_ratio=increase,"
         f"crop={W}:{H},"
         f"eq=contrast=1.10:saturation=1.25:brightness=0.01,"
         f"unsharp=5:5:0.8:3:3:0.4[basev]"),
        (f"[glow]scale={W}:{H}:force_original_aspect_ratio=increase,"
         f"crop={W}:{H},boxblur=28:10,"
         f"eq=brightness=0.14:saturation=1.8[glowv]"),
        f"[basev][glowv]blend=all_mode=screen:all_opacity=0.20[v1]",
    ]

    vchain = "[v1]fade=t=in:st=0:d=0.12:color=white"
    if srt_path and c.get("burn_subtitles", True):
        vchain += (
            f",subtitles=subs.srt:force_style="
            f"'FontName=DejaVu Sans,FontSize={font_size},Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
            "BackColour=&H99000000,BorderStyle=1,Outline=3,Shadow=0,"
            f"Alignment=2,MarginV={margin_v}'"
        )
    if wm_text:
        safe_wm = wm_text.replace(":", r"\:").replace("'", "")
        if has_font:
            vchain += (
                f",drawtext=fontfile={font_regular}:text='{safe_wm}':"
                f"fontcolor=white@0.78:fontsize={wm_font_size}:"
                "shadowcolor=black@0.85:shadowx=1:shadowy=1:"
                f"x=(w-text_w)/2:y=h-{wm_margin_v}"
            )
        else:
            vchain += (
                f",drawtext=text='{safe_wm}':"
                f"fontcolor=white@0.78:fontsize={wm_font_size}:"
                f"x=(w-text_w)/2:y=h-{wm_margin_v}"
            )
    vchain += "[outv]"
    fc_parts.append(vchain)

    cmd = ["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", src]
    bg_music = None
    for ext in [".mp3", ".m4a", ".wav"]:
        p = os.path.join(".", f"bg_music{ext}")
        if os.path.exists(p):
            bg_music = p
            break

    audio_map = "0:a?"
    if bg_music:
        cmd += ["-stream_loop", "-1", "-i", bg_music]
        vol = c.get("bg_music_volume", 0.18)
        if has_audio:
            fc_parts.append(
                f"[0:a]volume=1.0[voice];"
                f"[1:a]volume={vol},atrim=0:{dur:.3f}[music];"
                f"[voice][music]amix=inputs=2:duration=first:dropout_transition=2,"
                f"alimiter=limit=0.95[aout]"
            )
        else:
            fc_parts.append(f"[1:a]volume={vol},atrim=0:{dur:.3f},alimiter=limit=0.95[aout]")
        audio_map = "[aout]"
    elif c.get("auto_phonk_bed", True):
        bed = os.path.join(work_dir, "phonk_bed.wav")
        _make_phonk_bed(bed, dur)
        cmd += ["-i", bed]
        vol = c.get("bg_music_volume", 0.18)
        if has_audio:
            fc_parts.append(
                f"[0:a]volume=1.0[voice];"
                f"[1:a]volume={vol}[music];"
                f"[voice][music]amix=inputs=2:duration=first:dropout_transition=2,"
                f"alimiter=limit=0.95[aout]"
            )
        else:
            fc_parts.append(f"[1:a]volume={vol},alimiter=limit=0.95[aout]")
        audio_map = "[aout]"

    fc = ";".join(fc_parts)

    cmd += [
        "-t", f"{dur:.3f}",
        "-filter_complex", fc,
        "-map", "[outv]", "-map", audio_map,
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
    if proc.returncode != 0:
        print(f"[media] ⚠️ main render failed, running guaranteed simple fallback...", flush=True)
        print(f"[media] main stderr tail:\n{stderr[-1200:]}", flush=True)

        # Guaranteed simple vertical render fallback
        simple_vf = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
        if srt_path and c.get("burn_subtitles", True) and os.path.exists(os.path.join(work_dir, "subs.srt")):
            simple_vf += (
                f",subtitles=subs.srt:force_style="
                f"'FontName=DejaVu Sans,FontSize={font_size},Bold=1,"
                "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                f"BorderStyle=1,Outline=3,Alignment=2,MarginV={margin_v}'"
            )
        simple_cmd = [
            "ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", src,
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
