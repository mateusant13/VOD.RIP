import sys, psutil
sys.path.insert(0, '.')
me = psutil.Process()
def priv(tag):
    mi = me.memory_info()
    print('%s private=%.2fGB rss=%.2fGB' % (tag, getattr(mi,'private',0)/2**30, mi.rss/2**30))
priv('BASE')
import main
priv('AFTER_MAIN')
from services import archive_transcribe
priv('AFTER_TRANSCRIBE')
