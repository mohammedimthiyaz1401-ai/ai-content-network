#!/usr/bin/env python3
"""
publish_video.py
----------------
Flip an already-uploaded YouTube video to PUBLIC (direct publish,
no private-review step). Uses the same OAuth secrets as the daily
workflows.

Usage:
    python scripts/publish_video.py <video_id> [channel]

    python scripts/publish_video.py BL9eCh-26ew
    python scripts/publish_video.py BL9eCh-26ew channel_1

Exits 0 only when the video is confirmed public afterwards.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import requests

from youtube_uploader import get_access_token


def get_privacy(video_id: str, token: str) -> str:
    resp = requests.get(
        "https://www.googleapis.com/youtube/v3/videos",
        params={"part": "status", "id": video_id},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    resp.raise_for_status()
    items = resp.json().get("items") or []
    if not items:
        raise SystemExit(f"[FAIL] video {video_id} not found (wrong ID or wrong channel creds)")
    return items[0]["status"]["privacyStatus"]


def publish(video_id: str, channel: str = "channel_1") -> bool:
    token = get_access_token(channel)

    before = get_privacy(video_id, token)
    print(f"[PUBLISH] {video_id} on {channel}: currently '{before}'")
    if before == "public":
        print("[PUBLISH] Already public - nothing to do")
        return True

    resp = requests.put(
        "https://www.googleapis.com/youtube/v3/videos",
        params={"part": "status"},
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={"id": video_id, "status": {"privacyStatus": "public"}},
        timeout=30,
    )
    if resp.status_code != 200:
        print(f"[FAIL] update returned {resp.status_code}: {resp.text[:400]}")
        return False
    print(f"[PUBLISH] update OK: {resp.json().get('status', {}).get('privacyStatus')}")

    after = get_privacy(video_id, token)
    print(f"[PUBLISH] {video_id} is now '{after}'")
    return after == "public"


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    vid = sys.argv[1].strip()
    ch = sys.argv[2].strip() if len(sys.argv) > 2 else "channel_1"
    ok = publish(vid, ch)
    print("DONE: video is PUBLIC" if ok else "ERROR: video is NOT public")
    sys.exit(0 if ok else 1)
