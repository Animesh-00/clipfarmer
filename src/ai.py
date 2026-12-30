import json, os, re, time, requests
from .config import CFG, GROQ, ORKEY

OR_URL     = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL   = "https://api.groq.com/openai/v1/chat/completions"
GROQ_AUDIO = "https://api.groq.com/openai/v1/audio/transcriptions"

def _json_from(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        text = re.sub(r"^json\s*", "", text)
    s = min([i for i in (text.find("["), text.find("{")) if i != -1], default=0)
    e = max(text.rfind("]"), text.rfind("}"))
    return json.loads(text[s:e + 1])

def _chat(url, headers, model, system, user, timeout=180):
    r = requests.post(url, headers=headers, timeout=timeout, json={
        "model": model, "temperature": 0.35, "max_tokens": 1024,
        "messages": [{"role": "system", "content": system},
                     {"role": "user",   "content": user}],
    })
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"]

def _call_openai_compatible(base_url, api_key, model, system, user, timeout=180):
    url = base_url.rstrip("/") + "/chat/completions"
    r = requests.post(url, headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }, timeout=timeout, json={
        "model": model, "temperature": 0.35, "max_tokens": 1024,
        "messages": [{"role": "system", "content": system},
                     {"role": "user",   "content": user}],
    })
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"]

def llm(system, user):
    errors = []

    # 1. Groq primary + fallbacks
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

    # 2. OpenRouter auto-router
    or_models = list(CFG["llm"].get("openrouter_models", []))
    if CFG["llm"].get("openrouter_auto") and "openrouter/free" not in or_models:
        or_models.append("openrouter/free")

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

    # 3. Generic OpenAI-compatible fallback
    gf = CFG["llm"].get("generic_fallback", {})
    if gf.get("enabled") and gf.get("base_url") and gf.get("api_key_env"):
        api_key = os.environ.get(gf["api_key_env"], "")
        if api_key:
            for model in gf.get("models", []):
                try:
                    print(f"[ai] Generic fallback: {model}", flush=True)
                    return _call_openai_compatible(gf["base_url"], api_key, model, system, user)
                except Exception as e:
                    print(f"[ai] Generic failed ({model}): {e}", flush=True)
                    errors.append(f"generic/{model}: {e}")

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
                print(f"[ai] whisper 429, sleeping 8s before retry {attempt+1}/3...", flush=True)
                time.sleep(8)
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
    "You are an elite short-form video editor. You ONLY pick moments that make 100% sense "
    "as a standalone clip, with a strong hook in the first 3 seconds, a clear mini-story or payoff, "
    "and zero dependence on earlier context. If a moment needs background info, reject it. "
    "Score each candidate 1-10 for standalone quality and virality. Only return clips scored >= 7. "
    "Return ONLY valid JSON, no markdown, no extra text."
)

def _pick_from_window(segments, source_title, min_s, max_s, n):
    transcript = "\n".join(
        f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments
    )
    user = f"""Source video title: {source_title}

Transcript:
{transcript}

Pick at most {n} clips. Each clip MUST be self-contained (a viewer who never saw the source video must still understand and enjoy it).
Duration must be between {min_s} and {max_s} seconds, aligned to transcript segment boundaries.

Return a JSON array of objects with these exact keys:
{{
  "start": <float seconds>,
  "end": <float seconds>,
  "score": <int 1-10>,
  "hook": "<punchy 3-6 word hook, title case, no ALL CAPS>",
  "title": "<YouTube Shorts title <= 85 chars>",
  "summary": "<one sentence describing the moment>"
}}

Rules:
- Drop anything scored below 7.
- Reject intros, outros, sponsor reads, mid-conversation fragments, and jokes that need setup.
- Prefer clips with a clear beginning, middle, and punchline/payoff.
- If nothing qualifies, return [].
"""
    raw = llm(SYSTEM, user)
    clips = _json_from(raw)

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

def pick_highlights(segments, source_title, min_s, max_s, n):
    print(f"[ai] asking LLM to pick up to {n} clips...", flush=True)

    MAX_SEGS_PER_WINDOW = 180
    all_candidates = []
    total_windows = (len(segments) + MAX_SEGS_PER_WINDOW - 1) // MAX_SEGS_PER_WINDOW

    for w_idx in range(total_windows):
        window = segments[w_idx * MAX_SEGS_PER_WINDOW:(w_idx + 1) * MAX_SEGS_PER_WINDOW]
        if not window:
            continue
        print(f"[ai] window {w_idx + 1}/{total_windows} ({len(window)} segments)", flush=True)
        try:
            cands = _pick_from_window(window, source_title, min_s, max_s, n)
            all_candidates.extend(cands)
        except Exception as e:
            print(f"[ai] window {w_idx + 1} failed: {e}", flush=True)
        time.sleep(5)

    all_candidates.sort(key=lambda c: int(c.get("score", 0)), reverse=True)
    final = all_candidates[:n]
    print(f"[ai] total candidates: {len(all_candidates)}, final selected: {len(final)}", flush=True)
    return final
