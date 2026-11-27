"""`scripts/suite-gate.py --_summarise` must not green a session where nothing ran.

MEASURED 2026-11-27: `_summarise` returned None, so `main` returned pytest's rc
alone. A run where every arm SKIPPED printed `skipped=9 passed=0` and exited 0
-- the exact shape of a false green, and this repo carried 62 untagged skips
with no run ever going red for it.

Both directions are arms here: an all-skipped session must REFUSE, and a real
session with passing tests must still exit 0 (so the fix cannot turn a green
suite into a red one).
"""
import importlib.util
import sys
from pathlib import Path

GATE = Path(__file__).resolve().parents[2] / "scripts" / "suite-gate.py"


def _gate():
    spec = importlib.util.spec_from_file_location("suite_gate_under_test", GATE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_report(tmp_path, tests, failures, errors, skipped):
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites><testsuite name="pytest" tests="%d" failures="%d" '
        'errors="%d" skipped="%d" time="0.1">' % (tests, failures, errors, skipped)
    )
    for i in range(failures):
        xml += '<testcase classname="m" name="t%d"><failure message="boom"/></testcase>' % i
    xml += "</testsuite></testsuites>"
    path = tmp_path / "report.xml"
    path.write_text(xml, encoding="utf-8")
    return path


def test_all_skipped_session_refuses(tmp_path):
    """A session where every arm skipped is NOT a pass."""
    mod = _gate()
    report = _write_report(tmp_path, tests=9, failures=0, errors=0, skipped=9)
    rc = mod._summarise(report, 0)
    assert rc == 7, f"an all-skipped session must refuse with 7, got {rc}"


def test_real_pass_still_greens(tmp_path):
    """The adverse direction: a genuinely passing session must stay green."""
    mod = _gate()
    report = _write_report(tmp_path, tests=9, failures=0, errors=0, skipped=0)
    rc = mod._summarise(report, 0)
    assert rc == 0, f"a real pass must stay 0, got {rc}"


def test_partial_skip_with_passes_greens(tmp_path):
    """Some skips beside real passes is a normal session, not a refusal."""
    mod = _gate()
    report = _write_report(tmp_path, tests=9, failures=0, errors=0, skipped=2)
    rc = mod._summarise(report, 0)
    assert rc == 0, f"7 ran / 2 skipped must stay 0, got {rc}"


def test_missing_report_is_not_a_pass(tmp_path):
    """No report means no counts: rc 0 without evidence is a refusal."""
    mod = _gate()
    rc = mod._summarise(tmp_path / "absent.xml", 0)
    assert rc == 7, f"a missing report must not green, got {rc}"


def test_a_failing_run_keeps_its_own_code(tmp_path):
    """The refusal must never overwrite a real failure with 7."""
    mod = _gate()
    report = _write_report(tmp_path, tests=9, failures=1, errors=0, skipped=0)
    rc = mod._summarise(report, 1)
    assert rc == 1, f"a real failure must keep rc 1, got {rc}"


def test_empty_report_is_not_a_pass(tmp_path):
    mod = _gate()
    path = tmp_path / "empty.xml"
    path.write_text('<?xml version="1.0"?><testsuites></testsuites>', encoding="utf-8")
    rc = mod._summarise(path, 0)
    assert rc == 7, f"an empty report must not green, got {rc}"
