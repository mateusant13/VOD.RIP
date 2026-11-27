"""Before/after head counts for one channel's 8-per-platform wave.

Reads the SAME plan the client builds (newest 8 warmable rows per platform),
posts it as the wave does (one POST of 8 per platform), and measures the heads
that actually land on disk — no extrapolation.
"""
import json, os, re, sys, time, urllib.request, threading
from datetime import datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend'))

BASE = 'http://127.0.0.1:7897'
HEAD_DIR = 'H:/VOD.RIP-data/kd_preview/vod_head'
CID = sys.argv[1] if len(sys.argv) > 1 else 'ch_mrafykd6'
WINDOW_S = int(sys.argv[2]) if len(sys.argv) > 2 else 300

def post(path, payload, timeout=60):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(),
                                headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode())

def rows():
    p = os.path.join(os.environ['APPDATA'], 'VOD.RIP', 'settings.json')
    d = json.load(open(p, encoding='utf-8'))
    ch = next(c for c in d['saved_channels'] if c['id'] == CID)
    return ch

def start(v):
    try:
        return datetime.fromisoformat((v.get('created_at') or '').replace('Z', '+00:00')).timestamp()
    except Exception:
        return float('-inf')

def warmable(v):
    u = (v.get('url') or '').strip()
    if not u or v.get('availability') == 'subscriber_only':
        return False
    if v.get('content_kind') in ('clip', 'short'):
        return False
    if '/clips/' in u or 'clips.twitch.tv' in u or ('kick.com' in u and '/clips/' in u):
        return False
    return True

def vid_key(url):
    m = re.search(r'twitch\.tv/(?:[^/]+/)?videos/(\d+)', url)
    if m:
        return 'twitch_' + m.group(1)
    m = re.search(r'/videos?/([0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12})', url)
    if m:
        return 'kick_' + m.group(1).lower()
    return None

def heads_on_disk():
    out = set()
    for f in os.listdir(HEAD_DIR):
        if f.endswith('.bin'):
            out.add(re.sub(r'_\d+\.bin$', '', f))
    return out

ch = rows()
by = {}
for v in ch.get('vodVideos') or []:
    if not warmable(v):
        continue
    by.setdefault((v.get('platform') or '?').lower(), []).append(v)
plan = {}
for plat, lst in by.items():
    lst.sort(key=start, reverse=True)
    plan[plat] = [v['url'] for v in lst[:8]]

targets = {}
for plat in ('twitch', 'kick'):
    for u in plan.get(plat, []):
        k = vid_key(u)
        if k:
            targets[k] = (plat, u)

before = heads_on_disk()
print(f'channel={CID} {ch.get("displayName")}')
print('plan:', {p: len(u) for p, u in plan.items()})
print(f'BEFORE channel-target heads on disk: ' +
      json.dumps({p: sum(1 for k, (pp, _) in targets.items() if pp == p and k in before) for p in ('twitch', 'kick')}))
print(f'BEFORE total heads on disk: {len(before)}')

for plat in ('twitch', 'kick'):
    urls = plan.get(plat, [])
    if not urls:
        continue
    # fail-fast-ok: this module's get/post helper already defaults timeout= (25-60 s)
    st, body = post('/api/preview/warm/batch', {'urls': urls, 'prefer_height': 720})
    print(f'POST {plat} batch of {len(urls)} -> {st} {json.dumps(body)}')

t0 = time.monotonic()
last = None
while time.monotonic() - t0 < WINDOW_S:
    now = heads_on_disk()
    done = {p: sum(1 for k, (pp, _) in targets.items() if pp == p and k in now) for p in ('twitch', 'kick')}
    if done != last:
        print(f'  t={int(time.monotonic()-t0)}s heads: {json.dumps(done)} total={len(now)}')
        last = done
    if done['twitch'] == len(plan.get('twitch', [])) and done['kick'] == len(plan.get('kick', [])):
        break
    time.sleep(2)
after = heads_on_disk()
print(f'AFTER channel-target heads on disk: ' +
      json.dumps({p: sum(1 for k, (pp, _) in targets.items() if pp == p and k in after) for p in ('twitch', 'kick')}))
print(f'AFTER total heads on disk: {len(after)}  window={WINDOW_S}s')
missing = [k for k in targets if k not in after]
print('MISSING:', missing)
