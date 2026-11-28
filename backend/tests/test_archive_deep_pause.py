"""Deep search pause/resume — park-loop + poll-flag tests.

Pause is a `paused: threading.Event()` on the job (status stays 'running',
so dedupe/running-cap/prune need zero changes); the poll snapshot gains a
single `paused: bool` key. Every existing field stays byte-identical — old
FE builds must not break.

The fetch/enumeration seams (routers.archive._deep_fetch_transcript /
_deep_enumerate) are monkeypatched — no network, no real 1.5s pace.

Run from backend/:
python -m pytest tests/test_archive_deep_pause.py \
    tests/test_archive_deep_search.py tests/test_archive_search_kind_filter.py
"""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from routers import archive


def _video(vid: str, created: str, title: str = "t", content_kind: str = "short") -> dict:
    return {
        "id": vid,
        "title": title,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "created_at": created,
        "channel": "deepchan",
        "content_kind": content_kind,
        "duration": 60,
        "duration_string": "1:00",
        "views": 10,
        "thumbnail_url": None,
    }


def _payload(vid: str, lines: list[tuple[float, str]]) -> dict:
    return {
        "url": f"https://www.youtube.com/watch?v={vid}",
        "lang": "pt",
        "source": "auto",
        "has_subtitles": True,
        "rows": [{"offset_sec": s, "text": t} for s, t in lines],
    }


@pytest.fixture()
def fast_pace(monkeypatch):
    """No 1.5s pacing in tests — the gate itself is covered by reading code."""
    monkeypatch.setattr(archive, "_DEEP_MIN_GAP_S", 0.0)


@pytest.fixture(autouse=True)
def isolate_deep_jobs():
    """Deep jobs are module-global (dedupe + running cap read them); clear
    the table around each test so one test's sweep can't join/409 another's."""
    with archive._deep_jobs_lock:
        archive._deep_jobs.clear()
    yield
    with archive._deep_jobs_lock:
        for j in archive._deep_jobs.values():
            j["cancel"].set()
        archive._deep_jobs.clear()


@pytest.fixture()
def sole_resume_anchor():
    """The deep_jobs TABLE is module-global in a way the in-memory dict above
    is not: it lives in the conftest SESSION scratch DB (this module sets no
    scratch DB of its own) and nothing wipes it between tests. A crashed sweep
    another file left behind is therefore still 'running' here — and that is
    the exact production condition this module is about.

    _deep_start_db picks the NEWEST 'running' row for (handle_norm, query) as
    the resume anchor and finalizes every OTHER one (archive.py:2394-2407).
    That is the contract, but it makes the anchor the newest row rather than
    this test's own, so a foreign crash with a later updated_at silently
    demotes the row the test means to assert on. Drop the 'running' rows for
    THIS test's own (handle_norm, query) so the row set under test is exactly
    the rows it seeds. Scoped on purpose: other handles/queries and the
    terminal history are none of these tests' business.

    Symmetric teardown: a test that leaves its anchor 'running' would hand the
    next deepchan/cesar sweep a resume cursor it never asked for — the exact
    leak this fixture exists to stop, in the other direction. test_archive_
    deep_f4.py's resume test asserts resume_cursor == 2, and pytest runs
    explicitly-listed files in the order given, so a leaked row there reads
    back as some other test's cursor.
    """
    from services import archive_db

    def _drop() -> None:
        archive._ensure_deep_jobs_table()
        archive_db.execute(
            "DELETE FROM deep_jobs WHERE kind='deep' AND handle_norm=? AND query=? "
            "AND status='running'",
            (archive._deep_handle_norm("deepchan"), "cesar"),
        )

    _drop()
    yield archive._deep_handle_norm("deepchan")
    _drop()


def _start(monkeypatch, videos, fetcher) -> str:
    """Patch seams, start the job, return the id WITHOUT waiting for settle."""
    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)
    return asyncio.run(
        archive.archive_search_deep_start(
            archive.DeepSearchRequest(channel="deepchan", query="cesar")
        )
    )["job_id"]


def _poll(job_id: str) -> dict:
    return asyncio.run(archive.archive_search_deep_status(job_id))


