"""Every configured player_client must be a client the INSTALLED yt-dlp knows.

THE DEFECT THIS PINS. YouTube's n-challenge is only solved for the clients
that serve audio-only adaptive formats, so the transcription lane's
``bestaudio/best[vcodec=none][acodec!=none]`` gets nothing and the whole
YouTube ASR lane requeues. Recovering from that led to a change that
"worked" and was wrong: a client name that looks plausible but is not a
yt-dlp client at all.

``tv_embedded`` is not in ``INNERTUBE_CLIENTS`` for yt-dlp 2026.08.19. What
yt-dlp does with it is the dangerous part - it does not fail:

    _get_requested_clients (_video.py:2989)
        elif client not in allowed_clients:
            self.report_warning(f'Skipping unsupported client "{client}"')
    ...
    if not requested_clients:
        requested_clients.extend(default_clients)   # :3001-3002

An all-unsupported list is silently REPLACED by the default client set. So a
typo, or a client name copied from an older/newer yt-dlp, quietly reverts to
whatever yt-dlp would have used anyway - the change looks inert, the warning
is ``only_once`` and often not even surfaced, and the lane stays blocked for
a reason nobody can see. That is the same shape as the archive.db orphan
mistake: a wrong value that returns a plausible answer.

This is a pure static check against the INSTALLED package. No network, no
extract, no database.

NOTE ON WHAT IS EXPECTED HERE. ``visionos`` is the client measured to restore
audio-only on this box (see tools/ejs-probe/FINDING-visionos-correction.md);
it is deliberately NOT asserted as present, because adding it changes runtime
behaviour and belongs to whoever owns the session module. What is asserted is
only that no configured name is one yt-dlp would reject - the property that
makes a silent no-op impossible.

Run from backend/: python -m pytest tests/test_player_client_names.py
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _innertube_clients() -> set[str]:
    """The client keys the INSTALLED yt-dlp will actually accept."""
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.extractor.youtube._video import INNERTUBE_CLIENTS

    assert INNERTUBE_CLIENTS, "yt-dlp exposed no INNERTUBE_CLIENTS at all"
    return {c for c in INNERTUBE_CLIENTS if c[:1] != "_"}


def _configured_clients() -> list[tuple[str, list[str]]]:
    """Every player_client list literal in the tree, with its file:line.

    AST rather than import: these modules pull heavy dependencies and the
    check must not depend on a live session, a cookie store or the network.
    """
    found: list[tuple[str, list[str]]] = []
    for path in sorted(_BACKEND_ROOT.rglob("*.py")):
        if "tests" in path.relative_to(_BACKEND_ROOT).parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, OSError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if not (isinstance(key, ast.Constant) and key.value == "player_client"):
                    continue
                if isinstance(value, (ast.List, ast.Tuple)):
                    items = [
                        e.value for e in value.elts
                        if isinstance(e, ast.Constant) and isinstance(e.value, str)
                    ]
                    rel = path.relative_to(_BACKEND_ROOT).as_posix()
                    found.append((f"{rel}:{value.lineno}", items))
    return found


def _known_bad_names() -> set[str]:
    """Names that LOOK like clients and are not, kept as an explicit list.

    This exists so the failure message can say what to do, instead of only
    what is wrong. Both entries were measured against yt-dlp 2026.08.19.
    """
    return {
        "tv_embedded": "the YouTube TV embed client; yt-dlp spells it 'tv'",
        "web_embded": "typo of 'web_embedded'",
    }


def test_the_tree_actually_configures_a_player_client():
    """Guard the guard: if the AST scan ever finds nothing, it is lying.

    A scan that silently matches nothing is the same failure as a name yt-dlp
    silently ignores - it reports success while checking nothing.
    """
    found = _configured_clients()
    assert found, (
        "no player_client list literal found in backend/ - the AST scan is "
        "broken and every other test in this file is vacuous"
    )


@pytest.mark.parametrize("where,clients", _configured_clients(),
                         ids=[w for w, _ in _configured_clients()])
def test_configured_clients_are_supported(where, clients):
    """A configured name must exist in the installed yt-dlp's client table."""
    known = _innertube_clients()
    bad = [c for c in clients if c not in known]
    assert not bad, (
        f"{where} configures player_client {bad}, which the installed yt-dlp "
        f"does not support. yt-dlp will log 'Skipping unsupported client' and "
        f"SILENTLY fall back to its default client set (_video.py:2989 then "
        f"3001-3002), so this change is a no-op that looks like it worked. "
        f"Supported here: {sorted(known)}"
    )


def test_no_known_lookalike_names_are_configured():
    """Named lookalikes fail with a fix, not just a diff of two lists."""
    known = _innertube_clients()
    hints = _known_bad_names()
    offenders: dict[str, list[str]] = {}
    for where, clients in _configured_clients():
        for c in clients:
            if c in hints and c not in known:
                offenders.setdefault(c, []).append(where)
    assert not offenders, (
        f"{offenders}; " + "; ".join(
            f"did you mean {k.split('_embded')[0]!r}? {v}" for k, v in hints.items()
            if k in offenders)
    )


def test_the_default_client_table_is_read_from_the_installed_package():
    """Pins the premise: the check reads the installed yt-dlp, not a copy.

    If this ever hardcodes a client list, the guard rots the next time yt-dlp
    ships a rename, and it fails safe-looking instead of safe.
    """
    src = Path(__file__).read_text(encoding="utf-8")
    assert "INNERTUBE_CLIENTS" in src
    assert not re.search(r"=\s*\{[^}]*['\"]web['\"].*\}", src), (
        "a hardcoded client set leaked into this test; import it from "
        "yt_dlp.extractor.youtube._video instead"
    )
