import json, os, re, time, requests
from .config import CFG, GROQ, ORKEY

OR_URL     = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL   = "https://api.groq.com/openai/v1/chat/completions"
GROQ_AUDIO = "https://api.groq.com/openai/v1/audio/transcriptions"

# track if Groq daily quota is dead for this run
_GROQ_TPD_HIT = False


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
    # recover truncated objects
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


def _is_tpd_error(status, text):
    t = (text or "").lower()
    return status == 429 and ("tokens per day" in t or "tpd" in t)


def _chat(url, headers, model, system, user, timeout=120):
    global _GROQ_TPD_HIT
    r = requests.post(url, headers=headers, timeout=timeout, json={
        "model": model,
        "temperature": 0.3,
        "max_tokens": 2048,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    })
    if not r.ok:
        if url == GROQ_URL and _is_tpd_error(r.status_code, r.text):
            _GROQ_TPD_HIT = True
            print("[ai] ⚠️ Groq daily token limit reached — skipping Groq for the rest of this run", flush=True)
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    content = _safe_content(r.json())
    if not content:
        raise RuntimeError("Empty response content")
    return content


def llm(system, user):
    global _GROQ_TPD_HIT
    errors = []

    if not _GROQ_TPD_HIT:
        groq_models = [CFG["llm"]["groq_model"]] + CFG["llm"].get("groq_fallback_models", [])
        for model in groq_models:
            if not model:
                continue
            try:
                print(f"[ai] Groq: {model}", flush=True)
                return _chat(GROQ_URL, {"Authorization": f"Bearer {GROQ}"},
                             model, system, user)
            except Exception as e:
                print(f"[ai] Groq failed ({model}): {e}", flush=True)
                errors.append(f"groq/{model}: {e}")
                if _GROQ_TPD_HIT:
                    break

    or_models = list(CFG["llm"].get("openrouter_models", []))
    for model in or_models:
        try:
            print(f"[ai] OpenRouter: {model}", flush=True)
            return _chat(OR_URL, {
                "Authorization": f"Bearer {ORKEY}",
                "HTTP-Referer": "https://github.com/",
                "X-Title": "ClipFarmer",
            }, model, system, user)
        except Exception as e:
            print(f"[ai] OpenRouter failed ({model}): {e}", flush=True)
            errors.append(f"openrouter/{model}: {e}")

    raise RuntimeError("All LLM providers failed: " + " | ".join(errors))


def transcribe(chunks):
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
                wait = 8 * (attempt + 1)
                print(f"[ai] whisper 429, sleeping {wait}s before retry {attempt+1}/3...", flush=True)
                time.sleep(wait)
                continue
            if not r.ok:
                raise RuntimeError(f"whisper {r.status_code}: {r.text[:300]}")
            break

        data = r.json()
        for s in data.get("segments", []):
            all_segs.append({
                "start": s["start"] + offset,
                "end": s["end"] + offset,
                "text": s["text"].strip(),
            })
        print(f"[ai] chunk {idx}/{len(chunks)} done ({len(data.get('segments', []))} segments)", flush=True)
        time.sleep(2)

    all_segs.sort(key=lambda x: x["start"])
    print(f"[ai] transcript complete: {len(all_segs)} segments", flush=True)
    return all_segs


SYSTEM = (
    "You are an elite short-form video editor. Pick moments that make 100% sense as standalone clips "
    "with a strong hook in the first 3 seconds and a clear payoff. Score each 1-10 and keep only >= 7. "
    "Respond with valid JSON only: {\"clips\": [{\"start\": 0, \"end\": 25, \"score\": 8, "
    "\"hook\": \"...\", \"title\": \"...\", \"summary\": \"...\"}]}. No markdown."
)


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
            score = int(cl.get("score", 0))
            start = float(cl["start"])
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
    """Zero-API fallback: pick dense/energetic segments with keywords so a clip is always produced."""
    print("[ai] using local heuristic fallback highlighter...", flush=True)
    keywords = ("wow", "crazy", "insane", "never", "best", "worst", "money", "million",
                "win", "won", "lost", "secret", "impossible", "record", "world", "first",
                "actually", "wait", "what", "why", "how", "omg", "no way", "bro")

    scored = []
    for i, s in enumerate(segments):
        t = s["text"].lower()
        kw = sum(2 for k in keywords if k in t)
        length_score = len(t.split())
        # combine current + next 2 segments as candidate window
        window = segments[i:i + 3]
        if not window:
            continue
        start = window[0]["start"]
        end = window[-1]["end"]
        dur = end - start
        if dur < min_s or dur > max_s:
            continue
        score = kw * 10 + length_score
        scored.append((score, start, end, " ".join(x["text"] for x in window)))

    scored.sort(key=lambda x: x[0], reverse=True)
    chosen = []
    used_starts = []
    for score, start, end, text in scored:
        if any(abs(start - u) < 10 for u in used_starts):
            continue
        used_starts.append(start)
        title_words = text.split()[:7]
        title = " ".join(title_words).strip(" .,!?")
        if not title:
            title = source_title[:60]
        chosen.append({
            "start": start,
            "end": end,
            "score": 7,
            "hook": title[:40],
            "title": (title + " #shorts")[:85],
            "summary": text[:120],
        })
        if len(chosen) >= n:
            break
    return chosen


def pick_highlights(segments, source_title, min_s, max_s, n):
    print(f"[ai] asking LLM to pick up to {n} clips...", flush=True)

    max_windows = int(CFG["llm"].get("max_windows", 6))
    segs_per_window = int(CFG["llm"].get("segments_per_window", 80))

    total_windows_possible = (len(segments) + segs_per_window - 1) // segs_per_window
    windows_to_check = min(total_windows_possible, max_windows)

    # evenly sample windows across the whole video instead of checking the first 6 only
    step = max(1, total_windows_possible // windows_to_check) if windows_to_check else 1
    window_indices = list(range(0, total_windows_possible, step))[:windows_to_check]

    print(f"[ai] {len(segments)} segments -> {total_windows_possible} possible windows; checking {len(window_indices)} evenly spaced windows", flush=True)

    all_candidates = []
    for idx_num, w_idx in enumerate(window_indices, 1):
        window = segments[w_idx * segs_per_window:(w_idx + 1) * segs_per_window]
        if not window:
            continue
        print(f"[ai] window {idx_num}/{len(window_indices)} (video window {w_idx+1}/{total_windows_possible}, {len(window)} segments)", flush=True)

        try:
            cands = _pick_from_window(window, source_title, min_s, max_s, n)
            all_candidates.extend(cands)
        except Exception as e:
            print(f"[ai] window {idx_num} failed: {e}", flush=True)
            # if all LLM providers are dead this run, break early instead of wasting 30 minutes
            if _GROQ_TPD_HIT:
                print("[ai] Groq TPD hit and providers failing — stopping remaining windows early", flush=True)
                break
        time.sleep(2)

    if all_candidates:
        all_candidates.sort(key=lambda c: int(c.get("score", 0)), reverse=True)
        final = all_candidates[:n]
        print(f"[ai] total LLM candidates: {len(all_candidates)}, final selected: {len(final)}", flush=True)
        return final

    print("[ai] no LLM candidates found — falling back to local heuristic picker", flush=True)
    fallback = _local_fallback_highlights(segments, source_title, min_s, max_s, n)
    print(f"[ai] local fallback selected {len(fallback)} clip(s)", flush=True)
    return fallback
