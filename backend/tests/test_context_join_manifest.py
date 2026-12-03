from routers.downloads import JoinDownloadRequest, JoinSegment, _context_join_manifest


def test_context_join_manifest_tracks_sources_and_planned_timeline():
    manifest = _context_join_manifest(
        JoinDownloadRequest(
            title="edited sequence",
            segments=[
                JoinSegment(
                    url="https://www.twitch.tv/videos/123",
                    platform="twitch",
                    video_id="123",
                    start_sec=12.3,
                    end_sec=20.3,
                ),
                JoinSegment(
                    url="https://www.youtube.com/watch?v=abc",
                    platform="youtube",
                    video_id="abc",
                    start_sec=205.0,
                    end_sec=212.5,
                ),
            ],
        )
    )

    assert manifest["schema_version"] == 2
    assert manifest["kind"] == "vodrip.context_join"
    assert manifest["timeline_kind"] == "planned_source_duration_sum"
    assert manifest["planned_duration_sec"] == 15.5
    assert [
        (segment["platform"], segment["video_id"])
        for segment in manifest["segments"]
    ] == [("twitch", "123"), ("youtube", "abc")]
    assert [
        (segment["start_sec"], segment["end_sec"])
        for segment in manifest["segments"]
    ] == [(12.3, 20.3), (205.0, 212.5)]
    assert [
        (segment["planned_output_start_sec"], segment["planned_output_end_sec"])
        for segment in manifest["segments"]
    ] == [(0.0, 8.0), (8.0, 15.5)]
