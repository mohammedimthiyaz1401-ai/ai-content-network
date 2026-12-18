#!/usr/bin/env python3
"""
publish_video.py
----------------
Flip an already-uploaded YouTube video to PUBLIC (direct publish,
no private-review step). Uses the same OAuth secrets as the daily
workflows.

Verification uses YouTube oEmbed (no API scope needed), because the
OAuth apps are provisioned with the youtube.upload scope only, which
does not grant videos.list read access.

Usage:
    python scripts/publish_video.py <video_id> [channel]

    python scripts/publish_video.py BL9eCh-26ew
    python scripts/publish_video.py BL9eCh-26ew channel_1

Exits 0 only when the video is confirmed public afterwards.
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import requests

from youtube_uploader import get_access_token


def is_public(video_id: str) -> bool:
    """Public check that needs NO API scope: oEmbed only answers for public videos."""
    try:
        resp = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
            timeout=30,
        )
        return resp.status_code == 200
    except requests.RequestException as exc:
        print(f"[PUBLISH] oEmbed check error: {exc}")
        return False


def publish(video_id: str, channel: str = "channel_1") -> bool:
    token = get_access_token(channel)

    print(f"[PUBLISH] {video_id} on {channel}")
    if is_public(video_id):
        print("[PUBLISH] Already public (oEmbed 200) - nothing to do")
        return True
    print("[PUBLISH] oEmbed says not public yet -> flipping to public")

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
    print(f"[PUBLISH] videos.update HTTP {resp.status_code}")
    if resp.status_code != 200:
        print(f"[PUBLISH] response body: {resp.text[:600]}")
        return False
    try:
        print(f"[PUBLISH] update OK: {resp.json().get('status', {}).get('privacyStatus')}")
    except ValueError:
        print("[PUBLISH] update OK (non-JSON body)")

    # oEmbed/CDN can lag a few seconds after the flip - retry before failing.
    for attempt in range(6):
        if is_public(video_id):
            print(f"[PUBLISH] {video_id} confirmed PUBLIC (attempt {attempt + 1})")
            return True
        time.sleep(5)
    print(f"[PUBLISH] {video_id} still not public after 30s of oEmbed checks")
    return False


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    vid = sys.argv[1].strip()
    ch = sys.argv[2].strip() if len(sys.argv) > 2 else "channel_1"
    ok = publish(vid, ch)
    print("DONE: video is PUBLIC" if ok else "ERROR: video is NOT public")
    sys.exit(0 if ok else 1)
