"""No script may paint a window or steal focus from the owner's desktop.

WHY THIS EXISTS
---------------
Owner orders, verbatim:

  2026-11-07  "to vendo terminal dar pop up, DE NOVO, na minha tela"
  2026-11-08  "para de abrir a porra do novo chrome JA QUE TU TA usando o MEU"
  2026-11-08  "agora tu vai parar de testar o vodrip NA MINHA CARA. tu vai
               testar ele EM BACKGROUND SEM EU VER."

The console half already has `scripts/lib/hidden-exec.mjs` (one place that sets
`windowsHide: true`, because Node's default is FALSE for spawn/spawnSync). The
browser half has `scripts/lib/launchAppBrowser.mjs` (headless Chrome, visible
only with `--headed`). Four instruments bypassed those:

  scripts/heavy-lock.mjs:162,165           raw spawn, stdio inherit, no windowsHide
  scripts/_gate_noverdict_repro.mjs:44-49  spawnSync, no windowsHide
  scripts/probe-preview-matrix.mjs:9,17-26 Target.activateTarget on the owner's :7897 tab
  scripts/verify-click-5s.mjs:106,168,213  bringToFront() on CDP attachments

Each script now answers `--print-launch-options` with the exact options it hands
to its launcher, so the proof is the script's own runtime value, not a grep of a
literal. The RED state (before the fix) fails the first assertion of every test:
the flag does not exist.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from services.hidden_spawn import no_window_kwargs  # the ONE hidden-spawn kwargs
ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
NODE = os.environ.get("VODRIP_NODE") or shutil.which("node") or "node"


def _resolving_tree(name: str) -> Path:
    """A tree whose node_modules resolves `playwright`. ESM resolution walks up
    from the SCRIPT's own path (cwd cannot fix it), and `git worktree add` does
    not copy the seat's node_modules symlink, so: this tree when it has an
    install, else any sibling worktree under the same wip/ root, else the seat."""
    script = SCRIPTS / name
    for base in script.parents:
        if (base / "node_modules" / "playwright" / "package.json").exists():
            return base
    wip = ROOT.parent
    for root in (wip, wip.parent, Path("I:/vod-rip-wt"), Path("H:/VOD.RIP-worktrees")):
        if (root / "node_modules" / "playwright" / "package.json").exists():
            return root
        try:
            sibs = [c for c in sorted(root.iterdir()) if (c / "node_modules" / "playwright" / "package.json").exists()]
        except OSError:
            continue
        if sibs:
            return sibs[0]
    seat = os.environ.get("VODRIP_SEAT") or ""
    if seat and (Path(seat) / "node_modules" / "playwright" / "package.json").exists():
        return Path(seat)
    return ROOT


def _runnable_script(name: str) -> Path:
    """The script under test, placed where its imports resolve. ESM resolution
    walks up from the SCRIPT's own path (cwd cannot fix it) and `git worktree add`
    does not copy the seat's node_modules symlink, so the copy is staged inside a
    tree that has a complete install: this tree when it qualifies, else a sibling
    worktree / the seat. The copy is removed after the run."""
    tree = _resolving_tree(name)
    if tree == ROOT:
        return SCRIPTS / name
    stage = tree / "scripts"
    dst = stage / f"__selfcheck_{name}"
    dst.write_text(_source(name), encoding="utf-8")
    return dst


def _drop_copy(target: Path) -> None:
    if target.name.startswith("__selfcheck_"):
        try:
            target.unlink()
        except OSError:
            pass


def _source(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8", errors="replace")


def _code(text: str) -> str:
    """Drop prose so a comment that names the banned API is not a violation."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _launch_options(name: str, env_clear: tuple[str, ...] = ()) -> dict:
    assert "--print-launch-options" in _source(name), (
        f"{name} has no --print-launch-options selfcheck, so its launch options "
        "cannot be measured (RED: the instrument is unprovable)"
    )
    env = {k: v for k, v in os.environ.items() if k not in env_clear}
    target = _runnable_script(name)
    try:
        proc = subprocess.run(
            [NODE, str(target), "--print-launch-options"],
            cwd=str(target.parent.parent),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            **no_window_kwargs(),
        )
    finally:
        _drop_copy(target)
    assert proc.returncode == 0, (
        f"{name} --print-launch-options rc={proc.returncode}\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{name} --print-launch-options did not print one JSON object: {proc.stdout!r}"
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
    # The environment is inherited; printing it would leak credential values.
    assert set(opt.get("env", {})) == {"VODRIP_UI"}, opt


def test_probe_preview_matrix_uses_a_background_tab_and_never_activates() -> None:
    opt = _launch_options("probe-preview-matrix.mjs")
    assert opt.get("target") == "Target.createTarget", opt
    assert opt.get("background") is True, opt
    assert opt.get("closesTarget") is True, opt
    assert opt.get("activation") == "none", opt
    code = _code(_source("probe-preview-matrix.mjs"))
    assert "activateTarget" not in code, "the probe still activates a browser target"
    assert "createTarget" in code, "the probe no longer creates its own background target"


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
    assert not offenders, (
        "bringToFront() outside an explicit --headed/owner-authorized guard: "
        f"{offenders}"
    )
