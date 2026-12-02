"""The recorded Kick media ladder is a first-class offline replay arm."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "harness" / "twins"))

import replay  # noqa: E402


def _write_synthetic_kick(root: Path, **manifest_changes: object) -> bytes:
    body = b"recorded Kick media bytes"
    kick = root / "kick"
    kick.mkdir(parents=True)
    (kick / "seg0.bin").write_bytes(body)
    doc = {
        "schema": "vodrip.twin/v1",
        "twin": "kick",
        "recorded_at": "2026-11-26T21:16:30Z",
        "recorder": "py -3 harness/twins/media.py record kick",
        "files": [{
            "name": "seg0.bin",
            "kind": "media",
            "route": "/t/synthetic",
            "method": "GET",
            "status": 200,
            "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
        }],
    }
    doc.update(manifest_changes)
    (kick / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")
    return body


def test_verify_kick_replays_real_recorded_media_without_external_network(capsys):
    rc = replay.cmd_verify(["kick"])

    report = json.loads(capsys.readouterr().out)
    assert rc == 0, report
    assert report["verdict"] == "PASS"
    assert set(report["network_hosts"]) <= {"127.0.0.1", "::1", "localhost"}
    arm = report["twins"][0]
    assert arm["twin"] == "kick"
    assert arm["schema"] == "vodrip.twin/v1"
    assert arm["recorder"] == "py -3 harness/twins/media.py record kick"
    assert arm["replayed"]["segments_parsed"] >= 2
    assert len(arm["replayed"]["fetched"]) == 2


def test_verify_kick_refuses_absent_fixture_with_twin_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "TWINS", tmp_path)

    # The TwinMiss message names the missing manifest, not a cross-drive
    # relative path — `Twin.__init__` formats it against ROOT, which is
    # meaningless when the twin dir was relocated to a scratch drive.
    try:
        replay.verify_kick()
    except replay.TwinMiss as exc:
        assert f"twin {('kick')!r}" in str(exc)
        assert "manifest.json" in str(exc)
    else:
        pytest.fail("verify_kick() accepted a twin dir with no manifest.json")


@pytest.mark.parametrize("field,bad_value", [
    ("schema", "vodrip.twin/v2"),
    ("recorder", "py -3 harness/twins/replay.py record kick"),
])
def test_verify_kick_rejects_manifest_contract_drift(
        tmp_path, monkeypatch, field, bad_value):
    _write_synthetic_kick(tmp_path, **{field: bad_value})
    monkeypatch.setattr(replay, "TWINS", tmp_path)

    with pytest.raises(AssertionError, match=field):
        replay.verify_kick()


def test_verify_kick_rejects_corrupt_recorded_body(tmp_path, monkeypatch):
    body = _write_synthetic_kick(tmp_path)
    (tmp_path / "kick" / "seg0.bin").write_bytes(body + b" tampered")
    monkeypatch.setattr(replay, "TWINS", tmp_path)

    with pytest.raises(replay.TwinMiss, match="seg0.bin does not match its manifest"):
        replay.verify_kick()
