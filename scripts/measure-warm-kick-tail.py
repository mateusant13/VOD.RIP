"""Kick half of the wave: post the 8-row tail in two 4-URL halves (the queue is
8 deep) and report how many heads actually land, minute by minute."""
import json, os, re, sys, time, urllib.request
from datetime import datetime
BASE='http://127.0.0.1:7897'
HEAD_DIR='H:/VOD.RIP-data/kd_preview/vod_head'
CID=sys.argv[1]; WINDOW=int(sys.argv[2]) if len(sys.argv)>2 else 300
def post(payload):
    req=urllib.request.Request(BASE+'/api/preview/warm/batch', data=json.dumps(payload).encode(),
                               headers={'Content-Type':'application/json'}, method='POST')
    t0=time.monotonic()
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read()), int((time.monotonic()-t0)*1000)
d=json.load(open(os.path.join(os.environ['APPDATA'],'VOD.RIP','settings.json'),encoding='utf-8'))
ch=next(c for c in d['saved_channels'] if c['id']==CID)
rows=[v for v in ch['vodVideos'] if (v.get('platform') or '').lower()=='kick']
rows.sort(key=lambda v: v.get('created_at') or '', reverse=True)
urls=[v['url'] for v in rows[:8]]
def heads():
    fs=os.listdir(HEAD_DIR)
    out=set()
    for f in fs:
        if f.startswith('kick_') and f.endswith('.bin'):
            out.add(f[5:].rsplit('_',1)[0])
    return out
def keys():
    ks=[]
    for u in urls:
        m=re.search(r'/videos?/([0-9a-fA-F-]{36})', u)
        if m: ks.append(m.group(1).lower())
    return ks
ks=keys(); h0=heads()
print('kick tail ids:', len(ks), 'before ready:', sum(1 for k in ks if k in h0), 'total kick heads:', len(h0))
for i in (0,4):
    body, ms=post({'urls':urls[i:i+4], 'prefer_height':720})
    print(f'POST kick[{i}:{i+4}] {ms}ms -> {json.dumps(body)[:300]}')
    if i==0: time.sleep(20)
t0=time.monotonic(); last=None
while time.monotonic()-t0 < WINDOW:
    h=heads(); ready=sum(1 for k in ks if k in h)
    if ready != last:
        print(f'  t={int(time.monotonic()-t0)}s ready={ready}/8 total_kick_heads={len(h)}')
        last=ready
    if ready==8: break
    time.sleep(3)
h=heads()
print('AFTER ready:', sum(1 for k in ks if k in h), '/8  total kick heads:', len(h))
