"""A failing preview candidate must not be retried every pass.

Measured 2026-10-27 (runs/TC-20261027-preview-3s.md §42): after the startup warm
wave ended, the app still ran ~8-12 YouTube extracts per minute, and the producer
was this pass retrying the SAME ids - `yt-dlp: ERROR: [youtube] yuW53Wb8yvE: A
pagina precisa ser atualizada` at 22:46:15, kiLLn9dLvEc at 22:46:26, g1rlQ_jOCI4
at 22:46:34 - each attempt paying a full extract first. The error is not a gate
signal, so it armed no freeze, and nothing remembered it.

These tests pin the shape of the fix: the window grows, it is capped, it is per
candidate (one broken video never delays its neighbours), and success clears it.
"""

from __future__ import annotations

import pathlib
import sys
import time

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services import instant_preview as ip  # noqa: E402


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setattr(ip, "_BACKOFF_STATE_PATH", tmp_path / "preview-backoff.json")
    monkeypatch.setattr(ip, "_backoff_loaded", False)
    monkeypatch.setattr(ip, "_persist_last", 0.0)
    ip._failed.clear()
    yield
    ip._failed.clear()


def _restart() -> None:
    """What a supervisor restart does to this module: the map is empty on import."""
    ip._failed.clear()
    ip._backoff_loaded = False


def test_a_restart_keeps_the_window_a_candidate_already_owed():
    """Measured 2026-11-27: 1 011 failed extracts / 94 min while every restart
    re-paid the base window. The persisted AGE must survive the process."""
    key = ip._backoff_key("ch", _group("r1"))
    ip._note_candidate_failure(key)
    _restart()
    owed = ip._backoff_remaining(key)
    assert owed > 0.0, "a restart must not reset a known-bad candidate to due"
    assert owed <= ip._BACKOFF_BASE_SEC + 1.0


def test_a_second_failure_persists_its_larger_window_after_the_debounce():
    key = ip._backoff_key("ch", _group("r3"))
    ip._note_candidate_failure(key)
    time.sleep(ip._PERSIST_DEBOUNCE_S + 0.05)
    ip._note_candidate_failure(key)
    _restart()
    owed = ip._backoff_remaining(key)
    assert owed > ip._BACKOFF_BASE_SEC, owed  # count=2 owes 600 s, not 300


def test_a_success_is_persisted_too_so_the_restart_does_not_retry_it():
    key = ip._backoff_key("ch", _group("r2"))
    ip._note_candidate_failure(key)
    ip._clear_candidate_failure(key)
    _restart()
    assert ip._backoff_remaining(key) == 0.0
    assert key not in ip._backoff_state_file().read_text(encoding="utf-8")


def test_the_restart_arm_fails_when_persistence_is_disabled(monkeypatch):
    """The negative control: with the writer stubbed out, a restart resets the
    window to zero — the exact defect this persistence removes."""
    monkeypatch.setattr(ip, "_persist_backoff_locked", lambda *a, **k: None)
    key = ip._backoff_key("ch", _group("r4"))
    ip._note_candidate_failure(key)
    _restart()
    assert ip._backoff_remaining(key) == 0.0


def test_a_corrupt_state_file_is_a_no_op_not_a_crash(tmp_path, monkeypatch):
    path = tmp_path / "preview-backoff.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(ip, "_BACKOFF_STATE_PATH", path)
    monkeypatch.setattr(ip, "_backoff_loaded", False)
    assert ip._backoff_remaining("ch|v") == 0.0
    ip._note_candidate_failure("ch|v")  # must not raise on the way out either
    assert ip._backoff_remaining("ch|v") > 0.0


def _group(*ids: str) -> dict:
    return {"vod": {"vod_url": f"https://example.invalid/{ids[0]}", "vod_id": ids[0]},
            "aliases": [], "ids": list(ids)}


def test_the_first_failure_owes_the_base_window():
    group = _group("v1")
    key = ip._backoff_key("ch", group)
    assert ip._backoff_remaining(key) == 0.0
    assert ip._note_candidate_failure(key) == ip._BACKOFF_BASE_SEC
    assert ip._backoff_remaining(key) == pytest.approx(ip._BACKOFF_BASE_SEC, abs=1.0)


def test_the_window_doubles_and_is_capped():
    group = _group("v2")
    key = ip._backoff_key("ch", group)
    windows = [ip._note_candidate_failure(key) for _ in range(8)]
    assert windows[0] == pytest.approx(ip._BACKOFF_BASE_SEC)
    assert windows[1] == pytest.approx(ip._BACKOFF_BASE_SEC * 2)
    assert windows[2] == pytest.approx(ip._BACKOFF_BASE_SEC * 4)
    assert max(windows) == pytest.approx(ip._BACKOFF_MAX_SEC)
    # Every window is a window: the candidate is due again eventually.
    assert all(w <= ip._BACKOFF_MAX_SEC for w in windows)


