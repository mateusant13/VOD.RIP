"""One-shot live evidence: the real avatar fields on payloads this app already fetches.

Run: py -3 -B runs/probe-channel-avatars.py
Prints exact key paths + one real sample URL per platform. No writes.
"""
from __future__ import annotations

import json
import re
from urllib.parse import quote

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"


def kick(slug: str) -> None:
    from curl_cffi import requests as cffi

    r = cffi.get(f"https://kick.com/api/v2/channels/{slug}", impersonate="chrome", timeout=15)
    data = r.json()
    user = data.get("user") or {}
    print(f"[kick] HTTP {r.status_code} GET /api/v2/channels/{slug}")
    print(f"[kick] KEY PATH user.profile_pic = {user.get('profile_pic')!r}")


def twitch(login: str) -> None:
    # EXACT shape now in services/twitch_gql_service.TWITCH_STREAM_STATUS_QUERY
    query = """
query ChannelStream($login: String!) {
  user(login: $login) {
    profileImageURL(width: 300)
    stream { id }
  }
}
"""
    r = requests.post(
        "https://gql.twitch.tv/gql",
        json={"query": query, "variables": {"login": login}},
        headers={"Client-Id": CID, "User-Agent": UA},
        timeout=15,
    )
    body = r.json()
    user = (body.get("data") or {}).get("user") or {}
    print(f"[twitch] HTTP {r.status_code} POST gql user(login:$login) profileImageURL(width: 300)")
    print(f"[twitch] errors = {body.get('errors')!r}")
    print(f"[twitch] KEY PATH data.user.profileImageURL = {user.get('profileImageURL')!r}")


def youtube_tab(ref: str) -> None:
    import yt_dlp

    opts = {"extract_flat": "in_playlist", "quiet": True, "no_warnings": True,
            "skip_download": True, "playlistend": 1, "ignoreerrors": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/{ref}/videos", download=False) or {}
    thumbs = info.get("thumbnails") or []
    print(f"[youtube-tab] channel-tab extract ({ref}) channel={info.get('channel')!r}")
    print(f"[youtube-tab] KEY PATH thumbnails[0].url = {thumbs[0].get('url')!r}" if thumbs
          else "[youtube-tab] NO thumbnails")


def youtube_search(name: str) -> None:
    url = "https://www.youtube.com/results?search_query=" + quote(name) + "&sp=EgIQAg%253D%253D"
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=15)
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", r.text, re.S)
    if not m:
        print(f"[youtube-search] HTTP {r.status_code} NO ytInitialData")
        return
    data = json.loads(m.group(1))
    found = []

    def walk(node) -> None:
        if isinstance(node, dict):
            renderer = node.get("channelRenderer") or node.get("gridChannelRenderer")
            if isinstance(renderer, dict) and not found:
                thumbs = ((renderer.get("thumbnail") or {}).get("thumbnails") or [])
                if thumbs:
                    found.append(thumbs[0].get("url"))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    print(f"[youtube-search] HTTP {r.status_code} channel-search ytInitialData")
    print(f"[youtube-search] KEY PATH channelRenderer.thumbnail.thumbnails[0].url = {found[0]!r}"
          if found else "[youtube-search] NO channelRenderer thumbnails")


if __name__ == "__main__":
    for fn, arg in ((kick, "xqc"), (twitch, "xqc"),
                    (youtube_tab, "@xqc"), (youtube_search, "xqc")):
        try:
            fn(arg)
        except Exception as exc:
            print(f"[{fn.__name__}] FAILED {type(exc).__name__}: {exc}")
