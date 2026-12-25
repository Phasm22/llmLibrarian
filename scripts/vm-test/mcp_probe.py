#!/usr/bin/env python3
"""Small MCP client for the VM checks. Standard library only; never prints a token.

    mcp_probe.py search <env.mcp> <query> <expected text>   HTTP server from its env file
    mcp_probe.py stdio <cwd> <command> [args...]            initialize + tools/list
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.request

INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "vm-test", "version": "1"},
}


def read_env(path: str) -> dict[str, str]:
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                out[key] = value.strip("'\"")
    return out


def search(env_path: str, query: str, expected: str) -> int:
    env = read_env(env_path)
    url = "http://127.0.0.1:{}{}".format(
        env.get("LLMLIBRARIAN_MCP_PORT", "8765"), env.get("LLMLIBRARIAN_MCP_PATH", "/mcp")
    )
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "query_personal_knowledge", "arguments": {"query": query, "n_results": 5}},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + env.get("LLMLIBRARIAN_MCP_AUTH_TOKEN", ""),
        },
    )
    with urllib.request.urlopen(request, timeout=60) as resp:
        text = resp.read().decode()
    if expected in text:
        print("found")
        return 0
    print("not found in reply: " + text[:300].replace("\n", " "))
    return 1


def stdio(cwd: str, command: list[str]) -> int:
    proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    timer = threading.Timer(240, proc.kill)
    timer.start()
    assert proc.stdin and proc.stdout

    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def reply(want: int) -> dict:
        for line in proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                print("non-protocol line on stdout: " + line[:160].rstrip())
                continue
            if message.get("id") == want:
                return message
        raise RuntimeError(f"server closed stdout (exit {proc.wait()})")

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT})
        reply(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = reply(2).get("result", {}).get("tools") or []
        print(f"{len(tools)} tools")
        return 0 if tools else 1
    except (RuntimeError, BrokenPipeError) as exc:
        print(f"failed: {exc}")
        return 1
    finally:
        timer.cancel()
        proc.kill()


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "search":
        sys.exit(search(*sys.argv[2:]))
    if len(sys.argv) >= 4 and sys.argv[1] == "stdio":
        sys.exit(stdio(sys.argv[2], sys.argv[3:]))
    sys.exit(__doc__)