def _wait_running_poll(job_id: str, want_scanned: int, timeout_s: float = 10.0) -> dict:
    """Wait until scanned reaches `want_scanned` while still running."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = _poll(job_id)
        if snap["status"] == "running" and snap["scanned"] >= want_scanned:
            return snap
        time.sleep(0.01)
    snap = _poll(job_id)
    raise AssertionError(
        f"job never reached scanned={want_scanned} while running: {snap['status']}/{snap['scanned']}"
    )


def _wait_terminal(job_id: str, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = _poll(job_id)
        if snap["status"] != "running":
            return snap
        time.sleep(0.01)
    raise AssertionError("deep job did not settle in time")


def _wait_paused_flag(job_id: str, timeout_s: float = 5.0) -> dict:
    """Poll the job's own poll flag until the pause is observable."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = _poll(job_id)
        if snap["paused"] is True:
            return snap
        time.sleep(0.02)
    snap = _poll(job_id)
    raise AssertionError(
        f"pause never became observable within {timeout_s}s: "
        f"{snap['status']}/paused={snap['paused']}"
    )


def _wait_pause_settled(job_id: str, timeout_s: float = 5.0) -> dict:
    """Wait for in-flight fetches to land, then for scanned to hold still.

    'Hold still' is the condition the test means by 'pause settled': a
    changing counter here means workers are still running after the flag.
    """
    deadline = time.monotonic() + timeout_s
    first_scanned = None
    first_at = 0.0
    while time.monotonic() < deadline:
        snap = _poll(job_id)
        if snap["paused"] is True and snap["results"]:
            if first_scanned is None or snap["scanned"] != first_scanned:
                # An in-flight fetch can still land after the flag: re-anchor
                # on the new value instead of waiting for a stale one forever.
                first_scanned, first_at = snap["scanned"], time.monotonic()
            elif time.monotonic() - first_at >= 0.3:
                return snap
        time.sleep(0.02)
    snap = _poll(job_id)
    raise AssertionError(
        f"paused job never settled within {timeout_s}s: "
        f"scanned={snap['scanned']} (first={first_scanned}) "
        f"results={len(snap['results'])}"
    )


def _assert_scanned_frozen(
    job_id: str, expected: int, window_s: float = 0.8
) -> None:
    """Watch the paused job for `window_s`; fail on the FIRST counter move.

    A fixed sleep followed by one comparison can miss a worker that advances
    and then parks; this watches the observable counter for the whole window.
    """
    deadline = time.monotonic() + window_s
    while time.monotonic() < deadline:
        snap = _poll(job_id)
        assert snap["paused"] is True, "job unpaused while freeze was asserted"
        assert snap["scanned"] == expected, (
            f"pause leaked progress: scanned {expected} -> {snap['scanned']}")
        time.sleep(0.02)


def _videos(prefix: str, n: int, **kwargs) -> list[dict]:
    return [
        _video(f"{prefix}{i}", f"2024-04-{(i % 28) + 1:02d}T00:00:00+00:00", **kwargs)
        for i in range(n)
    ]


def _cesar_fetch(calls: list[str], delay: float = 0.01):
    def fetcher(vid: str) -> dict:
        calls.append(vid)
        time.sleep(delay)
        return _payload(vid, [(0.0, f"dar a cesar o que é de {vid}")])

    return fetcher


def test_pause_freezes_scanned_and_resume_continues(monkeypatch, fast_pace):
    """(a)+(b)+(d): pause parks the workers (scanned stops advancing, poll
    shows paused=True, status stays 'running'); resume lets the sweep finish."""
    videos = _videos("pa", 30, content_kind="short")
    calls: list[str] = []
    job_id = _start(monkeypatch, videos, _cesar_fetch(calls))

    _wait_running_poll(job_id, want_scanned=4)
    fresh = _poll(job_id)
    assert fresh["paused"] is False, "a running job starts unpaused"

    assert archive.archive_search_deep_pause(job_id) == {"ok": True}
    # Wait for the two in-flight fetches to land and scanned to hold still,
    # watching the job's own poll snapshot instead of guessing a settle delay.
    frozen = _wait_pause_settled(job_id)
    assert frozen["status"] == "running", "pause must NOT flip the status"
    assert frozen["paused"] is True
    assert frozen["scanned"] > 0
    assert frozen["total"] == 30, "progress counters stay poll-visible while paused"
    # Poll while paused keeps serving the accumulated partials.
    assert len(frozen["results"]) > 0, "partial hits must be poll-visible while paused"

    # Watch for a full window; a worker that advances and re-parks is caught.
    _assert_scanned_frozen(job_id, frozen["scanned"])
    again = _poll(job_id)
    assert again["scanned"] == frozen["scanned"], "pause must freeze scanned progress"

    assert archive.archive_search_deep_resume(job_id) == {"ok": True}
    final = _wait_terminal(job_id)
    assert final["status"] == "done"
    assert final["paused"] is False
    assert final["scanned"] == 30
    assert len(calls) == 30, "every video still fetched exactly once after resume"


