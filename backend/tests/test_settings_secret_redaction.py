"""The settings payload must never echo a write-only secret — and must keep the
presence flags the UI actually renders.

report.md #30 (security): ``youtube_po_token`` was serialized in plaintext by
GET /api/settings. It is a bearer credential for YouTube, the frontend never
reads it (`src/types.ts` is the only mention in the tree), and the POST path
treats ``None`` as "leave unchanged" — so redacting it cannot wipe it.

THE RULE: a secret that reaches the server once is echoed back zero times; a
flag the UI draws (``ai_api_key_set``) still answers "is one stored?" without
carrying the value.

Run from the backend directory:
    python -m pytest tests/test_settings_secret_redaction.py -q -p no:cacheprovider

No lifespan, no daemons: a bare app carrying only the settings router, and the
store seam patched at ``_load_settings_with_reconcile`` so no file is read or
written.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from models.schemas import AppSettings
from routers import settings as settings_router

PO_TOKEN = "po-token-SENTINEL-9f1c"
AI_KEY = "sk-SENTINEL-2b7e"
BRIDGE = "bridge-SENTINEL-44aa"


@pytest.fixture
def client(monkeypatch):
    stored = AppSettings(
        youtube_po_token=PO_TOKEN,
        ai_api_key=AI_KEY,
        cookie_bridge_token=BRIDGE,
    )
    monkeypatch.setattr(settings_router, "_load_settings_with_reconcile", lambda: stored)
    app = FastAPI()
    app.include_router(settings_router.router)
    return TestClient(app), stored


def test_get_settings_echoes_no_secret(client):
    c, _stored = client
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    r = c.get("/api/settings")
    assert r.status_code == 200, r.text[:400]
    body = r.text
    assert PO_TOKEN not in body, "youtube_po_token leaked in the settings payload"
    assert AI_KEY not in body, "ai_api_key leaked in the settings payload"
    assert BRIDGE not in body, "cookie_bridge_token leaked in the settings payload"
    payload = r.json()
    assert payload["youtube_po_token"] == ""
    assert payload["ai_api_key"] == ""
    assert payload["cookie_bridge_token"] == ""


def test_the_presence_flag_survives_redaction(client):
    """The UI draws a mask from this flag; redaction must not erase it."""
    c, _stored = client
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    payload = c.get("/api/settings").json()
    assert payload["ai_api_key_set"] is True


def test_redaction_does_not_mutate_the_stored_object(client):
    """The response copy is redacted; the live settings object keeps the secret
    so the app can still use it (a redaction that zeroed the store would be a
    data-loss bug wearing a security fix)."""
    c, stored = client
    # fail-fast-ok: in-process TestClient; the suite's pytest --timeout is the ceiling
    c.get("/api/settings")
    assert stored.youtube_po_token == PO_TOKEN
    assert stored.ai_api_key == AI_KEY
    assert stored.cookie_bridge_token == BRIDGE
