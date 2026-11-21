"""Regression tests for the watcher restart storm of 2026-11-15..21.

A security change turned the MCP *write* tools off by default. Every watcher
calls add_silo at startup and update_file per change, so all 27 of them began
failing on startup. Each failure exited non-zero, launchd's KeepAlive restarted
the process ~10s later, and 27 watchers re-attempting six times a minute tripped
the server's own 60/min rate limit — which kept the failure alive and wrote
~1.7 GB of one repeated line into stderr.

Four separate defects let a standing config error become a self-sustaining loop:

1. a retryable 429 reached the caller as a fatal error;
2. the caller exited on it, straight into the supervisor's arms;
3. the generated launchd plists had no ThrottleInterval (systemd's units were
   already capped by StartLimitBurst, so the storm was macOS-only);
4. a watcher unit that pinned LLMLIBRARIAN_MCP_PATH silently skipped loading the
   bearer token, so turning auth on would have traded 403s for 401s.
"""
import json
import os
from pathlib import Path

import pytest

import pal


# --- 1. a rate-limited call is retried, not raised -------------------------

_RATE_LIMIT_BODY = json.dumps(
    {
        "api": "error/v1",
        "error": {
            "code": "rate_limited",
            "message": "llmlibrarian MCP: read_cheap rate limit exceeded (60/min)",
            "retryable": True,
            "retry_after_s": 2,
        },
    }
)


def test_http_error_exposes_servers_retry_after():
    exc = pal._MCPHTTPError(429, _RATE_LIMIT_BODY)
    assert exc.retryable is True
    assert exc.retry_after_s == 2.0


def test_non_rate_limit_status_is_not_retryable():
    # A missing write tool is a standing config error; retrying cannot fix it.
    assert pal._MCPHTTPError(403, "forbidden").retryable is False
    assert pal._MCPHTTPError(404, "nope").retryable is False
    assert pal._MCPHTTPError(401, "unauthorized").retryable is False


def test_malformed_error_body_yields_no_retry_after():
    exc = pal._MCPHTTPError(429, "<html>Too Many Requests</html>")
    assert exc.retryable is True
    assert exc.retry_after_s is None


def test_post_retries_a_429_then_succeeds(monkeypatch):
    calls = {"n": 0}
    slept: list[float] = []

    def fake_post(body, timeout):
        calls["n"] += 1
        if calls["n"] < 3:
            raise pal._MCPHTTPError(429, _RATE_LIMIT_BODY)
        return {"id": body["id"], "result": {"ok": True}}

    monkeypatch.setattr(pal, "_mcp_post", fake_post)
    monkeypatch.setattr(pal.time, "sleep", lambda s: slept.append(s))

    reply = pal._mcp_post_with_retry({"id": 1}, 5.0)
    assert reply == {"id": 1, "result": {"ok": True}}
    assert calls["n"] == 3
    # Waited both times, honouring the server's retry_after_s floor.
    assert len(slept) == 2
    assert all(s >= 2.0 for s in slept)


def test_post_gives_up_after_bounded_attempts(monkeypatch):
    calls = {"n": 0}

    def always_limited(body, timeout):
        calls["n"] += 1
        raise pal._MCPHTTPError(429, _RATE_LIMIT_BODY)

    monkeypatch.setattr(pal, "_mcp_post", always_limited)
    monkeypatch.setattr(pal.time, "sleep", lambda s: None)

    with pytest.raises(pal._MCPHTTPError):
        pal._mcp_post_with_retry({"id": 1}, 5.0)
    # Bounded: a watcher must not retry forever and never report the problem.
    assert calls["n"] == pal._MCP_RETRY_ATTEMPTS


def test_post_does_not_retry_a_permanent_error(monkeypatch):
    calls = {"n": 0}

    def forbidden(body, timeout):
        calls["n"] += 1
        raise pal._MCPHTTPError(403, "write tools disabled")

    monkeypatch.setattr(pal, "_mcp_post", forbidden)
    monkeypatch.setattr(pal.time, "sleep", lambda s: pytest.fail("slept on a permanent error"))

    with pytest.raises(pal._MCPHTTPError):
        pal._mcp_post_with_retry({"id": 1}, 5.0)
    assert calls["n"] == 1