def test_cancel_while_paused_terminates_as_cancelled_unpaused(monkeypatch, fast_pace):
    """(c) + L1: the park loop re-checks cancel — a paused sweep is
    cancellable — and the terminal poll serves status cancelled with
    paused FALSE (no stale paused=true on the terminal job)."""
    videos = _videos("cp", 30, content_kind="short")
    calls: list[str] = []
    job_id = _start(monkeypatch, videos, _cesar_fetch(calls))

    _wait_running_poll(job_id, want_scanned=2)
    assert archive.archive_search_deep_pause(job_id) == {"ok": True}
    assert _wait_paused_flag(job_id)["paused"] is True

    assert archive.archive_search_deep_cancel(job_id) == {"ok": True}
    final = _wait_terminal(job_id)
    assert final["status"] == "cancelled"
    assert final["paused"] is False, "terminal jobs must not serve stale paused=true"
    # Cancel must have won over the park: queued-but-unstarted videos never
    # entered the fetcher after the cancel landed.
    assert len(calls) < 30


def test_the_pause_resume_cancel_handlers_are_synchronous_on_purpose():
    """A sync `def` here is the fix, not an oversight — so pin it.

    All three bodies take `_deep_jobs_lock` and touch job dicts. As `async def`
    they ran that on the event loop; `570494e` ("a blocking sqlite call on the
    asyncio loop") converted them, and FastAPI runs a sync handler in its
    threadpool instead. Turning one back into `async def` re-introduces the
    freeze this is here to prevent — and the tests below would have to
    `asyncio.run(...)` again, which is exactly the drift that left seven of
    these failing.
    """
    import inspect

    for fn in (
        archive.archive_search_deep_pause,
        archive.archive_search_deep_resume,
        archive.archive_search_deep_cancel,
    ):
        assert not inspect.iscoroutinefunction(fn), (
            f"{fn.__name__} is async again: it holds _deep_jobs_lock, so an async "
            "handler runs that lock on the event loop. Keep it a sync def."
        )


def test_pause_resume_404_unknown_job():
    """404 for unknown job ids on both endpoints."""
    for endpoint in (archive.archive_search_deep_pause, archive.archive_search_deep_resume):
        with pytest.raises(Exception) as exc:
            endpoint("nope")
        assert exc.value.status_code == 404


def test_pause_resume_409_on_finished_job(monkeypatch, fast_pace):
    """A done job answers pause/resume with 409 + an honest detail."""
    videos = _videos("t9", 2, content_kind="short")
    calls: list[str] = []
    job_id = _start(monkeypatch, videos, _cesar_fetch(calls))
    final = _wait_terminal(job_id)
    assert final["status"] == "done"
    for endpoint in (archive.archive_search_deep_pause, archive.archive_search_deep_resume):
        with pytest.raises(Exception) as exc:
            endpoint(job_id)
        assert exc.value.status_code == 409
        assert "done" in str(exc.value.detail)


