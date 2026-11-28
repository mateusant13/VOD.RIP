"""Repeatable self-check for the stale-intent block in .githooks/pre-commit.

Run: py -3 scripts/precommit_intent_selftest.py

Creates a throwaway git repo, installs the intent block read from the real hook
(no second copy of that logic), and exercises three arms:

  1. a plain docs commit after a prior commit passes with no declared intent;
  2. staging tests/t.py with a stale COMMIT_EDITMSG is refused, naming the path;
  3. the same commit succeeds with GATE_DECLARED set.

Exits 0 only when all three arms pass; every arm's hook output is printed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Git children must not flash a console on a console-less lane, and every child
# gets a ceiling: both are enforced by the t1 impl-gate.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Everything before the next fence is the declared-intent block of the hook.
END_MARKER = "# RUNTIME-UNDEFINED-NAMES FENCE"


def git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True):
    proc = subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True,
        timeout=60, creationflags=NO_WINDOW,
    )
    if check and proc.returncode:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}):\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc


def intent_block(repo_root: Path) -> str:
    hook = repo_root / ".githooks" / "pre-commit"
    text = hook.read_text(encoding="utf-8")
    if END_MARKER not in text:
        raise AssertionError(f"{hook} has no {END_MARKER!r} marker")
    block = text.split(END_MARKER, 1)[0].rstrip() + "\n"
    for needed in ("GATE_DECLARED", "COMMIT_EDITMSG", "git diff --cached"):
        if needed not in block:
            raise AssertionError(f"intent block from {hook} lacks {needed!r}")
    return block


def show_arm(name: str, proc) -> None:
    print(f"--- {name}: exit {proc.returncode}")
    if proc.stdout:
        print(proc.stdout, end="" if proc.stdout.endswith("\n") else "\n")
    if proc.stderr:
        print(proc.stderr, end="" if proc.stderr.endswith("\n") else "\n", file=sys.stderr)


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    block = intent_block(repo_root)

    base_env = os.environ.copy()
    base_env.pop("GATE_DECLARED", None)

    with tempfile.TemporaryDirectory(prefix="precommit-intent-selftest-") as scratch:
        tmp = Path(scratch)
        repo = tmp / "repo"
        repo.mkdir()
        hooks = tmp / "hooks"
        hooks.mkdir()

        git(repo, "init", "-q")
        git(repo, "config", "user.name", "selftest")
        git(repo, "config", "user.email", "selftest@local")
        git(repo, "config", "commit.gpgsign", "false")
        git(repo, "config", "core.hooksPath", str(hooks))

        hook_path = hooks / "pre-commit"
        hook_path.write_text(block, encoding="utf-8")
        hook_path.chmod(0o755)

        # Seed a first commit so COMMIT_EDITMSG trails HEAD by one message.
        docs = repo / "docs"
        docs.mkdir()
        (docs / "a.md").write_text("seed\n", encoding="utf-8")
        git(repo, "add", "docs/a.md")
        git(repo, "commit", "-q", "-m", "seed commit", env=base_env)

        # Arm 1: no declared intent, no boundary crossing -> allowed.
        (docs / "b.md").write_text("docs only\n", encoding="utf-8")
        git(repo, "add", "docs/b.md")
        arm1 = git(repo, "commit", "-m", "docs only", env=base_env, check=False)
        show_arm("arm 1: plain docs commit, empty declared intent", arm1)
        if arm1.returncode != 0:
            raise AssertionError("arm 1: docs commit was refused")

        # Arm 2: the same stale COMMIT_EDITMSG, now crossing into tests/.
        (repo / "tests").mkdir()
        (repo / "tests" / "t.py").write_text("def test_t(): pass\n", encoding="utf-8")
        git(repo, "add", "tests/t.py")
        head_before = git(repo, "rev-parse", "HEAD").stdout.strip()
        arm2 = git(repo, "commit", "-m", "add test", env=base_env, check=False)
        show_arm("arm 2: stale intent crossing tests/t.py", arm2)
        out2 = arm2.stdout + arm2.stderr
        if arm2.returncode == 0:
            raise AssertionError("arm 2: stale-intent crossing was allowed")
        if "REFUSED" not in out2 or "tests/t.py" not in out2:
            raise AssertionError(f"arm 2: refusal did not name tests/t.py: {out2}")
        if git(repo, "rev-parse", "HEAD").stdout.strip() != head_before:
            raise AssertionError("arm 2: refused commit still advanced HEAD")

        # Arm 3: identical staged state and stale COMMIT_EDITMSG, intent declared.
        env3 = base_env.copy()
        env3["GATE_DECLARED"] = "add test t.py"
        arm3 = git(repo, "commit", "-m", "add test", env=env3, check=False)
        show_arm("arm 3: declared intent crossing tests/t.py", arm3)
        if arm3.returncode != 0:
            raise AssertionError("arm 3: declared-intent commit was refused")
        tracked = git(repo, "show", "--pretty=format:", "--name-only", "HEAD").stdout
        if "tests/t.py" not in tracked:
            raise AssertionError(f"arm 3: tests/t.py not in the commit: {tracked}")

    print("PASS: all three stale-intent arms passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"SELFTEST FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
