"""Focused tests for tools/delta_minimize.py -- VOD.RIP bounded failure reducer.

Run directly (`py -3 tests/test_delta_minimize.py`) or under pytest. Every arm
drives the real console entry point in a subprocess; none of them imports the
reducer's internals, so a refactor that keeps the CLI contract still passes.

The oracle is a throwaway script in a temp directory. It is a *pair* predicate
("BAD" and "PAIR" must both be present) because a reducer that only ever keeps
one element would otherwise look correct.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Every console child here goes through the one hidden launcher: a console
# program started from a host with no console paints a window on the owner's
# desktop. See scripts/lib/hidden_exec.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "lib"))
from hidden_exec import no_window_kwargs  # noqa: E402

TOOL = Path(__file__).resolve().parents[1] / "tools" / "delta_minimize.py"

ORACLE = r'''import pathlib, subprocess, sys, time

MARKER = pathlib.Path(__file__).with_name("marker-%s.txt" % sys.argv[2])
CHILD = str(pathlib.Path(__file__).with_name("child.py"))
mode = sys.argv[2]
lines = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
if mode == "pair":
    sys.exit(1 if ("BAD" in lines and "PAIR" in lines) else 0)
if mode == "single":
    sys.exit(1 if "BAD" in lines else 0)
if mode == "race":
    # Assignment-barrier case: the root spawns a detached descendant as its first
    # act, before the reducer could plausibly have assigned it to a job.
    subprocess.Popen([sys.executable, CHILD, "3", str(MARKER)],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sys.exit(1 if ("BAD" in lines and "PAIR" in lines) else 0)
if mode == "slow":
    time.sleep(0.12)
    sys.exit(1 if ("BAD" in lines and "PAIR" in lines) else 0)
if mode == "signature":
    if "BAD" in lines:
        print("BOOM-REAL-SIGNATURE")
        sys.exit(1)
    sys.exit(0)
if mode == "always":
    sys.exit(1)
if mode == "hang":
    time.sleep(5)
    sys.exit(1)
if mode == "tree":
    # A descendant inherits stdout/stderr and outlives the direct child.
    subprocess.Popen([sys.executable, CHILD, "3", str(MARKER)])
    time.sleep(20)
    sys.exit(1)
if mode == "hold":
    # The root EXITS FIRST and a descendant keeps stdout open.
    if "BAD" in lines and "PAIR" in lines:
        subprocess.Popen([sys.executable, CHILD, "3", str(MARKER)])
        sys.exit(1)
    sys.exit(0)
if mode == "orphan":
    # The root exits first and the descendant closes stdio: no reader can see it.
    if "BAD" in lines and "PAIR" in lines:
        subprocess.Popen([sys.executable, CHILD, "3", str(MARKER)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sys.exit(1)
    sys.exit(0)
if mode == "silent":
    time.sleep(20)
    sys.exit(1)
if mode == "error":
    sys.exit(9)
raise SystemExit("unknown mode")
'''

CHILD = r'''import pathlib, sys, time
time.sleep(float(sys.argv[1]))
pathlib.Path(sys.argv[2]).write_text("survived\n")
'''

# How long a descendant waits before proving it survived, and how long the test
# must wait before "no marker" means anything.
DESCENDANT_DELAY_S = 3.0
DESCENDANT_PROOF_WAIT_S = DESCENDANT_DELAY_S + 1.5

NOISE = ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"]

# The reducer's own per-trial allowance beyond --timeout, plus slack for
# interpreter start-up on a loaded box. Kept above the tool's value on purpose:
# this is the ceiling a user was promised, not the internal constant.
CLEANUP_MARGIN_S = 5.0
MARGIN_SLACK_S = 1.5


def _oracle_dir(tmp: Path) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    p = tmp / "oracle.py"
    p.write_text(ORACLE, encoding="utf-8", newline="\n")
    (tmp / "child.py").write_text(CHILD, encoding="utf-8", newline="\n")
    return p


def _cmd(oracle: Path, mode: str) -> str:
    return json.dumps([sys.executable, str(oracle), "{case}", mode])


def _reduce(tmp: Path, elements, mode: str, *extra, timeout="20", max_trials="200",
            tool=TOOL, out=None):
    """Drive the CLI. Returns (rc, report, out_dir)."""
    oracle = _oracle_dir(tmp)
    case = tmp / "case.txt"
    case.write_text("\n".join(elements) + ("\n" if elements else ""),
                    encoding="utf-8", newline="\n")
    out = out if out is not None else tmp / ("out-" + mode)
    argv = [sys.executable, str(tool), "--input", str(case), "--out-dir", str(out),
            "--cmd", _cmd(oracle, mode), "--timeout", timeout,
            "--max-trials", max_trials, *extra]
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120, **no_window_kwargs())
    report = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
    return proc.returncode, report, out


# --------------------------------------------------------------------------- #
# arms
# --------------------------------------------------------------------------- #

def test_positive_pair_is_reduced_and_a_passing_neighbour_is_kept():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc, rep, out = _reduce(tmp, NOISE[:4] + ["BAD"] + NOISE[4:] + ["PAIR"], "pair")
        assert rc == 0, (rc, rep)
        assert rep["verdict"] == "MINIMIZED"
        assert sorted(rep["retained"]) == ["BAD", "PAIR"], rep["retained"]
        assert rep["neighbor_elements"] == 1, rep["neighbor_elements"]

        # both halves of the pair are independently replayable
        minimal = (out / "minimal.txt").read_text(encoding="utf-8")
        neighbour = (out / "neighbor.txt").read_text(encoding="utf-8")
        assert sorted(minimal.split()) == ["BAD", "PAIR"]
        assert "BAD" in neighbour or "PAIR" in neighbour

        oracle = tmp / "oracle.py"
        replay = tmp / "replay.txt"

        def run(text):
            # an independent replay: write the case and let the oracle read it
            replay.write_text(text, encoding="utf-8", newline="\n")
            return subprocess.run(
                [sys.executable, str(oracle), str(replay), "pair"],
                capture_output=True, timeout=120, **no_window_kwargs()).returncode

        assert run(minimal) != 0, "minimal case does not reproduce"
        assert run(neighbour) == 0, "neighbour does not pass"


def test_positive_is_deterministic():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        _, rep1, out1 = _reduce(tmp / "a", NOISE[:4] + ["BAD"] + NOISE[4:] + ["PAIR"], "pair")
        _, rep2, out2 = _reduce(tmp / "b", NOISE[:4] + ["BAD"] + NOISE[4:] + ["PAIR"], "pair")
        assert rep1["trials"] == rep2["trials"]
        assert rep1["retained"] == rep2["retained"]
        assert (out1 / "minimal.txt").read_bytes() == (out2 / "minimal.txt").read_bytes()
        assert (out1 / "neighbor.txt").read_bytes() == (out2 / "neighbor.txt").read_bytes()


def test_negative_without_the_predicate_does_not_reproduce():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc, rep, out = _reduce(tmp, NOISE + ["BAD"], "pair")  # PAIR removed
        assert rc == 2, (rc, rep)
        assert rep["verdict"] == "NO-REPRO"
        assert not (out / "minimal.txt").exists()


def test_unknown_timeout_fails_closed():
    with tempfile.TemporaryDirectory() as d:
        rc, rep, out = _reduce(Path(d), NOISE[:4], "hang", timeout="0.3")
        # a hang is UNKNOWN, never a PASS and never a FAIL
        assert rc == 1, (rc, rep)
        assert rep["verdict"] == "UNKNOWN"
        assert rep["reason"] == "first-trial:timeout"
        assert not (out / "minimal.txt").exists()


def test_unknown_unconditional_failure_has_no_neighbour():
    """The predicate removed from the ORACLE: every candidate fails, so no
    passing neighbour exists and the reducer must refuse to claim a minimum."""
    with tempfile.TemporaryDirectory() as d:
        rc, rep, out = _reduce(Path(d), NOISE[:4], "always")
        assert rc == 1, (rc, rep)
        assert rep["verdict"] == "UNKNOWN"
        assert rep["reason"] == "no-passing-neighbour", rep["reason"]
        assert not (out / "minimal.txt").exists()


def test_unknown_tool_error_fails_closed():
    with tempfile.TemporaryDirectory() as d:
        rc, rep, out = _reduce(Path(d), NOISE[:4], "error")
        assert rc == 1, (rc, rep)
        assert rep["reason"] == "first-trial:unexpected-rc:9"
        assert not (out / "minimal.txt").exists()


def test_timeout_bounds_the_whole_child_tree():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        started = time.monotonic()
        rc, rep, _ = _reduce(tmp, NOISE[:3], "tree", timeout="0.6")
        elapsed = time.monotonic() - started
        assert rc == 1, (rc, rep)
        assert rep["reason"] == "first-trial:timeout", rep["reason"]
        # Fixed margin; the defect was 18x-30x the declared bound.
        assert elapsed < 0.6 + CLEANUP_MARGIN_S + MARGIN_SLACK_S, elapsed
        # The elapsed bound alone is incidental (a survivor only makes the next
        # drain slower). Assert the observable the guarantee is about: the
        # descendant never writes its delayed marker.
        time.sleep(DESCENDANT_PROOF_WAIT_S)
        assert not (tmp / "marker-tree.txt").exists(), \
            "a descendant survived the tree timeout"


def _descendant_observations(tool=TOOL, wait=DESCENDANT_PROOF_WAIT_S) -> dict:
    """Run the owner scenario once and return its observables."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc, rep, _ = _reduce(tmp, NOISE[:4] + ["BAD"] + NOISE[4:] + ["PAIR"],
                             "orphan", tool=tool)
        if wait:
            time.sleep(wait)
        return {"rc": rc, "report": rep or {},
                "marker_written": (tmp / "marker-orphan.txt").exists()}


