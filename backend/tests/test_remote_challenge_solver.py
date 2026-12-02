"""The remote n-challenge solver grant must not silently disappear.

THE DEFECT THIS PINS. ``remote_components`` is what lets yt-dlp download and
execute the n-challenge solver script, and without it every audio-only itag
(140/251) drops out of the format list, the transcription lane's
``bestaudio/best[vcodec=none][acodec!=none]`` falls through to muxed itag 18,
and a speech recogniser is handed h264 video. That is a silent, expensive
regression: no error, no warning, just ~5x the bytes per job.

The failure mode being guarded against is a REFACTOR, not a config mistake. A
future contributor tidying ``sanitize_ytdlp_opts`` can drop the option, or move
it into a caller that some other module does not use, and nothing fails until
a full 8,311-video lane has requeued itself. So these tests assert the
EFFECTIVE opts handed to a real ``yt_dlp.YoutubeDL`` at the guarded seam — not
that a module-level constant equals a literal. A constant test would keep
passing if the constant stopped being applied.

The security side is asserted too, because the same drop is also a
security-relevant silent change in the OTHER direction: the grant must be
revocable, and revoked means the key is explicitly emptied rather than
inherited from whatever a caller passed in.

Run from backend/: python -m pytest tests/test_remote_challenge_solver.py
"""
from __future__ import annotations

import pytest

from services import ytdlp_guard
from services.ytdlp_guard import (
    EJS_REMOTE_SOLVER_COMPONENTS,
    execute_remote_challenge_solver,
    sanitize_ytdlp_opts,
)

ENV = "VODRIP_YT_EXECUTE_REMOTE_CHALLENGE_SOLVER"


@pytest.fixture()
def solver_on(monkeypatch):
    monkeypatch.setenv(ENV, "1")
    monkeypatch.setattr(ytdlp_guard, "_EJS_STATE_REPORTED", False, raising=False)
    return True


@pytest.fixture()
def solver_off(monkeypatch):
    """The one documented revert: =0 restores no remote fetch, no remote exec."""
    monkeypatch.setenv(ENV, "0")
    monkeypatch.setattr(ytdlp_guard, "_EJS_STATE_REPORTED", False, raising=False)
    return False


@pytest.fixture()
def solver_default(monkeypatch):
    """Unset = ON since 2026-10-31 (see the knob's docstring for the measurement).

    The measured decision (AGENTS.md, "The knob"): with the solver OFF the CDN
    refuses both yt-dlp's muxed 360p URL and the anonymized InnerTube tier, so
    every preview click fell to the window-HLS remux (18.3 s to canplay on a
    98%-CPU box vs a 2 131 ms card arm with the solver ON). Deleting the env
    var is therefore NOT a revert - the OFF arm is `=0` (or false/no/off).
    """
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(ytdlp_guard, "_EJS_STATE_REPORTED", False, raising=False)
    return True


# --- the grant reaches the seam, enabled -------------------------------------

def test_enabled_grant_lands_in_sanitize_opts(solver_on):
    """sanitize_ytdlp_opts is the decision point; the option must be set there."""
    out = sanitize_ytdlp_opts({"extractor_args": {"youtube": {"fetch_pot": ["auto"]}}})
    assert "ejs:github" in out["remote_components"]
    assert out["remote_components"] == list(EJS_REMOTE_SOLVER_COMPONENTS)