# --- 2. a fatal startup holds the process instead of exiting hot ----------

@pytest.fixture(autouse=True)
def _clean_hold_env():
    keys = ["LLMLIBRARIAN_WATCH_FAIL_HOLD", "LLMLIBRARIAN_WATCH_SUPERVISED"]
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_supervised_watcher_holds_before_exiting(monkeypatch):
    os.environ["LLMLIBRARIAN_WATCH_SUPERVISED"] = "1"
    slept: list[float] = []
    monkeypatch.setattr(pal.time, "sleep", lambda s: slept.append(s))

    rc = pal._watch_startup_hold("initial MCP add_silo failed: write tools disabled")

    assert rc == 1
    # One attempt per window instead of six a minute.
    assert slept == [300.0]


def test_foreground_watcher_fails_fast(monkeypatch):
    # No supervisor marker: a human at a terminal gets the error immediately
    # rather than an apparent five-minute hang.
    monkeypatch.setattr(pal.time, "sleep", lambda s: pytest.fail("foreground run slept"))
    assert pal._watch_startup_hold("boom") == 1


def test_hold_window_is_overridable(monkeypatch):
    os.environ["LLMLIBRARIAN_WATCH_SUPERVISED"] = "1"
    os.environ["LLMLIBRARIAN_WATCH_FAIL_HOLD"] = "30"
    slept: list[float] = []
    monkeypatch.setattr(pal.time, "sleep", lambda s: slept.append(s))
    pal._watch_startup_hold("boom")
    assert slept == [30.0]


def test_hold_can_be_disabled_even_when_supervised(monkeypatch):
    os.environ["LLMLIBRARIAN_WATCH_SUPERVISED"] = "1"
    os.environ["LLMLIBRARIAN_WATCH_FAIL_HOLD"] = "0"
    monkeypatch.setattr(pal.time, "sleep", lambda s: pytest.fail("slept with hold disabled"))
    assert pal._watch_startup_hold("boom") == 1


# --- 3. the launchd plist carries a restart floor -------------------------

def _render_plist(tmp_path):
    import plistlib

    from jobs_runtime import JobSpec, render_launchd_plist

    job = JobSpec(
        id="job-1",
        kind="watch",
        slug="recipes-55cf8f91",
        source_path=str(tmp_path / "Recipes"),
        service_name="io.llmlibrarian.watch.recipes-55cf8f91",
        log_path=str(tmp_path / "watch.log"),
        interval=3600.0,
        debounce=30.0,
    )
    xml = render_launchd_plist(
        job,
        python_executable="/usr/bin/python3",
        pal_path="/opt/llmLibrarian/pal.py",
        workdir="/opt/llmLibrarian",
        env={},
    )
    return plistlib.loads(xml.encode("utf-8"))


def test_launchd_plist_throttles_restarts(tmp_path):
    from jobs_runtime import WATCH_THROTTLE_SECONDS

    payload = _render_plist(tmp_path)
    assert payload["KeepAlive"] is True
    # Without this launchd restarts a failing watcher every 10s, forever.
    assert payload["ThrottleInterval"] == WATCH_THROTTLE_SECONDS
    assert WATCH_THROTTLE_SECONDS >= 60


def test_launchd_plist_marks_the_watcher_supervised(tmp_path):
    payload = _render_plist(tmp_path)
    assert payload["EnvironmentVariables"]["LLMLIBRARIAN_WATCH_SUPERVISED"] == "1"


def test_systemd_unit_still_caps_start_attempts(tmp_path):
    from jobs_runtime import JobSpec, render_systemd_unit

    job = JobSpec(
        id="job-1",
        kind="watch",
        slug="recipes-55cf8f91",
        source_path=str(tmp_path / "Recipes"),
        service_name="io.llmlibrarian.watch.recipes-55cf8f91",
        log_path=str(tmp_path / "watch.log"),
        interval=3600.0,
        debounce=30.0,
    )
    unit = render_systemd_unit(
        job,
        python_executable="/usr/bin/python3",
        pal_path="/opt/llmLibrarian/pal.py",
        workdir="/opt/llmLibrarian",
        env={},
    )
    assert "StartLimitBurst=3" in unit
    assert 'Environment="LLMLIBRARIAN_WATCH_SUPERVISED=1"' in unit