def _race_observations(tool=TOOL) -> dict:
    """The assignment-barrier scenario: a descendant spawned as the root's first act."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc, rep, _ = _reduce(tmp, ["BAD", "PAIR"], "race", tool=tool)
        time.sleep(DESCENDANT_PROOF_WAIT_S)
        return {"rc": rc, "report": rep or {},
                "marker_written": (tmp / "marker-race.txt").exists()}


def _assert_pair_preserved(out: Path, minimal_before: bytes,
                           neighbor_before: bytes) -> None:
    """The owner control: a failed publication leaves both files byte-identical."""
    assert (out / "minimal.txt").read_bytes() == minimal_before, \
        "the previous minimal.txt was left overwritten"
    assert (out / "neighbor.txt").read_bytes() == neighbor_before, \
        "the previous neighbor.txt changed"


def _assert_no_descendant_survives(obs: dict) -> None:
    """The owner control: after a full reduction, no descendant may still write."""
    assert obs["rc"] == 0, (obs["rc"], obs["report"])
    assert obs["report"].get("verdict") == "MINIMIZED", obs["report"].get("verdict")
    assert obs["marker_written"] is False, \
        "a descendant closed stdio and survived the trial"


def _writer_observations(tool=TOOL) -> dict:
    """Run the two-writer scenario once and return its observables."""
    with tempfile.TemporaryDirectory() as d:
        rc1, out1, err1, rc2, out2, err2, out = _two_writers(Path(d), tool=tool)
        runs = out / "runs"
        archives = sorted(p.name for p in runs.iterdir() if p.is_dir()) \
            if runs.exists() else []
        top = (json.loads((out / "report.json").read_text(encoding="utf-8"))
               if (out / "report.json").exists() else {})
        return {
            "rc1": rc1, "err1": err1,
            "report1": json.loads(out1) if out1.strip().startswith("{") else {},
            "rc2": rc2, "out2": out2, "err2": err2,
            "archives": archives, "top": top,
            "pair_present": ((out / "minimal.txt").exists()
                             and (out / "neighbor.txt").exists()),
        }


def _assert_second_writer_refuses(obs: dict) -> None:
    """The owner control: one output directory, two writers, one survivor."""
    assert obs["rc1"] == 0, (obs["rc1"], obs["err1"][-400:])
    assert obs["report1"].get("verdict") == "MINIMIZED", obs["report1"].get("verdict")
    assert obs["rc2"] == 1, (obs["rc2"], obs["out2"])
    assert "output-dir-in-use" in obs["err2"], obs["err2"][-400:]
    assert not obs["out2"].strip().startswith("{"), \
        "the refused writer published a report"
    assert len(obs["archives"]) == 1, obs["archives"]
    assert obs["top"].get("verdict") == "MINIMIZED", obs["top"].get("verdict")
    assert obs["top"].get("run_id") == obs["report1"].get("run_id"), \
        (obs["top"].get("run_id"), obs["report1"].get("run_id"))
    assert obs["pair_present"], "the verified pair was lost"


def test_broken_second_pair_write_restores_the_previous_verified_pair():
    """A failure on the SECOND top-level replace must not leave a split pair.

    Injection: Windows refuses to `os.replace` over a read-only target, so a
    read-only `neighbor.txt` fails only the second write. The second run's
    intended reduction differs from the stored one (proved from the archive), so
    `minimal.txt` really was replaced before the failure.
    """
    if os.name != "nt":
        return  # the injection needs a read-only target, which only Windows refuses
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc1, rep1, out = _reduce(tmp, ["BAD", "PAIR"], "pair")
        assert rc1 == 0 and rep1["verdict"] == "MINIMIZED", (rc1, rep1)
        minimal_before = (out / "minimal.txt").read_bytes()
        neighbor_before = (out / "neighbor.txt").read_bytes()
        os.chmod(out / "neighbor.txt", stat.S_IREAD)
        try:
            rc2, rep2, _ = _reduce(tmp, ["BAD", "n1", "n2", "PAIR"], "single",
                                   out=out)
        finally:
            os.chmod(out / "neighbor.txt", stat.S_IWRITE)

        assert rc2 == 1, (rc2, rep2)
        assert rep2["verdict"] == "UNKNOWN", rep2["verdict"]
        assert rep2["reason"].startswith("publish-error:"), rep2["reason"]
        assert rep2["artifacts"] == {}, rep2["artifacts"]
        assert rep2["elements_out"] is None and rep2["minimal_sha256"] is None

        # The control is not vacuous: the second run intended DIFFERENT bytes.
        intended = (out / "runs" / rep2["run_id"] / "minimal.txt").read_bytes()
        assert intended != minimal_before, \
            "the second run produced the same minimal bytes; the injection proved nothing"

        _assert_pair_preserved(out, minimal_before, neighbor_before)

        # the archive must not keep a MINIMIZED claim for an unpublished run
        archived = json.loads(
            (out / "runs" / rep2["run_id"] / "report.json").read_text(encoding="utf-8"))
        assert archived["verdict"] == "UNKNOWN", archived["verdict"]
        assert archived["retained"] is None, archived["retained"]


def test_descendant_spawned_as_the_roots_first_act_cannot_survive():
    """Assignment-barrier owner control: the job owns the child BEFORE it runs.

    The oracle spawns a detached descendant as its first action, so an
    assignment that happened after spawn would be raced by real user code.
    """
    _assert_no_descendant_survives(_race_observations())


def test_descendant_that_closes_stdio_does_not_outlive_the_trial():
    """The root exits first and the descendant closes stdio, so no reader can
    see it. It must still be torn down with the tree."""
    _assert_no_descendant_survives(_descendant_observations())


def test_stdout_holding_descendant_cannot_exceed_the_declared_bound():
    """Root exits first with a descendant holding stdout. The shipped code
    returned 8.2 s at --timeout 1 because pipe.close() waited on the reader.
    The declared ceiling is --timeout + the cleanup margin."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        started = time.monotonic()
        rc, rep, _ = _reduce(tmp, NOISE[:3] + ["BAD", "PAIR"], "hold", timeout="1")
        elapsed = time.monotonic() - started
        assert rc == 1, (rc, rep)
        assert rep["verdict"] == "UNKNOWN", rep["verdict"]
        assert rep["reason"] == "first-trial:output-drain-timeout", rep["reason"]
        assert elapsed < 1 + CLEANUP_MARGIN_S + MARGIN_SLACK_S, elapsed
        time.sleep(DESCENDANT_PROOF_WAIT_S)
        assert not (tmp / "marker-hold.txt").exists(), \
            "the stdout-holding descendant survived the drain bound"