@pytest.mark.parametrize(
    ("fixture_name", "expected"),
    [("solver_on", True), ("solver_default", True), ("solver_off", False)],
    ids=["explicit-on", "unset-is-on", "explicit-off"],
)
def test_both_arms_of_the_knob_land_in_sanitize_opts(request, fixture_name, expected):
    """THE SEAM SEES BOTH ARMS OF THE KNOB, explicitly.

    The earlier seam test only proved the enabled arm. That left the disable arm
    dependent on other tests, and the arm that matters for security ("can the
    operator actually turn it off?") was never asserted at the decision point.

    It also pins the default the code actually implements, not the one the
    stale comment claimed: `unset` is ON (the 2026-10-31 measured decision) and
    only `=0`/false/no/off reverts. Both arms are asserted here because the
    grant is a security decision in EITHER direction - silently granting remote
    code execution and silently blocking it are both silent regressions.

    The fixture is resolved through `request.getfixturevalue` so the arm is
    actually established (setenv/delenv + the once-flags reset) - naming it in
    the parametrize table alone would leave the OFF arm running against a
    process env the test never set, which is exactly how a "both arms" test
    ends up asserting ON three times.
    """
    request.getfixturevalue(fixture_name)
    assert execute_remote_challenge_solver() is expected, fixture_name
    out = sanitize_ytdlp_opts({})
    if expected:
        assert out["remote_components"] == list(
            EJS_REMOTE_SOLVER_COMPONENTS
        ), fixture_name
    else:
        # The knob is OFF, so the seam must EMPTY the key rather than inherit
        # it - a caller's own value must not survive into the effective opts.
        assert out["remote_components"] == [], fixture_name


def test_enabled_grant_survives_a_caller_that_omits_everything(solver_on):
    """The seam ADDS the grant. It is not inherited from an opt bag."""
    assert sanitize_ytdlp_opts({})["remote_components"] == \
        list(EJS_REMOTE_SOLVER_COMPONENTS)


def test_enabled_grant_is_what_yt_dlp_receives_at_the_seam(solver_on):
    """THE REAL ASSERTION: effective opts at the egress, not a constant.

    Drives ``guarded_youtube_dl`` and captures the dict the real
    ``yt_dlp.YoutubeDL`` is constructed with. If the option stops being
    applied anywhere between sanitize and the constructor, this fails — which
    a test that only read a module constant would not.
    """
    yt_dlp = pytest.importorskip("yt_dlp")
    seen: dict = {}

    class _Fake:
        def extract_info(self, url, download=False):
            return {}

    class _Recorder:
        def __init__(self, params):
            seen.update(params)

        def __enter__(self):
            return _Fake()

        def __exit__(self, *exc):
            return False

    real = yt_dlp.YoutubeDL
    try:
        yt_dlp.YoutubeDL = _Recorder
        with ytdlp_guard.guarded_youtube_dl({}):
            pass
    finally:
        yt_dlp.YoutubeDL = real

    assert "ejs:github" in (seen.get("remote_components") or ())


def test_channel_seam_gets_the_grant_too(solver_on):
    """The channel seam is a second egress; it must not be the un-governed one."""
    yt_dlp = pytest.importorskip("yt_dlp")
    seen: dict = {}

    class _Fake:
        def extract_info(self, url, download=False):
            return {}

    class _Recorder:
        def __init__(self, params):
            seen.update(params)

        def __enter__(self):
            return _Fake()

        def __exit__(self, *exc):
            return False

    real = yt_dlp.YoutubeDL
    try:
        yt_dlp.YoutubeDL = _Recorder
        with ytdlp_guard.guarded_youtube_dl_channel({}):
            pass
    finally:
        yt_dlp.YoutubeDL = real

    assert "ejs:github" in (seen.get("remote_components") or ())


# --- the grant is revocable --------------------------------------------------

def test_unset_means_the_grant_is_on(solver_default):
    """Unset = ON (measured decision, 2026-10-31), NOT deny-by-default.

    Without the solver, yt-dlp's muxed 360p URL carries no solved ``n=`` and
    the CDN answers 403 on it AND on the anonymized InnerTube tier, so every
    preview click dropped to the window-HLS remux: measured 18.3 s to canplay
    on a 98%-CPU box, against a 2 131 ms card arm with the solver ON. That
    measurement is why the default is ON - AGENTS.md records the decision and
    names it, and the knob's own docstring repeats it.

    The revert is ``=0``/false/no/off, and unsetting is NOT one any more: this
    test is what makes an accidental flip back to ``default=False`` fail
    instead of silently costing previews a remux per click.
    """
    assert execute_remote_challenge_solver() is True
    assert sanitize_ytdlp_opts({})["remote_components"] == list(
        EJS_REMOTE_SOLVER_COMPONENTS
    )


