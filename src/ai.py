import json, os, re, requests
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
        "model": model, "temperature": 0.4,
        "messages": [{"role": "system", "content": system},
                     {"role": "user",   "content": user}],
    })
    if not r.ok:
        raise RuntimeError(f"{r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"]

def llm(system, user):
    errors = []
    for model in [CFG["llm"]["groq_model"], CFG["llm"].get("groq_fallback_model")]:
        if not model:
            continue
        try:
            print(f"[ai] Groq primary: {model}", flush=True)
            return _chat(GROQ_URL, {"Authorization": f"Bearer {GROQ}"},
                         model, system, user)
        except Exception as e:
            print(f"[ai] Groq failed ({model}): {e}", flush=True)
            errors.append(f"groq/{model}: {e}")

    for model in CFG["llm"]["openrouter_models"]:
        try:
            print(f"[ai] OpenRouter backup: {model}", flush=True)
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
    print(f"[ai] transcribing {len(chunks)} audio chunk(s)...", flush=True)
    all_segs = []
    for idx, ch in enumerate(chunks, 1):
        path = ch["path"]
        offset = ch.get("start", 0.0)
        size_mb = os.path.getsize(path) / (1024 * 1024)
        print(f"[ai] chunk {idx}/{len(chunks)} ({size_mb:.2f} MB, offset {offset:.0f}s)...", flush=True)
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
        if not r.ok:
            raise RuntimeError(f"whisper {r.status_code}: {r.text[:300]}")
        data = r.json()
        for s in data.get("segments", []):
            all_segs.append({
                "start": s["start"] + offset,
                "end": s["end"] + offset,
                "text": s["text"].strip(),
            })
        print(f"[ai] chunk {idx}/{len(chunks)} done ({len(data.get('segments', []))} segments)", flush=True)

    all_segs.sort(key=lambda x: x["start"])
    print(f"[ai] transcript complete: {len(all_segs)} segments", flush=True)
    return all_segs

SYSTEM = (
    "You are a viral short-form video editor. Given a timestamped transcript, "
    "pick the most engaging, self-contained moments. Each must make sense without "
    "the rest of the video. Avoid intros, outros, sponsor reads, and anything that "
    "relies on visuals you cannot see described. Return ONLY valid JSON."
)

def pick_highlights(segments, source_title, min_s, max_s, n):
    print(f"[ai] asking LLM to pick up to {n} clips...", flush=True)
    # Cap transcript length so we don't blow token limits on long podcasts
    max_segs = 600
    if len(segments) > max_segs:
        print(f"[ai] transcript has {len(segments)} segments, trimming to {max_segs}", flush=True)
        segments = segments[:max_segs]

    transcript = "\n".join(
        f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in segments
    )
    user = f"""Video title: {source_title}

Transcript:
{transcript}

Return a JSON array of at most {n} clips, each:
{{"start": <seconds, float>, "end": <seconds, float>, "hook": "<title-case hook <=60 chars>", "title": "<YouTube title <=90 chars>", "summary": "<one sentence>"}}

Rules:
- duration must be between {min_s} and {max_s} seconds
- start and end must align to transcript segment boundaries
- hooks should be curiosity/emotion driven, no clickbait all-caps
- if nothing is good, return []
"""
    raw = llm(SYSTEM, user)
    clips = _json_from(raw)
    print(f"[ai] LLM returned {len(clips)} clip candidates", flush=True)
    return clips