def test_result_dict_carries_video_kind_when_known_and_omits_when_unknown(
    monkeypatch, fast_pace
):
    """The contract addition: deep hits ship video_kind in the SAME
    vocabulary the unified search ships (content_kind 'video' -> 'vod',
    same map as _deep_seed_video_rows) so the FE kind chips compose;
    when unknown the key is omitted (never guessed). Cached (Pass 1)
    and fetched (Pass 2) hits both spell it."""
    from services import archive_db

    cached = _video("vkc", "2024-05-02T00:00:00+00:00", "cached hit", content_kind="video")
    fetched = _video("vkf", "2024-05-01T00:00:00+00:00", "fetched hit", content_kind="short")
    unknown = _video("vku", "2024-05-03T00:00:00+00:00", "mystery hit")
    del unknown["content_kind"]
    videos = [cached, fetched, unknown]
    # Pre-warm the transcript cache for the Pass 1 video.
    archive_db.insert_transcript("youtube", "vkc", [{
        "seg_idx": 0, "start_sec": 0.0, "end_sec": 1.0,
        "text": "dar a cesar o que é de cesar (cache)",
    }])
    calls: list[str] = []
    job_id = _start(monkeypatch, videos, _cesar_fetch(calls))
    final = _wait_terminal(job_id)
    assert final["status"] == "done"
    by_id = {r["id"]: r for r in final["results"]}
    assert by_id["vkc"]["video_kind"] == "vod", "Pass 1 upload hit maps video->vod"
    assert calls == ["vkf", "vku"], "cached video must not be fetched"
    assert by_id["vkf"]["video_kind"] == "short", "Pass 2 hit carries the tab kind"
    assert "video_kind" not in by_id["vku"], "unknown kind must omit the key"


def test_stale_running_rows_finalized_and_live_job_joins_before_db(
    monkeypatch, fast_pace, sole_resume_anchor
):
    """FIX-5: a crashed sweep leaves a permanent status='running' deep_jobs
    row that would otherwise be resurrected forever. When a fresh sweep
    starts (resuming from the newest such row R), every OTHER stale running
    row for the same channel+query MUST be finalized to 'interrupted' (its
    scan prefix is duplicated, not independently resumed). A second POST for
    a LIVE in-process sweep joins BEFORE the DB resume lookup, so the join
    path never re-reads (let alone re-finalizes) the persisted rows."""
    from services import archive_db

    videos = [_video("f1", "2024-01-02T00:00:00+00:00", content_kind="short"),
              _video("f2", "2024-01-01T00:00:00+00:00", content_kind="short")]
    calls: list[str] = []
    gate = threading.Event()      # test -> sweep: let the parked fetch finish
    in_flight = threading.Event()  # sweep -> test: the sweep is provably live

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        if vid == "f1":
            # Park the sweep here so it is provably STILL LIVE when the join
            # POST below runs. Without this the sweep can finish in
            # milliseconds (fast_pace sets the gap to 0 and both videos are
            # tiny), the in-process job is already terminal, and the join
            # correctly returns a NEW job_id — a race, not a product defect.
            # gate.wait() is bounded so a failed assertion can never leave the
            # sweep thread parked forever.
            in_flight.set()
            gate.wait(10.0)
        return _payload(vid, [(0.0, f"dar a cesar o que é de {vid}")])

    ts_resume = "2026-01-02T00:00:00+00:00"  # newest -> the resume source
    ts_older = "2026-01-01T00:00:00+00:00"
    norm = sole_resume_anchor
    # Two stale crashed-sweep rows for deepchan/cesar: xstale2 is the NEWEST
    # ('running', cursor=2) and becomes the resume source; xbrother is an
    # older sibling crash that a correct sweep must finalize as interrupted.
    archive_db.execute(
        "INSERT INTO deep_jobs (id, kind, handle, handle_norm, query, status, "
        "scanned, total, cursor, truncated, no_transcript, error, started_at, updated_at) "
        "VALUES ('xstale2', 'deep', 'deepchan', ?, 'cesar', 'running', 2, 4, 2, 0, 0, NULL, ?, ?)",
        (norm, ts_resume, ts_resume),
    )
    archive_db.execute(
        "INSERT INTO deep_jobs (id, kind, handle, handle_norm, query, status, "
        "scanned, total, cursor, truncated, no_transcript, error, started_at, updated_at) "
        "VALUES ('xbrother', 'deep', 'deepchan', ?, 'cesar', 'running', 1, 4, 1, 0, 0, NULL, ?, ?)",
        (norm, ts_older, ts_older),
    )

    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)
    job_id = _start(monkeypatch, videos, fetcher)

    # The sweep must be mid-flight (parked in the fetcher) before anything
    # below claims the job is LIVE. Bounded so a regression surfaces as this
    # assertion, not as a 10s stall inside the join POST.
    assert in_flight.wait(10.0), (
        "the sweep never reached the fetcher — the join assertions below would "
        "be testing a job that is already terminal"
    )

    # Start happening: the sibling must already have been finalized by the
    # resume-finalize in _deep_start_db (xstale is the resume source, so it
    # stays 'running' until the live sweep re-persists/replaces it).
    def row_status(row_id: str) -> str:
        rows = archive_db.query("SELECT status FROM deep_jobs WHERE id=?", (row_id,))
        return rows[0]["status"] if rows else None

    assert row_status("xbrother") == "interrupted", (
        "a non-resume sibling 'running' row must be finalized to interrupted"
    )
    assert row_status("xstale2") in ("running", None), (
        "resume-source row is the anchor until the live sweep writes its own"
    )

    # Join-before-lookup: while the sweep is LIVE in-process, a duplicate
    # POST for the same handle must JOIN and NOT re-finalize/restart. The
    # join path never even reads the DB (in-memory only).
    def boom(norm2, query2):
        raise AssertionError("join path must NOT hit _deep_start_db (DB lookup)")
    monkeypatch.setattr(archive, "_deep_start_db", boom)
    joined_id = asyncio.run(
        archive.archive_search_deep_start(
            archive.DeepSearchRequest(channel="deepchan", query="cesar")
        )
    )
    assert joined_id["job_id"] == job_id, "live in-process sweep must join"
    assert joined_id.get("joined") is True

    gate.set()  # release the parked fetch so the sweep can reach terminal
    final = _wait_terminal(job_id)
    assert final["status"] == "done"
    assert sorted(calls) == ["f1", "f2"]


