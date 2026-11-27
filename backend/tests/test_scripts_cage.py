"""`scripts/lib/cage.py` must cage a heavy tool at launch, and never refuse.

Measured 2026-11-10: a 12.24 GB index build was launched bare and the watcher's
stutter DM ranked that pid as the volume owner (`I: busy=296.3 %`,
`lat=81.76 ms`). The rule forbidding it already existed, so the repair is the
gate the tool applies to itself — which makes these three arms the guard.

The already-caged arm asserts the ONE thing "idempotent by construction" means
observably: a process that carries `VODRIP_CAGED=1` spawns nothing. "It did not
raise" is satisfied by a no-op; a recorder installed on every spawn primitive
the module could reach is not.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

CAGE = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "cage.py"


def _cage():
    spec = importlib.util.spec_from_file_location("scripts_lib_cage", CAGE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _spy_spawns(monkeypatch) -> list[tuple[str, tuple]]:
    """Record every spawn primitive `cage` can reach; return the recording."""
    import subprocess

    spawns: list[tuple[str, tuple]] = []

    def _run(*args, **kw):  # noqa: ANN001 - shape is the assertion
        spawns.append(("run", args))
        raise AssertionError(f"cage spawned a child: subprocess.run{args}")

    def _popen(*args, **kw):  # noqa: ANN001
        spawns.append(("Popen", args))
        raise AssertionError(f"cage spawned a child: subprocess.Popen{args}")

    def _execv(*args, **kw):  # noqa: ANN001
        spawns.append(("execv", args))
        raise AssertionError(f"cage re-exec'd the process: os.execv{args}")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(subprocess, "Popen", _popen)
    monkeypatch.setattr(os, "execv", _execv)
    return spawns


def test_install_itagain_returns_when_already_caged(monkeypatch, tmp_path, capsys) -> None:
    mod = _cage()
    monkeypatch.setenv(mod.CAGED_ENV, "1")
    # A REAL watcher home on disk: the path that would otherwise re-exec. The
    # env flag is the only thing between "no-op" and "spawn a child", so the
    # recorder below can only stay empty if the flag is honoured.
    home = tmp_path / "watcher-home"
    (home / "watcher").mkdir(parents=True)
    (home / "watcher" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setenv(mod.WATCHER_HOME_ENV, str(home))
    spawns = _spy_spawns(monkeypatch)

    assert mod.ensure_caged() is None
    assert spawns == [], f"an already-caged process spawned: {spawns}"
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "", (
        "an already-caged process wrote output on its no-op path: "
        f"out={captured.out!r} err={captured.err!r}"
    )
    assert os.environ[mod.CAGED_ENV] == "1"


def test_it_reexecs_under_the_watcher_with_the_same_argv(monkeypatch, tmp_path) -> None:
    mod = _cage()
    home = tmp_path / "watcher-home"
    (home / "watcher").mkdir(parents=True)
    (home / "watcher" / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.delenv(mod.CAGED_ENV, raising=False)
    monkeypatch.setenv(mod.WATCHER_HOME_ENV, str(home))
    monkeypatch.setenv("PYTHONPATH", "")

    calls: list[tuple[list[str], dict]] = []

    class _Done:
        returncode = 0

    def fake_run(argv, env=None, **kw):  # noqa: ANN001 - shape is the assertion
        calls.append((argv, env or {}))
        return _Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(SystemExit) as exit_info:
        mod.ensure_caged(cpu=25)
    assert exit_info.value.code == 0
    assert len(calls) == 1
    argv, env = calls[0]
    assert argv[:5] == [sys.executable, "-m", "watcher", "run", "--cpu"]
    assert argv[5] == "25" and argv[6] == "--"
    assert argv[7] == sys.executable and argv[8:] == sys.argv
    assert env[mod.CAGED_ENV] == "1"
    assert str(home) in env["PYTHONPATH"].split(os.pathsep)


def test_a_box_without_the_watcher_runs_uncapped_instead_of_refusing(monkeypatch, tmp_path, capsys) -> None:
    mod = _cage()
    monkeypatch.delenv(mod.CAGED_ENV, raising=False)
    monkeypatch.setenv(mod.WATCHER_HOME_ENV, str(tmp_path / "nope"))
    mod.ensure_caged()  # returns: an absent cage must never block the tool
    assert "UNCAPPED" in capsys.readouterr().err
