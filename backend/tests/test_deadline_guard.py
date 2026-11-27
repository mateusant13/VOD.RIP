"""The opt-in per-test deadline stays inert by default and surfaces its budget."""

import threading


def _guard_module(pytestconfig):
    """The conftest pytest actually loaded, not any other `conftest` on sys.path."""
    for plugin in pytestconfig.pluginmanager.get_plugins():
        path = str(getattr(plugin, "__file__", "") or "").replace("\\", "/")
        if path.endswith("/backend/conftest.py"):
            return plugin
    raise AssertionError("backend/conftest.py was not loaded as a pytest plugin")


def test_deadline_guard_is_inert_without_env(pytestconfig, monkeypatch):
    """No env var: the fast test runs and no watchdog thread is armed."""
    monkeypatch.delenv("VODRIP_TEST_DEADLINE_SEC", raising=False)
    assert _guard_module(pytestconfig)._deadline_seconds() is None
    assert not [t for t in threading.enumerate() if t.name == "vodrip-test-deadline"]
    assert 1 + 1 == 2


def test_configured_deadline_is_surfaced(pytestconfig, monkeypatch):
    """A configured value reaches the guard instead of being silently ignored."""
    monkeypatch.setenv("VODRIP_TEST_DEADLINE_SEC", "1.25")
    assert _guard_module(pytestconfig)._deadline_seconds() == 1.25