def test_stale_finalize_holds_when_a_newer_crashed_row_is_already_present(
    monkeypatch, fast_pace, sole_resume_anchor
):
    """The same FIX-5 contract with the table ALREADY polluted — the shape a
    crashed backend leaves behind, and the one that used to make the sibling
    assertion above read someone else's crash.

    deep_jobs is the conftest session scratch DB, so a stale 'running' row
    from any earlier file is a real hazard here — the fixture clears those at
    setup, and this test then recreates the shape deterministically: one
    crashed row NEWER than two older siblings. The contract is about the
    NEWEST running row, not about any particular row this file seeded: the
    newest is the resume anchor and every OTHER running sibling for the same
    channel+query is finalized to 'interrupted'. That is asserted here by
    naming the rows, so this test is immune to whatever else the table holds —
    and it fails if the finalize logic ever stops finalizing.

    sole_resume_anchor is requested for its TEARDOWN, not its setup: this test
    deliberately leaves a fresh 'running' row behind (that IS the condition
    under test), and deep_jobs is session-global. Handing the next
    deepchan/cesar sweep a cursor it never asked for is the same leak in the
    other direction — the fixture's own docstring, and the reason
    test_deep_restart_resumes_from_persisted_cursor in the sibling f4 file
    reads a cursor of 5 instead of its seeded 2 when this file runs first.
    """
    from services import archive_db

    videos = [_video("g1", "2024-02-02T00:00:00+00:00", content_kind="short"),
              _video("g2", "2024-02-01T00:00:00+00:00", content_kind="short")]
    calls: list[str] = []

    def fetcher(vid: str) -> dict:
        calls.append(vid)
        return _payload(vid, [(0.0, f"dar a cesar o que é de {vid}")])

    norm = archive._deep_handle_norm("deepchan")
    archive._ensure_deep_jobs_table()
    # xcrashed is the newest crash (a later wall clock than the two below) and
    # is therefore the resume anchor; the two older siblings must be finalized.
    for row_id, ts in (
        ("gcrashed", "2026-10-03T18:00:00+00:00"),
        ("gold1", "2026-01-02T00:00:00+00:00"),
        ("gold2", "2026-01-01T00:00:00+00:00"),
    ):
        archive_db.execute(
            "INSERT INTO deep_jobs (id, kind, handle, handle_norm, query, status, "
            "scanned, total, cursor, truncated, no_transcript, error, started_at, updated_at) "
            "VALUES (?, 'deep', 'deepchan', ?, 'cesar', 'running', 5, 20, 5, 0, 0, NULL, ?, ?)",
            (row_id, norm, ts, ts),
        )

    monkeypatch.setattr(archive, "_deep_enumerate", lambda handle: (videos, False, len(videos)))
    monkeypatch.setattr(archive, "_deep_fetch_transcript", fetcher)
    job_id = _start(monkeypatch, videos, fetcher)

    def row_status(row_id: str) -> str:
        rows = archive_db.query("SELECT status FROM deep_jobs WHERE id=?", (row_id,))
        return rows[0]["status"] if rows else None

    assert row_status("gold1") == "interrupted", "older sibling must be finalized"
    assert row_status("gold2") == "interrupted", "older sibling must be finalized"
    assert row_status("gcrashed") in ("running", None), (
        "the NEWEST running row is the resume anchor, whoever inserted it"
    )
    final = _wait_terminal(job_id)
    assert final["status"] == "done"