def test_tree_guard_names_the_mechanism_that_bounded_the_tree():
    """The report names the mechanism, so a silent downgrade to the pid-based
    fallback is visible instead of assumed."""
    with tempfile.TemporaryDirectory() as d:
        rc, rep, _ = _reduce(Path(d), NOISE[:2] + ["BAD", "PAIR"], "pair")
        assert rc == 0, (rc, rep)
        expected = "job-object" if os.name == "nt" else "process-group"
        assert rep["tree_guard"] == expected, rep["tree_guard"]



def test_first_output_silence_is_a_bounded_timeout():
    with tempfile.TemporaryDirectory() as d:
        started = time.monotonic()
        rc, rep, _ = _reduce(Path(d), NOISE[:3], "silent",
                             "--first-output-timeout", "0.5", timeout="20")
        elapsed = time.monotonic() - started
        assert rc == 1, (rc, rep)
        assert rep["reason"] == "first-trial:first-output-timeout", rep["reason"]
        assert elapsed < 5.0, elapsed


def test_fail_rc_zero_is_usage():
    with tempfile.TemporaryDirectory() as d:
        rc, rep, out = _reduce(Path(d), NOISE[:2], "pair", "--fail-rc", "0")
        assert rc == 3, (rc, rep)
        assert rep is None
        assert not (out / "report.json").exists()


