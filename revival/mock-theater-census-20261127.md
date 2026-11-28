# The gate's `mock_theater` count is a count of mocks, not of theater (2026-11-27)

**Verdict: 0 theater files in the in-scope population.** 201 files carry the gate's
flag (>= 10 mock-ish regex hits); every one of them has at least one arm that
asserts product output, state, a raised error, or a real request. The 27 bare
`assert_called*` / `.call_count` / `call_args` assertions found all sit beside a
product assertion in the same arm.

That makes the gate's second-largest deduction (`score -= min(20, len(mock_theater))`,
saturated at 207 files) structurally unearnable: the rule reads
`PY_MOCK_RE = monkeypatch|unittest\.mock|MagicMock|@patch|\bpatch\(` per file and
never asks what the arms assert. The two arms that DID test only a mock were found
by reading them, not by this rule (fixed in `ff444d2c`).

Reported, not patched: the script lives in the shared skill tree
(`C:/Users/Administrador/.agents/skills/project-revival/scripts/test_quality_audit.py`),
and this repo does not patch shared skill scripts.

Method and full table follow, produced by the census lane.

---

# Mock-theater census (in-scope tail of test_quality_audit.py)

Gate command: `py -3 C:/Users/Administrador/.agents/skills/project-revival/scripts/test_quality_audit.py scan --repo . --json` (saved to `tmp/quality-gate.json`): score 80, `mock_theater_files=207`. The JSON only exposes `top_mock_theater` (15 rows), so the full population was re-derived with the gate module's own `PY_MOCK_RE`, `_iter_test_files` and threshold 10 (`tmp/mock-population.json`, 207 rows). Excluded 6 rows: 2 under `scripts/` plus `test_caption_translate.py`, `test_disk_tiering.py`, `test_live_click_path_no_upstream_wait.py`, `test_live_captions.py`. In-scope: 201 files.

Every in-scope file was opened and parsed with `ast` by `tmp/census_asserts.py`. Each test arm's assertions were read and classified as PRODUCT (return value, real file/row/response, raised error, or a real request observed at a seam), REQUEST (a product request read from a recording leaf, counted as product state), or MOCK (only `assert_called*`, `.called`, `.call_count`, or `call_args` with no product payload). LEGITIMATE = at least one arm asserts product state; MIXED = that plus an arm whose assertions are all MOCK; THEATER = no arm asserts product state.

