"""Oracle lint: download-manager lock discipline (07-C5 bug class).

Forbids, structurally:
  N1 nested acquire  - `with self._lock:` inside another `with self._lock:`
                       (the 44009cf self-deadlock mechanism: the worker's Paused
                       finally re-acquired the non-reentrant lock it already held).
  N2 call-in-holder  - a call to a lock-taking helper (_notify_sse, get,
                       get_all, pause, cancel, _has_active_runtime,
                       discard_from_queue, remove_history, _purge_download_runtime)
                       while `_lock` is held (re-entry via a helper = the same
                       deadlock class).
  N3 io-in-holder    - persistence/IO calls (_db.*, os.*, open(), time.sleep,
                       subprocess) while `_lock` is held (manager-wide stall
                       behind disk latency = the deferred JSON-under-lock issue).
                       Reported only (soft): escalating it to hard is the
                       pre-agreed trigger for the full state/persist lock split.

N4 shadowed-handler - an `except` arm for a subclass-or-equal of an EARLIER
                       arm in the same Try (unreachable arm = dead weight;
                       live-exception handling silently bypasses it). Hard.

Exit 0 = no hard violations (N1/N2/N4); exit 1 = hard violations printed.
Runnable on any revision:  python lock_lint.py <path-to-download_manager.py>

SCOPE, extended 2026-10-25 (the archive_db.search() self-deadlock):
``self._lock`` is not the only non-reentrant lock in this tree, and this lint
defaulted to it, so the same bug class in a module-level ``threading.Lock()``
was structurally invisible - which is exactly how ``search()`` held
``_search_cache_lock`` and called ``_search_gen_now()``, which takes it again.
The rules are unchanged; only *which* lock and *which* sinks they see is now a
parameter:

  --attr-lock NAME   a ``self.<NAME>`` lock (default: ``_lock``; repeatable)
  --name-lock NAME   a bare module-level lock, acquired by ``with NAME:``
  --sink NAME        an extra lock-taking helper; sinks are matched on a
                     ``self.NAME()`` receiver OR a bare ``NAME()`` call, so a
                     module-level helper is expressible

Defaults are unchanged, so the download-manager oracle
(tests/test_lock_lint.py + fixtures/dm_e136310.py) still measures the same
sites. The archive_db surface is pinned by
tests/test_archive_search_lock_lint.py.

N2's shape is a *named-sinks allowlist*, not a call graph: pure AST cannot
resolve which called method actually takes ``_lock`` (that requires an
interprocedural analysis the stdlib does not give us). The allowlist is the
documented invariant — it is (a subset of) the set of DownloadManager methods
that acquire ``self._lock`` and are reachable as re-entry sinks — so adding a
new lock-taking method is a deliberate, lint-visible act. The structural
backstop behind N2 is the single non-reentrant lock: any re-entry self-deadlocks
loudly, and the LockHoldWitness deathlock pins
(test_download_pause_deadlock.py / test_download_cancel_deadlock.py) keep it
observable. Two-hop chains (a holder calling a closure that calls a helper) are
invisible to N2 by design; that is the recorded escalation trigger to the
single-writer actor model.
"""
import ast
import sys

DEFAULT_LOCK_ATTRS = {"_lock"}
# Invariant: allowlist of TOP-LEVEL DownloadManager methods that acquire
# self._lock and are reachable as re-entry sinks while the non-reentrant lock
# is held. It is NOT exhaustive of every method containing `with self._lock:`:
# pure AST cannot build a call graph, and the worker closures nested inside
# _spawn_worker (e.g. _download_worker_body, the progress/poller closures)
# lexically nest `with self._lock` bodies inside _spawn_worker's brief hold —
# adding THEIR (nested-def) names would false-positive. Add any new top-level
# lock-taking helper callable from a holder to this set (N2 is a named-sinks
# denylist, documented above). Verified: adding the four below produced zero
# new hard hits at tip.
HELPERS_THAT_TAKE_LOCK = {
    "_notify_sse", "get", "get_all", "get_active_and_history", "pause",
    "cancel", "resume", "_has_active_runtime", "discard_from_queue",
    "remove_history", "_purge_download_runtime", "register_sse",
    "unregister_sse", "_submit", "set_max_workers",
    "_force_stop_download", "start_download", "cancel_all",
    "get_resumable_entry",
}
IO_ATTRS = {"_db"}
IO_FUNCS = {"open", "sleep", "run", "Popen", "check_output"}
IO_MODULES = {"os", "subprocess", "shutil", "time"}