def test_turning_it_off_restores_the_previous_behaviour(solver_off):
    """ONE documented way to turn it off, and it actually reverts.

    Set to 0/false/no/off => the key is explicitly emptied, so the previous
    safe-but-blocked behaviour (no remote fetch, challenge unsolved) returns
    rather than depending on a caller's opts. This is the only OFF arm: unset
    stays ON (see test_unset_means_the_grant_is_on), so an operator who
    deletes the variable has NOT reverted anything.
    """
    for raw in ("0", "false", "no", "off", "OFF", " False "):
        import os

        os.environ[ENV] = raw
        try:
            assert execute_remote_challenge_solver() is False, raw
            assert sanitize_ytdlp_opts({})["remote_components"] == [], raw
        finally:
            os.environ.pop(ENV, None)


def test_a_caller_cannot_smuggle_the_grant_past_the_seam(solver_off):
    """Disabled means DISABLED, even if a caller passes the component in.

    Without this, the knob would be decorative: any call site could enable
    remote code execution while the process-wide setting reads "off", and the
    operator's one documented revert would not actually revert.
    """
    out = sanitize_ytdlp_opts({"remote_components": ["ejs:github", "ejs:npm"]})
    assert out["remote_components"] == []


# --- turning it off also stops USING an already-cached script ---------------

def test_disabling_purges_the_cached_solver_script(monkeypatch, tmp_path):
    """`remote_components=[]` alone does NOT turn the grant off.

    yt-dlp caches the downloaded solver at
    ``<cachedir>/challenge-solver/lib.json`` (ejs.py `_web_release_source` ->
    `ie.cache.store`), and `_cached_source` reads it WITHOUT consulting
    `remote_components`. So a box that solved the challenge once would keep
    EXECUTING the cached script with the knob at 0, and an operator told
    "set it to 0" would be told a falsehood.

    This was measured, not theorised: with the knob off but the cache
    populated, the format list still carried audio-only itags 140/251.
    """
    cachedir = tmp_path / "yt-dlp"
    lib = cachedir / "challenge-solver" / "lib.json"
    lib.parent.mkdir(parents=True)
    lib.write_text('{"yt-dlp_version": "x", "data": {}}', encoding="utf-8")
    assert lib.is_file()

    monkeypatch.setenv(ENV, "0")
    monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
    sanitize_ytdlp_opts({"cachedir": str(cachedir)})
    assert not lib.exists(), (
        "the cached solver script survived: the grant is unfetched but still "
        "executed, so 'set it to 0' does not actually turn it off"
    )


def test_disabling_purges_the_cached_CORE_script_too(monkeypatch, tmp_path):
    """Purging only `lib.json` leaves the grant half on.

    `_iter_script_sources` yields PYPACKAGE -> CACHE -> BUILTIN -> WEB, and
    `_web_release_source` (the only thing that consults `remote_components`)
    is what wrote BOTH `core.json` and `lib.json` — it runs per
    `script_type`. So a box that solved once, then had the knob set to 0,
    would keep loading and EXECUTING a cached remote `core.js` straight from
    the cache, ahead of the vendored copy, while the operator had been told
    the grant was fully off.

    This is the assertion the original purge could not have passed: it moved
    the target from a single file to a tuple, and this test fails against the
    single-file version.

    The behavioural symptom hides this — the vendored `lib` stubs are ~245-byte
    shims that require the npm package, so the n-challenge stays unsolved
    either way and the audio-only itags stay absent. Only reading the source
    order tells you the box is still executing remote JS.
    """
    cachedir = tmp_path / "yt-dlp"
    for name in ("core.json", "lib.json"):
        p = cachedir / "challenge-solver" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"yt-dlp_version": "x", "data": {}}', encoding="utf-8")

    monkeypatch.setenv(ENV, "0")
    monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
    sanitize_ytdlp_opts({"cachedir": str(cachedir)})

    for name in ("core.json", "lib.json"):
        assert not (cachedir / "challenge-solver" / name).exists(), (
            f"cached remote solver {name} survived: the grant is unfetched but "
            "still executed, so 'set it to 0' does not actually turn it off"
        )