| file | hits | arms | product-asserting arms | verdict | strongest product assertion |
|---|---:|---:|---:|---|---|
| backend/tests/test_transcribe_hybrid_pool.py | 95 | 16 | 16 | LEGITIMATE | backend/tests/test_transcribe_hybrid_pool.py:271 |
| backend/tests/test_photon_asr_sidecar.py | 94 | 33 | 33 | LEGITIMATE | backend/tests/test_photon_asr_sidecar.py:168 |
| backend/tests/test_worker_budget_ram.py | 82 | 11 | 11 | LEGITIMATE | backend/tests/test_worker_budget_ram.py:209 |
| backend/tests/test_prefetch_cache.py | 77 | 25 | 25 | LEGITIMATE | backend/tests/test_prefetch_cache.py:136 |
| backend/tests/test_parakeet_lane.py | 68 | 32 | 32 | LEGITIMATE | backend/tests/test_parakeet_lane.py:135 |
| backend/tests/test_live_capture.py | 67 | 20 | 19 | LEGITIMATE | backend/tests/test_live_capture.py:71 |
| backend/tests/test_same_vod_hybrid.py | 66 | 9 | 9 | LEGITIMATE | backend/tests/test_same_vod_hybrid.py:67 |
| backend/tests/test_instant_preview.py | 63 | 27 | 27 | LEGITIMATE | backend/tests/test_instant_preview.py:112 |
| backend/tests/test_warm_batch_law.py | 61 | 15 | 15 | LEGITIMATE | backend/tests/test_warm_batch_law.py:81 |
| backend/tests/test_cookie_bridge.py | 57 | 56 | 56 | LEGITIMATE | backend/tests/test_cookie_bridge.py:87 |
| backend/tests/test_worker_sup_no_boot_storm.py | 56 | 19 | 19 | LEGITIMATE | backend/tests/test_worker_sup_no_boot_storm.py:167 |
| backend/tests/test_transcribe_pull_drain.py | 55 | 16 | 16 | LEGITIMATE | backend/tests/test_transcribe_pull_drain.py:136 |
| backend/tests/test_asr_runtime_status.py | 54 | 18 | 18 | LEGITIMATE | backend/tests/test_asr_runtime_status.py:140 |
| backend/tests/test_transcript_fix.py | 54 | 41 | 41 | LEGITIMATE | backend/tests/test_transcript_fix.py:135 |
| backend/tests/test_exhaust_disk_scratch.py | 52 | 29 | 29 | LEGITIMATE | backend/tests/test_exhaust_disk_scratch.py:63 |
| backend/tests/test_warm_click_disk_session.py | 51 | 12 | 12 | LEGITIMATE | backend/tests/test_warm_click_disk_session.py:65 |
| backend/tests/test_cache_dir_router.py | 50 | 12 | 12 | LEGITIMATE | backend/tests/test_cache_dir_router.py:54 |
| backend/tests/test_exhaust_events_device.py | 50 | 12 | 12 | LEGITIMATE | backend/tests/test_exhaust_events_device.py:55 |
| backend/tests/test_photon_asr_weights.py | 50 | 24 | 24 | LEGITIMATE | backend/tests/test_photon_asr_weights.py:117 |
| backend/tests/test_transcribe_fetch_resume.py | 50 | 21 | 21 | LEGITIMATE | backend/tests/test_transcribe_fetch_resume.py:219 |
| backend/tests/test_caption_priority.py | 47 | 5 | 5 | LEGITIMATE | backend/tests/test_caption_priority.py:55 |
| backend/tests/test_gpu_batching.py | 45 | 15 | 15 | LEGITIMATE | backend/tests/test_gpu_batching.py:269 |
| backend/tests/test_whisper_model_settings.py | 45 | 20 | 20 | LEGITIMATE | backend/tests/test_whisper_model_settings.py:71 |
| backend/tests/test_youtube_channel_walk_governor.py | 42 | 26 | 25 | LEGITIMATE | backend/tests/test_youtube_channel_walk_governor.py:261 |
| backend/tests/test_live_parallel_fetch.py | 41 | 13 | 13 | LEGITIMATE | backend/tests/test_live_parallel_fetch.py:102 |
| backend/tests/test_kick_resilience.py | 40 | 14 | 14 | LEGITIMATE | backend/tests/test_kick_resilience.py:86 |
| backend/tests/test_playlist_ttfb_bound.py | 40 | 14 | 14 | LEGITIMATE | backend/tests/test_playlist_ttfb_bound.py:118 |
| backend/tests/test_preview_asr_subtitles.py | 40 | 15 | 15 | LEGITIMATE | backend/tests/test_preview_asr_subtitles.py:220 |
| backend/tests/test_mirror_first.py | 39 | 14 | 14 | LEGITIMATE | backend/tests/test_mirror_first.py:157 |
| backend/tests/test_subtitles_caption_first.py | 39 | 8 | 8 | LEGITIMATE | backend/tests/test_subtitles_caption_first.py:165 |
| backend/tests/test_twitch_kick_rate_signals.py | 39 | 19 | 19 | LEGITIMATE | backend/tests/test_twitch_kick_rate_signals.py:193 |
| backend/tests/test_moments_detector.py | 38 | 36 | 36 | LEGITIMATE | backend/tests/test_moments_detector.py:232 |
| backend/tests/test_transcribe_pause_gate.py | 38 | 12 | 12 | LEGITIMATE | backend/tests/test_transcribe_pause_gate.py:82 |
| backend/tests/test_ytdlp_governor_gate.py | 37 | 15 | 15 | LEGITIMATE | backend/tests/test_ytdlp_governor_gate.py:180 |
| backend/tests/test_run_listener_watchdog.py | 36 | 12 | 12 | LEGITIMATE | backend/tests/test_run_listener_watchdog.py:179 |
| backend/tests/test_age_gate_caption_park.py | 34 | 8 | 8 | LEGITIMATE | backend/tests/test_age_gate_caption_park.py:177 |
| backend/tests/test_age_park_survives_restart.py | 34 | 16 | 16 | LEGITIMATE | backend/tests/test_age_park_survives_restart.py:282 |
| backend/tests/test_disk_detect.py | 34 | 17 | 17 | LEGITIMATE | backend/tests/test_disk_detect.py:121 |
| backend/tests/test_warm_youtube_leg_counters.py | 34 | 9 | 9 | LEGITIMATE | backend/tests/test_warm_youtube_leg_counters.py:159 |
| backend/tests/test_twitch_batch_warm.py | 33 | 14 | 14 | LEGITIMATE | backend/tests/test_twitch_batch_warm.py:85 |
| backend/tests/test_cookie_extension_install.py | 32 | 17 | 17 | LEGITIMATE | backend/tests/test_cookie_extension_install.py:40 |
| backend/tests/test_clip_warm_law.py | 31 | 26 | 26 | LEGITIMATE | backend/tests/test_clip_warm_law.py:132 |
| backend/tests/test_youtube_pagination.py | 31 | 6 | 6 | LEGITIMATE | backend/tests/test_youtube_pagination.py:179 |
| backend/tests/test_caption_ingest_f3.py | 30 | 9 | 9 | LEGITIMATE | backend/tests/test_caption_ingest_f3.py:107 |
| backend/tests/test_quality_policy.py | 30 | 18 | 18 | LEGITIMATE | backend/tests/test_quality_policy.py:152 |
| backend/tests/test_transcribe_fetch_readrate.py | 30 | 10 | 10 | LEGITIMATE | backend/tests/test_transcribe_fetch_readrate.py:61 |
| backend/tests/test_autostart_background.py | 29 | 7 | 7 | LEGITIMATE | backend/tests/test_autostart_background.py:70 |
| backend/tests/test_info_video_concurrent_resolve.py | 29 | 8 | 8 | LEGITIMATE | backend/tests/test_info_video_concurrent_resolve.py:90 |
| backend/tests/test_live_status_batch.py | 29 | 8 | 8 | LEGITIMATE | backend/tests/test_live_status_batch.py:77 |
| backend/tests/test_poll_cost_bounds.py | 29 | 5 | 5 | LEGITIMATE | backend/tests/test_poll_cost_bounds.py:83 |
| backend/tests/test_vod_hover_warm.py | 29 | 15 | 15 | LEGITIMATE | backend/tests/test_vod_hover_warm.py:72 |
| backend/tests/test_worker_resident_model.py | 29 | 4 | 4 | LEGITIMATE | backend/tests/test_worker_resident_model.py:73 |
| backend/tests/test_archive_deep_search.py | 28 | 10 | 10 | LEGITIMATE | backend/tests/test_archive_deep_search.py:103 |
| backend/tests/test_subtitles_router.py | 28 | 11 | 11 | LEGITIMATE | backend/tests/test_subtitles_router.py:167 |
| backend/tests/test_warm_list_refresh.py | 28 | 25 | 25 | LEGITIMATE | backend/tests/test_warm_list_refresh.py:88 |
| backend/tests/test_youtube_live_info_memo.py | 28 | 12 | 12 | LEGITIMATE | backend/tests/test_youtube_live_info_memo.py:153 |
| backend/tests/test_background_takeover_cost.py | 26 | 11 | 11 | LEGITIMATE | backend/tests/test_background_takeover_cost.py:69 |
| backend/tests/test_extract_swr_metadata.py | 26 | 10 | 10 | LEGITIMATE | backend/tests/test_extract_swr_metadata.py:117 |
| backend/tests/test_remote_challenge_solver.py | 26 | 16 | 16 | LEGITIMATE | backend/tests/test_remote_challenge_solver.py:67 |
| backend/tests/test_resumable_downloads.py | 26 | 11 | 11 | LEGITIMATE | backend/tests/test_resumable_downloads.py:98 |
| backend/tests/test_scratch_db_teardown.py | 26 | 13 | 13 | LEGITIMATE | backend/tests/test_scratch_db_teardown.py:83 |
| backend/tests/test_disk_router.py | 25 | 11 | 11 | LEGITIMATE | backend/tests/test_disk_router.py:89 |
| backend/tests/test_live_refresh_yields_to_a_click.py | 25 | 3 | 3 | LEGITIMATE | backend/tests/test_live_refresh_yields_to_a_click.py:46 |
| backend/tests/test_transcribe_queue_starvation.py | 25 | 4 | 4 | LEGITIMATE | backend/tests/test_transcribe_queue_starvation.py:77 |
| backend/tests/test_youtube_hls_stale_reextract.py | 25 | 7 | 7 | LEGITIMATE | backend/tests/test_youtube_hls_stale_reextract.py:102 |
| backend/tests/test_buffered_fetch_single_thread.py | 24 | 5 | 5 | LEGITIMATE | backend/tests/test_buffered_fetch_single_thread.py:157 |
| backend/tests/test_decode_audio_throttle.py | 24 | 6 | 6 | LEGITIMATE | backend/tests/test_decode_audio_throttle.py:137 |
| backend/tests/test_live_tile_master_keepwarm.py | 24 | 8 | 8 | LEGITIMATE | backend/tests/test_live_tile_master_keepwarm.py:66 |
| backend/tests/test_transcribe_scratch_reclaim.py | 24 | 9 | 9 | LEGITIMATE | backend/tests/test_transcribe_scratch_reclaim.py:71 |
| backend/tests/test_worker_generation_refresh_main.py | 24 | 2 | 2 | LEGITIMATE | backend/tests/test_worker_generation_refresh_main.py:78 |
| backend/tests/test_archive_deep_pause.py | 23 | 10 | 10 | LEGITIMATE | backend/tests/test_archive_deep_pause.py:173 |
| backend/tests/test_cookie_refresh_policy.py | 23 | 5 | 5 | LEGITIMATE | backend/tests/test_cookie_refresh_policy.py:98 |
| backend/tests/test_orig_titles_sweep_pacing.py | 23 | 8 | 8 | LEGITIMATE | backend/tests/test_orig_titles_sweep_pacing.py:136 |
| backend/tests/test_preview_master_servability.py | 23 | 6 | 6 | LEGITIMATE | backend/tests/test_preview_master_servability.py:34 |
| backend/tests/test_transcribe_once_grace.py | 23 | 3 | 3 | LEGITIMATE | backend/tests/test_transcribe_once_grace.py:100 |
| backend/tests/test_transcribe_plan_watch_debounce.py | 23 | 12 | 12 | LEGITIMATE | backend/tests/test_transcribe_plan_watch_debounce.py:52 |
| backend/tests/test_transcribe_resume_offset_is_monotone.py | 23 | 8 | 8 | LEGITIMATE | backend/tests/test_transcribe_resume_offset_is_monotone.py:102 |
| backend/tests/test_unwarmable_classes.py | 23 | 20 | 20 | LEGITIMATE | backend/tests/test_unwarmable_classes.py:118 |
| backend/tests/test_archive_deep_f4.py | 22 | 7 | 7 | LEGITIMATE | backend/tests/test_archive_deep_f4.py:144 |
| backend/tests/test_boot_lookup_fan_out.py | 22 | 3 | 3 | LEGITIMATE | backend/tests/test_boot_lookup_fan_out.py:142 |
| backend/tests/test_exhaust_boot.py | 22 | 5 | 5 | LEGITIMATE | backend/tests/test_exhaust_boot.py:94 |
| backend/tests/test_preview_timing_ledger_liveness.py | 22 | 7 | 7 | LEGITIMATE | backend/tests/test_preview_timing_ledger_liveness.py:137 |
| backend/tests/test_archive_enrich_v2.py | 21 | 11 | 11 | LEGITIMATE | backend/tests/test_archive_enrich_v2.py:59 |
| backend/tests/test_cookie_import_browser.py | 21 | 11 | 11 | LEGITIMATE | backend/tests/test_cookie_import_browser.py:84 |
| backend/tests/test_preview_cold_resolve.py | 21 | 6 | 6 | LEGITIMATE | backend/tests/test_preview_cold_resolve.py:145 |
| backend/tests/test_transcribe_idle_close_keeps_model.py | 21 | 4 | 4 | LEGITIMATE | backend/tests/test_transcribe_idle_close_keeps_model.py:68 |
| backend/tests/test_upstream_stall.py | 21 | 5 | 5 | LEGITIMATE | backend/tests/test_upstream_stall.py:120 |
| backend/tests/test_cache_free_floor.py | 20 | 4 | 4 | LEGITIMATE | backend/tests/test_cache_free_floor.py:78 |
| backend/tests/test_chat_backfill_concurrency.py | 20 | 4 | 4 | LEGITIMATE | backend/tests/test_chat_backfill_concurrency.py:176 |
| backend/tests/test_chat_backfill_jobs.py | 20 | 9 | 9 | LEGITIMATE | backend/tests/test_chat_backfill_jobs.py:110 |
| backend/tests/test_hls_segment_retry.py | 20 | 8 | 8 | LEGITIMATE | backend/tests/test_hls_segment_retry.py:72 |
| backend/tests/test_preview_e2e.py | 20 | 18 | 17 | LEGITIMATE | backend/tests/test_preview_e2e.py:406 |
| backend/tests/test_scheduler_yields_to_owner.py | 20 | 8 | 8 | LEGITIMATE | backend/tests/test_scheduler_yields_to_owner.py:71 |
| backend/tests/test_transcribe_scratch_reaper.py | 20 | 12 | 12 | LEGITIMATE | backend/tests/test_transcribe_scratch_reaper.py:46 |
| backend/tests/test_youtube_gate_classification.py | 20 | 8 | 8 | LEGITIMATE | backend/tests/test_youtube_gate_classification.py:62 |
| backend/tests/test_archive_semantic.py | 19 | 17 | 17 | LEGITIMATE | backend/tests/test_archive_semantic.py:149 |
| backend/tests/test_dead_owner_and_fetch_timeout.py | 19 | 9 | 9 | LEGITIMATE | backend/tests/test_dead_owner_and_fetch_timeout.py:57 |
| backend/tests/test_persist_fixes.py | 19 | 19 | 19 | LEGITIMATE | backend/tests/test_persist_fixes.py:78 |
| backend/tests/test_queue_policy.py | 19 | 19 | 19 | LEGITIMATE | backend/tests/test_queue_policy.py:88 |
| backend/tests/test_transcribe_failure_classes.py | 19 | 12 | 12 | LEGITIMATE | backend/tests/test_transcribe_failure_classes.py:170 |
| backend/tests/test_transcribe_interrupted_claim.py | 19 | 8 | 8 | LEGITIMATE | backend/tests/test_transcribe_interrupted_claim.py:54 |
| backend/tests/test_archive_search_robust.py | 18 | 15 | 15 | LEGITIMATE | backend/tests/test_archive_search_robust.py:108 |
| backend/tests/test_kick_pagination.py | 18 | 8 | 8 | LEGITIMATE | backend/tests/test_kick_pagination.py:105 |
| backend/tests/test_live_detection_fast.py | 18 | 6 | 6 | LEGITIMATE | backend/tests/test_live_detection_fast.py:73 |
| backend/tests/test_preview_twitch_fastfail.py | 18 | 7 | 7 | LEGITIMATE | backend/tests/test_preview_twitch_fastfail.py:83 |
| backend/tests/test_warm_master_path.py | 18 | 14 | 14 | LEGITIMATE | backend/tests/test_warm_master_path.py:84 |
| backend/tests/test_watchdog_batched_lookup.py | 18 | 5 | 5 | LEGITIMATE | backend/tests/test_watchdog_batched_lookup.py:155 |
| backend/tests/test_youtube_playability_structured.py | 18 | 12 | 12 | LEGITIMATE | backend/tests/test_youtube_playability_structured.py:114 |
| backend/tests/test_youtube_preview_extract_race.py | 18 | 5 | 5 | LEGITIMATE | backend/tests/test_youtube_preview_extract_race.py:193 |
| backend/tests/test_yt_gate.py | 18 | 15 | 15 | LEGITIMATE | backend/tests/test_yt_gate.py:109 |
| backend/tests/test_api_pid_claim.py | 17 | 6 | 6 | LEGITIMATE | backend/tests/test_api_pid_claim.py:214 |
| backend/tests/test_archive_events.py | 17 | 13 | 13 | LEGITIMATE | backend/tests/test_archive_events.py:79 |
| backend/tests/test_download_no_silent_trim.py | 17 | 2 | 2 | LEGITIMATE | backend/tests/test_download_no_silent_trim.py:67 |
| backend/tests/test_instant_preview_backoff.py | 17 | 14 | 14 | LEGITIMATE | backend/tests/test_instant_preview_backoff.py:72 |
| backend/tests/test_prefetch_platform_breaker.py | 17 | 3 | 3 | LEGITIMATE | backend/tests/test_prefetch_platform_breaker.py:56 |
| backend/tests/test_rate_budget.py | 17 | 32 | 32 | LEGITIMATE | backend/tests/test_rate_budget.py:74 |
| backend/tests/test_warm_leg_runs_first.py | 17 | 2 | 2 | LEGITIMATE | backend/tests/test_warm_leg_runs_first.py:73 |
| backend/tests/test_archive_yt_captions.py | 16 | 20 | 20 | LEGITIMATE | backend/tests/test_archive_yt_captions.py:76 |
| backend/tests/test_claim_gate_reason.py | 16 | 6 | 6 | LEGITIMATE | backend/tests/test_claim_gate_reason.py:103 |
| backend/tests/test_download_manager.py | 16 | 16 | 16 | LEGITIMATE | backend/tests/test_download_manager.py:81 |
| backend/tests/test_queue_claim_policy.py | 16 | 12 | 12 | LEGITIMATE | backend/tests/test_queue_claim_policy.py:116 |
| backend/tests/test_scripts_cage.py | 16 | 3 | 3 | LEGITIMATE | backend/tests/test_scripts_cage.py:72 |
| backend/tests/test_twitch_vod_resolve_cache.py | 16 | 9 | 9 | LEGITIMATE | backend/tests/test_twitch_vod_resolve_cache.py:96 |
| backend/tests/test_archive_transcribe_download.py | 15 | 4 | 4 | LEGITIMATE | backend/tests/test_archive_transcribe_download.py:122 |
| backend/tests/test_asr_device_reporting.py | 15 | 6 | 6 | LEGITIMATE | backend/tests/test_asr_device_reporting.py:110 |
| backend/tests/test_boot_warm_incremental.py | 15 | 4 | 4 | LEGITIMATE | backend/tests/test_boot_warm_incremental.py:86 |
| backend/tests/test_channel_discovery.py | 15 | 5 | 5 | LEGITIMATE | backend/tests/test_channel_discovery.py:64 |
| backend/tests/test_cookie_auto_import.py | 15 | 10 | 10 | LEGITIMATE | backend/tests/test_cookie_auto_import.py:96 |
| backend/tests/test_preview_cache_ceiling.py | 15 | 12 | 12 | LEGITIMATE | backend/tests/test_preview_cache_ceiling.py:86 |
| backend/tests/test_preview_panel_polls_do_not_requery.py | 15 | 3 | 3 | LEGITIMATE | backend/tests/test_preview_panel_polls_do_not_requery.py:63 |
| backend/tests/test_snapshot_key_unify.py | 15 | 7 | 7 | LEGITIMATE | backend/tests/test_snapshot_key_unify.py:103 |
| backend/tests/test_transcribe_commit_ceiling.py | 15 | 8 | 8 | LEGITIMATE | backend/tests/test_transcribe_commit_ceiling.py:168 |
| backend/tests/test_worker_sup_clean_exit.py | 15 | 8 | 8 | LEGITIMATE | backend/tests/test_worker_sup_clean_exit.py:37 |
| backend/tests/test_youtube_auth.py | 15 | 6 | 6 | LEGITIMATE | backend/tests/test_youtube_auth.py:19 |
| backend/tests/test_ai_ask.py | 14 | 16 | 16 | LEGITIMATE | backend/tests/test_ai_ask.py:143 |
| backend/tests/test_archive_transcribe_selection.py | 14 | 12 | 12 | LEGITIMATE | backend/tests/test_archive_transcribe_selection.py:77 |
| backend/tests/test_guard_api_port_busy.py | 14 | 3 | 3 | LEGITIMATE | backend/tests/test_guard_api_port_busy.py:43 |
| backend/tests/test_live_resolve_memo.py | 14 | 7 | 7 | LEGITIMATE | backend/tests/test_live_resolve_memo.py:82 |
| backend/tests/test_master_progressive_ready.py | 14 | 7 | 7 | LEGITIMATE | backend/tests/test_master_progressive_ready.py:79 |
| backend/tests/test_progressive_refresh_fallback.py | 14 | 8 | 8 | LEGITIMATE | backend/tests/test_progressive_refresh_fallback.py:137 |
| backend/tests/test_snapshot_store_index.py | 14 | 2 | 2 | LEGITIMATE | backend/tests/test_snapshot_store_index.py:218 |
| backend/tests/test_transcribe_job_cap.py | 14 | 4 | 4 | LEGITIMATE | backend/tests/test_transcribe_job_cap.py:27 |
| backend/tests/test_warm_intake_asks_the_budget.py | 14 | 3 | 3 | LEGITIMATE | backend/tests/test_warm_intake_asks_the_budget.py:47 |
| backend/tests/test_worker_lane_planner.py | 14 | 16 | 16 | LEGITIMATE | backend/tests/test_worker_lane_planner.py:69 |
| backend/tests/test_youtube_innertube.py | 14 | 17 | 17 | LEGITIMATE | backend/tests/test_youtube_innertube.py:70 |
| backend/tests/test_ytdlp_forbidden_plugin_probe.py | 14 | 4 | 4 | LEGITIMATE | backend/tests/test_ytdlp_forbidden_plugin_probe.py:73 |
| backend/tests/test_archive_search_cache.py | 13 | 15 | 15 | LEGITIMATE | backend/tests/test_archive_search_cache.py:123 |
| backend/tests/test_channel_index.py | 13 | 12 | 12 | LEGITIMATE | backend/tests/test_channel_index.py:135 |
| backend/tests/test_cookie_store_path.py | 13 | 11 | 11 | LEGITIMATE | backend/tests/test_cookie_store_path.py:91 |
| backend/tests/test_download_pool.py | 13 | 10 | 10 | LEGITIMATE | backend/tests/test_download_pool.py:62 |
| backend/tests/test_embed_model_follows_the_weights.py | 13 | 4 | 4 | LEGITIMATE | backend/tests/test_embed_model_follows_the_weights.py:45 |
| backend/tests/test_error_log.py | 13 | 5 | 5 | LEGITIMATE | backend/tests/test_error_log.py:37 |
| backend/tests/test_kick_ingest_groups.py | 13 | 4 | 4 | LEGITIMATE | backend/tests/test_kick_ingest_groups.py:64 |
| backend/tests/test_master_open_rung.py | 13 | 7 | 7 | LEGITIMATE | backend/tests/test_master_open_rung.py:218 |
| backend/tests/test_partial_resume_park_law.py | 13 | 7 | 7 | LEGITIMATE | backend/tests/test_partial_resume_park_law.py:100 |
| backend/tests/test_prog_head_splice.py | 13 | 5 | 5 | LEGITIMATE | backend/tests/test_prog_head_splice.py:85 |
| backend/tests/test_rl_counter.py | 13 | 24 | 24 | LEGITIMATE | backend/tests/test_rl_counter.py:169 |
| backend/tests/test_vod_head_segment_token.py | 13 | 6 | 6 | LEGITIMATE | backend/tests/test_vod_head_segment_token.py:140 |
| backend/tests/test_chat_emotes.py | 12 | 14 | 14 | LEGITIMATE | backend/tests/test_chat_emotes.py:95 |
| backend/tests/test_claim_gate_preflight.py | 12 | 3 | 3 | LEGITIMATE | backend/tests/test_claim_gate_preflight.py:68 |
| backend/tests/test_data_dir_migration.py | 12 | 2 | 2 | LEGITIMATE | backend/tests/test_data_dir_migration.py:13 |
| backend/tests/test_guard_binding_seam.py | 12 | 9 | 9 | LEGITIMATE | backend/tests/test_guard_binding_seam.py:132 |
| backend/tests/test_live_events_mux.py | 12 | 10 | 10 | LEGITIMATE | backend/tests/test_live_events_mux.py:148 |
| backend/tests/test_live_upcoming_no_egress.py | 12 | 3 | 3 | LEGITIMATE | backend/tests/test_live_upcoming_no_egress.py:73 |
| backend/tests/test_preview_live_edge_prewarm.py | 12 | 10 | 10 | LEGITIMATE | backend/tests/test_preview_live_edge_prewarm.py:94 |
| backend/tests/test_prog_head_hls_only.py | 12 | 10 | 10 | LEGITIMATE | backend/tests/test_prog_head_hls_only.py:178 |
| backend/tests/test_segment_extinf_audit.py | 12 | 5 | 5 | LEGITIMATE | backend/tests/test_segment_extinf_audit.py:26 |
| backend/tests/test_transcribe_fetch_child.py | 12 | 5 | 5 | LEGITIMATE | backend/tests/test_transcribe_fetch_child.py:132 |
| backend/tests/test_warm_refresh_cadence.py | 12 | 3 | 3 | LEGITIMATE | backend/tests/test_warm_refresh_cadence.py:33 |
| backend/tests/test_archive_jobs_api.py | 11 | 6 | 6 | LEGITIMATE | backend/tests/test_archive_jobs_api.py:85 |
| backend/tests/test_audio_only_format_spec.py | 11 | 4 | 4 | LEGITIMATE | backend/tests/test_audio_only_format_spec.py:199 |
| backend/tests/test_channel_instant_paint.py | 11 | 3 | 3 | LEGITIMATE | backend/tests/test_channel_instant_paint.py:87 |
| backend/tests/test_channel_pagination.py | 11 | 9 | 9 | LEGITIMATE | backend/tests/test_channel_pagination.py:259 |
| backend/tests/test_chat_full_history.py | 11 | 7 | 7 | LEGITIMATE | backend/tests/test_chat_full_history.py:105 |
| backend/tests/test_clip_metadata_fill.py | 11 | 5 | 5 | LEGITIMATE | backend/tests/test_clip_metadata_fill.py:64 |
| backend/tests/test_health_playlist_audit_counters.py | 11 | 4 | 4 | LEGITIMATE | backend/tests/test_health_playlist_audit_counters.py:56 |
| backend/tests/test_innertube_wall_budget.py | 11 | 4 | 4 | LEGITIMATE | backend/tests/test_innertube_wall_budget.py:74 |
| backend/tests/test_original_titles.py | 11 | 12 | 12 | LEGITIMATE | backend/tests/test_original_titles.py:111 |
| backend/tests/test_pot_wait_does_not_latch_when_cold.py | 11 | 3 | 3 | LEGITIMATE | backend/tests/test_pot_wait_does_not_latch_when_cold.py:42 |
| backend/tests/test_preview_badge_no_db.py | 11 | 5 | 5 | LEGITIMATE | backend/tests/test_preview_badge_no_db.py:51 |
| backend/tests/test_preview_panel_chat_count.py | 11 | 2 | 2 | LEGITIMATE | backend/tests/test_preview_panel_chat_count.py:46 |
| backend/tests/test_silent_failure_receipts.py | 11 | 5 | 5 | LEGITIMATE | backend/tests/test_silent_failure_receipts.py:45 |
| backend/tests/test_age_park_holds_while_signed_out.py | 10 | 6 | 6 | LEGITIMATE | backend/tests/test_age_park_holds_while_signed_out.py:162 |
| backend/tests/test_archive_db_backfill_lock.py | 10 | 2 | 2 | LEGITIMATE | backend/tests/test_archive_db_backfill_lock.py:85 |
| backend/tests/test_asr_plan_oscillation.py | 10 | 11 | 11 | LEGITIMATE | backend/tests/test_asr_plan_oscillation.py:265 |
| backend/tests/test_download_cancel_spin.py | 10 | 3 | 3 | LEGITIMATE | backend/tests/test_download_cancel_spin.py:42 |
| backend/tests/test_download_sidecars.py | 10 | 30 | 30 | LEGITIMATE | backend/tests/test_download_sidecars.py:110 |
| backend/tests/test_live_chat_page_cap.py | 10 | 4 | 4 | LEGITIMATE | backend/tests/test_live_chat_page_cap.py:101 |
| backend/tests/test_live_prewarm_open_rung.py | 10 | 3 | 3 | LEGITIMATE | backend/tests/test_live_prewarm_open_rung.py:120 |
| backend/tests/test_preview_media_marks_user_activity.py | 10 | 6 | 6 | LEGITIMATE | backend/tests/test_preview_media_marks_user_activity.py:89 |
| backend/tests/test_prog_head_signature_retry.py | 10 | 2 | 2 | LEGITIMATE | backend/tests/test_prog_head_signature_retry.py:83 |
| backend/tests/test_session_cache_stat_count.py | 10 | 2 | 2 | LEGITIMATE | backend/tests/test_session_cache_stat_count.py:98 |
| backend/tests/test_transcribe_generation_bound.py | 10 | 9 | 9 | LEGITIMATE | backend/tests/test_transcribe_generation_bound.py:61 |
| backend/tests/test_transcribe_shards.py | 10 | 4 | 4 | LEGITIMATE | backend/tests/test_transcribe_shards.py:348 |
| backend/tests/test_unusable_warm_snapshot.py | 10 | 3 | 3 | LEGITIMATE | backend/tests/test_unusable_warm_snapshot.py:55 |
| backend/tests/test_vod_availability.py | 10 | 19 | 19 | LEGITIMATE | backend/tests/test_vod_availability.py:51 |
| backend/tests/test_vod_prewarm_playlist_seed.py | 10 | 7 | 7 | LEGITIMATE | backend/tests/test_vod_prewarm_playlist_seed.py:93 |
| backend/tests/test_ws1_queue_priority.py | 10 | 12 | 12 | LEGITIMATE | backend/tests/test_ws1_queue_priority.py:114 |
| backend/tests/test_youtube_parallel_extract.py | 10 | 3 | 3 | LEGITIMATE | backend/tests/test_youtube_parallel_extract.py:46 |
| backend/tests/test_ytdlp_download.py | 10 | 3 | 3 | LEGITIMATE | backend/tests/test_ytdlp_download.py:96 |
| backend/tests/test_ytdlp_outcomes.py | 10 | 29 | 29 | LEGITIMATE | backend/tests/test_ytdlp_outcomes.py:306 |

## Summary

- Total in-scope: 201
- LEGITIMATE: 201
- THEATER: 0
- MIXED: 0
- Fixed: 0
- Arms whose assertions are all mock observations: 0
- Mock-observation assertions found: 24 MOCK + 3 REQUEST-classified assertions

No in-scope file qualified for a fix: every file has at least one arm asserting product output/state, and no arm's assertions are all mock observations. All 27 `assert_called*`, `.call_count` and `call_args` assertions found sit beside a product assertion in the same arm (e.g. `backend/tests/test_archive_events.py:455`, `backend/tests/test_cookie_extension_install.py:119`, `backend/tests/test_quality_policy.py:221`), so they are supporting contract checks rather than the sole oracle. Three arms have no inline `assert` and were read in full: they assert via `raise AssertionError` in a try/except (`test_live_capture.py:189`), via a helper whose body asserts (`test_preview_e2e.py:117`), and via a module reload whose import-time self-checks assert (`test_youtube_channel_walk_governor.py:656`). All three are legitimate product oracles.

Because no file was fixed, no production line changed; there is no red proof or `python -m pytest <fixed file> -x -q` output to report. The census itself was produced by `py -3 tmp/census_asserts.py` (exit 0), which reads every in-scope file rather than sampling file names.
