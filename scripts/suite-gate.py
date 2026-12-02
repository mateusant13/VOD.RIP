"""Run the backend suite behind a declared CPU ceiling. The ceiling is a NUMBER here.

Why this file exists (measured 2026-11-08, owner order on stutter DMs): six full
suite runs in one day each put ~1.9 cores on the box and 14.5 MB/s on the I:
volume (busy 407 %, 205 ms per operation), and the owner's own interactive work
was behind it. The DM that arrived accused the pane HOST (`herdr.exe`), which
`python -m watcher profile` measured at 21.9 % of ONE core = 1.1 % of the
machine: the host was not the producer, the suite running under it was.

So the launch line stops living in a chat message. Every gate run goes through
`python -m watcher run --cpu <ceiling> --`, which puts the whole tree in a Windows
Job Object whose cap the children inherit - measured: a pytest spawned by a
capped job is inside the cap (JobObjectCpuRateControlInformation in force, and
`run` returns the child's own exit code).

Usage:
    py -3 scripts/suite-gate.py backend/tests/test_x.py ...   # a slice, ceiling 20 %
    py -3 scripts/suite-gate.py --slice transcribe            # a named slice
    py -3 scripts/suite-gate.py --full                        # whole backend, ceiling 20 %
    py -3 scripts/suite-gate.py --slice chat --cpu 12         # a lower ceiling, owner working

A SLICE IS THE DEFAULT AND THE ONLY DEFAULT. A bare invocation used to mean the
whole backend — 673 s uncapped / 967 s under this file's own ceiling — so every
verification that did not name its targets bought the entire suite, which is the
bill this file exists to remove. A bare run now REFUSES with rc 2 and prints the
slice names; the whole-suite case has to be asked for with `--full`.

WHY 20 AND NOT LOWER (measured 2026-11-08, two full capped runs): at 12 % of the
box the suite goes red on arms that measure wall-clock latency, because a starved
process cannot keep a sub-second deadline - that is the machine, not the code, and
a gate that reports it loses its authority. 20 % of 20 logical cores is four cores:
still a ceiling the owner's interactive work never queues behind (the earlier
20 % run put the suite at 1.9 cores and the box stayed responsive), and high enough
that the timing arms mean what they measure.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from hidden_exec import no_window_kwargs  # noqa: E402
from check_slice_coverage import check as coverage_check  # noqa: E402


def _pid_alive(pid: int) -> bool:
    """True when `pid` is a live process. `os.kill` is never used on Windows."""
    try:
        import psutil
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != "zombie"
    except Exception:  # noqa: BLE001 - cannot ask: assume alive, never steal a live lock
        return True

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CPU = 20
TESTS = Path("backend/tests")
# The skill-side fail-fast rail is a suite-gate STEP, not a hook step: measured
# 2026-11-27 at 2.95 s for a 902-file walk, over the hook's 2 s budget.
FAIL_FAST_AUDIT = Path(
    "C:/Users/Administrador/.agents/skills/project-revival/scripts/fail_fast_audit.py"
)
FAIL_FAST_WALL_S = 300.0

# NAMED SLICES. A slice you have to re-type is a slice that gets forgotten, and
# the files nobody types rot silently: measured 2026-11-10, BOTH
# test_asr_plan_oscillation.py and test_worker_lane_planner.py faked
# `_claim_next_job` as `lambda: None` while `run_worker` calls it with
# `exclude_ids=`, so the worker thread died with TypeError and SEVEN arms in the
# first file were red at HEAD — nobody had run them, because nothing names them.
# Globs, not lists, so a new file in the same family is covered the day it lands.
SLICES = {
    "transcribe": [
        "test_*transcri*.py", "test_asr_*.py", "test_worker*.py",
        "test_parakeet*.py", "test_*scratch*.py", "test_*fetch*.py",
        # The chat-backfill claim/dispatch surface lives in
        # archive_transcribe.py (the refill loop + _claim_next_job), so its
        # tests belong to the family that edits it. Without this glob
        # test_chat_backfill_concurrency.py — the arm that pins ONE chat job in
        # flight per child — matched no slice and would rot unrun. Deliberately
        # NOT "test_*chat*.py": that also drags test_chat_full_history_e2e_real
        # (network) into a capped slice.
        "test_chat_backfill*.py", "test_chat_job_budget_requeue.py",
        "test_scheduler_yt_chat_backfill.py",
    ],
    "warm": [
        "test_*warm*.py", "test_prog_head*.py", "test_youtube*.py",
        "test_preview*.py", "test_instant*.py",
    ],
    # `test_semantic*.py` resolved to ZERO files (the family is
    # `test_archive_semantic*.py`); the correct family glob is one character
    # wider and names both real arms.
    "search": ["test_archive_search*.py", "test_*search*.py", "test_*semantic*.py"],
    # The settings surface: the boot payload (2.44 MB until it was split), the
    # saved-channels endpoint, the save path's lock behaviour and its liveness
    # contract. Added 2026-11-25 because a change to the settings payload broke
    # `test_settings_no_loop_block.py` and NO slice matched it — the gate could
    # not have caught the regression it caused.
    # `test_disk*.py` added 2026-11-28: the Settings > Disk surface (usage
    # census, cleanups, the disk-burden sampler). A memo there touched
    # `routers/disk.py` and NO slice matched its arms - the same gap this
    # slice was created for, one surface over.
    "settings": ["test_settings*.py", "test_*settings*.py", "test_disk*.py"],
    # The gallery surface: `routers/gallery.py` + `services/stitch.py` +
    # `services/hour_titles.py` + `services/research.py`. One router, one
    # stitched-VOD pipeline, and the two generators that feed its chapters.
    # Added 2026-11-30 because an entire lane of work (the stitch engine, the
    # hour-title generator, the thread reconstruction) landed with NO slice
    # naming any of its seven test files - measured as 10 uncovered files
    # against this registry, which is the same silent-gap defect the
    # chat/live/jobs slices were created for.
    # `test_gallery*.py` is the router's own family (the file is named for the
    # router, not for a keyword in it). `test_hour_titles*.py` is the hour-title
    # generator's family; it is NOT `test_*titles*.py`, which also drags the
    # archive/subtitle title siblings (test_original_titles.py,
    # test_search_titles_remote.py) into a slice for a different surface.
    # `test_cookie_bridge*.py` (not the whole `test_cookie*.py` family) is the
    # bridge's origin contract: `test_cookie_extension_install.py` is
    # `routers/cookie_bridge.py`'s install flow, and `test_*stall*.py` in "jobs"
    # already matched it ACCIDENTALLY ("install" contains "stall") - the
    # registry must not rely on a substring accident as the only thing that
    # names a file.
    "gallery": [
        "test_gallery*.py", "test_stitch*.py",
        "test_hour_titles*.py", "test_research*.py",
        "test_*twin*.py", "test_thread_eval*.py", "test_revival*.py",
        "test_vodrip*.py", "test_silent_*.py", "test_cookie_bridge*.py",
        # The extension install/contract files live on the same router
        # (`routers/cookie_bridge.py`), so they belong here and not to a
        # substring accident in "jobs".
        "test_cookie_extension*.py",
        # The typed-refusal seam shared by every surface above: a
        # CANNOT-MEASURE that must not be dressed up as a pass.
        "test_*false_green*.py",
    ],
    # The chat/dedupe surface: what a stutter episode on this lane actually
    # edits (sinks, the watchdog, the dedupe key, the ingest path). Added
    # 2026-11-19 after SIX accepted fixes on it were re-checked with hand-typed
    # `py -3 -m pytest <four files>` under a `watcher run --cpu 10` cage typed
    # per invocation - the ceiling existed but lived in the chat message, not in
    # this registry, which is the failure mode the slice work above exists to
    # end. `test_*chat*.py` is deliberate here (unlike `transcribe`): the chat
    # family IS what this slice means, and pytest.ini's `addopts` already
    # deselects `real`/`network`, so the *_e2e_real arm stays opt-in.
    "chat": [
        "test_*chat*.py", "test_*sink*.py", "test_archive_watchdog.py",
        "test_content_dedup.py", "test_*dedupe*.py", "test_*dedup*.py",
        "test_archive_kick*.py", "test_kick_*.py", "test_rl_counter.py",
        # The scheduler's Kick ingest leg: its snapshot freshness gate is the
        # SAME contract as Twitch's, on the same table. Named explicitly
        # because `test_kick_*.py` above does not match `test_scheduler_*`.
        "test_scheduler_kick_snapshot_gate.py",
    ],
    # The playback/refresh surface: hls signing, the Twitch/LiveRefresh
    # 403-resign path, segment retry, the yt-dlp render picker. Added the same
    # day for the same reason as "chat": `test_twitch_live_refresh_resign.py`
    # (263 lines, the arm for commit 1b8cd935) matched NO slice, so the fix for
    # a Twitch LIVE 403 could regress with nobody running its proof.
    # `*_real.py` files here are auto-marked `real` by backend/conftest.py and
    # stay opt-in through pytest.ini's addopts.
    "live": [
        # `test_live_*.py` is the family this slice is NAMED for and was missing
        # from the first version of it (measured 2026-11-19: 20 live-family
        # files matched no slice, including test_live_replay.py and
        # test_live_dvr_playlist_trim.py - the rail's own arms). A slice whose
        # name is not its glob is the prose-inventory defect in code.
        "test_live_*.py", "test_*hls*.py", "test_twitch_*.py", "test_ytdlp_*.py",
        "test_youtube_live*.py", "test_kick_403*.py", "test_upstream_*.py",
    ],
    # The job claim/queue/gate family. Added 2026-11-19 because SIX of the six
    # red arms measured at HEAD lived here and NONE of them matched a slice -
    # the same defect the chat/live slices were added for, one surface further.
    # What running it found, all three fixed the same day:
    #   * test_claim_gate_preflight.py assigned `at.claim_gate_reason` on the
    #     MODULE (not monkeypatch), so its "db gone" fake outlived the file and
    #     killed six arms of test_claim_gate_reason.py;
    #   * test_claim_gate_reason.py left `at._transcribe_cap[0] == 1` behind (an
    #     item write monkeypatch cannot undo), breaking test_gpu_batching.py -
    #     now repaired by conftest's `_reset_transcribe_gate_globals`;
    #   * test_queue_claim_policy.py's scheduler arms asserted against
    #     `transcribe-vod`, which is defaultEnabled=False, so one went red and
    #     its "disabled" sibling passed VACUOUSLY.
    # The family is glob-shaped on purpose: `jobs`, `claim`, `liveness`, `gate`,
    # `batch`.
    "jobs": [
        "test_job_liveness*.py", "test_archive_jobs_*.py", "test_queue_claim*.py",
        "test_claim_gate*.py", "test_gpu_batching.py", "test_supervisor_*.py",
        "test_*stall*.py", "test_*deadlock*.py", "test_*_gate.py",
        "test_*gate_escape*.py", "test_hidden_spawn_job.py", "test_suite_lock.py",
        # The archive_jobs LOOKUP surface: `latest_job(platform, video_id, kind)`
        # is the queue's hottest read (every chat/transcribe producer asks it
        # once per candidate per pass). Named explicitly because the file is
        # about an INDEX, and `test_*_gate.py` above does not match it — a test
        # that matches no slice is the defect this registry exists to prevent.
        "test_jobs_video_lookup_index.py",
    ],
}


def failfast_preflight(repo: Path) -> int:
    """Run the fail-fast rail on this tree; 0 clean, 7 refused, 3 CANNOT-MEASURE.

    The rail prints its own JSON and rc and this function does not capture or
    replay them: AGENTS.md §6 forbids a verdict that lives only in a redirected
    file. rc 1 becomes a named refusal; rc 3 (a truncated walk or a missing
    instrument) is never read as green; a wrapper timeout is a CANNOT-MEASURE,
    not a FAIL.
    """
    t0 = time.perf_counter()
    if not FAIL_FAST_AUDIT.is_file():
        print("suite-gate: CANNOT-MEASURE - fail-fast rail missing at %s" % FAIL_FAST_AUDIT,
              file=sys.stderr)
        return 3
    cmd = [sys.executable, str(FAIL_FAST_AUDIT), "scan", "--repo", str(repo),
           "--gate", "--deadline", "180", "--max-files", "20000"]
    # no_window_kwargs hides the window but DETACHES child stdio on Windows; the
    # handles are explicit so the rail's own JSON (the verdict, not a file copy)
    # reaches the caller. Measured 2026-11-27: without them, a child `print`
    # vanished and this gate reported rc with no findings above it.
    try:
        rc = subprocess.call(cmd, timeout=FAIL_FAST_WALL_S,
                             stdout=sys.stdout, stderr=sys.stderr,
                             **no_window_kwargs({"cwd": str(REPO)}))
    except subprocess.TimeoutExpired:
        print("suite-gate: CANNOT-MEASURE - fail-fast rail did not return in %.0fs"
              % FAIL_FAST_WALL_S, file=sys.stderr)
        return 3
    print("suite-gate: fail-fast rail rc=%d wall=%.2fs (%s)"
          % (rc, time.perf_counter() - t0, FAIL_FAST_AUDIT))
    if rc == 1:
        print("suite-gate: REFUSED - the findings printed above are jobs with no ceiling. "
              "Bound each site (timeout=, signal/AbortSignal, --max-time, -TimeoutSec) "
              "or mark a real daemon with `# fail-fast-ok: <reason>`.", file=sys.stderr)
        return 7
    if rc != 0:
        print("suite-gate: CANNOT-MEASURE - fail-fast rail rc=%d (truncated walk or "
              "unreadable population), not a green verdict." % rc, file=sys.stderr)
        return 3
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--cpu", type=int, default=DEFAULT_CPU,
                    help="percent of the machine, inherited by every child")
    ap.add_argument("--watcher", default="I:/!watcher",
                    help="the watcher checkout that carries `run --cpu`")
    ap.add_argument("--slice", choices=sorted(SLICES),
                    help="named test family (%s); expands to its files"
                         % ", ".join(sorted(SLICES)))
    ap.add_argument("--failfast-only", action="store_true",
                    help="run only the fail-fast rail preflight, no suite")
    ap.add_argument("--failfast-repo", default=str(REPO),
                    help="tree the rail scans; a fixture seam for --failfast-only")
    ap.add_argument("targets", nargs="*", help="pytest targets (required unless --slice/--full)")
    ap.add_argument("--full", action="store_true",
                    help="run the whole backend suite (673-967 s); a bare run refuses instead")
    ap.add_argument("--coverage", action="store_true",
                    help="refuse before running tests when a test file matches no slice")
    args = ap.parse_args(argv)

    if args.coverage:
        rc = coverage_check(REPO)
        if rc:
            return rc
    rail_rc = failfast_preflight(Path(args.failfast_repo))
    if rail_rc:
        return rail_rc
    if args.failfast_only:
        return 0

    if args.slice and args.full:
        print("suite-gate: --slice and --full are exclusive", file=sys.stderr)
        return 2
    if args.full and args.targets:
        print("suite-gate: --full and explicit targets are exclusive", file=sys.stderr)
        return 2
    if not args.targets and not args.slice and not args.full:
        # A bare run is the whole suite, and that is a 673-967 s bill nobody asked
        # for. Refuse with the names, so the caller chooses instead of defaulting.
        print("suite-gate: REFUSED - name your targets, a --slice, or --full.\n"
              "  slices: %s\n"
              "  re-check by slice (`git diff --name-only` gives the files); --full is the whole backend."
              % ", ".join(sorted(SLICES)), file=sys.stderr)
        return 2
    if args.slice:
        if args.targets:
            print("suite-gate: --slice and explicit targets are exclusive", file=sys.stderr)
            return 2
        found = sorted({
            str(path).replace("\\", "/")
            for pattern in SLICES[args.slice]
            for path in TESTS.glob(pattern)
        })
        if not found:
            # A slice that names nothing is a silent pass — the exact failure
            # this option exists to remove.
            print("suite-gate: slice %r matched no file under %s"
                  % (args.slice, TESTS), file=sys.stderr)
            return 2
        args.targets = found

    # A JUnit XML is the VERDICT, because stdout is not guaranteed: measured
    # 2026-11-08, `watcher run` does not relay the child's stdout through every
    # harness, so a run could finish with no counts visible here. The exit code
    # alone cannot say WHICH arms fell.
    report = Path(tempfile.gettempdir()) / ("suite-gate-%d.xml" % __import__("os").getpid())
    inner = [sys.executable, "-m", "pytest", *(args.targets or ["backend/tests"]),
             "-q", "--no-header", "-rf", "--junitxml=%s" % report]
    watcher = Path(args.watcher)
    if (watcher / "watcher" / "__main__.py").exists():
        cmd = [sys.executable, "-m", "watcher", "run", "--cpu", str(args.cpu), "--", *inner]
        where = str(watcher)
    else:
        # No cage available: say so loudly instead of running the suite uncapped
        # and pretending the ceiling was honoured.
        print("suite-gate: %s not found; refusing to run UNCAPPED" % watcher, file=sys.stderr)
        return 4

    # ONE heavy job at a time is this file's whole point, so it is enforced where
    # the second session is STARTED and not inside a fixture 90 s later: the repo's
    # conftest takes `.vodrip-pytest-suite.lock`, and a second session that waited
    # on it inside a fixture was killed by pytest.ini's 180 s per-test deadline
    # (measured 2026-11-08: exit 1, no summary, three runs spent). A live holder
    # means a suite is already running; refuse, name it, and let the caller choose.
    lock = Path(tempfile.gettempdir()) / ".vodrip-pytest-suite.lock"
    if lock.exists():
        try:
            holder = int(lock.read_text().split()[0])
        except (OSError, ValueError, IndexError):
            holder = 0
        if holder and _pid_alive(holder):
            print("suite-gate: REFUSED - a pytest session (pid %d) already holds %s. "
                  "One heavy job at a time; wait for it or slice your run."
                  % (holder, lock), file=sys.stderr)
            return 6
    print("suite-gate: ceiling %d%% of the machine, %d target(s): %s"
          % (args.cpu, len(args.targets or ["backend/tests"]),
             " ".join(args.targets or ["backend/tests"])))
    env = dict(**__import__("os").environ)
    env.setdefault("PYTHONPATH", str(watcher))
    env["PYTHONUNBUFFERED"] = "1"
    # PRIVATE-COMMIT CEILING (watcher dm-f843aa8e22284c3bafc8, 2026-11-28): the
    # inner pytest of `--slice transcribe` parked 1.81 GB of private commit
    # against 0.26 GB resident (7.0x) because torch/numpy size their native
    # arenas from the CPU count at import. ASSIGNED, not `setdefault`: an
    # inherited arena is exactly what this pins. Two threads is the measured
    # production value in worker_server._BLAS_THREADS; a bare `import numpy` on
    # this box costs 0.62 GB unpinned vs 0.05 GB pinned to 2.
    for _blas_var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
                      "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
                      "VECLIB_MAXIMUM_THREADS"):
        env[_blas_var] = "2"
    # The ceiling is the WALL, and it is a number: the child runs to completion
    # by design (it is the suite), so the timeout is not there to cut a long run
    # — it is there so a wedged one reports instead of hanging forever (the same
    # reason backend/pytest.ini carries `timeout = 180` per test). 12 h is >7x
    # the slowest censused full run (967 s at a 20 % ceiling), so it cannot
    # truncate an honest one, and tools/perf_offenders.py (SPAWN-NO-TIMEOUT)
    # refuses a spawn that declares no wall at all.
    RUN_CEILING_S = 43200
    # A GATE WHOSE TREE MOVED IS NOT A VERDICT. `inspect.getsource` re-reads a
    # module from DISK while a test's line offsets came from the module as it
    # was IMPORTED, so an edit during the run makes text assertions read the
    # wrong block and report reds that do not exist. Measured TWICE on
    # 2026-11-10 (`--slice transcribe`: first `_run_worker`, then `main`), each
    # cleared by one re-run on a frozen tree. Same rule as `--max-wall`'s "a cut
    # run is never GREEN": detect it, say it, exit 3.
    before = _tree_stamp()
    # no_window_kwargs: a console child spawned from a console-less parent makes
    # Windows allocate a NEW console and Windows Terminal paints it on the
    # owner's screen. The repo's own census (test_no_console_children) caught this
    # file doing it with a bare creationflags=, which its AST check does not read
    # as proof. The flag set is the only guard - `detached` is not.
    try:
        # timeout= is a REAL keyword of the call, not a key inside the
        # no_window_kwargs dict: the census reads the AST, and an option buried in
        # a dict literal is invisible to it (SPAWN-NO-TIMEOUT fired on the
        # first shape and not on this one).
        rc = subprocess.call(
            cmd,
            timeout=RUN_CEILING_S,
            **no_window_kwargs({"cwd": str(REPO), "env": env}),
        )
        rc = _summarise(report, rc)
        moved = _tree_moved(before)
        if moved:
            print(
                "suite-gate: TREE MOVED DURING THE RUN (%d module(s) changed, e.g. %s) — "
                "the verdict is not GREEN; re-run on a frozen tree. Red arms named above "
                "may be the edit, not the code (inspect.getsource reads from disk)."
                % (len(moved), ", ".join(moved[:3])),
                file=sys.stderr,
            )
            return 3
        return rc
    except subprocess.TimeoutExpired:
        print(
            "suite-gate: the suite did not finish in %ds — killed (a run that "
            "long is wedged, and reporting beats hanging)" % RUN_CEILING_S,
            file=sys.stderr,
        )
        return 5


def _tree_stamp() -> dict:
    """(path -> (mtime_ns, size)) for every .py this repo's tests can import."""
    stamp = {}
    for path in REPO.glob("backend/**/*.py"):
        try:
            st = path.stat()
        except OSError:
            continue
        stamp[str(path)] = (st.st_mtime_ns, st.st_size)
    return stamp