# --- 4. pinned routing must not suppress the bearer token ----------------

_ROUTING_KEYS = [
    "LLMLIBRARIAN_MCP_URL",
    "LLMLIBRARIAN_MCP_HOST",
    "LLMLIBRARIAN_MCP_PORT",
    "LLMLIBRARIAN_MCP_PATH",
    "LLMLIBRARIAN_MCP_BEARER_TOKEN",
]


@pytest.fixture
def env_mcp(tmp_path):
    saved = {k: os.environ.get(k) for k in _ROUTING_KEYS + ["LLMLI_MCP_ENV_FILE"]}
    for k in saved:
        os.environ.pop(k, None)
    path = tmp_path / ".env.mcp"
    path.write_text(
        "LLMLIBRARIAN_MCP_HOST=127.0.0.1\n"
        "LLMLIBRARIAN_MCP_PORT=8766\n"
        "LLMLIBRARIAN_MCP_PATH=/mcp\n"
        "LLMLIBRARIAN_MCP_AUTH_TOKEN=s3cret-token\n"
        "LLMLIBRARIAN_MCP_REQUIRE_AUTH=true\n"
    )
    os.environ["LLMLI_MCP_ENV_FILE"] = str(path)
    yield path
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_pinned_path_still_loads_the_token(env_mcp):
    # What the generated watcher units actually do: pin routing, carry no token.
    os.environ["LLMLIBRARIAN_MCP_PATH"] = "/mcp"
    pal._ensure_mcp_client_env()
    assert os.environ.get("LLMLIBRARIAN_MCP_BEARER_TOKEN") == "s3cret-token"


def test_pinned_routing_is_left_exactly_as_given(env_mcp):
    # Loading the token must not drag the file's other routing keys in and move
    # the port out from under an explicit host/path.
    os.environ["LLMLIBRARIAN_MCP_HOST"] = "127.0.0.1"
    os.environ["LLMLIBRARIAN_MCP_PATH"] = "/mcp"
    pal._ensure_mcp_client_env()
    assert os.environ.get("LLMLIBRARIAN_MCP_PORT") is None
    assert pal._mcp_url() == "http://127.0.0.1:8765/mcp"


def test_an_explicit_token_is_never_overwritten(env_mcp):
    os.environ["LLMLIBRARIAN_MCP_PATH"] = "/mcp"
    os.environ["LLMLIBRARIAN_MCP_BEARER_TOKEN"] = "mine"
    pal._ensure_mcp_client_env()
    assert os.environ["LLMLIBRARIAN_MCP_BEARER_TOKEN"] == "mine"


def test_unpinned_client_still_gets_routing_and_token(env_mcp):
    pal._ensure_mcp_client_env()
    assert os.environ.get("LLMLIBRARIAN_MCP_PORT") == "8766"
    assert os.environ.get("LLMLIBRARIAN_MCP_BEARER_TOKEN") == "s3cret-token"


def test_no_token_is_loaded_when_the_server_has_auth_off(tmp_path):
    saved = {k: os.environ.get(k) for k in _ROUTING_KEYS + ["LLMLI_MCP_ENV_FILE"]}
    for k in saved:
        os.environ.pop(k, None)
    try:
        path = tmp_path / ".env.mcp"
        path.write_text(
            "LLMLIBRARIAN_MCP_PATH=/mcp\n"
            "LLMLIBRARIAN_MCP_AUTH_TOKEN=s3cret-token\n"
            "LLMLIBRARIAN_MCP_REQUIRE_AUTH=false\n"
        )
        os.environ["LLMLI_MCP_ENV_FILE"] = str(path)
        os.environ["LLMLIBRARIAN_MCP_PATH"] = "/mcp"
        pal._ensure_mcp_client_env()
        assert os.environ.get("LLMLIBRARIAN_MCP_BEARER_TOKEN") is None
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
