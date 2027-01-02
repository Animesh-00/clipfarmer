import json, os, re, time, requests
from .config import CFG, GROQ, ORKEY

OR_URL     = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL   = "https://api.groq.com/openai/v1/chat/completions"
GROQ_AUDIO = "https://api.groq.com/openai/v1/audio/transcriptions"

_GROQ_LLM_DEAD = False
_GROQ_WHISPER_DEAD = False

def _safe_content(resp):
    msg = resp["choices"][0].get("message", {})
    content = msg.get("content") or msg.get("reasoning_content") or msg.get("refusal") or ""
    return content.strip()

def _json_from(text):
    if not text:
        raise ValueError("Empty LLM response")
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```", 2)
        if len(parts) >= 2:
            text = re.sub(r"^json\s*", "", parts[1])
    try:
        return json.loads(text)
    except Exception:
        pass
    starts = [i for i in (text.find("["), text.find("{")) if i != -1]
    if not starts:
        raise ValueError(f"No JSON found: {text[:200]}")
    s = min(starts)
    e = max(text.rfind("]"), text.rfind("}"))
    if e > s:
        try:
            return json.loads(text[s:e + 1])
        except Exception:
            pass
    objs = re.findall(r'\{[^{}]*"start"\s*:\s*[0-9.]+[^{}]*\}', text)
    recovered = []
    for o in objs:
        try:
            recovered.append(json.loads(o))
        except Exception:
            pass
    if recovered:
        return {"clips": recovered}
    raise ValueError(f"Malformed JSON: {text[:200]}")

def _chat(url, headers, model, system, user, max_tokens=2048, timeout=90):
    global _GROQ_LLM_DEAD
    # Groq's gpt-oss models are reasoning models: without reasoning_effort they
    # can burn the whole max_tokens budget on hidden reasoning and return an
    # empty content string. Keep reasoning short and retry once with more room.
    reasoning = url == GROQ_URL and "gpt-oss" in str(model).lower()
    last_err = "Empty response content"
    for tokens in (max_tokens, max_tokens * 2):
        payload = {
            "model": model,
            "temperature": 0.3,
            "max_tokens": tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if reasoning:
            payload["reasoning_effort"] = "low"
        r = requests.post(url, headers=headers, timeout=timeout, json=payload)
        if not r.ok:
            txt = r.text or ""
            if url == GROQ_URL and r.status_code == 429 and ("tokens per day" in txt.lower() or "tpd" in txt.lower()):
                _GROQ_LLM_DEAD = True
            raise RuntimeError(f"{r.status_code}: {txt[:260]}")
        content = _safe_content(r.json())
        if content:
            return content
        last_err = "Empty response content"
    raise RuntimeError(last_err)

def llm(system, user):
    global _GROQ_LLM_DEAD
    errors = []

    if not _GROQ_LLM_DEAD:
        models = [CFG["llm"]["groq_model"]] + CFG["llm"].get("groq_fallback_models", [])
        for model in models:
            if not model:
                continue
            try:
                print(f"[ai] Groq LLM: {model}", flush=True)
                return _chat(GROQ_URL, {"Authorization": f"Bearer {GROQ}"}, model, system, user)
            except Exception as e:
                print(f"[ai] Groq LLM failed ({model}): {e}", flush=True)
                errors.append(f"groq/{model}: {e}")
                if _GROQ_LLM_DEAD:
                    break

    or_models = [m for m in (CFG["llm"].get("openrouter_models") or []) if m]
    if not or_models and CFG["llm"].get("openrouter_auto"):
        or_models = ["openrouter/auto"]
    if ORKEY and or_models:
        for model in or_models:
            try:
                print(f"[ai] OpenRouter LLM: {model}", flush=True)
                headers = {
                    "Authorization": f"Bearer {ORKEY}",
                    "X-Title": "ClipFarmer",
                }
                return _chat(OR_URL, headers, model, system, user)
            except Exception as e:
                print(f"[ai] OpenRouter LLM failed ({model}): {e}", flush=True)
                errors.append(f"openrouter/{model}: {e}")

    raise RuntimeError("All LLM providers failed: " + " | ".join(errors))

def transcribe(chunks):
    global _GROQ_WHISPER_DEAD
    if _GROQ_WHISPER_DEAD:
        raise RuntimeError("Groq Whisper already hit limit this run")

    print(f"[ai] transcribing {len(chunks)} audio chunk(s) with {CFG['llm']['groq_whisper_model']}...", flush=True)
    all_segs = []
    for idx, ch in enumerate(chunks, 1):
        path = ch["path"]
        offset = ch.get("start", 0.0)
        size_mb = os.path.getsize(path) / (1024 * 1024)
        print(f"[ai] chunk {idx}/{len(chunks)} ({size_mb:.2f} MB, offset {offset:.0f}s)...", flush=True)

        r = None
        for attempt in range(3):
            with open(path, "rb") as f:
                r = requests.post(
                    GROQ_AUDIO,
                    headers={"Authorization": f"Bearer {GROQ}"},
                    files={"file": ("audio.mp3", f, "audio/mpeg")},
                    data={
                        "model": CFG["llm"]["groq_whisper_model"],
                        "response_format": "verbose_json",
                        "timestamp_granularities[]": "segment",
                    },
                    timeout=600,
                )
            if r.status_code == 429:
                txt = r.text or ""
                if "tokens per day" in txt.lower() or "tpd" in txt.lower():
                    _GROQ_WHISPER_DEAD = True
                    raise RuntimeError(f"Whisper daily limit hit: {txt[:200]}")
                wait = 6 * (attempt + 1)
                print(f"[ai] whisper 429, sleeping {wait}s before retry {attempt+1}/3...", flush=True)
                time.sleep(wait)
                continue
            if not r.ok:
                raise RuntimeError(f"whisper {r.status_code}: {r.text[:260]}")
            break

        if r is None or not r.ok:
            status = r.status_code if r is not None else "no response"
            body = r.text[:260] if r is not None else ""
            raise RuntimeError(f"whisper {status}: {body}")

        data = r.json()
        for s in data.get("segments", []):
            all_segs.append({
                "start": s["start"] + offset,
                "end": s["end"] + offset,
                "text": s["text"].strip(),
            })
        print(f"[ai] chunk {idx}/{len(chunks)} done ({len(data.get('segments', []))} segments)", flush=True)
        time.sleep(1.5)

    all_segs.sort(key=lambda x: x["start"])
    print(f"[ai] transcript complete: {len(all_segs)} segments", flush=True)
    return all_segs

def transcribe_local(chunks):
    """Whole-video transcription on the runner with faster-whisper (no API key)."""
    model_name = (CFG.get("llm") or {}).get("local_whisper_model", "base")
    print(f"[ai] local Whisper ({model_name}) transcribing {len(chunks)} chunk(s)...", flush=True)
    try:
        from faster_whisper import WhisperModel
    except Exception as e:
        print(f"[ai] faster-whisper not installed: {e}", flush=True)
        return []
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    all_segs = []
    for idx, ch in enumerate(chunks, 1):
        path = ch["path"]
        offset = ch.get("start", 0.0)
        segments, _ = model.transcribe(path, vad_filter=True)
        n = 0
        for s in segments:
            txt = (s.text or "").strip()
            if txt:
                all_segs.append({
                    "start": float(s.start) + offset,
                    "end": float(s.end) + offset,
                    "text": txt,
                })
                n += 1
        print(f"[ai] local Whisper chunk {idx}/{len(chunks)} done ({n} segments)", flush=True)
    all_segs.sort(key=lambda x: x["start"])
    print(f"[ai] local transcript complete: {len(all_segs)} segments", flush=True)
    return all_segs

def transcribe_local_window(video_path, start, end, work_dir):
    print(f"[ai] local Whisper fallback for clip {start:.1f}s → {end:.1f}s...", flush=True)
    import subprocess
    clip_wav = os.path.join(work_dir, "local_clip.wav")
    subprocess.run([
        "ffmpeg", "-y", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
        "-i", video_path, "-vn", "-ac", "1", "-ar", "16000", clip_wav
    ], check=True, capture_output=True)

    try:
        from faster_whisper import WhisperModel
        model = WhisperModel("tiny", device="cpu", compute_type="int8")
        segments, _ = model.transcribe(clip_wav, vad_filter=True)
        out = []
        for s in segments:
            out.append({
                "start": float(s.start) + start,
                "end": float(s.end) + start,
                "text": (s.text or "").strip(),
            })
        print(f"[ai] local Whisper produced {len(out)} segments", flush=True)
        return out
    except Exception as e:
        print(f"[ai] local Whisper unavailable/failed: {e}", flush=True)
        return []

SYSTEM = (
    "You are an elite short-form video editor. Pick moments that make 100% sense as standalone clips "
    "with a strong hook in the first 3 seconds and a clear payoff. Score each 1-10 and keep only >= 7. "
    "Respond with valid JSON only: {\"clips\": [{\"start\": 0, \"end\": 25, \"score\": 8, "
    "\"hook\": \"...\", \"title\": \"...\", \"summary\": \"...\"}]}. No markdown."
)

def _compact_transcript_segments(segments, max_segs=70):
    if len(segments) <= max_segs:
        return segments
    keywords = ("wow", "crazy", "insane", "never", "best", "worst", "money", "million",
                "win", "won", "lost", "secret", "impossible", "record", "world", "first",
                "actually", "wait", "what", "why", "how", "omg", "no way", "bro", "stop")

    def score(s):
        t = s["text"].lower()
        kw = sum(3 for k in keywords if k in t)
        punct = 2 if any(p in t for p in ("!", "?")) else 0
        return kw + punct + min(len(t.split()), 15) * 0.1

    # One best segment per equal time slice, so the sample covers the whole
    # video instead of clustering in a few loud moments.
    n = len(segments)
    chosen = []
    for b in range(max_segs):
        lo = b * n // max_segs
        hi = max(lo + 1, (b + 1) * n // max_segs)
        best_i = max(range(lo, min(hi, n)), key=lambda i: score(segments[i]))
        chosen.append(best_i)
    chosen = sorted(set(chosen))
    return [segments[i] for i in chosen]

def _pick_from_window(segments, source_title, min_s, max_s, n):
    transcript = "\n".join(f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments)
    user = f"""Source video: {source_title}

Transcript:
{transcript}

Pick up to {n} clips, duration {min_s}-{max_s}s, self-contained only.
Return JSON: {{"clips": [{{"start": 0.0, "end": 25.0, "score": 8, "hook": "...", "title": "...", "summary": "..."}}]}}
If nothing qualifies: {{"clips": []}}."""
    raw = llm(SYSTEM, user)
    parsed = _json_from(raw)
    clips = parsed.get("clips", []) if isinstance(parsed, dict) else parsed if isinstance(parsed, list) else []
    good = []
    for cl in clips:
        try:
            score = int(float(cl.get("score", 0)))
            start = max(0.0, float(cl["start"]))
            end = float(cl["end"])
            if score < 7:
                continue
            if end - start < min_s or end - start > max_s:
                continue
            cl["start"], cl["end"] = start, end
            good.append(cl)
        except Exception:
            continue
    return good

def _local_fallback_highlights(segments, source_title, min_s, max_s, n):
    print("[ai] using local heuristic highlighter...", flush=True)
    keywords = ("wow", "crazy", "insane", "never", "best", "worst", "money", "million",
                "win", "won", "lost", "secret", "impossible", "record", "world", "first",
                "actually", "wait", "what", "why", "how", "omg", "no way", "bro", "stop")
    if not segments:
        return []

    candidates = []
    total_dur = segments[-1]["end"] - segments[0]["start"]
    for i in range(len(segments)):
        start = segments[i]["start"]
        if start < min(10, total_dur * 0.05):
            continue
        text_parts = []
        end = start
        j = i
        while j < len(segments):
            end = segments[j]["end"]
            dur = end - start
            text_parts.append(segments[j]["text"])
            if dur >= min_s and (dur >= min_s + 6 or dur >= max_s * 0.75):
                break
            if dur >= max_s:
                break
            j += 1
        dur = end - start
        if dur < min_s or dur > max_s:
            continue
        text = " ".join(text_parts)
        tl = text.lower()
        kw = sum(3 for k in keywords if k in tl)
        punct = sum(2 for p in ("!", "?") if p in text)
        density = len(text.split()) / max(dur, 1)
        score = kw * 10 + punct * 4 + density * 5
        candidates.append((score, start, end, text))

    candidates.sort(key=lambda x: x[0], reverse=True)
    chosen = []
    used = []
    for score, start, end, text in candidates:
        # skip anything that overlaps an already chosen clip (with 5s margin)
        if any(start < ue + 5 and end > us - 5 for us, ue in used):
            continue
        used.append((start, end))
        words = text.replace("\n", " ").split()
        title = " ".join(words[:8]).strip(" .,!?")
        if not title:
            title = source_title[:60]
        hook = " ".join(words[:5]).strip(" .,!?") or title
        chosen.append({
            "start": start,
            "end": end,
            "score": 7,
            "hook": hook[:50],
            "title": (title + " #shorts")[:85],
            "summary": text[:140],
        })
        if len(chosen) >= n:
            break
    return chosen

def pick_highlights(segments, source_title, min_s, max_s, n):
    print(f"[ai] picking up to {n} clips from {len(segments)} segments...", flush=True)

    picked = []
    if not _GROQ_LLM_DEAD and segments:
        max_segs = min(120, max(70, 15 * max(1, n)))
        compact = _compact_transcript_segments(segments, max_segs=max_segs)
        print(f"[ai] sending ONE compact LLM request ({len(compact)} segments)", flush=True)
        try:
            cands = _pick_from_window(compact, source_title, min_s, max_s, n)
            if cands:
                cands.sort(key=lambda c: int(c.get("score", 0)), reverse=True)
                picked = cands[:max(1, n)]
                print(f"[ai] LLM selected {len(picked)} clip(s)", flush=True)
        except Exception as e:
            print(f"[ai] LLM compact call failed ({e}) — switching to local heuristic", flush=True)

    # Top up with heuristic picks if the LLM returned fewer clips than asked
    # (or failed), so a long video still yields multiple clips.
    if len(picked) < n:
        for cl in _local_fallback_highlights(segments, source_title, min_s, max_s, n):
            if len(picked) >= n:
                break
            if any(cl["start"] < p["end"] + 5 and cl["end"] > p["start"] - 5 for p in picked):
                continue
            picked.append(cl)

    return picked
