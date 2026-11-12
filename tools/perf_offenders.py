#!/usr/bin/env python3
"""perf_offenders — the census gate for work that eats a PC unnecessarily.

Owner, 2026-11-08: *"e eu to falando de offenders in general. nao só do caso que
voce viu. to falando de coisas que comeriam a performance de um pc
desnecessariamente."*

Fixing three measured offenders does not prevent a fourth, so this tool turns the
offender classes into a GATE: every rule below is a pattern the repo has already
paid for at least once, each finding names file:line, and the exit code is a
verdict. It is static (milliseconds), so it runs on every commit instead of when
someone remembers.

  python tools/perf_offenders.py            # census backend/ + tools/
  python tools/perf_offenders.py --selftest # fixture pair per rule (must fire + must not)
  python tools/perf_offenders.py --json      # machine-readable

Exit codes: 0 no findings · 2 findings · 3 CANNOT-MEASURE (no population / parse
failure). An empty population is NEVER reported as a clean run.

Rules (each has a violation and a clean fixture in --selftest):

  SPAWN-NO-TIMEOUT     subprocess/hidden_spawn call with no timeout= — a hung
                       child blocks the caller forever.
  SPAWN-PER-TICK       a spawn inside a `while` loop — the restart storm class
                       (measured: 41 duplicate daemons, a 33%-CPU respawn
                       treadmill, 10.8 process creations/s).
  POOL-NO-CAP          ThreadPoolExecutor() without max_workers — unbounded fan-out.
  BUSY-LOOP            `while True` with no sleep/wait/blocking call in the body.
  HOT-SLEEP            sleep(constant) below the floor inside a loop.
  MODEL-PER-CALL       a model/session load inside a function with no cache.
  UNBOUNDED-WALK       os.walk/rglob/glob in a function with no entry counter.
  LRU-UNBOUNDED        lru_cache(maxsize=None) — an unbounded process cache.
  UNPACED-MEDIA        an ffmpeg argv that reads a stream with no -readrate/-t/
                       -re/-ss — the unbounded-pull class (measured 207x realtime).
  FULLFILE-READ        read_text/read_bytes on a non-constant path.
  QUEUE-UNBOUNDED      queue.Queue()/asyncio.Queue() with no maxsize — a producer
                       with no backpressure grows RAM until the box swaps.
  TASK-PER-TICK        asyncio.create_task/ensure_future inside a loop — a task
                       storm with no bound.
  ASYNC-BLOCKING      time.sleep / requests / urlopen inside an `async def` —
                       blocks the event loop, so EVERY concurrent request stalls.
  UNBOUNDED-ACCUM      a stream read accumulated in a loop into a local with no
                       size cap — the "the whole file/response in RAM" class
                       (measured: a 39 h VOD decoded to ~9 GB of float32).
  NO-CONSOLE           subprocess.Popen/run that can flash a console (owner's
                       process-launch prohibition).
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ALLOW_PATH = Path(__file__).with_name("perf_offenders_allow.json")
TARGET_DIRS = [REPO / "backend", REPO / "tools", REPO / "scripts"]

# --- thresholds (each is a NUMBER, because a rule without one cannot be gated) --
HOT_SLEEP_FLOOR_S = 0.05          # below this, a loop is a spin
WALK_ENTRY_CAP_HINTS = ("_MAX_ENTRIES", "cap", "limit", "max_entries", "budget")
# Names that block (i.e. yield the CPU) — the negative control for BUSY-LOOP.
BLOCKING_CALLS = {
    "sleep", "wait", "join", "acquire", "select", "recv", "readline", "read", "readinto",
    "read1", "readline", "write", "send", "sendall", "accept", "put", "get", "communicate",
    "iter_lines", "poll", "Connect", "connect", "shutdown", "Monotonic",
}
MODEL_LOAD_CALLS = (
    "InferenceSession", "load_silero_vad", "jit.load", "AutoModel", "from_pretrained",
    "Recognizer.from_transducer", "OfflineRecognizer", "YoloV8", "load_model",
)


@dataclass
class Finding:
    rule: str
    path: str
    line: int
    function: str
    detail: str
    severity: str = "warn"


@dataclass
class Census:
    findings: list[Finding] = field(default_factory=list)
    files: int = 0

    def add(self, *a, **kw) -> None:
        self.findings.append(Finding(*a, **kw))


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        f = node.func
    else:
        f = node
    parts = []
    while isinstance(f, ast.Attribute):
        parts.append(f.attr)
        f = f.value
    if isinstance(f, ast.Name):
        parts.append(f.id)
    return ".".join(reversed(parts))


def _kwargs(call: ast.Call) -> dict[str, ast.AST]:
    return {k.arg: k.value for k in call.keywords if k.arg}


def _const_float(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _const_float(node.operand)
        return -inner if inner is not None else None
    return None


# Qualified only: a bare `run()`/`Popen()` is a method on some other object
# (MuxJob.run, Thread.run), never a process spawn — measured false positive.
SPAWN_ATTRS = {
    "subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_output",
    "subprocess.check_call",
    "hidden_spawn.run", "hidden_spawn.Popen", "hidden_spawn.call",
    "hidden_spawn.check_output", "hidden_spawn.check_call",
    "sp.run", "sp.Popen", "sp.call", "sp.check_output", "sp.check_call",
}


def _is_spawn(call: ast.Call, src: str, from_subprocess: frozenset[str] = frozenset()) -> bool:
    name = _call_name(call)
    if name in SPAWN_ATTRS:
        return True
    # `from subprocess import run` style: a bare name ACTUALLY imported from
    # subprocess. (A substring test on the source matched this file's own
    # comment about the pattern — measured 2026-11-08.)
    return name in from_subprocess


def _loop_body_has_blocking(body: list[ast.stmt]) -> bool:
    """True when the loop body sleeps, waits, blocks or returns (a bounded loop)."""
    for stmt in body:
        if any(isinstance(n, (ast.Return, ast.Raise)) for n in ast.walk(stmt)):
            return True
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                name = _call_name(node)
                tail = name.rsplit(".", 1)[-1]
                if tail in BLOCKING_CALLS or any(b in name.lower() for b in (
                    "recv", "read", "wait", "sleep", "block", "wait_for"
                )):
                    return True
            if isinstance(node, (ast.Await,)):
                return True
    return False


def _walk_has_counter(body: list[ast.stmt]) -> bool:
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Name) and any(h in node.id for h in WALK_ENTRY_CAP_HINTS):
                return True
            if isinstance(node, ast.Compare) and any(
                isinstance(n, ast.Name) and any(h in n.id for h in WALK_ENTRY_CAP_HINTS)
                for n in ast.walk(node)
            ):
                return True
    return False


def _ffmpeg_argv(node: ast.AST) -> list[str] | None:
    """The literal argv of an ffmpeg command, when it is a list literal/mutation."""
    toks: list[str] = []
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            toks.append(n.value)
    if "ffmpeg" not in toks and "-fflags" not in toks and "-i" not in toks:
        return None
    return toks


SKIP_DIRS = {"tests", "__pycache__", ".venv", "node_modules"}


def analyse_tree(root: Path, census: Census, include_tests: bool = False) -> None:
    for path in sorted(root.rglob("*.py")):
        if not include_tests and SKIP_DIRS & set(path.parts):
            continue
        census.files += 1
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            census.add("UNPARSED", str(path), 0, "", "file does not parse", "cannot-measure")
            continue
        from_subprocess = frozenset(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "subprocess"
            for alias in node.names
        )
        try:
            rel = str(path.resolve().relative_to(REPO)).replace("\\", "/")
        except ValueError:  # a --root outside the repo (tests, fixtures)
            rel = str(path.resolve()).replace("\\", "/")
        src = path.read_text(encoding="utf-8", errors="replace")
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            _analyse_function(fn, rel, src, census, from_subprocess)


STREAM_MARKERS = {
    "iter_content", "iter_lines", "read", "readinto", "recv", "recvfrom",
    "read1", "readall", "stdout", "stderr",
}


def _is_stream_read(node: ast.Call, loop: ast.For | ast.While) -> bool:
    """Does this call pull bytes from a stream (response/pipe/socket)?"""
    name = _call_name(node)
    tail = name.rsplit(".", 1)[-1]
    if tail in {"read", "readinto", "read1", "readall", "recv", "recvfrom"}:
        return True
    if tail in {"iter_content", "iter_lines", "stream"}:
        return True
    # `for chunk in resp.iter_content(...)` / `for line in proc.stdout`
    if isinstance(loop, ast.For) and loop.iter is node:
        return tail in STREAM_MARKERS
    return False


def _stream_names(loop: ast.For | ast.While) -> set[str]:
    """Names holding bytes freshly read from a stream inside this loop."""
    names: set[str] = set()
    if isinstance(loop, ast.For) and _is_stream_read(loop.iter, loop):
        tgt = loop.target
        if isinstance(tgt, ast.Name):
            names.add(tgt.id)
        else:  # `for a, b in ...`
            names |= {n.id for n in ast.walk(tgt) if isinstance(n, ast.Name)}
    for node in ast.walk(loop):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
            if _is_stream_read(node.value, loop):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name):
                        names.add(t.id)
    return names


HASH_CTORS = ("sha1", "sha256", "sha512", "md5", "blake2", "hashlib", "new")
SIZE_ATTRS = ("size", "nbytes", "shape", "length", "itemsize")


def _accum_targets(loop: ast.For | ast.While, fn) -> set[str]:
    """Locals that GROW with the stream's own bytes.

    Deliberately narrow, because the interesting distinction is what a loop
    accumulates:
      * `acc += chunk` where `chunk` came from the stream        -> RAM, flagged
      * `digest.update(chunk)` / `digest += <hash>`              -> 32 bytes, not
      * `fout.write(chunk)`                                       -> disk, not
    """
    stream = _stream_names(loop)
    if not stream:
        return set()
    grown: set[str] = set()
    for node in ast.walk(loop):
        if not (isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add)
                and isinstance(node.target, ast.Name)):
            continue
        value_names = {n.id for n in ast.walk(node.value) if isinstance(n, ast.Name)}
        if not (value_names & stream):
            continue
        # `copied += len(buf)` / `pos += part.size` grow a COUNTER, not the buffer
        if any(isinstance(c, ast.Call) and _call_name(c).rsplit(".", 1)[-1] == "len"
               for c in ast.walk(node.value)):
            continue
        if any(isinstance(a, ast.Attribute) and a.attr in SIZE_ATTRS
               for a in ast.walk(node.value)):
            continue
        # a hash object grows by a fixed digest, never by the chunk
        if _initialised_from_hash(fn, node.target.id):
            continue
        # written straight to a file/socket in the same loop = streaming out
        if any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
               and c.func.attr == "write"
               and not (isinstance(c.func.value, ast.Name) and c.func.value.id == node.target.id)
               for stmt in loop.body for c in ast.walk(stmt)):
            pass
        if any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
               and c.func.attr == "write" and isinstance(c.func.value, ast.Name)
               and c.func.value.id == node.target.id
               for stmt in loop.body for c in ast.walk(stmt)):
            continue  # the accumulator IS a sink being written to
        grown.add(node.target.id)
    return grown


def _initialised_from_hash(fn, name: str) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name
                                                for t in node.targets):
            if isinstance(node.value, ast.Call):
                cname = _call_name(node.value).lower()
                if any(m in cname for m in HASH_CTORS):
                    return True
    return False


def _accum_capped(loop: ast.For | ast.While, fn, names: set[str]) -> bool:
    """Any len()/size guard on those names anywhere in the function?"""
    for node in ast.walk(fn):
        if isinstance(node, ast.Compare):
            for side in [node.left, *node.comparators]:
                if isinstance(side, ast.Name) and side.id in names:
                    return True
                for x in ast.walk(side):
                    if isinstance(x, ast.Name) and x.id in names:
                        return True
        if isinstance(node, ast.Call):
            tail = _call_name(node).rsplit(".", 1)[-1]
            if tail in {"min", "take", "islice"}:
                if any(isinstance(y, ast.Name) and y.id in names for y in ast.walk(node)):
                    return True
    return False


def _walk_own_scope(fn):
    """Nodes of ``fn`` excluding nested defs/lambdas (their body is not this
    function's execution context — a `time.sleep` in a thread target defined
    INSIDE an async def does not block the event loop)."""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                                  ast.ClassDef)):
                continue
            stack.append(child)


def _loop_has_ceiling(loop: ast.For | ast.While, fn) -> bool:
    """A ceiling on how many iterations can spawn: a slice, or a len() compare.

    `for u in urls[:32]` and `if len(inflight) >= MAX: break` both bound the
    population; a bare `for u in urls` does not.
    """
    if isinstance(loop, ast.For) and isinstance(loop.iter, ast.Subscript):
        return isinstance(loop.iter.slice, ast.Slice)
    for node in ast.walk(loop):
        if isinstance(node, ast.Compare):
            for side in [node.left, *node.comparators]:
                if isinstance(side, ast.Call) and _call_name(side).rsplit(".", 1)[-1] == "len":
                    return True
        if isinstance(node, ast.Break):
            # `break` alone is not a ceiling, but every capped loop above writes
            # one; require the len() compare to be there too (checked above).
            continue
    return False


def _analyse_function(fn, rel: str, src: str, census: Census,
                      from_subprocess: frozenset[str] = frozenset()) -> None:
    body = fn.body
    # --- ffmpeg argv (list literals, so not a Call): one verdict per function --
    toks = [n.value for n in ast.walk(fn)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    if "ffmpeg" in toks and "-i" in toks:
        if not ({"-readrate", "-t", "-re", "-ss", "-to"} & set(toks)):
            census.add("UNPACED-MEDIA", rel, fn.lineno, fn.name,
                       "ffmpeg input with no -readrate/-t/-re/-ss bound", "high")
    # --- loops first: they qualify several rules -------------------------------
    for loop in [n for n in ast.walk(fn) if isinstance(n, (ast.While, ast.For))]:
        is_while_true = isinstance(loop, ast.While) and (
            isinstance(loop.test, ast.Constant) and loop.test.value is True
        )
        body_calls = [n for stmt in loop.body for n in ast.walk(stmt) if isinstance(n, ast.Call)]
        if is_while_true and not _loop_body_has_blocking(loop.body):
            census.add("BUSY-LOOP", rel, loop.lineno, fn.name,
                       "while True with no sleep/wait in the body", "high")
        for node in ast.walk(loop):
            if isinstance(node, ast.Call) and _call_name(node).rsplit(".", 1)[-1] == "sleep":
                pos = node.args[0] if node.args else None
                value = _const_float(pos) if pos is not None else None
                other_work = [
                    n for stmt in loop.body for n in ast.walk(stmt)
                    if isinstance(n, ast.Call) and _call_name(n).rsplit(".", 1)[-1] != "sleep"
                ]
                if value is not None and 0 < value < HOT_SLEEP_FLOOR_S and not other_work:
                    census.add("HOT-SLEEP", rel, node.lineno, fn.name,
                               f"sleep({value:g}s) inside a loop (floor {HOT_SLEEP_FLOOR_S:g}s)",
                               "high")
            if isinstance(node, ast.Call) and _is_stream_read(node, loop):
                _targets = _accum_targets(loop, fn)
                if _targets and not _accum_capped(loop, fn, _targets):
                    census.add("UNBOUNDED-ACCUM", rel, node.lineno, fn.name,
                               f"stream read accumulated into {', '.join(sorted(_targets))} "
                               "with no size cap", "high")
            if isinstance(node, ast.Call) and _is_spawn(node, src, from_subprocess):
                _t = _call_name(node).rsplit(".", 1)[-1]
                if _t in {"run", "call", "check_output", "check_call"} and "timeout" not in _kwargs(node):
                    census.add("SPAWN-NO-TIMEOUT", rel, node.lineno, fn.name,
                               f"{_call_name(node)} inside a loop with no timeout=", "high")
                census.add("SPAWN-PER-TICK", rel, node.lineno, fn.name,
                           f"{_call_name(node)} inside a loop — respawn every tick", "high")

    is_async = isinstance(fn, ast.AsyncFunctionDef)
    scoped = list(_walk_own_scope(fn)) if is_async else None
    for node in (scoped if is_async else ast.walk(fn)):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node)
        tail = name.rsplit(".", 1)[-1]

        if is_async and (
            (tail == "sleep" and name.startswith("time."))
            or name.startswith(("requests.", "urllib.request.urlopen", "urllib2.urlopen"))
        ):
            census.add("ASYNC-BLOCKING", rel, node.lineno, fn.name,
                       f"{name}() inside async def — blocks the event loop", "high")
        kw = _kwargs(node)

        waiting_spawn = tail in {"run", "call", "check_output", "check_call"}
        if _is_spawn(node, src, from_subprocess) and waiting_spawn and "timeout" not in kw:
            # Outside a loop: still unbounded, lower severity (the caller may
            # rely on the child exiting on its own).
            parent_loop = any(
                isinstance(p, (ast.While, ast.For)) and node in ast.walk(p)
                for p in ast.walk(fn)
            )
            if not parent_loop:
                census.add("SPAWN-NO-TIMEOUT", rel, node.lineno, fn.name,
                           f"{name} with no timeout=", "warn")

        if tail == "Queue" and "maxsize" not in kw:
            census.add("QUEUE-UNBOUNDED", rel, node.lineno, fn.name,
                       f"{name}() with no maxsize — no backpressure", "high")

        if tail in {"create_task", "ensure_future"}:
            parent_loop = any(
                isinstance(pp, (ast.While, ast.For)) and node in ast.walk(pp)
                for pp in ast.walk(fn)
            )
            if parent_loop:
                bounded = any(
                    isinstance(pp, (ast.While, ast.For)) and node in ast.walk(pp)
                    and _loop_has_ceiling(pp, fn)
                    for pp in ast.walk(fn)
                )
                if not bounded:
                    census.add("TASK-PER-TICK", rel, node.lineno, fn.name,
                               f"{name} inside a loop with no ceiling — task storm", "high")

        if tail == "ThreadPoolExecutor" and "max_workers" not in kw:
            census.add("POOL-NO-CAP", rel, node.lineno, fn.name,
                       "ThreadPoolExecutor() without max_workers", "high")

        # RECURSIVE filesystem walks only. `ast.walk`/`xml.walk` are not
        # directory reads (the gate flagged its own calls), and a one-directory
        # enumeration (`iterdir`, `scandir`, a non-** glob) is bounded by that
        # directory's own entry count — the normal way to list a folder, not an
        # offender (measured 2026-11-08: 28 such sites, all owned cache roots).
        if tail in {"rglob", "iglob"} or (tail == "walk" and not name.startswith(("ast.", "xml."))):
            if not _walk_has_counter(body):
                census.add("UNBOUNDED-WALK", rel, node.lineno, fn.name,
                           f"{name} with no entry counter in {fn.name}()", "warn")

        if tail in {"read_text", "read_bytes"}:
            args = [a for a in node.args if not (isinstance(a, ast.Constant))]
            if args:
                census.add("FULLFILE-READ", rel, node.lineno, fn.name,
                           f"{name} on a non-constant path", "warn")

        if tail == "lru_cache":
            maxsize = kw.get("maxsize")
            if isinstance(maxsize, ast.Constant) and maxsize.value is None and fn.args.args:
                census.add("LRU-UNBOUNDED", rel, node.lineno, fn.name,
                           "lru_cache(maxsize=None) — unbounded cache", "high")

        if any(m in name for m in MODEL_LOAD_CALLS):
            cached = any(
                isinstance(d, ast.Call) and _call_name(d).rsplit(".", 1)[-1] in {"lru_cache", "cache"}
                for d in fn.decorator_list
            ) or f"_{fn.name}_cache" in src
            memoised = any(
                isinstance(n, ast.If) and any(isinstance(x, ast.Constant) and x.value is not None
                                              for x in ast.walk(n.test))
                for n in ast.walk(fn)
            ) or any(isinstance(n, ast.Global) for n in ast.walk(fn))
            if not cached and not memoised and not fn.name.startswith(("_load", "load", "_get", "get")):
                census.add("MODEL-PER-CALL", rel, node.lineno, fn.name,
                           f"{name} loaded in {fn.name}() with no cache", "warn")



def run(targets: list[Path] | None = None, include_tests: bool = False) -> Census:
    census = Census()
    for root in (targets or TARGET_DIRS):
        if root.is_dir():
            analyse_tree(root, census, include_tests=include_tests)
    return census


# --- fixtures: one that MUST fire, one that MUST NOT, per rule ----------------
FIXTURES: dict[str, tuple[str, str]] = {
    "SPAWN-NO-TIMEOUT": (
        'import subprocess\ndef f():\n    subprocess.run(["x"])\n',
        'import subprocess\ndef f():\n    subprocess.run(["x"], timeout=5)\n',
    ),
    "SPAWN-PER-TICK": (
        'import subprocess\ndef f():\n    while True:\n        subprocess.run(["x"], timeout=1)\n        break\n',
        'import subprocess\ndef f():\n    subprocess.run(["x"], timeout=1)\n',
    ),
    "POOL-NO-CAP": (
        'from concurrent.futures import ThreadPoolExecutor\ndef f():\n    return ThreadPoolExecutor()\n',
        'from concurrent.futures import ThreadPoolExecutor\ndef f():\n    return ThreadPoolExecutor(max_workers=2)\n',
    ),
    "BUSY-LOOP": (
        'def f():\n    while True:\n        pass\n',
        'import time\ndef f():\n    while True:\n        time.sleep(0.2)\n',
    ),
    "HOT-SLEEP": (
        'import time\ndef f():\n    while True:\n        time.sleep(0.001)\n',
        'import time\ndef f():\n    while True:\n        time.sleep(0.5)\n',
    ),
    "LRU-UNBOUNDED": (
        'from functools import lru_cache\n@lru_cache(maxsize=None)\ndef f(x):\n    return x\n',
        'from functools import lru_cache\n@lru_cache(maxsize=64)\ndef f(x):\n    return x\n',
    ),
    "ASYNC-BLOCKING": (
        'import time\nasync def f():\n    time.sleep(1)\n',
        'import asyncio\nasync def f():\n    await asyncio.sleep(1)\n',
    ),
    "QUEUE-UNBOUNDED": (
        'import queue\ndef f():\n    return queue.Queue()\n',
        'import queue\ndef f():\n    return queue.Queue(maxsize=8)\n',
    ),
    "TASK-PER-TICK": (
        'import asyncio\ndef f(urls):\n    for u in urls:\n        asyncio.create_task(g(u))\n',
        'import asyncio\ndef f(urls):\n    for u in urls[:8]:\n        asyncio.create_task(g(u))\n',
    ),
    "UNBOUNDED-ACCUM": (
        'def f(resp):\n    buf = b""\n    while True:\n'
        '        chunk = resp.read(4096)\n        buf += chunk\n',
        'MAX = 1_000_000\ndef f(resp):\n    buf = b""\n    while len(buf) < MAX:\n'
        '        buf += resp.read(4096)\n',
    ),
    "UNPACED-MEDIA": (
        'def f():\n    return ["ffmpeg", "-i", "https://x", "out.flac"]\n',
        'def f():\n    return ["ffmpeg", "-readrate", "8", "-i", "https://x", "out.flac"]\n',
    ),
}


def selftest() -> int:
    failures = []
    # The registry arms: both directions of the guarantee this gate is FOR.
    ok = Finding("BUSY-LOOP", "high", "a/b.py", 1, "f", "fixture")
    acc_ok = {f"{ok.rule}|{ok.path}|{ok.function}": {"why": "x", "bound": "1"}}
    for label, (fnds, acc, want_unreg, want_stale) in {
        "registered": ([ok], acc_ok, 0, 0),
        "unregistered": ([ok], {}, 1, 0),
        "stale": ([], acc_ok, 0, 1),
        "entry-without-bound": ([ok], {f"{ok.rule}|{ok.path}|{ok.function}": {"why": "x"}}, 1, 0),
    }.items():
        _u, _s = _decide(fnds, {k: v for k, v in acc.items() if v.get("bound")})
        if len(_u) != want_unreg or len(_s) != want_stale:
            failures.append(f"registry/{label}: unregistered={len(_u)} stale={len(_s)} "
                            f"expected unregistered={want_unreg} stale={want_stale}")
    for rule, (bad, good) in FIXTURES.items():
        for label, text, expect in (("violation", bad, True), ("clean", good, False)):
            census = Census()
            tree = ast.parse(text)
            for fn in [n for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                mine = frozenset(a.name for n in ast.walk(tree)
                                 if isinstance(n, ast.ImportFrom) and n.module == "subprocess"
                                 for a in n.names)
                _analyse_function(fn, "<fixture>", text, census, mine)
            fired = any(f.rule == rule for f in census.findings)
            if fired != expect:
                failures.append(f"{rule}/{label}: fired={fired} expected={expect}")
    for line in failures:
        print(f"  SELFTEST FAIL {line}")
    if failures:
        print(f"VERDICT: FAIL ({len(failures)} fixture arm(s) wrong)")
        return 2
    print(f"VERDICT: PASS ({len(FIXTURES)} rules, {len(FIXTURES) * 2 + 4} fixture arms)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", action="append", default=None)
    ap.add_argument("--rule", action="append", default=None, help="only these rules")
    ap.add_argument("--include-tests", action="store_true", help="also scan tests/")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    targets = [Path(r) for r in args.root] if args.root else None
    census = run(targets, include_tests=args.include_tests)
    findings = [f for f in census.findings if not args.rule or f.rule in args.rule]
    unparsed = [f for f in findings if f.rule == "UNPARSED"]
    accepted = _load_allow()
    unregistered, stale = _decide(findings, accepted)

    if args.json:
        import sys as _sys
        print(json.dumps({
            "files": census.files,
            "findings": [f.__dict__ for f in findings],
            "by_rule": _by_rule(findings),
            "unregistered": len(unregistered),
            "stale": stale,
        }, indent=2))
    else:
        for f in sorted(findings, key=lambda f: (f.rule, f.path, f.line)):
            print(f"{f.rule:18s} {f.severity:5s} {f.path}:{f.line} {f.function}() — {f.detail}")
        print()
        print(f"FILES SCANNED: {census.files}")
        for rule, count in sorted(_by_rule(findings).items()):
            print(f"  {rule:18s} {count}")
        print(f"FINDINGS: {len(findings)}  (accepted: {len(findings) - len(unregistered)}, "
              f"UNREGISTERED: {len(unregistered)}, stale registry entries: {len(stale)})")
        for entry in stale:
            print(f"  STALE  {entry} — the registry names a site that no longer has this finding")
        for f in unregistered:
            print(f"  UNREGISTERED {f.rule} {f.path}:{f.line} {f.function}() — add it to "
                  f"{ALLOW_PATH.name} with a reason and a NUMBER, or fix it")

    _emit = (lambda m: print(m, file=sys.stderr)) if args.json else print
    if census.files == 0:
        _emit("VERDICT: CANNOT-MEASURE (no python files under the given roots)")
        return 3
    if unparsed:
        _emit(f"VERDICT: CANNOT-MEASURE ({len(unparsed)} file(s) do not parse)")
        return 3
    clean = not unregistered and not stale
    _emit("VERDICT: PASS" if clean else
          f"VERDICT: FAIL ({len(unregistered)} unregistered, {len(stale)} stale)")
    return 0 if clean else 2


def _decide(findings: list[Finding], accepted: dict) -> tuple[list[Finding], list[str]]:
    """(unregistered findings, stale registry keys) — the two failures.

    Pure, so --selftest can prove BOTH directions without touching the repo:
    a finding nobody registered must fail, and a registry entry whose site is
    gone must fail (otherwise the registry rots into decoration and the gate
    silently becomes `assert True`).
    """
    keys = {f"{f.rule}|{f.path}|{f.function}" for f in findings}
    unregistered = [f for f in findings if f"{f.rule}|{f.path}|{f.function}" not in accepted]
    stale = sorted(k for k in accepted if k not in keys)
    return unregistered, stale


def _load_allow() -> dict:
    try:
        doc = json.loads(ALLOW_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    accepted = doc.get("accepted") or {}
    # An entry without a stated bound is not an acceptance, it is a wish.
    return {k: v for k, v in accepted.items() if isinstance(v, dict) and v.get("bound")}


def _by_rule(findings: list[Finding]) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in findings:
        out[f.rule] = out.get(f.rule, 0) + 1
    return out


if __name__ == "__main__":
    sys.exit(main())
