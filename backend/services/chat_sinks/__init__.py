"""Live chat capture sinks — one class per platform, all buffering rows into
the local archive via ChatSink (flush every 5s or 100 rows).

NOTHING HERE IS IMPORTED EAGERLY. Measured 2026-11-01 on this box, the eager
version cost **2 573 ms** on `import services.chat_sinks`, because `yt_live`
drags `live_capture -> kick_api_service -> ytdlp_service -> the whole yt-dlp
subtree` (and `youtube_session` alone is 473 ms of its own work). That import
sits on the API's BOOT path (`backend/app.py:40` -> routers/subtitles.py ->
archive_ytdlp -> chat_sinks), so the cost was paid before :7897 could answer
anything - long enough for dev-all's API monitor to classify the booting
process as dead and kill it, which crash-looped the stack at 08:31.

Python imports a package before any of its submodules, so the only way a caller
that wants one sink (`_ws`, a Pusher socket) avoids paying for all three is to
make this module's names lazy. `from services.chat_sinks import kick_realtime`
still works: the import system falls back to the submodule when `__getattr__`
declines the name.
"""
from __future__ import annotations

import importlib
from typing import Any

__all__ = ["ChatSink", "KickRealtimeSink", "TwitchIRCSink", "YTLiveSink", "SINKS"]

#: platform -> (module, class) for the three capture sinks.
_SINK_MODULES: dict[str, tuple[str, str]] = {
    "twitch": ("services.chat_sinks.twitch_irc", "TwitchIRCSink"),
    "kick": ("services.chat_sinks.kick_realtime", "KickRealtimeSink"),
    "youtube": ("services.chat_sinks.yt_live", "YTLiveSink"),
}

_LAZY: dict[str, tuple[str, str]] = {
    "ChatSink": ("services.chat_sinks.base", "ChatSink"),
    **{cls: spec for spec in _SINK_MODULES.values() for cls in [spec[1]]},
}

_SINKS: dict[str, Any] | None = None


def __getattr__(name: str) -> Any:
    global _SINKS
    if name == "SINKS":
        if _SINKS is None:
            sinks = {plat: getattr(importlib.import_module(mod), attr)
                     for plat, (mod, attr) in _SINK_MODULES.items()}
            # The archive contract: one sink per platform, each declaring its own.
            assert set(sinks) == {"twitch", "kick", "youtube"}, set(sinks)
            for _plat, _cls in sinks.items():
                assert _cls.platform == _plat, (_plat, _cls.platform)
            _SINKS = sinks
        return _SINKS
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(target[0]), target[1])