def _tree_moved(before: dict) -> list:
    """Files whose mtime or size changed while the suite ran."""
    after = _tree_stamp()
    changed = [p for p, sig in after.items() if before.get(p) != sig]
    changed += [p for p in before if p not in after]

    def _short(p: str) -> str:
        try:
            return str(Path(p).relative_to(REPO))
        except ValueError:
            return p

    return sorted(_short(p) for p in changed)


def _summarise(report: Path, rc: int) -> int:
    """Print the counts and the failing ids from the JUnit XML, not from stdout.

    Returns the exit code this run must carry. MEASURED 2026-11-27: this
    returned None, so `main` returned pytest's rc alone -- a run where every
    arm SKIPPED printed "skipped=9 passed=0" and exited 0, the exact shape of
    a false green (the repo had 62 untagged skips and no run ever went red for
    it). A session that collected nothing, or where nothing ran, is not a pass.
    """
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(str(report)).getroot()
    except Exception:  # noqa: BLE001 - a missing report must not mask the exit code
        # No report means no counts: if the child still said 0, nothing is proven.
        print("suite-gate: exit %d (no JUnit report at %s)" % (rc, report))
        return 7 if rc == 0 else rc
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    if suite is None:
        print("suite-gate: exit %d (empty report)" % rc)
        return 7 if rc == 0 else rc
    counts = "passed=%s failed=%s errors=%s skipped=%s in %ss" % (
        int(suite.get("tests", 0)) - int(suite.get("failures", 0))
        - int(suite.get("errors", 0)) - int(suite.get("skipped", 0)),
        suite.get("failures", 0), suite.get("errors", 0),
        suite.get("skipped", 0), suite.get("time", "?"))
    print("suite-gate: exit %d — %s" % (rc, counts))
    ran = int(suite.get("tests", 0)) - int(suite.get("skipped", 0))
    if rc == 0 and ran <= 0:
        print(
            "suite-gate: exit 0 but NOTHING RAN (%d collected, %d skipped) -- "
            "a session where every arm skipped is not a pass. Name the arms and "
            "fix or delete them." % (int(suite.get("tests", 0)),
                                      int(suite.get("skipped", 0))),
            file=sys.stderr,
        )
        rc = 7
    for case in root.iter("testcase"):
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        if bad is not None:
            first = (bad.get("message") or "").strip().splitlines()
            print("  RED %s::%s — %s"
                  % (case.get("classname"), case.get("name"), first[0][:140] if first else ""))
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