def test_a_success_clears_the_backoff():
    group = _group("v3")
    key = ip._backoff_key("ch", group)
    ip._note_candidate_failure(key)
    ip._note_candidate_failure(key)
    assert ip._backoff_remaining(key) > 0.0
    ip._clear_candidate_failure(key)
    assert ip._backoff_remaining(key) == 0.0


def test_the_window_expires(monkeypatch):
    group = _group("v4")
    key = ip._backoff_key("ch", group)
    clock = {"now": 10_000.0}
    monkeypatch.setattr(ip.time, "monotonic", lambda: clock["now"])
    ip._note_candidate_failure(key)
    assert ip._backoff_remaining(key) > 0.0
    clock["now"] += ip._BACKOFF_BASE_SEC + 1.0
    assert ip._backoff_remaining(key) == 0.0


def test_backoff_is_per_candidate_not_per_channel():
    broken = _group("bad")
    healthy = _group("good")
    kb = ip._backoff_key("same-channel", broken)
    kh = ip._backoff_key("same-channel", healthy)
    ip._note_candidate_failure(kb)
    assert ip._backoff_remaining(kb) > 0.0
    assert ip._backoff_remaining(kh) == 0.0


def test_the_key_is_stable_across_groups_of_the_same_video():
    # The pass rebuilds groups every pass; a key that drifted would never hit.
    a = ip._group_ids(_group("v5"))
    b = ip._group_ids(_group("v5"))
    assert a == b
    assert ip._backoff_key("ch", _group("v5")) == ip._backoff_key("ch", _group("v5"))


def test_the_map_is_bounded_under_a_pathological_channel_set(monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ip.time, "monotonic", lambda: clock["now"])
    for i in range(5000):
        clock["now"] += 0.001  # distinct ages: the cap evicts the OLDEST
        ip._note_candidate_failure(f"ch|v{i}")
    # A fresh storm never ages out, so the cap must hold by itself: the earlier
    # tolerance (`<= 4096 + 1000`, measured 2026-11-27) admitted the leak.
    assert len(ip._failed) == ip._BACKOFF_MAX_ENTRIES
    assert "ch|v0" not in ip._failed  # the oldest went first
    assert "ch|v4999" in ip._failed
    # Once the failures are old, the next failure prunes them.
    clock["now"] += ip._BACKOFF_MAX_SEC + 1.0
    ip._note_candidate_failure("ch|fresh")
    assert len(ip._failed) == 1


def test_a_transient_read_failure_does_not_latch_an_empty_map(tmp_path, monkeypatch):
    """One sharing violation at boot must not cost the whole process its backoff."""
    path = tmp_path / "preview-backoff.json"
    path.write_text('{"ch|keep": [10.0, 1]}', encoding="utf-8")
    monkeypatch.setattr(ip, "_BACKOFF_STATE_PATH", path)
    monkeypatch.setattr(ip, "_backoff_loaded", False)
    real_read = pathlib.Path.read_text
    calls = {"n": 0}

    def flaky(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(13, "locked by another process")
        return real_read(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", flaky)
    assert ip._backoff_remaining("ch|keep") == 0.0   # the fault window
    assert ip._backoff_loaded is False               # NOT latched
    assert ip._backoff_remaining("ch|keep") > 0.0    # the retry sees the file


def test_the_pass_actually_consults_the_backoff():
    """The mechanism must be WIRED, not merely importable.

    A pure helper nobody calls is decorative green: the pass is what burns the
    extracts, so this asserts at AST level that ``run_pass`` reads the remaining
    window, skips on it, records the failure on the exception path, and clears
    it on success.
    """
    import ast

    src = (BACKEND / "services" / "instant_preview.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    run_pass = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "run_pass"
    )
    calls: list[str] = [
        n.func.id
        for n in ast.walk(run_pass)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    ]
    assert "_backoff_remaining" in calls, "run_pass never reads the backoff window"
    assert "_note_candidate_failure" in calls, "run_pass never records a failure"
    assert "_clear_candidate_failure" in calls, "run_pass never clears on success"

    # And the skip must be a REAL guard, not a value thrown away and not a
    # dead `if False:` kept to satisfy the name check above. Structurally: an
    # `if <name> > 0:` whose body skips the candidate.
    guards = [
        node for node in ast.walk(run_pass)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and any(isinstance(op, ast.Gt) for op in node.test.ops)
        and any(isinstance(inner, ast.Continue) for inner in ast.walk(node))
    ]
    assert guards, "run_pass has no `if <owed> > 0: continue` guard"
    supervised = {node.test.left.id for node in guards}
    assert "_backoff_remaining" in ast.get_source_segment(src, run_pass)
    # The guard's condition must be fed by the call, not by a constant.
    body_src = ast.get_source_segment(src, run_pass) or ""
    for name in supervised:
        assert f"{name} = _backoff_remaining(" in body_src, (
            f"the `{name}` guard is not fed by _backoff_remaining()"
        )