def test_removed_is_a_multiset_delta():
    with tempfile.TemporaryDirectory() as d:
        rc, rep, _ = _reduce(Path(d), ["BAD", "BAD", "PAIR"], "pair")
        assert rc == 0, (rc, rep)
        assert rep["elements_in"] - rep["elements_out"] == len(rep["removed"])
        assert rep["removed"] == ["BAD"], rep["removed"]


def test_input_sha256_is_the_raw_file_digest():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        oracle = _oracle_dir(tmp)
        case = tmp / "case.txt"
        case.write_bytes(b"n1\nBAD\nPAIR")  # deliberately no trailing newline
        out = tmp / "out-raw"
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--input", str(case), "--out-dir", str(out),
             "--cmd", _cmd(oracle, "pair"), "--timeout", "20"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, **no_window_kwargs())
        report = json.loads(proc.stdout)
        assert proc.returncode == 0, (proc.returncode, report)
        assert report["input_sha256"] == hashlib.sha256(case.read_bytes()).hexdigest()
        assert report["input_sha256_source"] == "raw-file-bytes"


def test_failed_rerun_does_not_present_stale_minimized_report():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc1, rep1, out = _reduce(tmp, ["BAD", "PAIR"], "pair")
        assert rc1 == 0 and rep1["verdict"] == "MINIMIZED"
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--input", str(tmp / "missing.txt"),
             "--out-dir", str(out), "--cmd", _cmd(tmp / "oracle.py", "pair"),
             "--timeout", "20"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, **no_window_kwargs())
        assert proc.returncode == 1, proc.returncode
        top = json.loads((out / "report.json").read_text(encoding="utf-8"))
        assert top["verdict"] == "UNKNOWN", top["verdict"]
        assert top["reason"].startswith("input-error:"), top["reason"]
        assert (out / "minimal.txt").exists(), "previous verified pair was deleted"


