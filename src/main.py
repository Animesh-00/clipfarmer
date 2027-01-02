import os, shutil, subprocess, tempfile, time
from .config import CFG
from . import state as st, monitor, media, ai, upload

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

def process_video(video, state, budget):
    work = tempfile.mkdtemp(prefix=f"cf_{video['id']}_")
    try:
        print(f"[*] processing {video['url']}", flush=True)
        src = media.download_video(video["url"], work)

        dur = _duration(src)
        if 0 < dur < 90:
            print(f"[!] skipping very short video ({dur:.1f}s < 90s)", flush=True)
            st.mark_video(state, video["id"])
            st.save(state)
            return budget

        c = CFG["clip"]
        min_s = c.get("min_duration", 18)
        max_s = c.get("max_duration", 58)
        segs = []
        clips = []

        try:
            chunks = media.extract_audio_chunks(src, work)
            if chunks:
                segs = ai.transcribe(chunks)
        except Exception as e:
            print(f"[!] Groq Whisper unavailable ({e}) — using local fallback", flush=True)
            segs = []

        if segs:
            want = min(int(c.get("max_clips_per_video", 6)), budget)
            clips = ai.pick_highlights(
                segs, video["title"], min_s, max_s, want
            ) or []
        else:
            w_start, w_end = media.pick_audio_window(src, work, min_s, max_s)
            segs = ai.transcribe_local_window(src, w_start, w_end, work)
            title_words = (segs[0]["text"].split()[:8] if segs else video["title"].split()[:8])
            title = " ".join(title_words).strip(" .,!?") or video["title"][:60]
            clips = [{
                "start": w_start,
                "end": w_end,
                "score": 8,
                "hook": title[:45],
                "title": (title + " #shorts")[:85],
                "summary": (segs[0]["text"][:120] if segs else f"Highlight from {video['title']}"),
            }]

        if not clips:
            w_start, w_end = media.pick_audio_window(src, work, min_s, max_s)
            clips = [{
                "start": w_start,
                "end": w_end,
                "score": 7,
                "hook": video["title"][:45],
                "title": (video["title"][:75] + " #shorts")[:85],
                "summary": f"Highlight from {video['title']}",
            }]

        for i, cl in enumerate(clips):
            if budget <= 0:
                break
            c_start = max(0.0, float(cl["start"]))
            c_end = float(cl["end"])
            if dur > 0:
                c_end = min(c_end, dur)
            if c_end - c_start < 5:
                print(f"[!] skipping clip with invalid window {c_start:.1f}s → {c_end:.1f}s", flush=True)
                continue
            key = f"{video['id']}:{int(c_start)}:{int(c_end)}"
            if key in state["uploaded_clips"]:
                continue

            srt = os.path.join(work, f"sub{i}.srt")
            if segs:
                media.write_srt(segs, c_start, c_end, srt)
            else:
                srt = None

            out = os.path.join(work, f"clip{i}.mp4")
            media.make_clip(src, c_start, c_end, out, srt,
                             segments=segs if segs else None,
                             hook=cl.get("hook") or "")

            title = (
                (cl.get("title") or cl.get("hook") or video["title"])
                + CFG["upload"]["title_suffix"]
            )
            desc = (
                cl.get("summary", "")
                + CFG["upload"]["description_footer"].format(source_url=video["url"])
            )

            try:
                print(f"[upload] 📤 Uploading clip {i+1}/{len(clips)}...", flush=True)
                vid = upload.upload(
                    out, title, desc,
                    privacy=CFG["upload"]["privacy"],
                    category_id=CFG["upload"]["category_id"],
                )
                st.mark_clip(state, key)
                st.save(state)
                print(f"[+] uploaded {vid} — {title}", flush=True)
                budget -= 1
                time.sleep(20)
            except Exception as e:
                print(f"[!] upload failed: {e}", flush=True)
                msg = str(e).lower()
                if any(t in msg for t in ("quotaexceeded", "uploadlimitexceeded", "dailylimitexceeded")):
                    print("[!] YouTube quota/upload limit hit, ending run", flush=True)
                    budget = 0

        return budget
    finally:
        shutil.rmtree(work, ignore_errors=True)

def main():
    state = st.load()
    run = CFG["run"]
    budget = run["max_total_clips"]
    processed_videos = 0

    force_url = (CFG.get("force_video_url") or "").strip()
    if force_url:
        vid = ""
        if "v=" in force_url:
            vid = force_url.split("v=")[-1].split("&")[0]
        else:
            vid = force_url.rstrip("/").split("/")[-1]
        print(f"[*] FORCE processing {force_url}", flush=True)
        budget = process_video({
            "id": vid or "forced",
            "title": f"Forced clip {vid}",
            "url": force_url,
            "channel": "forced",
        }, state, budget)
        state["initialized"] = True
        st.save(state)
        print(f"[done] budget left: {budget}", flush=True)
        return

    if CFG["live"]["enabled"]:
        for ch in CFG["channels"]:
            try:
                live_id = monitor.live_video_id(ch["handle"])
                if live_id:
                    print(f"[live] {ch['name']} is live: https://youtu.be/{live_id}", flush=True)
            except Exception as e:
                print(f"[!] live check failed for {ch['handle']}: {e}", flush=True)

    for ch in CFG["channels"]:
        if budget <= 0 or processed_videos >= run["max_videos_per_run"]:
            break

        try:
            vids = monitor.new_videos(
                ch["handle"], state,
                backfill=run["first_run_backfill"]
            )
            st.save(state)
        except Exception as e:
            print(f"[!] monitor failed for {ch['handle']}: {e}", flush=True)
            continue

        if not vids:
            print(f"[monitor] {ch['handle']}: 0 new long-form videos to process", flush=True)
            continue

        for v in vids:
            if budget <= 0 or processed_videos >= run["max_videos_per_run"]:
                break
            try:
                budget = process_video(v, state, budget)
                st.mark_video(state, v["id"])
                st.save(state)
            except Exception as e:
                print(f"[!] skipped {v['url']} — {e}", flush=True)
                continue
            processed_videos += 1

    state["initialized"] = True
    st.save(state)
    print(f"[done] budget left: {budget}", flush=True)

if __name__ == "__main__":
    main()
