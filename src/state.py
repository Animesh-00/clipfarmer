import json, os

PATH = "state.json"

def load():
    if not os.path.exists(PATH):
        return {"seen_videos": [], "uploaded_clips": [], "initialized": False}
    with open(PATH) as f:
        return json.load(f)

def save(state):
    with open(PATH, "w") as f:
        json.dump(state, f, indent=2)

def mark_video(state, vid_id):
    if vid_id not in state["seen_videos"]:
        state["seen_videos"].append(vid_id)

def mark_clip(state, key):
    if key not in state["uploaded_clips"]:
        state["uploaded_clips"].append(key)