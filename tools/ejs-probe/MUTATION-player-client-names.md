Mutation proof for tests/test_player_client_names.py (2026-10-05).

Green:  9 passed.
Red:    planting "tv_embedded" into the player_client list at
        services/youtube_session.py:531 -> 2 failed, 7 passed, exit 1.
        - test_configured_clients_are_supported[services/youtube_session.py:531]
        - test_no_known_lookalike_names_are_configured
        The failure text names the file:line, the offending value, the
        silent-fallback mechanism (_video.py:2989 then 3001-3002) and the 13
        client names read from the installed yt-dlp.

The two test methods are separate on purpose: one is the general property
(every configured name is supported), the other is a named lookalike with a
"did you mean" hint. Removing the lookalike list still leaves the property
enforced; removing the property leaves nothing.
