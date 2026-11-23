"""One question: can a LIVE-FILTERED YouTube search find the channel a streamer
is live on, when the channel slug is not simply the name?

Writes nothing; prints one line per candidate live result.
"""
import json
import re
import sys
import urllib.parse
import urllib.request

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# sp=EgJAAQ%3D%3D is YouTube's "Live now" type filter.
LIVE_FILTER = urllib.parse.quote("EgJAAQ%253D%253D", safe="")


def live_results(name: str):
    url = (
        "https://www.youtube.com/results?search_query="
        + urllib.parse.quote(name)
        + "&sp=EgIQAg%253D%253D"
    )
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", "replace")
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m:
        return None, "no ytInitialData"
    data = json.loads(m.group(1))
    out = []

    def walk(node):
        if isinstance(node, dict):
            vr = node.get("channelRenderer") or node.get("gridChannelRenderer")
            if isinstance(vr, dict):
                title = "".join(
                    r.get("text", "")
                    for r in (vr.get("title") or {}).get("runs", [])
                )
                owner = "".join(
                    r.get("text", "")
                    for r in ((vr.get("ownerText") or {}).get("runs") or [])
                )
                badges = [
                    b.get("metadataBadgeRenderer", {}).get("label")
                    for b in (vr.get("badges") or [])
                ]
                ch = vr.get("channelThumbnailSupportedRenderers") or {}
                out.append(
                    {
                        "video": vr.get("videoId"),
                        "title": title,
                        "owner": owner,
                        "badges": [b for b in badges if b],
                        "canonical": (vr.get("navigationEndpoint") or {}).get(
                            "browseEndpoint", {}
                        ).get("canonicalBaseUrl"),
                        "viewers": ((vr.get("viewCountText") or {}).get("simpleText")),
                        "has_thumb_owner": bool(ch),
                    }
                )
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return out, None


for name in sys.argv[1:]:
    rows, err = live_results(name)
    print(f"== {name}: {err or f'{len(rows)} live results'}")
    for r in (rows or [])[:6]:
        print(
            f"   {r['owner']!r} | {r['canonical']} | {r['video']} | "
            f"{r['badges']} | {r['title'][:60]!r} | {r['viewers']}"
        )
