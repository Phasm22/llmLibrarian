"""The HTTP server keeps answering while a silo folder scan is stuck.

macOS suspends the first access to a guarded folder (~/Documents, ~/Desktop, …)
until someone answers the permission prompt. That wait must not hold the event loop.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request

import pytest
import uvicorn

import image_embeddings
import mcp_server
from mcp_server import HealthState


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post_tool_call(port: int, name: str) -> str:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        data=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}
        ).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    with urllib.request.urlopen(request, timeout=5) as resp:
        return resp.read().decode()


@pytest.fixture
def blocked_server(monkeypatch, tmp_path):
    """A real ``_serve_http`` server whose only silo folder never answers."""
    scanning, release = threading.Event(), threading.Event()

    def _stuck_scan(_path):
        scanning.set()
        release.wait(30)
        return True

    servers: list[uvicorn.Server] = []

    class _RecordedServer(uvicorn.Server):
        def __init__(self, config):
            super().__init__(config)
            servers.append(self)

    db = tmp_path / "db"
    db.mkdir()
    port = _free_port()
    for name in ("LLMLIBRARIAN_MCP_LITE_PATH", "LLMLIBRARIAN_MCP_PATH", "LLMLIBRARIAN_MCP_AUTH_TOKEN", "LLMLIBRARIAN_MCP_AUTH_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLMLIBRARIAN_MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("LLMLIBRARIAN_MCP_PORT", str(port))
    monkeypatch.setenv("LLMLIBRARIAN_MCP_REQUIRE_AUTH", "0")
    monkeypatch.setattr(mcp_server, "_DB_PATH", str(db))
    monkeypatch.setattr(mcp_server, "_db_present_last", None)
    monkeypatch.setattr(mcp_server, "_HEALTH", HealthState())
    monkeypatch.setattr(mcp_server, "_image_backend_watch_thread", None)
    monkeypatch.setattr(mcp_server, "IMAGE_BACKEND_WATCH_SECONDS", 86_400.0)  # one check only
    monkeypatch.setattr(mcp_server, "_IMAGE_EXTRA_STATE", {"required": False, "warned": False})
    monkeypatch.setattr(mcp_server, "_configured_silo_paths", lambda: [str(tmp_path / "Documents")])
    monkeypatch.setattr(
        image_embeddings,
        "image_backend_status",
        lambda **_kw: {"status": "missing", "reason": "x", "checked_at": 0.0},
    )
    monkeypatch.setattr(image_embeddings, "folder_has_image_files", _stuck_scan)
    monkeypatch.setattr(uvicorn, "Server", _RecordedServer)

    thread = threading.Thread(target=mcp_server._serve_http, args=("http",), daemon=True)
    thread.start()
    try:
        assert scanning.wait(20), "the startup check never reached the silo folder"
        yield port, release
    finally:
        release.set()
        for server in servers:
            server.should_exit = True
        thread.join(20)
        # Let the check finish while its patches are still in place.
        deadline = time.monotonic() + 5
        while not mcp_server._IMAGE_EXTRA_STATE["required"] and time.monotonic() < deadline:
            time.sleep(0.02)


def _healthz(port: int) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
        return json.load(resp)


def test_healthz_and_tools_answer_while_a_silo_folder_scan_is_stuck(blocked_server):
    port, release = blocked_server

    body = _healthz(port)
    assert body["ok"] is True
    assert body["image_backend"] == "missing"
    assert body["image_backend_required"] is False  # not known yet
    assert "silo_count" in _post_tool_call(port, "list_silos")
    assert not release.is_set()

    # Once the folder answers, the check completes and is reported as before.
    release.set()
    deadline = time.monotonic() + 5
    while not _healthz(port)["image_backend_required"]:
        assert time.monotonic() < deadline, "the check never finished"
        time.sleep(0.02)