def test_the_purge_file_list_matches_what_yt_dlp_actually_caches():
    """The purge list is pinned against the INSTALLED yt-dlp, not against a guess.

    `_web_release_source` caches by `ScriptType.value`, and `cache.py` appends
    `.json`. If a yt-dlp upgrade renames or adds a script type, this fails
    instead of silently leaving one behind — which is the failure this whole
    purge exists to prevent.
    """
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.extractor.youtube.jsc._builtin.ejs import ScriptType

    expected = {f"{t.value}.json" for t in ScriptType}
    assert set(ytdlp_guard._EJS_CACHED_SOLVER_FILES) == expected, (
        f"yt-dlp caches {sorted(expected)} for the challenge solver, but the "
        f"revoke path only removes {sorted(ytdlp_guard._EJS_CACHED_SOLVER_FILES)}"
    )
    # And the section name is the one yt-dlp itself uses.
    from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP

    assert EJSBaseJCP._CACHE_SECTION == "challenge-solver"


def test_disabling_leaves_unrelated_cache_files_alone(monkeypatch, tmp_path):
    """The purge must remove ONE known file, not the cache dir.

    yt-dlp's cache also holds the po_token (`youtube-sigfuncs`, player
    caches). Deleting those would silently break authentication — a much worse
    outcome than a stale solver script.
    """
    cachedir = tmp_path / "yt-dlp"
    solver = cachedir / "challenge-solver" / "lib.json"
    sigfuncs = cachedir / "youtube-sigfuncs" / "8ab5c328-main-102.json"
    pot = cachedir / "pot" / "player.json"
    for p in (solver, sigfuncs, pot):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}", encoding="utf-8")

    monkeypatch.setenv(ENV, "0")
    monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
    sanitize_ytdlp_opts({"cachedir": str(cachedir)})

    assert not solver.exists()
    assert sigfuncs.exists(), "the purge deleted a po_token cache file"
    assert pot.exists(), "the purge deleted a POT cache file"