def _seed_job(row_id: str, kind: str, handle_norm: str, status: str = "running") -> None:
    from services import archive_db

    archive._ensure_deep_jobs_table()
    archive_db.execute(
        "INSERT INTO deep_jobs (id, kind, handle, handle_norm, query, status, "
        "scanned, total, cursor, truncated, no_transcript, error, started_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'cesar', ?, 489, 839, 489, 1, 1, NULL, "
        "'2026-11-09T10:03:00+00:00', '2026-11-09T10:03:00+00:00')",
        (row_id, kind, handle_norm, handle_norm, status),
    )


def _job_status(row_id: str):
    from services import archive_db

    rows = archive_db.query("SELECT status FROM deep_jobs WHERE id=?", (row_id,))
    return rows[0]["status"] if rows else None


@pytest.fixture()
def orphan_rows():
    """Rows seeded here must not leak into the resume-anchor logic of other
    files (deep_jobs is the session scratch DB). They use their own handles,
    and are deleted on the way out."""
    from services import archive_db

    ids = ("orphan-sweep", "caption-livechan")
    for row_id in ids:
        archive_db.execute("DELETE FROM deep_jobs WHERE id=?", (row_id,))
    yield
    for row_id in ids:
        archive_db.execute("DELETE FROM deep_jobs WHERE id=?", (row_id,))


def test_status_reports_an_orphaned_sweep_as_interrupted_and_cancel_clears_it(orphan_rows):
    """MEASURED 2026-11-09: a `--reload` mid-sweep left a row at
    scanned=489/839 'running'. The status endpoint echoed `running` with
    `results: []` forever and /cancel answered 404, because both only looked
    in the in-process _deep_jobs dict.

    A 'running' row with no in-memory entry has no thread behind it: the
    sweep writes 'running' only from the thread that owns that entry, and
    _deep_prune_locked never evicts a running job. So the endpoint must say
    'interrupted' (keeping the real counters) and cancel must clear it."""
    _seed_job("orphan-sweep", "deep", "orphanchan")
    with archive._deep_jobs_lock:
        assert "orphan-sweep" not in archive._deep_jobs

    snap = asyncio.run(archive.archive_search_deep_status("orphan-sweep"))
    assert snap["status"] == "interrupted", "an orphan must not keep reporting 'running'"
    assert snap["scanned"] == 489 and snap["total"] == 839, "counters are the run's truth"
    assert snap["resumed"] is True, "a DB-recovered job is still resumable"

    assert archive.archive_search_deep_cancel("orphan-sweep") == {"ok": True}, (
        "the UI shows the job, so cancel must not 404"
    )
    assert _job_status("orphan-sweep") == "interrupted"

    # pause/resume have nothing to act on, but must say WHY (409), not 404.
    for endpoint in (archive.archive_search_deep_pause, archive.archive_search_deep_resume):
        with pytest.raises(Exception) as exc:
            endpoint("orphan-sweep")
        assert exc.value.status_code == 409
        assert "not running in this process" in str(exc.value.detail)


def test_a_live_caption_cursor_is_not_reported_or_flipped_as_a_deep_job(orphan_rows):
    """deep_jobs also holds the channel caption-ingest cursors
    (kind='caption', 16 rows on the live archive). Their status='running' is
    owned by a pump thread, not by _deep_jobs — so a poll for one must 404
    and MUST NOT flip a live cursor to 'interrupted'."""
    _seed_job("caption-livechan", "caption", "livechan")

    for call in (
        lambda: asyncio.run(archive.archive_search_deep_status("caption-livechan")),
        lambda: archive.archive_search_deep_cancel("caption-livechan"),
    ):
        with pytest.raises(Exception) as exc:
            call()
        assert exc.value.status_code == 404, "a caption cursor is not a deep search job"
    assert _job_status("caption-livechan") == "running", (
        "the caption pump's cursor must survive a stray deep-search poll"
    )
