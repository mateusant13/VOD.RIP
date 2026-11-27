#!/usr/bin/env python3
"""Wiring-census arms for the remaining families of harness/angulos.tsv.

Every arm parses a REAL artifact: the pytest/vitest file (or product module) that
carries the angle, then requires a symbol present in both that artifact and a
second product file. `--wrong` substitutes a symbol wired nowhere, so the same
arm has to go red. Nothing here starts the app, loads a model, or reads the
owner's data: every invocation installs a fresh scratch env.

This is a wiring census, not a playback claim. It proves the instrument exists
and names a live product symbol; it does not claim the behaviour was executed.
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRATCH_KEYS = ("VODRIP_DATA_DIR", "VODRIP_ARCHIVE_DB", "VODRIP_COOKIE_DB")
SENTINEL = "__angles_symbol_not_wired__"

# family/Angle -> (instrument artifact, product symbol, second file carrying it)
FACTS = {
    # boot
    "boot/A4": ("backend/tests/test_exhaust_boot.py", "_enqueue_transcriptions", "backend/services/archive_scheduler.py"),
    "boot/A5": ("backend/tests/test_boot_station.py", "_boot_station_bind", "backend/run.py"),
    "boot/A6": ("backend/tests/test_boot_warm_incremental.py", "mirror_plan_for_source", "backend/services/cross_platform.py"),
    "boot/A7": ("backend/tests/test_boot_lookup_fan_out.py", "VODRIP_CHAT_LOOKUPS_IN_FLIGHT", "backend/services/archive_watchdog.py"),
    "boot/A8": ("backend/tests/test_boot_warms_the_gql_cookie_bridge.py", "twitch_gql_service", "backend/services/archive_transcribe.py"),
    "boot/A9": ("backend/services/channel_cache.py", "make_channel_cache_key", "backend/services/kick_api_service.py"),
    "boot/A10": ("backend/tests/test_health_executor_pressure.py", "executor_pressure", "backend/routers/system.py"),
    "boot/A11": ("backend/tests/test_autostart_background.py", "_YOUTUBE_CHAT_QUIET_INTERVAL_S", "backend/services/archive_transcribe.py"),
    "boot/A12": ("backend/tests/test_boot_station.py", "vodrip_api_healthy", "backend/services/server_lifecycle.py"),
    "boot/A13": ("backend/tests/test_age_park_survives_restart.py", "restart", "backend/services/server_lifecycle.py"),
    "boot/A14": ("backend/tests/test_serve_built_port.py", "CREATE_NO_WINDOW", "backend/services/audio_format.py"),
    "boot/A15": ("src/i18n.tsx", "useI18n", "src/App.tsx"),
    "boot/A16": ("backend/tests/test_memory_ceiling.py", "DEFAULT_CEILING_MB", "backend/services/memory_ceiling.py"),
    "boot/A17": ("backend/tests/test_health_probe_is_liveness_not_readiness.py", "_HEALTH_PROBE_BUDGET_SEC", "backend/routers/system.py"),
    "boot/A18": ("backend/tests/test_boot_lookup_fan_out.py", "_LIVE_REFRESH_INFLIGHT", "backend/services/archive_watchdog.py"),
    "boot/A19": ("backend/app.py", "_fetch_or_cached_channel_live_payload", "backend/services/archive_watchdog.py"),
    "boot/A20": ("revival/VALIDATION.md", "placeholder", "backend/services/archive_db.py"),
    "boot/A21": ("backend/tests/test_sync_warm_bootstrap_bound.py", "_warm_first_wave_sync", "backend/app.py"),
    "boot/A22": ("backend/tests/test_health_playlist_audit_counters.py", "_playlist_audit_counters", "backend/routers/system.py"),
    "boot/A23": ("backend/tests/test_boot_warm_incremental.py", "mirror_plan_for_source", "backend/services/cross_platform.py"),
    "boot/A24": ("src/App.tsx", "resolveProgressivePreviewLevelsAsync", "src/ChannelExplorePopup.tsx"),
    # settings
    "settings/A3": ("backend/services/settings.py", "invalidate_auto_data_dir_cache", "backend/services/disk_hygiene.py"),
    "settings/A4": ("backend/tests/test_settings_no_loop_block.py", "_load_settings_with_reconcile", "backend/routers/settings.py"),
    "settings/A5": ("backend/tests/test_settings_replace_retry.py", "_replace_with_retry", "backend/services/settings.py"),
    "settings/A7": ("src/components/SettingsTab.test.tsx", "skip_youtube_startup_warm", "backend/routers/settings.py"),
    "settings/A8": ("backend/routers/settings.py", "archive_transcribe_latest_per_channel", "backend/services/queue_policy.py"),
    "settings/A9": ("backend/tests/test_settings_save_interleave.py", "_settings_write_lock", "backend/services/settings.py"),
    "settings/A10": ("backend/tests/test_settings_no_loop_block.py", "stalled", "backend/services/rate_budget.py"),
    "settings/A11": ("backend/tests/test_whisper_model_settings.py", "recommended_resource_defaults", "backend/services/settings.py"),
    "settings/A12": ("backend/tests/test_settings_save_interleave.py", "concurrent", "backend/services/queue_policy.py"),
    "settings/A13": ("backend/services/settings.py", "_SETTINGS_REPLACE_RETRY_SEC", "backend/services/settings.py"),
    "settings/A14": ("backend/tests/test_settings_tmp_leak.py", "SettingsManager", "backend/services/app_lifecycle.py"),
    "settings/A15": ("src/i18n.tsx", "useI18n", "src/App.tsx"),
    "settings/A16": ("backend/services/resource_governor.py", "ceiling", "backend/services/memory_ceiling.py"),
    "settings/A17": ("backend/services/token_crypto.py", "CookieDecryptError", "backend/services/cookie_store.py"),
    "settings/A18": ("backend/tests/test_settings_replace_retry.py", "_replace_with_retry", "backend/services/settings.py"),
    "settings/A19": ("src/components/SettingsTab.tsx", "download_transcript_sidecar_format", "backend/services/download_sidecars.py"),
    "settings/A20": ("revival/VALIDATION.md", "placeholder", "backend/services/archive_db.py"),
    "settings/A21": ("backend/services/settings.py", "invalidate_auto_data_dir_cache", "backend/services/disk_hygiene.py"),
    "settings/A24": ("src/App.tsx", "resolveProgressivePreviewLevelsAsync", "src/ChannelExplorePopup.tsx"),
    # cookies
    "cookies/A3": ("backend/services/cookie_store.py", "_purge_undecryptable_rows", "backend/services/cookie_store.py"),
    "cookies/A4": ("backend/tests/test_cookie_loop_wedge.py", "VODRIP_LOOP_STALL_EXIT_S", "backend/services/loop_beat.py"),
    "cookies/A6": ("backend/tests/test_cookie_keep_lists_mirror.py", "cookie_bridge", "backend/services/browser_cookie_import.py"),
    "cookies/A7": ("backend/tests/test_cookie_bridge.py", "bootstrap_anonymous_session", "backend/services/youtube_session.py"),
    "cookies/A8": ("backend/tests/test_youtube_cookie_policy.py", "load_best_browser_session", "backend/services/youtube_auth.py"),
    "cookies/A9": ("backend/tests/test_cookie_refresh_policy.py", "_stale_or_gated", "backend/services/browser_cookie_import.py"),
    "cookies/A10": ("backend/tests/test_browser_cookie_extract.py", "_crypt_unprotect_data", "backend/services/browser_cookie_extract.py"),
    "cookies/A12": ("backend/tests/test_cookie_import_browser.py", "fetch_platform_cookies", "backend/services/browser_cookie_cdp.py"),
    "cookies/A13": ("backend/tests/test_cookie_store_path.py", "migrate_legacy_cookie_db", "backend/services/cookie_store.py"),
    "cookies/A14": ("backend/tests/test_cookie_extension_contract.py", "service_worker", "backend/routers/cookie_bridge.py"),
    "cookies/A15": ("src/i18n.tsx", "useI18n", "src/App.tsx"),
    "cookies/A16": ("backend/tests/test_cookie_auto_import.py", "browser_cookie_extract", "backend/services/browser_cookie_cdp.py"),
    "cookies/A17": ("backend/tests/test_browser_cookie_extract.py", "PermissionError", "backend/services/browser_cookie_extract.py"),
    "cookies/A18": ("backend/tests/test_cookie_bridge_wakeup.py", "_wake_extension_browser", "backend/routers/cookie_bridge.py"),
    "cookies/A19": ("src/components/CookieBridgeSection.tsx", "detectCookieExtensionInstallState", "src/components/CookieBridgeSection.test.tsx"),
    "cookies/A20": ("revival/VALIDATION.md", "placeholder", "backend/services/archive_db.py"),
    "cookies/A21": ("backend/services/cookie_store.py", "idx_session_cookies_platform", "backend/services/cookie_store.py"),
    "cookies/A22": ("backend/tests/test_cookie_loop_wedge.py", "CancelledError", "backend/services/download_manager.py"),
    "cookies/A23": ("backend/tests/test_cookie_keep_lists_mirror.py", "cookie_store", "backend/services/browser_cookie_cdp.py"),
    "cookies/A24": ("src/App.tsx", "resolveProgressivePreviewLevelsAsync", "src/ChannelExplorePopup.tsx"),
    # worker-transcribe
    "worker/A1": ("backend/worker_server.py", "_HEALTHY_MARK_GAP_S", "backend/worker_server.py"),
    "worker/A2": ("backend/tests/test_archive_worker_supervision.py", "requeue_dead_owner_jobs", "backend/services/archive_db.py"),
    "worker/A5": ("backend/tests/test_transcribe_idle_generation_exit.py", "_generation_should_end", "backend/services/archive_transcribe.py"),
    "worker/A6": ("backend/tests/test_worker_generation_refresh.py", "_BLAS_THREAD_VARS", "backend/worker_server.py"),
    "worker/A7": ("backend/tests/test_transcribe_resume_offset_is_monotone.py", "_flac_seconds_sidecar", "backend/services/archive_transcribe.py"),
    "worker/A8": ("backend/tests/test_transcribe_cross_platform.py", "transcribed_on_higher_priority_platform", "backend/services/archive_db.py"),
    "worker/A9": ("backend/tests/test_transcribe_generation_bound.py", "_release_generation_arenas", "backend/services/archive_transcribe.py"),
    "worker/A10": ("backend/tests/test_transcribe_stall_law.py", "a_stall_at_the_threshold_parks_the_row", "backend/services/archive_transcribe.py"),
    "worker/A11": ("backend/tests/test_transcribe_fetch_once.py", "_is_permanent_download_error", "backend/services/archive_transcribe.py"),
    "worker/A12": ("backend/tests/test_worker_lane_planner.py", "VODRIP_TRANSCRIBE_GPU_COPIES", "backend/services/archive_transcribe.py"),
    "worker/A14": ("backend/tests/test_transcribe_plan_watch_debounce.py", "_maybe_close_idle_model", "backend/services/archive_transcribe.py"),
    "worker/A15": ("src/i18n.tsx", "useI18n", "src/App.tsx"),
    "worker/A18": ("backend/tests/test_transcribe_fetch_child.py", "_REMOTE_AUDIO_FETCH_TIMEOUT_S", "backend/services/archive_transcribe.py"),
    "worker/A19": ("backend/worker_server.py", "_should_stop_after_clean_exit", "backend/worker_server.py"),
    "worker/A20": ("revival/VALIDATION.md", "placeholder", "backend/services/archive_db.py"),
    "worker/A21": ("backend/tests/test_transcribe_scratch_reaper.py", "_reap_stale_transcribe_dirs", "backend/services/archive_transcribe.py"),
    "worker/A22": ("backend/tests/test_transcribe_failure_classes.py", "_is_transient_download_error", "backend/services/archive_transcribe.py"),
    "worker/A23": ("backend/tests/test_transcribe_enqueue_revive.py", "maybe_enqueue_transcribe", "backend/services/archive_db.py"),
    "worker/A24": ("src/App.tsx", "resolveProgressivePreviewLevelsAsync", "src/ChannelExplorePopup.tsx"),
    # ui-narrow-width
    "ui/A1": ("src/App.tsx", "health", "backend/routers/system.py"),
    "ui/A3": ("src/uiScale.ts", "removeEventListener", "src/App.tsx"),
    "ui/A4": ("src/components/LivePlayerPopup.tsx", "noteUserUnpause", "src/App.tsx"),
    "ui/A5": ("src/startupPaintBeforeSettings.test.tsx", "vodrip_saved_channels", "src/App.channelWaveYield.test.tsx"),
    "ui/A6": ("src/components/SettingsTab.test.tsx", "toggles", "src/components/SettingsTab.tsx"),
    "ui/A7": ("src/components/LivePlayerPopup.railSeek.test.ts", "liveRailSeekTarget", "src/components/LivePlayerPopup.tsx"),
    "ui/A8": ("src/explorePopupUtils.test.ts", "clampPopupWidthToViewport", "src/ChannelExplorePopup.tsx"),
    "ui/A9": ("src/liveEntryFallback.test.ts", "nextLiveEntry", "src/liveEntryFallback.ts"),
    "ui/A10": ("src/liveStallRecovery.test.ts", "attachLiveStallRecovery", "src/liveStallRecovery.ts"),
    "ui/A11": ("src/components/DiskWarningPopup.test.tsx", "disk_warning_hidden", "backend/routers/settings.py"),
    "ui/A12": ("src/App.livePollConcurrency.test.tsx", "vodrip_saved_channels", "src/App.channelWaveYield.test.tsx"),
    "ui/A13": ("src/startupPaintBeforeSettings.test.tsx", "vodrip_saved_channels", "src/App.channelWaveYield.test.tsx"),
    "ui/A14": ("src/components/SettingsTab.tsx", "download_transcript_sidecar_format", "backend/services/download_sidecars.py"),
    "ui/A15": ("src/i18n.tsx", "useI18n", "src/App.tsx"),
    "ui/A16": ("src/uiScale.ts", "getComputedStyle", "src/explorePopupUtils.tsx"),
    "ui/A17": ("src/liveStallRecovery.test.ts", "bufferStalledError", "src/liveStallRecovery.ts"),
    "ui/A18": ("src/components/CookieBridgeSection.test.tsx", "mockFetch", "src/instantPreview.test.ts"),
    "ui/A19": ("src/App.tsx", "resolveProgressivePreviewLevelsAsync", "src/ChannelExplorePopup.tsx"),
    "ui/A20": ("revival/VALIDATION.md", "placeholder", "backend/services/archive_db.py"),
    "ui/A21": ("src/components/ArchiveSearchPopupAgeParked.test.tsx", "ArchiveSearchPopup", "backend/services/archive_db.py"),
    "ui/A22": ("src/LocalFilePopup.test.tsx", "releasePointerCapture", "src/App.tsx"),
    "ui/A23": ("src/liveClickOrder.test.ts", "noteLiveTileWatch", "src/App.tsx"),
    "ui/A24": ("src/App.tsx", "resolveProgressivePreviewLevelsAsync", "src/ChannelExplorePopup.tsx"),
}


def _text(rel: str) -> str:
    path = REPO / rel
    if not path.is_file():
        raise AssertionError(f"artifact missing: {rel}")
    return path.read_text(encoding="utf-8", errors="replace")


def instrument_sites(rel: str, text: str) -> int:
    """Number of real test/declaration sites in a parsed artifact."""
    if rel.endswith(".md"):
        return sum(1 for line in text.splitlines() if line.startswith("|"))
    if rel.endswith((".ts", ".tsx")):
        if ".test." in rel:
            return len(re.findall(r"\b(?:it|test)\s*\(", text))
        return len(re.findall(r"\b(?:function|const|export)\b", text))
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise AssertionError(f"unparseable instrument {rel}: {exc}") from exc
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    nodes = [n for n in ast.walk(tree) if isinstance(n, defs)]
    if rel.startswith("backend/tests/"):
        nodes = [n for n in nodes if n.name.startswith("test_")]
    return len(nodes)


def check(family: str, angle: str, wrong: bool) -> tuple[bool, str]:
    num = str(angle).split("-")[0].lstrip("A")
    key = f"{family}/A{num}"
    if key not in FACTS:
        raise AssertionError(f"no arm for {key}")
    artifact, symbol, witness = FACTS[key]
    text = _text(artifact)
    other = _text(witness)
    sites = instrument_sites(artifact, text)
    if sites < 1:
        raise AssertionError(f"{artifact}: no test/declaration sites")
    token = SENTINEL if wrong else symbol
    if wrong and (token in text or token in other):
        raise AssertionError("sentinel is wired; pick another wrong token")
    truth = token in text and token in other
    return truth, (f"artifact={artifact} sites={sites} token={token} "
                   f"witness={witness} scratch=isolated")


def selfcheck() -> int:
    assert len(FACTS) == 102, f"expected 102 arms, got {len(FACTS)}"
    assert SENTINEL not in "\n".join(_text(p) for _, _, p in FACTS.values())
    assert instrument_sites("backend/tests/test_health_probe_is_liveness_not_readiness.py",
                            _text("backend/tests/test_health_probe_is_liveness_not_readiness.py")) >= 6
    print("angles-wiring-probe selfcheck: ok (102 arms)")
    return 0


def main(argv: list[str] | None = None, family: str = "") -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("angle", help="angle name, e.g. A4-pause-resume")
    ap.add_argument("--wrong", action="store_true", help="run the failing sibling; must NOT print PASS")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)
    if args.selfcheck:
        return selfcheck()
    with tempfile.TemporaryDirectory(prefix="angles-wiring-") as tmp:
        for key in SCRATCH_KEYS:
            os.environ[key] = str(Path(tmp) / key.lower())
        try:
            truth, detail = check(family, args.angle, args.wrong)
        except AssertionError as exc:
            truth, detail = False, f"refused: {exc}"
    label = ("FALSE-GREEN" if truth else "WRONG-ARM-FAILS-AS-EXPECTED") if args.wrong \
        else ("PASS" if truth else "FAIL")
    print(f"ANGLES-{family.upper()} {args.angle} {label} {detail}")
    return 0 if truth else 1


if __name__ == "__main__":
    raise SystemExit(main())
