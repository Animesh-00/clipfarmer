import os, requests

TOKEN_URL   = "https://oauth2.googleapis.com/token"
UPLOAD_INIT = "https://www.googleapis.com/upload/youtube/v3/videos"

def _token():
    r = requests.post(TOKEN_URL, data={
        "client_id":     os.environ["YT_CLIENT_ID"],
        "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"],
        "grant_type":    "refresh_token",
    }, timeout=60)
    r.raise_for_status()
    return r.json()["access_token"]

def upload(path, title, description, privacy="public", category_id="24"):
    token = _token()
    size = os.path.getsize(path)
    init = requests.post(
        UPLOAD_INIT,
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": "video/mp4",
        },
        json={
            "snippet": {
                "title": title[:100],
                "description": description[:4900],
                "categoryId": category_id,
            },
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
        },
        timeout=120,
    )
    if not init.ok:
        body = (init.text or "").lower()
        if "quotaexceeded" in body:
            raise RuntimeError("quotaExceeded: YouTube daily upload quota hit")
        if "uploadlimitexceeded" in body or "dailylimitexceeded" in body:
            raise RuntimeError("uploadLimitExceeded: YouTube daily upload limit hit")
        init.raise_for_status()
    url = init.headers["Location"]
    with open(path, "rb") as f:
        r = requests.put(
            url,
            headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
            data=f,
            timeout=1800,
        )
    r.raise_for_status()
    return r.json()["id"]