def test_failed_rerun_preserves_the_previous_verified_pair():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc1, _, out = _reduce(tmp, ["BAD", "PAIR"], "pair")
        assert rc1 == 0
        minimal_before = (out / "minimal.txt").read_bytes()
        neighbor_before = (out / "neighbor.txt").read_bytes()
        rc2, rep2, _ = _reduce(tmp, ["BAD"], "pair")  # PAIR removed -> NO-REPRO
        assert rc2 == 2, (rc2, rep2)
        assert rep2["verdict"] == "NO-REPRO"
        assert rep2["artifacts"] == {}
        assert (out / "minimal.txt").read_bytes() == minimal_before
        assert (out / "neighbor.txt").read_bytes() == neighbor_before


def test_minimized_runs_are_versioned_and_prior_archive_survives():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        rc1, rep1, out = _reduce(tmp, ["BAD", "PAIR"], "pair")
        assert rc1 == 0
        first_report = rep1["run_id"]
        first_dir = out / "runs" / first_report
        first_minimal = (first_dir / "minimal.txt").read_bytes()
        rc2, rep2, _ = _reduce(tmp, ["BAD", "PAIR"], "pair")
        assert rc2 == 0
        assert rep2["run_id"] != first_report
        assert (out / "runs" / first_report / "report.json").exists()
        assert (out / "runs" / first_report / "minimal.txt").read_bytes() == first_minimal
        assert (out / "runs" / rep2["run_id"] / "minimal.txt").exists()


def test_preexisting_hardlink_is_refused_not_followed():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        oracle = _oracle_dir(tmp)
        case = tmp / "case.txt"
        case.write_text("BAD\nPAIR\n", encoding="utf-8", newline="\n")
        out = tmp / "out-hardlink"
        out.mkdir()
        outside = tmp / "outside-sentinel.txt"
        outside.write_text("keep\n", encoding="utf-8", newline="\n")
        os.link(outside, out / "candidate.txt")
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--input", str(case), "--out-dir", str(out),
             "--cmd", _cmd(oracle, "pair"), "--timeout", "20"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, **no_window_kwargs())
        assert proc.returncode == 1, (proc.returncode, proc.stderr)
        assert outside.read_text(encoding="utf-8") == "keep\n"
        assert (out / "candidate.txt").read_text(encoding="utf-8") == "keep\n"


