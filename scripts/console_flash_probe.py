"""Count console windows that PAINT during a window of time.

Owner complaint (2026-11-07, three times): a terminal tab appears on his screen
for a fraction of a second and steals the foreground. That lifetime is 0.28-0.78 s,
so any sampling slower than a few hundred milliseconds reports zero and lies.

This probe walks every top-level window 5x/second, resolves its owning process and
prints each console window it ever saw, with the image name and the class. Exit
code is 0 only when no console window belonging to one of the watched images
appeared, so it can gate a run.

    py -3 scripts/console_flash_probe.py --seconds 180
    py -3 scripts/console_flash_probe.py --seconds 60 --images python.exe,nvidia-smi.exe

Deliberately no psutil-free fallback: psutil is already a dependency and the
window->pid mapping is the whole point.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import sys
import time

user32 = ctypes.windll.user32
kern32 = ctypes.windll.kernel32

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

# Console-host window classes. A child that gets its own console shows one of
# these; Windows Terminal (the default host on this box) uses
# CASCADIA_HOSTING_WINDOW_CLASS.
CONSOLE_CLASSES = {
    "ConsoleWindowClass",
    "CASCADIA_HOSTING_WINDOW_CLASS",
    "PseudoConsoleWindow",
}


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _pid(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _image(pid: int) -> str:
    """Image name for a pid without psutil's full process enumeration cost."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = kern32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return "?"
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kern32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1]
        return "?"
    finally:
        kern32.CloseHandle(h)


def scan(images: set[str]) -> list[tuple[int, int, str, str, bool]]:
    """Console windows of `images` that are visible right now.

    Windows that already existed before the watch are NOT evidence: the user's own
    terminal is a CASCADIA_HOSTING_WINDOW_CLASS window and is visible the whole
    time. Callers must compare hwnd identity against a baseline - `new_since()`
    does that.
    """
    hits: list[tuple[int, int, str, str, bool]] = []

    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = _class_name(hwnd)
        if cls not in CONSOLE_CLASSES:
            return True
        pid = _pid(hwnd)
        image = _image(pid)
        if images and image.lower() not in images:
            return True
        foreground = bool(user32.GetForegroundWindow() == hwnd)
        hits.append((hwnd, pid, image, cls, foreground))
        return True

    user32.EnumWindows(WNDENUMPROC(visit), 0)
    return hits


def _recent_processes(seconds: float = 3.0) -> list[str]:
    """Processes that started within `seconds` - the child behind a popped window."""
    try:
        import psutil
    except Exception:
        return []
    now = time.time()
    rows = []
    for proc in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
        try:
            if now - proc.info["create_time"] > seconds:
                continue
        except Exception:
            continue
        image = proc.info["name"] or "?"
        cmd = " ".join(proc.info["cmdline"] or [])[:120]
        rows.append(f"{proc.info['pid']} {image} :: {cmd}")
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--interval", type=float, default=0.2)
    ap.add_argument(
        "--images",
        default=(
            "python.exe,nvidia-smi.exe,tasklist.exe,taskkill.exe,powershell.exe,node.exe,"
            # The window itself belongs to the console HOST, not to the child that
            # caused it: a cmd.exe/stdout child shows a conhost/openconsole window.
            "conhost.exe,openconsole.exe,windowsterminal.exe,wt.exe"
        ),
    )
    args = ap.parse_args(argv)
    images = {i.strip().lower() for i in args.images.split(",") if i.strip()}

    # Only windows that did NOT exist when the watch started are evidence: the
    # user's own terminal is a CASCADIA_HOSTING_WINDOW_CLASS window and is visible
    # the whole time, so counting visible windows reports a permanent "flash".
    baseline = {hwnd for hwnd, *_ in scan(images)}
    seen: dict[int, dict] = {}
    deadline = time.monotonic() + args.seconds
    polls = 0
    while time.monotonic() < deadline:
        polls += 1
        for hwnd, pid, image, cls, fg in scan(images):
            if hwnd in baseline:
                continue
            if hwnd not in seen:
                # First sighting: name the child that caused it, because the window
                # belongs to the console HOST and the host's pid says nothing.
                seen[hwnd] = {
                    "pid": pid, "image": image, "class": cls, "fg": False, "count": 0,
                    "at": time.strftime("%H:%M:%S"),
                    "recent": _recent_processes(3.0),
                }
            rec = seen[hwnd]
            rec["count"] += 1
            rec["fg"] = rec["fg"] or fg
        time.sleep(args.interval)

    print(f"polls={polls} interval={args.interval}s baseline_windows={len(baseline)}")
    if not seen:
        print("VERDICT: CLEAN - no console window painted")
        return 0
    for hwnd, rec in sorted(seen.items(), key=lambda kv: -kv[1]["count"]):
        print(
            f"FLASH hwnd={hwnd} pid={rec['pid']} image={rec['image']} class={rec['class']} "
            f"polls_seen={rec['count']} foreground={rec['fg']} at={rec.get('at')}"
        )
        for row in rec.get("recent", []):
            print(f"    started-within-3s: {row}")
    print(f"VERDICT: {len(seen)} console window(s) painted")
    return 1


if __name__ == "__main__":
    sys.exit(main())