class Visitor(ast.NodeVisitor):
    def __init__(self, lock_attrs=None, name_locks=None, sinks=None):
        self.violations = []
        self.depth = 0
        # Defaults reproduce the original download-manager surface exactly.
        self.lock_attrs = set(DEFAULT_LOCK_ATTRS if lock_attrs is None else lock_attrs)
        self.name_locks = set(name_locks or ())
        self.sinks = set(HELPERS_THAT_TAKE_LOCK) | set(sinks or ())

    def _is_hold(self, node) -> bool:
        for item in node.items:
            ce = item.context_expr
            if (
                isinstance(ce, ast.Attribute)
                and ce.attr in self.lock_attrs
                and isinstance(ce.value, ast.Name)
                and ce.value.id == "self"
            ):
                return True
            if isinstance(ce, ast.Name) and ce.id in self.name_locks:
                return True
        return False

    def visit_With(self, node):
        if self._is_hold(node):
            if self.depth >= 1:
                self.violations.append(("N1 nested acquire", node.lineno))
            self.depth += 1
            for child in node.body:
                self.visit(child)
            self.depth -= 1
        else:
            self.generic_visit(node)

    def visit_FunctionDef(self, node):
        # Execution boundary: a `def` nested inside a hold is DEFINED now but RUNS
        # later (as a task, a thread target, or a callback) - usually after the hold
        # is released, and always on a different execution. Treating its body as part
        # of the enclosing hold produced two false N1/N2 hits on 2026-10-25
        # (routers/channels.py `_bg_refresh` at a `with _bg_refresh_lock:` inside the
        # hold that merely defines it, and youtube_pot_service.py `_run` called by a
        # thread it starts). At depth 0 this is a no-op, so top-level functions are
        # still walked normally.
        if self.depth >= 1:
            return
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        if self.depth >= 1:
            return
        self.generic_visit(node)

    def visit_Call(self, node):
        if self.depth >= 1:
            f = node.func
            name = None
            if isinstance(f, ast.Attribute):
                name = f.attr
                if isinstance(f.value, ast.Attribute) and f.value.attr in IO_ATTRS:
                    self.violations.append(("N3 IO in holder (_db)", node.lineno))
                elif isinstance(f.value, ast.Name) and f.value.id in IO_MODULES:
                    self.violations.append((f"N3 IO in holder ({f.value.id})", node.lineno))
            elif isinstance(f, ast.Name):
                name = f.id
            receiver_is_self = (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
            )
            if name in self.sinks and (
                receiver_is_self or isinstance(f, ast.Name)
            ):
                self.violations.append((f"N2 lock-taking call in holder: {name}", node.lineno))
            elif name in IO_FUNCS and isinstance(f, ast.Name):
                self.violations.append((f"N3 IO in holder ({name})", node.lineno))
        self.generic_visit(node)


def _covers(broad: str, narrow: str) -> bool:
    """True when an except arm typing `broad` makes a later arm `narrow` shadowed.

    Degrades to exact-name equality when the names are not importable in this
    process (they usually are not — exception classes live in project modules).
    """
    if broad == narrow:
        return True
    try:
        b, n = eval(broad), eval(narrow)
    except Exception:
        return False
    return (
        isinstance(n, type)
        and isinstance(b, type)
        and issubclass(n, b)
    )


class ShadowedHandler(ast.NodeVisitor):
    """N4: an `except` arm for a subclass-or-equal of an EARLIER arm in the
    same Try is unreachable for try-body exceptions (the 44009cf deferred
    dead `:716` second `except Exception`)."""

    def __init__(self):
        self.violations = []

    def visit_Try(self, node):
        seen = []
        for h in node.handlers:
            if h.type is None:
                tname = "BaseException"
            elif isinstance(h.type, ast.Name):
                tname = h.type.id
            else:
                tname = ast.unparse(h.type)
            for prev in seen:
                if _covers(prev, tname):
                    self.violations.append(
                        ("N4 shadowed handler (%s after %s)" % (tname, prev), h.lineno)
                    )
                    break
            seen.append(tname)
        self.generic_visit(node)


def main(path: str, lock_attrs=None, name_locks=None, sinks=None) -> int:
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    v = Visitor(lock_attrs=lock_attrs, name_locks=name_locks, sinks=sinks)
    v.visit(tree)
    s = ShadowedHandler()
    s.visit(tree)
    v.violations += s.violations
    for kind, line in sorted(v.violations, key=lambda x: x[1]):
        print(f"{path}:{line}: {kind}")
    hard = len([x for x in v.violations if x[0].startswith(("N1", "N2", "N4"))])
    soft = len(v.violations) - hard
    print(f"hard violations (N1+N2+N4): {hard}; soft (N3): {soft}")
    return 1 if hard else 0


def _parse_argv(argv):
    """positional path, then --attr-lock/--name-lock/--sink (repeatable).

    Hand-rolled so the lint stays a single stdlib-only file with no argparse
    surface to drift; unknown flags are a usage error rather than a silent
    default, because a lint that quietly checks the wrong lock is worse than
    no lint.
    """
    path = None
    lock_attrs, name_locks, sinks = [], [], []
    it = iter(argv)
    for arg in it:
        if arg == "--attr-lock":
            lock_attrs.append(next(it))
        elif arg == "--name-lock":
            name_locks.append(next(it))
        elif arg == "--sink":
            sinks.append(next(it))
        elif arg.startswith("--"):
            raise SystemExit(f"lock_lint: unknown option {arg}")
        elif path is None:
            path = arg
        else:
            raise SystemExit(f"lock_lint: unexpected extra argument {arg}")
    if path is None:
        raise SystemExit("lock_lint: usage: lock_lint.py <path> [--attr-lock NAME] "
                         "[--name-lock NAME] [--sink NAME]")
    return path, lock_attrs, name_locks, sinks


if __name__ == "__main__":
    _path, _attrs, _names, _sinks = _parse_argv(sys.argv[1:])
    sys.exit(main(
        _path,
        lock_attrs=_attrs or None,
        name_locks=_names or None,
        sinks=_sinks or None,
    ))