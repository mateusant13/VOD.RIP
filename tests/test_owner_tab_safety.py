"""Owner-desktop safety is measured through each script's real launch options."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
NODE = os.environ.get("VODRIP_NODE") or shutil.which("node") or "node"


def _source(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8", errors="replace")


def _code(text: str) -> str:
    """Ignore prose when checking for focus-stealing calls."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _launch_options(
    name: str, *args: str, env_clear: tuple[str, ...] = ()
) -> dict:
    assert "--print-launch-options" in _source(name), (
        f"{name} has no --print-launch-options selfcheck"
    )
    env = {k: v for k, v in os.environ.items() if k not in env_clear}
    proc = subprocess.run(
        [NODE, str(SCRIPTS / name), "--print-launch-options", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert proc.returncode == 0, (
        f"{name} --print-launch-options rc={proc.returncode}\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{name} did not print one JSON object: {proc.stdout!r}"
        ) from exc


def test_heavy_lock_child_is_hidden() -> None:
    opt = _launch_options("heavy-lock.mjs")
    assert opt.get("spawn") == "hiddenSpawn", opt
    for arm in ("direct", "shellRetry"):
        assert opt[arm]["windowsHide"] is True, opt
        assert opt[arm]["stdio"] == "inherit", opt


def test_gate_noverdict_repro_child_is_hidden() -> None:
    opt = _launch_options("_gate_noverdict_repro.mjs")
    assert opt.get("spawn") == "hiddenSpawnSync", opt
    assert opt.get("windowsHide") is True, opt
    # The child inherits the environment; never print credential values.
    assert set(opt.get("env", {})) == {"VODRIP_UI"}, opt


def test_probe_preview_matrix_uses_a_background_tab_and_never_activates() -> None:
    opt = _launch_options("probe-preview-matrix.mjs")
    assert opt.get("target") == "Target.createTarget", opt
    assert opt.get("background") is True, opt
    assert opt.get("closesTarget") is True, opt
    assert opt.get("activation") == "none", opt
    code = _code(_source("probe-preview-matrix.mjs"))
    assert "activateTarget" not in code
    assert "createTarget" in code


def test_verify_click_never_takes_focus_by_default() -> None:
    opt = _launch_options("verify-click-5s.mjs", env_clear=("VODRIP_GATE_HEADED",))
    assert opt.get("bringToFront") is False, opt
    assert opt.get("activation") == "none", opt
    code = _code(_source("verify-click-5s.mjs"))
    offenders = [
        line.strip()
        for line in code.splitlines()
        if "bringToFront" in line and "HEADED" not in line
    ]
    assert not offenders, f"unguarded focus calls: {offenders}"


def test_verify_click_focus_requires_explicit_headed() -> None:
    opt = _launch_options("verify-click-5s.mjs", "--headed")
    assert opt.get("bringToFront") is True, opt
    assert opt.get("activation") == "explicit-headed", opt