def test_positive_fail_match_signature_is_minimized():
    with tempfile.TemporaryDirectory() as d:
        rc, rep, _ = _reduce(Path(d), NOISE[:3] + ["BAD"], "signature",
                             "--fail-match", "BOOM-REAL-SIGNATURE")
        assert rc == 0, (rc, rep)
        assert rep["verdict"] == "MINIMIZED", rep["verdict"]
        assert rep["retained"] == ["BAD"], rep["retained"]


def test_disable_fail_match_mutation_turns_positive_control_red():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        source = TOOL.read_text(encoding="utf-8")
        needle = "if self.fail_match and self.fail_match not in (out + err):"
        assert source.count(needle) == 1, "mutation anchor moved"
        mutated = tmp / "mutated_delta_minimize.py"
        mutated.write_text(source.replace(needle, "if self.fail_match:"),
                           encoding="utf-8", newline="\n")
        oracle = _oracle_dir(tmp)
        case = tmp / "case.txt"
        case.write_text("n1\nn2\nBAD\n", encoding="utf-8", newline="\n")
        out = tmp / "out-mutated"
        proc = subprocess.run(
            [sys.executable, str(mutated), "--input", str(case),
             "--out-dir", str(out), "--cmd", _cmd(oracle, "signature"),
             "--timeout", "20", "--fail-match", "BOOM-REAL-SIGNATURE"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, **no_window_kwargs())
        report = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
        assert not (proc.returncode == 0 and report
                    and report.get("verdict") == "MINIMIZED"), \
            "a mutation that disables fail-match still produced MINIMIZED"
        assert proc.returncode == 1, (proc.returncode, report)


def test_report_claims_no_result_when_publication_fails():
    """A publish error must not leave retained/removed/elements_out behind: the
    report asserted a reduction it never published."""
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        oracle = _oracle_dir(tmp)
        case = tmp / "case.txt"
        case.write_text("BAD\nPAIR\n", encoding="utf-8", newline="\n")
        out = tmp / "out-pub"
        out.mkdir()
        (out / "neighbor.txt").mkdir()   # a directory where a file must go
        proc = subprocess.run(
            [sys.executable, str(TOOL), "--input", str(case), "--out-dir", str(out),
             "--cmd", _cmd(oracle, "pair"), "--timeout", "20"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, **no_window_kwargs())
        report = json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else None
        assert proc.returncode == 1, (proc.returncode, report)
        assert report["verdict"] == "UNKNOWN", report["verdict"]
        assert report["reason"].startswith("publish-error:"), report["reason"]
        for field in ("retained", "removed", "elements_out", "neighbor_elements",
                      "minimal_sha256", "neighbor_sha256"):
            assert report[field] is None, (field, report[field])
        assert report["artifacts"] == {}, report["artifacts"]
        on_disk = json.loads((out / "report.json").read_text(encoding="utf-8"))
        assert on_disk["verdict"] == "UNKNOWN", on_disk["verdict"]
        assert on_disk["retained"] is None, on_disk["retained"]


def _two_writers(tmp: Path, tool=TOOL):
    """Start a second writer once the first has provably taken the directory."""
    oracle = _oracle_dir(tmp)
    elements = ["BAD"] + ["n%d" % i for i in range(8)] + ["PAIR"]
    case = tmp / "case-conc.txt"
    case.write_text("\n".join(elements) + "\n", encoding="utf-8", newline="\n")
    out = tmp / "out-conc"
    argv = [sys.executable, str(tool), "--input", str(case), "--out-dir", str(out),
            "--cmd", _cmd(oracle, "slow"), "--timeout", "20", "--max-trials", "200"]
    first = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", **no_window_kwargs())
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (out / "report.json").exists():
        time.sleep(0.02)
    assert (out / "report.json").exists(), "the first writer never published its latch"
    second = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", **no_window_kwargs())
    out1, err1 = first.communicate(timeout=180)
    out2, err2 = second.communicate(timeout=180)
    return first.returncode, out1, err1, second.returncode, out2, err2, out


def test_concurrent_writers_on_one_out_dir_cannot_collide():
    """One output directory is one writer: the second invocation must refuse
    before it can touch the first one's report, pair or archive."""
    _assert_second_writer_refuses(_writer_observations())


# --- mutations: each guard must be the thing its control depends on --------- #

def _mutant(tmp: Path, anchor: str, replacement: str) -> Path:
    """Copy the tool with exactly one anchor replaced; refuse an ambiguous anchor."""
    return _mutant_multi(tmp, [(anchor, replacement)])


def _mutant_multi(tmp: Path, edits) -> Path:
    """Copy the tool with a coordinated set of replacements (one logical mutation)."""
    tmp.mkdir(parents=True, exist_ok=True)
    source = TOOL.read_text(encoding="utf-8")
    for anchor, replacement in edits:
        assert source.count(anchor) == 1, "mutation anchor moved: %r" % anchor[:70]
        source = source.replace(anchor, replacement)
    path = tmp / "mutant_delta_minimize.py"
    path.write_text(source, encoding="utf-8", newline="\n")
    return path


TREE_GUARD_ANCHOR = (
    "        api = _win_job()\n"
    "        if api is None:\n"
    "            return None")
TREE_GUARD_MUTATION = (
    "        api = None\n"
    "        if api is None:\n"
    "            return None")

# The pre-fix ordering: spawn normally, then assign half a second later. The
# delay is what makes the window deterministic; without it a Python root cannot
# spawn before the assignment lands.
SPAWN_FLAG_ANCHOR = '            return {"creationflags": _SPAWN_SUSPENDED}'
SPAWN_FLAG_MUTATION = '            return {"creationflags": 0}'
BIND_ORDER_ANCHOR = "        guard_mode = guard.bind(proc)"
BIND_ORDER_MUTATION = (
    "        time.sleep(0.5)   # MUTATION: assignment no longer precedes user code\n"
    "        guard_mode = guard.bind(proc)")

PAIR_RESTORE_ANCHOR = "        _restore_pair(targets, prior)"
PAIR_RESTORE_MUTATION = "        pass  # MUTATION: the previous pair is not restored"

OUTPUT_LOCK_ANCHOR = (
    '        if os.name == "nt":\n'
    "            import msvcrt\n"
    "            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)\n"
    "        else:\n"
    "            import fcntl\n"
    "            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)")
OUTPUT_LOCK_MUTATION = "        pass  # MUTATION: the latch is gone"


def test_mutation_without_a_job_object_cannot_report_minimized():
    """Falsifier: force `_win_job()` to fail, and the run must REFUSE.

    The r3 build published MINIMIZED with four live descendants in this shape.
    The run now stops before spawning: no oracle code runs, no descendant exists,
    and the report can only be UNKNOWN with a tree-guard reason.
    """
    if os.name != "nt":
        return  # the job object is Windows-only here; POSIX stays unmeasured
    with tempfile.TemporaryDirectory() as d:
        mutant = _mutant(Path(d) / "m", TREE_GUARD_ANCHOR, TREE_GUARD_MUTATION)
        obs = _descendant_observations(tool=mutant, wait=0)
        assert obs["rc"] == 1, (obs["rc"], obs["report"])
        assert obs["report"].get("verdict") != "MINIMIZED", obs["report"].get("verdict")
        assert "tree-guard" in (obs["report"].get("reason") or ""), \
            obs["report"].get("reason")
        assert obs["report"].get("tree_guard") != "job-object", \
            obs["report"].get("tree_guard")
        assert obs["marker_written"] is False, \
            "a refused run still executed oracle code"


def test_mutation_assigning_after_spawn_lets_a_descendant_escape():
    """Falsifier for the barrier: reinstate spawn-then-assign and it goes RED.

    On the pre-fix build a 0.5 s delay before assignment leaked a detached
    descendant. With the job populated while the child is suspended, the same
    delay cannot open a window: the control stays GREEN.
    """
    if os.name != "nt":
        return
    with tempfile.TemporaryDirectory() as d:
        mutant = _mutant_multi(Path(d) / "m", [
            (SPAWN_FLAG_ANCHOR, SPAWN_FLAG_MUTATION),
            (BIND_ORDER_ANCHOR, BIND_ORDER_MUTATION),
        ])
        obs = _race_observations(tool=mutant)
        assert obs["marker_written"] is True, \
            "the mutant did not let a descendant escape; the control is not falsifiable"
        try:
            _assert_no_descendant_survives(obs)
        except AssertionError:
            pass  # RED, as the falsifier requires
        else:
            raise AssertionError(
                "assignment after spawn still looked bounded")


def test_mutation_without_pair_restore_splits_the_pair():
    """Falsifier for the pair transaction: remove the restore, the control goes RED."""
    if os.name != "nt":
        return
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        mutant = _mutant(tmp / "m", PAIR_RESTORE_ANCHOR, PAIR_RESTORE_MUTATION)
        rc1, rep1, out = _reduce(tmp, ["BAD", "PAIR"], "pair", tool=mutant)
        assert rc1 == 0 and rep1["verdict"] == "MINIMIZED", (rc1, rep1)
        minimal_before = (out / "minimal.txt").read_bytes()
        neighbor_before = (out / "neighbor.txt").read_bytes()
        os.chmod(out / "neighbor.txt", stat.S_IREAD)
        try:
            rc2, rep2, _ = _reduce(tmp, ["BAD", "n1", "n2", "PAIR"], "single",
                                   out=out, tool=mutant)
        finally:
            os.chmod(out / "neighbor.txt", stat.S_IWRITE)
        assert rc2 == 1, (rc2, rep2)
        assert (out / "minimal.txt").read_bytes() != minimal_before, \
            "the mutation did not split the pair; the control is not falsifiable"
        try:
            _assert_pair_preserved(out, minimal_before, neighbor_before)
        except AssertionError:
            pass  # RED, as the falsifier requires
        else:
            raise AssertionError(
                "the pair restore was removed but the control stayed GREEN")


def test_mutation_without_the_output_latch_allows_a_writer_collision():
    """Falsifier: remove the single-writer latch and the OWNER control above must
    go RED -- two writers on one output directory are no longer separated."""
    with tempfile.TemporaryDirectory() as d:
        mutant = _mutant(Path(d) / "m", OUTPUT_LOCK_ANCHOR, OUTPUT_LOCK_MUTATION)
        obs = _writer_observations(tool=mutant)
        # the mutation really produced a collision, so the RED is about exclusion
        assert "output-dir-in-use" not in obs["err2"], obs["err2"][-400:]
        assert obs["report1"].get("run_id") == (obs["top"] or {}).get("run_id"), \
            "the mutant writers did not share a run id"
        try:
            _assert_second_writer_refuses(obs)
        except AssertionError:
            pass  # RED, as the falsifier requires
        else:
            raise AssertionError(
                "the output latch was removed but the writer control stayed GREEN")


def test_selftest_leaves_no_temp_directory():
    parent = Path(tempfile.gettempdir())
    before = {p.name for p in parent.glob("delta-min-selftest-*")}
    proc = subprocess.run([sys.executable, str(TOOL), "--selftest"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180, **no_window_kwargs())
    after = {p.name for p in parent.glob("delta-min-selftest-*")}
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert after - before == set(), after - before


def test_trial_budget_is_a_ceiling():
    with tempfile.TemporaryDirectory() as d:
        rc, rep, _ = _reduce(Path(d), NOISE[:4] + ["BAD"] + NOISE[4:] + ["PAIR"],
                             "pair", max_trials="3")
        assert rc == 1, (rc, rep)
        assert rep["reason"].startswith("budget-exhausted"), rep["reason"]
        assert rep["trials"] <= 3


def test_cli_selftest_passes():
    proc = subprocess.run([sys.executable, str(TOOL), "--selftest"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180, **no_window_kwargs())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DELTA-MINIMIZE-SELFTEST PASS" in proc.stdout


def test_help_documents_every_verdict():
    proc = subprocess.run([sys.executable, str(TOOL), "--help"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=30, **no_window_kwargs())
    assert proc.returncode == 0
    for token in ("MINIMIZED", "UNKNOWN", "NO-REPRO", "USAGE", "{case}"):
        assert token in proc.stdout, token


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   %s" % name)
            except Exception as exc:  # noqa: BLE001 - a selftest reports, never hides
                failed += 1
                print("FAIL %s: %s" % (name, exc))
    print("test_delta_minimize: %s" % ("PASS" if not failed else "FAIL (%d)" % failed))
    sys.exit(1 if failed else 0)
