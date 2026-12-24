#!/usr/bin/env python3
"""
YouTube uploader — reads kit.json and uploads video + thumbnail.
Requires env vars: YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN
Run auth.py once to get your refresh token.
"""

import os, sys, json, argparse, mimetypes, time
import urllib.request, urllib.parse

sys.path.insert(0, os.path.dirname(__file__))
from topic_validation import EntityValidationError, assert_publishable_metadata, log_entity_rejection
from pre_publish_gate import PrePublishBlocked, run_pre_publish_gate

CLIENT_ID     = os.environ.get("YOUTUBE_CLIENT_ID")
CLIENT_SECRET = os.environ.get("YOUTUBE_CLIENT_SECRET")
REFRESH_TOKEN = os.environ.get("YOUTUBE_REFRESH_TOKEN")
TOKEN_URL     = "https://oauth2.googleapis.com/token"
UPLOAD_URL    = "https://www.googleapis.com/upload/youtube/v3/videos"
THUMB_URL     = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"


def get_access_token():
    payload = urllib.parse.urlencode({
        "client_id":     CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "refresh_token": REFRESH_TOKEN,
        "grant_type":    "refresh_token",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=payload,
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())["access_token"]
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"YouTube token refresh failed HTTP {e.code}: {body}") from e


def youtube_category_id(niche: str | None = None, title: str = "", description: str = "") -> str:
    """Map content niche/keywords to a YouTube categoryId (not hardcoded Sports)."""
    text = f"{niche or ''} {title} {description}".lower()
    if niche == "high_cpm" or any(
        k in text for k in ("ai ", "finance", "invest", "saas", "money", "credit", "stock")
    ):
        return "28"  # Science & Technology
    if niche == "app_safety" or any(
        k in text for k in ("apk", "is it safe", "the truth", "vidmate", "snaptube", "vpn")
    ):
        return "28"  # Science & Technology
    if any(k in text for k in ("game", "gaming", "esports", "nintendo", "xbox", "playstation")):
        return "20"  # Gaming
    if any(k in text for k in ("sport", "nfl", "nba", "mlb", "soccer", "football", "tennis", "world cup")):
        return "17"  # Sports
    if any(k in text for k in ("news", "lawsuit", "election", "policy", "trump", "breaking")):
        return "25"  # News & Politics
    return "24"  # Entertainment (default for viral Shorts)


def upload_video(
    access_token,
    video_path,
    title,
    description,
    tags=None,
    scheduled_utc=None,
    privacy="private",
    category_id=None,
    opener: str = "",
    trend: str = "",
    niche: str = "",
):
    """Resumable upload. Returns video_id.
    privacy: "private" | "public" | "unlisted"
    scheduled_utc: ISO 8601 string — if set, video stays private until that time.

    Fail-closed: named-entity + similarity pre-publish gate runs before any upload bytes.
    """
    try:
        run_pre_publish_gate(
            title=title,
            description=description,
            opener=opener,
            trend=trend,
            niche=niche,
            source="upload.upload_video",
        )
    except PrePublishBlocked:
        raise
    except EntityValidationError as exc:
        # Belt-and-suspenders — gate already covers this, but keep legacy path clear.
        log_entity_rejection("upload.upload_video", title, {"description": description, "error": str(exc)})
        raise

    status = privacy
    publish_at = None

    if scheduled_utc:
        status = "private"          # must be private to schedule
        publish_at = scheduled_utc  # ISO 8601 e.g. "2025-12-15T15:30:00Z"

    snippet = {
        "title":       title,
        "description": description,
        "categoryId":  str(category_id or youtube_category_id(title=title, description=description)),
    }
    if tags:
        snippet["tags"] = [str(t).strip() for t in tags if str(t).strip()][:15]

    metadata = {
        "snippet": snippet,
        "status": {
            "privacyStatus": status,
            # COPPA / Studio "Made for Kids" — must be set or uploads can block publishing.
            "selfDeclaredMadeForKids": False,
        },
    }
    if publish_at:
        metadata["status"]["publishAt"] = publish_at

    body = json.dumps(metadata).encode()
    file_size = os.path.getsize(video_path)

    # Step 1: initiate resumable session
    init_req = urllib.request.Request(
        UPLOAD_URL + "?uploadType=resumable&part=snippet,status",
        data=body,
        headers={
            "Authorization":          f"Bearer {access_token}",
            "Content-Type":           "application/json",
            "X-Upload-Content-Type":  "video/mp4",
            "X-Upload-Content-Length": str(file_size),
        }
    )
    init_req.get_method = lambda: "POST"
    try:
        with urllib.request.urlopen(init_req) as r:
            session_uri = r.headers["Location"]
    except urllib.error.HTTPError as e:
        # YouTube's JSON body carries the real reason (quota, API disabled, no channel)
        raise RuntimeError(f"YouTube upload init failed HTTP {e.code}: {e.read().decode(errors='replace')}") from e

    # Step 2: upload bytes
    chunk = 8 * 1024 * 1024   # 8 MB
    uploaded = 0
    video_id = None

    with open(video_path, "rb") as f:
        while uploaded < file_size:
            data = f.read(chunk)
            end  = uploaded + len(data) - 1
            hdrs = {
                "Authorization":  f"Bearer {access_token}",
                "Content-Type":   "video/mp4",
                "Content-Range":  f"bytes {uploaded}-{end}/{file_size}",
            }
            req = urllib.request.Request(session_uri, data=data, headers=hdrs)
            req.get_method = lambda: "PUT"
            try:
                with urllib.request.urlopen(req) as r:
                    if r.status in (200, 201):
                        resp = json.loads(r.read())
                        video_id = resp["id"]
                        print(f"  ✓ Uploaded: https://youtu.be/{video_id}")
                        break
            except urllib.error.HTTPError as e:
                if e.code == 308:  # Resume Incomplete
                    uploaded = int(e.headers.get("Range","bytes=0-0").split("-")[1]) + 1
                    f.seek(uploaded)
                    continue
                raise
            uploaded += len(data)

    return video_id