def test_purge_never_raises_on_a_missing_or_unwritable_cache(monkeypatch, tmp_path, caplog):
    """A cache problem must not break yt-dlp — it is logged and the run goes on.

    "Never raises" is satisfied by a purge that quietly does nothing at all, so
    both failure shapes are pinned to their documented outcome: the caller still
    gets the guard's answer back with the grant emptied, a missing cache dir is
    NOT created by the purge, and an unremovable solver script survives intact
    with the reason on the log instead of an exception in the extractor.
    """
    import logging
    import os

    caplog.set_level(logging.WARNING, logger=ytdlp_guard.logger.name)
    monkeypatch.setenv(ENV, "0")

    def _guard_warnings():
        return [
            r.getMessage()
            for r in caplog.records
            if r.name == ytdlp_guard.logger.name and r.levelno >= logging.WARNING
        ]

    # 1. A path that does not exist (here or anywhere below it).
    missing = tmp_path / "nope" / "deeper"
    monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
    out = sanitize_ytdlp_opts({"cachedir": str(missing)})
    assert out["remote_components"] == [], "the disabled grant was not cleared"
    assert not missing.exists(), "the purge created a cache dir as a side effect"
    assert _guard_warnings() == [], (
        f"a missing cache dir is the normal case, not a warning: {_guard_warnings()}"
    )

    # 2. A cache dir that EXISTS and holds the solver script, but the script
    #    cannot be removed. Windows refuses `unlink` of a read-only FILE
    #    (WinError 5); POSIX refuses it when the DIRECTORY is not writable —
    #    both are set, so one code path is an unremovable script on either OS.
    cachedir = tmp_path / "yt-dlp"
    solver_dir = cachedir / "challenge-solver"
    stuck = solver_dir / "lib.json"
    solver_dir.mkdir(parents=True)
    stuck.write_text("{}", encoding="utf-8")
    os.chmod(stuck, 0o444)
    os.chmod(solver_dir, 0o555)
    try:
        caplog.clear()
        monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
        out = sanitize_ytdlp_opts({"cachedir": str(cachedir)})
        assert out["remote_components"] == []
        assert stuck.is_file(), "the arm needs the file to survive for it to mean anything"
        assert stuck.read_text(encoding="utf-8") == "{}"
        assert any("could not purge cached solver script" in m for m in _guard_warnings()), (
            "a purge that failed said nothing, so 'off means off' is unfalsifiable: "
            f"{_guard_warnings()}"
        )
    finally:
        os.chmod(solver_dir, 0o777)
        os.chmod(stuck, 0o666)

    # 3. Control: the same call DOES remove that file once it is writable, so
    #    "the file survived" above is the permission, not a purge that never runs.
    monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
    # `core.json` must not exist for the loop to reach `lib.json` on both OSes;
    # the loop breaks at the first failure, and the control needs a clean pass.
    sanitize_ytdlp_opts({"cachedir": str(cachedir)})
    assert not stuck.exists(), "the purge did not remove a writable solver script"
    assert solver_dir.is_dir(), "the purge removed the cache directory, not just the script"


def test_enabling_does_not_purge_the_cache(monkeypatch, tmp_path):
    """The purge is a REVERT action; enabling must not delete a warm cache."""
    cachedir = tmp_path / "yt-dlp"
    lib = cachedir / "challenge-solver" / "lib.json"
    lib.parent.mkdir(parents=True)
    lib.write_text("{}", encoding="utf-8")

    monkeypatch.setenv(ENV, "1")
    monkeypatch.setattr(ytdlp_guard, "_EJS_PURGE_DONE", False, raising=False)
    out = sanitize_ytdlp_opts({"cachedir": str(cachedir)})
    assert out["remote_components"] == list(EJS_REMOTE_SOLVER_COMPONENTS)
    assert lib.exists(), "enabling the solver deleted the cached script"


# --- the knob is legible and pinned -----------------------------------------

def test_knob_name_states_that_it_executes_remote_code():
    """The env var name must read as what it does, not as an opaque flag.

    A name like VODRIP_YTDLP_OPT_7 gives an operator no way to know they just
    granted remote code execution, so this is a real safety property, not
    cosmetics.
    """
    assert "EXECUTE" in ENV
    assert "REMOTE" in ENV


def test_only_the_pinned_github_source_is_granted(solver_on):
    """One source, one grant.

    ``ejs:npm`` would fetch npm packages at solve time — a SECOND remote source
    with a different trust and supply chain. The grant must not widen silently.
    """
    granted = set(sanitize_ytdlp_opts({})["remote_components"])
    assert granted == set(EJS_REMOTE_SOLVER_COMPONENTS)
    assert "ejs:npm" not in granted


def test_pinned_version_and_hash_are_readable_from_the_installed_ytdlp():
    """'What code ran' must be answerable after the fact.

    The version tag and the sha3-512 that gates the download both come from the
    INSTALLED yt-dlp's vendored manifest — not from us — so the audit trail is
    the package's, not this file's.
    """
    manifest = ytdlp_guard._ejs_vendor_manifest()
    assert manifest.get("version"), "installed yt-dlp exposes no EJS version"
    assert len(manifest.get("lib_min_hash", "")) == 128, (
        "expected a sha3-512 hex digest for yt.solver.lib.min.js"
    )
