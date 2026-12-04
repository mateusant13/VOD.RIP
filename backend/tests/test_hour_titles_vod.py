"""Explicit-VOD hourly title packets use bounded archive reads and fake LFM."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from routers import gallery  # noqa: E402
from services import hour_titles  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_hour_title_cache():
    hour_titles.clear_cache()
    yield
    hour_titles.clear_cache()


class _Response:
    status_code = 200

    def __init__(self, content):
        self.content = content

    def json(self):
        return {"choices": [{"message": {"content": self.content}}]}


class _GroundedTitles:
    def __init__(self):
        self.payloads = []

    def __call__(self, api_key, payload):
        self.payloads.append(payload)
        prompt = payload["messages"][-1]["content"]
        if "Hour 2\n" in prompt:
            return _Response("A porta abriu e o chat reagiu")
        if "amaldiçoada" in prompt:
            return _Response("A faca amaldiçoada aparece no altar")
        if "voltou" in prompt:
            return _Response("A faca voltou e assustou o chat")
        return _Response("A faca apareceu e o chat confirmou")


def _present(model_dir=None):
    return hour_titles.ModelAvailability(True, Path(str(model_dir or "fake-model")))


def _fake_query(metadata, rows_by_table):
    calls = []

    def query(sql, params):
        calls.append((sql, params))
        if "FROM videos WHERE" in sql:
            return [metadata] if metadata is not None else []
        table = "transcripts" if "FROM transcripts " in sql else "messages"
        found = []
        rows = rows_by_table.get(table, [])
        for index in range(0, len(params), 4):
            low, high = float(params[index + 2]), float(params[index + 3])
            bucket = sorted([
                row for row in rows if low <= row["offset_sec"] < high
            ], key=lambda row: (row["offset_sec"], row["id"]))[:1]
            found.extend(bucket)
        return sorted(found, key=lambda row: (row["offset_sec"], row["id"]))

    return query, calls


def _multi_vod_query(metadata_by_ref, rows_by_ref):
    calls = []

    def query(sql, params):
        calls.append((sql, params))
        if "FROM videos WHERE" in sql:
            return [metadata_by_ref[tuple(params)]] if tuple(params) in metadata_by_ref else []
        table = "transcripts" if "FROM transcripts " in sql else "messages"
        ref = (str(params[0]), str(params[1]))
        rows = rows_by_ref.get((table, *ref), [])
        windows = [
            (float(params[index + 2]), float(params[index + 3]))
            for index in range(0, len(params), 4)
            if index + 3 < len(params)
        ]
        return sorted(
            [row for row in rows if any(low <= row["offset_sec"] < high for low, high in windows)],
            key=lambda row: (row["offset_sec"], row["id"]),
        )

    return query, calls


class _SequenceTitles:
    def __init__(self, titles_by_excerpt):
        self.titles_by_excerpt = titles_by_excerpt
        self.prompts = []

    def __call__(self, api_key, payload):
        prompt = payload["messages"][-1]["content"]
        self.prompts.append(prompt)
        for excerpt, title in self.titles_by_excerpt.items():
            if excerpt in prompt:
                return _Response(title)
        raise AssertionError("the prompt omitted its source excerpt")


def test_explicit_vod_hour_titles_are_bounded_cited_and_timestamp_honest():
    query, calls = _fake_query(
        {
            "platform": "youtube", "video_id": "yt-cellbit", "channel": "CellbitLives",
            "title": "Cellbit live", "duration_sec": 5400, "started_at": None,
        },
        {
            "transcripts": [
                {"id": 1, "offset_sec": 30.0, "text": "A faca apareceu."},
                {"id": 2, "offset_sec": 4000.0, "text": "A porta abriu."},
            ],
            "messages": [
                {"id": 3, "offset_sec": 40.0, "text": "O chat confirmou."},
                {"id": 4, "offset_sec": 4100.0, "text": "O chat reagiu."},
            ],
        },
    )
    adapter = _GroundedTitles()

    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": "YOUTUBE", "video_id": "yt-cellbit"}],
        adapter=adapter,
        availability_probe=_present,
        api_key="local",
        query_fn=query,
        transcript_source_fn=lambda platform, video_id: (platform, video_id),
        chat_row_id_fn=lambda platform, video_id: video_id,
    )

    video = packet["videos"][0]
    assert packet["schema"] == "vodrip.hour_titles.v1"
    assert packet["status"] == video["status"] == "complete"
    assert [hour["source_hour"] for hour in video["hours"]] == [1, 2]
    assert [hour["status"] for hour in video["hours"]] == ["generated", "generated"]
    assert all(hour["title_source"] == "lfm2.5" for hour in video["hours"])
    assert video["hours"][0]["title"] == "A faca apareceu e o chat confirmou"
    assert video["hours"][1]["title"] == "A porta abriu e o chat reagiu"
    assert packet["oracle_status"] == "not_run"
    assert video["timestamp_status"] == "unknown"
    assert all(hour["wall_start_at"] is None for hour in video["hours"])
    assert all(e["wall_time"] is None and e["wall_time_provenance"] == "unknown"
               for hour in video["hours"] for e in hour["evidence"])
    assert {e["kind"] for hour in video["hours"] for e in hour["evidence"]} == {"chat", "transcript"}
    assert all(len(hour["evidence"]) <= 12 for hour in video["hours"])
    assert [(e["id"], e["offset_sec"]) for e in video["hours"][0]["evidence"]] == [
        (1, 30.0), (3, 40.0),
    ]
    assert len(adapter.payloads) == 2
    assert video["hours"][0]["title"] in adapter.payloads[1]["messages"][-1]["content"]

    sample_calls = [(sql, params) for sql, params in calls if "FROM videos WHERE" not in sql]
    assert len(sample_calls) == 4  # two indexed source statements x two hours
    assert all(sql.count("LIMIT 1") == 6 and "SELECT * FROM (" in sql
               for sql, _ in sample_calls)
    assert all("substr(text, 1, 181)" in sql for sql, _ in sample_calls)
    assert all(params[0:2] == ("youtube", "yt-cellbit") for _, params in sample_calls)


def test_known_broadcast_start_is_the_only_wall_time_source():
    query, _ = _fake_query(
        {
            "platform": "twitch", "video_id": "tw-cellbit", "channel": "cellbit",
            "title": "Cellbit live", "duration_sec": 3600,
            "started_at": "2026-11-26T20:00:00Z",
        },
        {"messages": [{"id": 7, "offset_sec": 30.0, "text": "A faca voltou."}]},
    )
    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": "twitch", "video_id": "tw-cellbit"}],
        adapter=_GroundedTitles(), availability_probe=_present, query_fn=query,
        transcript_source_fn=lambda platform, video_id: (platform, video_id),
        chat_row_id_fn=lambda platform, video_id: video_id,
    )
    video = packet["videos"][0]
    hour = video["hours"][0]
    assert video["timestamp_status"] == "known"
    assert video["timestamp_provenance"] == "videos.started_at"
    assert hour["wall_start_at"] == "2026-11-26T20:00:00Z"
    assert hour["evidence"][0]["wall_time"] == "2026-11-26T20:00:30Z"
    assert hour["evidence"][0]["wall_time_provenance"] == "videos.started_at + source offset"


def test_missing_duration_and_empty_hour_are_explicit_without_model_calls():
    missing_query, missing_calls = _fake_query(
        {"platform": "twitch", "video_id": "tw-1", "duration_sec": None, "started_at": None},
        {},
    )
    adapter = _GroundedTitles()
    missing = hour_titles.generate_vod_hour_titles(
        [{"platform": "twitch", "video_id": "tw-1"}],
        adapter=adapter, availability_probe=_present, query_fn=missing_query,
    )
    assert missing["videos"][0]["status"] == "unknown_duration"
    assert missing["videos"][0]["timestamp_status"] == "unknown"
    assert missing["videos"][0]["hours"] == []
    assert len(missing_calls) == 1
    assert adapter.payloads == []

    empty_query, _ = _fake_query(
        {"platform": "twitch", "video_id": "tw-2", "duration_sec": 3600, "started_at": None},
        {},
    )
    empty = hour_titles.generate_vod_hour_titles(
        [{"platform": "twitch", "video_id": "tw-2"}],
        adapter=adapter, availability_probe=lambda *_: pytest.fail("empty evidence must not probe the model"),
        query_fn=empty_query,
        transcript_source_fn=lambda platform, video_id: (platform, video_id),
        chat_row_id_fn=lambda platform, video_id: video_id,
    )
    assert empty["status"] == "partial"
    assert empty["videos"][0]["hours"][0]["status"] == "no_evidence"
    assert empty["videos"][0]["hours"][0]["title"] is None
    assert adapter.payloads == []


def test_total_hour_budget_refuses_before_evidence_reads():
    query, calls = _fake_query(
        {"platform": "youtube", "video_id": "long", "duration_sec": 73 * 3600, "started_at": None},
        {},
    )
    with pytest.raises(hour_titles.CannotMeasure, match="total-hour-budget-exceeded"):
        hour_titles.generate_vod_hour_titles(
            [{"platform": "youtube", "video_id": "long"}],
            query_fn=query,
        )
    assert len(calls) == 1


def test_late_hour_evidence_survives_temporally_stratified_sampling_and_model_combines_it():
    late_rows = [
        {"id": 10 + i, "offset_sec": 10.0 + i, "text": f"Mensagem repetida {i}."}
        for i in range(24)
    ]
    transcript_rows = [
        {"id": 100 + bucket, "offset_sec": bucket * 600 + 20.0,
         "text": "A faca amaldiçoada aparece no altar." if bucket == 5
         else f"Evento rotineiro do segmento {bucket}."}
        for bucket in range(6)
    ]
    query, calls = _fake_query(
        {"platform": "twitch", "video_id": "tw-late", "duration_sec": 3600,
         "started_at": None},
        {"transcripts": transcript_rows, "messages": late_rows},
    )
    adapter = _GroundedTitles()
    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": "twitch", "video_id": "tw-late"}],
        adapter=adapter, availability_probe=_present, query_fn=query,
        transcript_source_fn=lambda platform, video_id: (platform, video_id),
        chat_row_id_fn=lambda platform, video_id: video_id,
    )

    hour = packet["videos"][0]["hours"][0]
    transcript_cites = [item for item in hour["evidence"] if item["kind"] == "transcript"]
    assert [item["offset_sec"] for item in transcript_cites] == [
        20.0, 620.0, 1220.0, 1820.0, 2420.0, 3020.0,
    ]
    assert transcript_cites[-1]["id"] == 105
    assert "faca amaldiçoada" in transcript_cites[-1]["excerpt"]
    assert hour["title"] == "A faca amaldiçoada aparece no altar"
    transcript_queries = [call for call in calls if "FROM transcripts " in call[0]]
    assert len(transcript_queries) == 1
    assert transcript_queries[0][0].count("LIMIT 1") == 6
    assert packet["evidence_query_max_per_hour"] == 2
    assert packet["evidence_query_max_total"] == 144
    assert packet["evidence_rows_max_total"] == 864
    assert packet["title_generation_calls_max_total"] == 72


def test_chat_and_transcript_citations_follow_only_resolved_canonical_sources():
    requested = ("twitch", "tw-cellbit-vod")
    chat_source = ("twitch", "twitch-live-cellbit-1795289737000")
    transcript_source = ("youtube", "yt-cellbit-mirror")
    unrelated = ("twitch", "twitch-live-unrelated-1795289737000")
    calls = []

    def query(sql, params):
        calls.append((sql, params))
        if "FROM videos WHERE" in sql:
            return [{
                "platform": requested[0], "video_id": requested[1],
                "channel": "cellbit", "title": "Cellbit live",
                "duration_sec": 3600, "started_at": None,
            }]
        table = "transcripts" if "FROM transcripts " in sql else "messages"
        expected_source = transcript_source if table == "transcripts" else chat_source
        assert tuple(params[:2]) == expected_source
        assert tuple(params[:2]) != unrelated
        offset = 100.0 if table == "transcripts" else 200.0
        matching_bucket = any(
            float(params[index + 2]) <= offset < float(params[index + 3])
            for index in range(0, len(params), 4)
        )
        return ([{
            "id": 901 if table == "transcripts" else 902,
            "offset_sec": offset, "text": "A faca amaldiçoada volta ao altar.",
        }] if matching_bucket else [])

    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": requested[0], "video_id": requested[1]}],
        adapter=_GroundedTitles(), availability_probe=_present, query_fn=query,
        transcript_source_fn=lambda platform, video_id: transcript_source,
        chat_row_id_fn=lambda platform, video_id: chat_source[1],
    )
    citations = packet["videos"][0]["hours"][0]["evidence"]
    assert {(row["kind"], row["video_id"], row["storage_platform"], row["storage_video_id"])
            for row in citations} == {
                ("transcript", requested[1], *transcript_source),
                ("chat", requested[1], *chat_source),
            }
    assert all(row["platform"] == requested[0] for row in citations)
    assert all(row["wall_time"] is None for row in citations)
    assert all(tuple(params[:2]) != unrelated for sql, params in calls
               if "FROM messages " in sql or "FROM transcripts " in sql)


def test_youtube_started_at_is_not_treated_as_broadcast_wall_time():
    query, _ = _fake_query(
        {"platform": "youtube", "video_id": "yt-upload", "duration_sec": 3600,
         "started_at": "2026-11-26T20:00:00Z"},
        {"messages": [{"id": 77, "offset_sec": 30.0, "text": "A faca voltou no chat."}]},
    )
    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": "youtube", "video_id": "yt-upload"}],
        adapter=_GroundedTitles(), availability_probe=_present, query_fn=query,
        chat_row_id_fn=lambda platform, video_id: video_id,
        transcript_source_fn=lambda platform, video_id: None,
    )
    video = packet["videos"][0]
    evidence = video["hours"][0]["evidence"][0]
    assert video["timestamp_status"] == "unknown"
    assert video["timestamp_provenance"] == "unknown"
    assert video["hours"][0]["wall_start_at"] is None
    assert evidence["wall_time"] is None
    assert evidence["wall_time_provenance"] == "unknown"


def test_trusted_lives_sort_by_broadcast_time_and_share_hourly_title_context():
    early = ("twitch", "live-early")
    late = ("twitch", "live-late")
    metadata = {
        early: {
            "platform": "twitch", "video_id": early[1], "channel": "cellbit",
            "title": "Cellbit live", "duration_sec": 3600,
            "started_at": "2026-11-18T20:00:00Z",
        },
        late: {
            "platform": "twitch", "video_id": late[1], "channel": "cellbit",
            "title": "Cellbit live", "duration_sec": 3600,
            "started_at": "2026-11-18T21:00:00Z",
        },
    }
    early_excerpt = "A faca surge no lago."
    late_excerpt = "A faca retorna à torre."
    query, _ = _multi_vod_query(metadata, {
        ("messages", *early): [{"id": 1, "offset_sec": 30.0, "text": early_excerpt}],
        ("messages", *late): [{"id": 2, "offset_sec": 45.0, "text": late_excerpt}],
    })
    adapter = _SequenceTitles({
        early_excerpt: "A faca surge no lago",
        late_excerpt: "A faca retorna à torre",
    })

    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": "twitch", "video_id": late[1]}, {"platform": "twitch", "video_id": early[1]}],
        adapter=adapter, availability_probe=_present, query_fn=query,
        transcript_source_fn=lambda platform, video_id: (platform, video_id),
        chat_row_id_fn=lambda platform, video_id: video_id,
    )

    sequence = packet["narrative_sequence"]
    assert [(row["video_id"], row["source_hour"]) for row in sequence] == [
        (early[1], 1), (late[1], 1),
    ]
    assert [row["wall_start_at"] for row in sequence] == [
        "2026-11-18T20:00:00Z", "2026-11-18T21:00:00Z",
    ]
    assert all(row["sequence_basis"] == "trusted_broadcast_start" for row in sequence)
    assert all(row["continuity_scope"] == "channel_timeline" for row in sequence)
    assert all(row["timestamp_provenance"] == "videos.started_at + source offset" for row in sequence)
    assert [row["evidence"][0]["excerpt"] for row in sequence] == [early_excerpt, late_excerpt]
    assert "Previous titles:\n1. A faca surge no lago" in adapter.prompts[1]


def test_unknown_live_times_keep_vod_local_sequences_without_cross_vod_context():
    first = ("youtube", "upload-one")
    second = ("youtube", "upload-two")
    metadata = {
        first: {
            "platform": "youtube", "video_id": first[1], "channel": "CellbitLives",
            "title": "Cellbit live upload", "duration_sec": 7200,
            # An upload date is not a trusted broadcast start.
            "started_at": "2026-11-18T20:00:00Z",
        },
        second: {
            "platform": "youtube", "video_id": second[1], "channel": "CellbitLives",
            "title": "Cellbit live upload", "duration_sec": 3600,
            "started_at": None,
        },
    }
    first_excerpt = "A faca aparece na cozinha."
    first_later_excerpt = "A faca muda para o quarto."
    second_excerpt = "A faca surge no salão."
    query, _ = _multi_vod_query(metadata, {
        ("messages", *first): [
            {"id": 11, "offset_sec": 30.0, "text": first_excerpt},
            {"id": 12, "offset_sec": 3630.0, "text": first_later_excerpt},
        ],
        ("messages", *second): [{"id": 21, "offset_sec": 45.0, "text": second_excerpt}],
    })
    adapter = _SequenceTitles({
        first_excerpt: "A faca aparece na cozinha",
        first_later_excerpt: "A faca muda para o quarto",
        second_excerpt: "A faca surge no salão",
    })

    packet = hour_titles.generate_vod_hour_titles(
        [{"platform": "youtube", "video_id": first[1]}, {"platform": "youtube", "video_id": second[1]}],
        adapter=adapter, availability_probe=_present, query_fn=query,
        transcript_source_fn=lambda platform, video_id: (platform, video_id),
        chat_row_id_fn=lambda platform, video_id: video_id,
    )

    sequence = packet["narrative_sequence"]
    assert [(row["video_id"], row["source_hour"]) for row in sequence] == [
        (first[1], 1), (first[1], 2), (second[1], 1),
    ]
    assert all(row["wall_start_at"] is None for row in sequence)
    assert all(row["timestamp_provenance"] == "unknown" for row in sequence)
    assert all(row["sequence_basis"] == "source_hour_only" for row in sequence)
    assert all(row["continuity_scope"] == "source_vod_only" for row in sequence)
    assert "A faca aparece na cozinha" in adapter.prompts[1]
    assert "Previous titles:\n(none)" in adapter.prompts[2]
    assert sequence[0]["evidence"][0]["excerpt"] == first_excerpt
    assert sequence[2]["evidence"][0]["excerpt"] == second_excerpt


def test_gallery_hour_title_job_uses_existing_poll_surface_and_fake_archive(monkeypatch, tmp_path):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))

    class _InlineExecutor:
        def submit(self, function, *args):
            function(*args)

    monkeypatch.setattr(gallery, "_JOB_EXECUTOR", _InlineExecutor())
    packet = {
        "schema": "vodrip.hour_titles.v1", "status": "partial", "total_hours": 1,
        "videos": [{"platform": "youtube", "video_id": "yt-1", "status": "partial", "hours": [
            {"source_hour": 1, "status": "no_evidence", "title": None, "evidence": []},
        ]}],
    }
    def fake_generate(refs, *, on_progress):
        assert refs == [{"platform": "youtube", "video_id": "yt-1"}]
        on_progress({"phase": "titles", "completed_hours": 1, "total_hours": 1})
        return packet

    monkeypatch.setattr(hour_titles, "generate_vod_hour_titles", fake_generate)
    app = FastAPI()
    app.include_router(gallery.router)
    with TestClient(app) as client:
        created = client.post(
            "/api/gallery/hour-titles",
            json={"videos": [{"platform": "YouTube", "video_id": "yt-1"}]},
        )
        assert created.status_code == 202
        body = created.json()
        assert body["videos"] == [{"platform": "youtube", "video_id": "yt-1"}]
        status = client.get(body["status_url"])
        assert status.status_code == 200
        assert status.json()["status"] == gallery.JOB_DONE
        assert status.json()["progress"]["completed_hours"] == 1
        assert status.json()["result"] == packet


def test_hour_title_jobs_dedupe_only_while_active_and_refresh_completed_evidence(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(gallery, "_ACTIVE_HOUR_TITLE_JOBS", {})

    class _DeferredExecutor:
        def __init__(self):
            self.jobs = []

        def submit(self, function, *args):
            self.jobs.append((function, args))

        def run_next(self):
            function, args = self.jobs.pop(0)
            function(*args)

    executor = _DeferredExecutor()
    monkeypatch.setattr(gallery, "_JOB_EXECUTOR", executor)
    current_evidence = ["old transcript evidence"]

    def fake_generate(refs, *, on_progress):
        on_progress({"phase": "titles", "completed_hours": 1, "total_hours": 1})
        excerpt = current_evidence[0]
        return {
            "schema": "vodrip.hour_titles.v1", "status": "complete", "total_hours": 1,
            "oracle_status": "not_run",
            "videos": [{"platform": "youtube", "video_id": "yt-refresh", "status": "complete",
                        "hours": [{"source_hour": 1, "status": "generated",
                                   "title": excerpt, "evidence": [{"excerpt": excerpt}]}]}],
        }

    monkeypatch.setattr(hour_titles, "generate_vod_hour_titles", fake_generate)
    app = FastAPI()
    app.include_router(gallery.router)
    body = {"videos": [{"platform": "youtube", "video_id": "yt-refresh"}]}
    with TestClient(app) as client:
        first = client.post("/api/gallery/hour-titles", json=body).json()
        same_while_queued = client.post("/api/gallery/hour-titles", json=body).json()
        assert same_while_queued["id"] == first["id"]
        assert len(executor.jobs) == 1

        executor.run_next()
        old_status = client.get(first["status_url"]).json()
        assert old_status["result"]["videos"][0]["hours"][0]["title"] == "old transcript evidence"

        current_evidence[0] = "new transcript evidence"
        refreshed = client.post("/api/gallery/hour-titles", json=body).json()
        assert refreshed["id"] == first["id"]
        assert refreshed["status"] == gallery.JOB_QUEUED
        executor.run_next()
        new_status = client.get(refreshed["status_url"]).json()
        assert new_status["status"] == gallery.JOB_DONE
        assert new_status["result"]["videos"][0]["hours"][0]["title"] == "new transcript evidence"
        assert new_status["result"]["videos"][0]["hours"][0]["evidence"][0]["excerpt"] == "new transcript evidence"


def test_gallery_hour_title_job_rejects_duplicate_vod_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("VODRIP_DATA_DIR", str(tmp_path / "data"))
    app = FastAPI()
    app.include_router(gallery.router)
    with TestClient(app) as client:
        response = client.post("/api/gallery/hour-titles", json={"videos": [
            {"platform": "youtube", "video_id": "yt-1"},
            {"platform": "YOUTUBE", "video_id": "yt-1"},
        ]})
    assert response.status_code == 422
