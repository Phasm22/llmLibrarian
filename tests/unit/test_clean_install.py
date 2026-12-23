"""First-run install behaviour that only shows on a machine with no prior state."""

from __future__ import annotations

import json
import re
import stat
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import pal

ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()


@pytest.fixture
def clean_mac(monkeypatch, tmp_path: Path):
    """A checkout with a launchd template, no .env.mcp, and no real launchctl."""
    repo = tmp_path / "checkout"
    (repo / "deploy" / "launchd").mkdir(parents=True)
    (repo / "src").mkdir()
    for name in ("cli.py", "pyproject.toml"):
        (repo / name).write_text("")
    template = "deploy/launchd/com.tjm4.llmlibrarian-mcp.plist"
    (repo / template).write_text((ROOT / template).read_text())
    agents = tmp_path / "LaunchAgents"
    for key in ("LLMLI_MCP_ENV_FILE", "LLMLIBRARIAN_MCP_URL", "LLMLIBRARIAN_MCP_PORT", "LLMLIBRARIAN_CHROMA_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLMLIBRARIAN_DB", str(tmp_path / "my index"))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(pal, "PAL_HOME", tmp_path / ".pal")
    monkeypatch.setattr(pal.jobsrt, "supported_service_manager", lambda *_: "launchd")
    monkeypatch.setattr(pal.jobsrt, "launchd_agents_dir", lambda *_: agents)
    monkeypatch.setattr(pal, "_mcp_port_preflight", lambda: None)
    commands: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(pal.subprocess, "run", fake_run)
    return repo, agents, commands


def test_mcp_install_creates_a_private_read_only_env_file(clean_mac):
    repo, agents, commands = clean_mac
    res = runner.invoke(pal.app, ["mcp", "install"])
    assert res.exit_code == 0, res.output
    env_file = repo / ".env.mcp"
    env = pal._parse_env_file(env_file)
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert len(env["LLMLIBRARIAN_MCP_AUTH_TOKEN"]) == 64
    assert env["LLMLIBRARIAN_MCP_AUTH_TOKEN"] not in res.output
    assert env["LLMLIBRARIAN_MCP_HOST"] == "127.0.0.1"
    assert env["LLMLIBRARIAN_MCP_ENABLE_WRITE_TOOLS"] == "false"
    assert env["LLMLIBRARIAN_DB"].endswith("my index")
    # No Chroma service here, so the server must not be told to use one.
    assert "LLMLIBRARIAN_CHROMA_HOST" not in env
    assert (agents / "com.llmlibrarian.mcp.plist").exists()
    assert any(cmd[:2] == ["launchctl", "load"] for cmd in commands)


def test_mcp_install_after_chroma_uses_the_chroma_server(clean_mac):
    repo, agents, _ = clean_mac
    agents.mkdir()
    (agents / "com.llmlibrarian.chroma.plist").write_text("")
    assert runner.invoke(pal.app, ["mcp", "install", "--allow-writes"]).exit_code == 0
    env = pal._parse_env_file(repo / ".env.mcp")
    assert env["LLMLIBRARIAN_CHROMA_HOST"] == "127.0.0.1"
    assert env["LLMLIBRARIAN_MCP_ENABLE_WRITE_TOOLS"] == "true"
    assert pal._watch_write_problem() is None


def test_mcp_install_never_rewrites_an_existing_env_file(clean_mac):
    repo, _, _ = clean_mac
    text = "LLMLIBRARIAN_MCP_AUTH_TOKEN=real-token\n"
    (repo / ".env.mcp").write_text(text)
    assert runner.invoke(pal.app, ["mcp", "install"]).exit_code == 0
    assert (repo / ".env.mcp").read_text() == text
    refused = runner.invoke(pal.app, ["mcp", "install", "--allow-writes"])
    assert refused.exit_code == 1
    assert "LLMLIBRARIAN_MCP_ENABLE_WRITE_TOOLS=true" in refused.output
    assert (repo / ".env.mcp").read_text() == text


def test_mcp_install_refuses_the_example_placeholder_token(clean_mac):
    repo, agents, commands = clean_mac
    (repo / ".env.mcp").write_text((ROOT / ".env.mcp.example").read_text())
    res = runner.invoke(pal.app, ["mcp", "install"])
    assert res.exit_code == 1
    assert "openssl rand" in res.output
    assert not agents.exists() and commands == []


def test_daemon_install_fails_when_watchers_could_not_write(clean_mac, monkeypatch):
    monkeypatch.setattr(pal, "_sync_daemon_services", lambda emit_output=True: 0)
    assert runner.invoke(pal.app, ["mcp", "install"]).exit_code == 0
    res = runner.invoke(pal.app, ["daemon", "install"])
    assert res.exit_code == 1
    assert "LLMLIBRARIAN_MCP_ENABLE_WRITE_TOOLS=true" in res.output
    assert "LLMLIBRARIAN_MCP_AUTH_TOKEN_SCOPES=read,write" in res.output


def test_purge_data_still_works_after_a_plain_uninstall(clean_mac, tmp_path: Path):
    db = tmp_path / "my index"
    db.mkdir()
    (tmp_path / ".pal" / "logs").mkdir(parents=True)
    assert "Nothing installed." in runner.invoke(pal.app, ["uninstall", "--yes"]).output
    assert db.exists()
    res = runner.invoke(pal.app, ["uninstall", "--purge-data", "--yes"])
    assert res.exit_code == 0, res.output
    assert str(db) in res.output
    assert not db.exists() and not (tmp_path / ".pal" / "logs").exists()


def test_launcher_refuses_the_example_placeholder_token():
    res = subprocess.run(
        ["bash", str(ROOT / "scripts" / "run_mcp_http.sh")],
        env={"PATH": "/usr/bin:/bin", "LLMLI_MCP_ENV_FILE": str(ROOT / ".env.mcp.example")},
        capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 1
    assert "example placeholder" in res.stderr


def test_env_example_has_no_machine_specific_paths():
    assert "/Users/" not in (ROOT / ".env.mcp.example").read_text()


def test_mcpb_manifest_references_declared_user_config():
    manifest = json.loads((ROOT / "manifest.json").read_text())
    used = set(re.findall(r"\$\{([^}]+)\}", json.dumps(manifest["server"])))
    assert used == {f"user_config.{key}" for key in manifest["user_config"]}


def test_mcpb_pack_contains_everything_the_project_build_needs(tmp_path: Path):
    import sys
    import zipfile

    out = tmp_path / "x.mcpb"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "pack_mcpb.py"), str(out)], check=True)
    names = set(zipfile.ZipFile(out).namelist())
    assert {"manifest.json", "mcp_server.py", "pyproject.toml", "uv.lock", "pal_registry.py",
            "scripts/run_mcp_http.sh", "src/state.py"} <= names
    assert not any(Path(n).name.startswith(".env") or n.startswith("tests/") for n in names)
