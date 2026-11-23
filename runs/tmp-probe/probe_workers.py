"""psutil thread-CPU attribution probe: who owns CHANNEL_EXECUTOR's threads."""
import time, psutil, sys
p = psutil.Process()
def snap():
    d = {}
    for t in p.threads():
        try:
            n = t._asdict().get('name') or ''
        except Exception:
            n = ''
    return d