def upload_thumbnail(access_token, video_id, thumb_path):
    with open(thumb_path, "rb") as f:
        data = f.read()
    mime = "image/png" if thumb_path.endswith(".png") else "image/jpeg"
    req = urllib.request.Request(
        f"{THUMB_URL}?videoId={video_id}",
        data=data,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type":  mime,
        }
    )
    req.get_method = lambda: "POST"
    try:
        with urllib.request.urlopen(req) as r:
            body = r.read().decode("utf-8", errors="replace")
            print(f"  ✓ Thumbnail set ({len(data)} bytes)")
            if body.strip():
                print(f"    YouTube thumb response: {body[:240]}")
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")
        print(f"  [WARN] Thumbnail upload failed HTTP {e.code}: {err[:400]}")
        # Do not abort the publish — video already uploaded.
        return False
    return True

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", default="output/kit.json", help="Path to kit.json")
    ap.add_argument("--no-schedule", action="store_true",
                    help="Upload immediately (public) instead of scheduling")
    args = ap.parse_args()

    if not all([CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN]):
        print("❌ Missing env vars. Run auth.py first to get YOUTUBE_REFRESH_TOKEN.")
        sys.exit(1)

    with open(args.kit) as f:
        kit = json.load(f)

    print(f"📤 Uploading: {kit['title']}")

    # Fail closed before touching YouTube auth / bytes.
    try:
        from pre_publish_gate import gate_kit
        from daily_cap import DailyCapExceeded, assert_under_daily_cap

        assert_under_daily_cap(source="upload.main")
        gate_kit(kit, source="upload.main")
    except DailyCapExceeded as exc:
        print(f"❌ Skipping publish — daily upload cap reached.")
        print(f"   {exc}")
        sys.exit(3)
    except PrePublishBlocked as exc:
        print(f"❌ Skipping publish — pre-publish gate blocked this kit.")
        print(f"   reason={exc.reason}: {exc}")
        sys.exit(2)

    token = get_access_token()

    scheduled = None if args.no_schedule else kit.get("scheduled_time_utc")
    # Without a schedule, go public immediately (CI auto-publish). Scheduled uploads stay private until publishAt.
    privacy = "public" if args.no_schedule else "private"
    category_id = youtube_category_id(
        niche=kit.get("niche"),
        title=kit.get("title", ""),
        description=kit.get("description", ""),
    )
    print(f"  YouTube categoryId={category_id} (niche={kit.get('niche', 'n/a')})")
    try:
        vid_id = upload_video(
            token,
            kit["video"],
            kit["title"],
            kit["description"],
            tags=kit.get("tags"),
            scheduled_utc=scheduled,
            privacy=privacy,
            category_id=category_id,
            opener=str(kit.get("opener") or kit.get("hook") or ""),
            trend=str(kit.get("trend_topic") or kit.get("trend") or kit.get("topic") or ""),
            niche=str(kit.get("niche") or ""),
        )
    except PrePublishBlocked as exc:
        print(f"❌ Skipping publish — pre-publish gate blocked this kit.")
        print(f"   reason={exc.reason}: {exc}")
        sys.exit(2)

    if vid_id and os.path.exists(kit.get("thumbnail","")):
        upload_thumbnail(token, vid_id, kit["thumbnail"])

    print(f"✅ Done. video_id={vid_id}")
    if scheduled:
        print(f"   Scheduled for: {scheduled}")

    # Persist YouTube URL so Postiz (Facebook link posts) and other steps can reuse it.
    if vid_id:
        kit["youtube_id"] = vid_id
        kit["youtube_url"] = f"https://youtu.be/{vid_id}"
        try:
            with open(args.kit, "w", encoding="utf-8") as f:
                json.dump(kit, f, indent=2, ensure_ascii=False)
                f.write("\n")
            print(f"  Wrote youtube_url to {args.kit}")
        except OSError as exc:
            print(f"  [WARN] Could not update kit with youtube_url: {exc}")

    from similarity_guard import extract_cta_from_description, record_catalog_entry
    from daily_cap import record_daily_upload

    from app_safety import resolve_app_id

    trend_topic = str(kit.get("trend_topic") or kit.get("trend") or "")
    try:
        record_catalog_entry(
            title=kit.get("title", ""),
            opener=str(kit.get("opener") or kit.get("hook") or ""),
            cta=extract_cta_from_description(kit.get("description", "")),
            trend=trend_topic or str(kit.get("topic") or ""),
            app_id=resolve_app_id(trend_topic or str(kit.get("topic") or kit.get("title") or "")),
            description=kit.get("description", ""),
            source="upload.success",
            youtube_id=str(vid_id or ""),
        )
        record_daily_upload(
            title=str(kit.get("title") or ""),
            slot=str(kit.get("slot") or ""),
            source="upload.success",
        )
    except Exception as exc:
        print(f"  ❌ Catalog/daily-cap update failed after YouTube upload: {exc}")
        print(f"     video_id={vid_id} — aborting so dedup state stays consistent.")
        sys.exit(3)


if __name__ == "__main__":
    main()
