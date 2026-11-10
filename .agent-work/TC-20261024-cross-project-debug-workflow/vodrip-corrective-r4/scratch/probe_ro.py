import os, stat, tempfile, pathlib
d = pathlib.Path(tempfile.mkdtemp(dir=".", prefix="probe-ro-"))
t = d / "neighbor.txt"
t.write_text("OLD\n", encoding="utf-8")
os.chmod(t, stat.S_IREAD)
tmp = d / ".tmp-x"
tmp.write_text("NEW\n", encoding="utf-8")
try:
    os.replace(tmp, t)
    print("READONLY-REPLACE rc=OK (unexpected on win32)")
except OSError as e:
    print("READONLY-REPLACE rc=FAIL type=%s winerror=%s errno=%s" % (type(e).__name__, getattr(e, "winerror", None), e.errno))
print("ATTR", oct(os.stat(t).st_mode), "BYTES", t.read_bytes())
os.chmod(t, stat.S_IWRITE)
t.unlink(); tmp.unlink(missing_ok=True); d.rmdir()
