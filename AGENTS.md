---
description: Read before any code change in this repo — operational contracts, runtime/deploy rules, and the invariants that override every other doc.
type: doc
alwaysApply: true
updated: 2026-11-21
---

# AGENTS

Primary source of truth for coding agents in this repo.

If any other document conflicts with this file, follow `AGENTS.md`.

## What this project is (read first)

llmLibrarian is a **local personal knowledge index**: folders → chunks in Chroma → retrieval tools for assistants or CLI. It is **not** a chat product; it is a **context engine** with deterministic ingest, registry/manifest state, and observable repair paths.

**Human story:** [README.md](README.md) and [docs/GUIDE.md](docs/GUIDE.md).  
**Contracts:** [docs/TECH.md](docs/TECH.md), [docs/orchestration-matrix.md](docs/orchestration-matrix.md).

Agent priorities:

1. Keep behavior **deterministic and observable** (no hidden memory, no prompt-only routing flags).
2. Prefer **MCP tools** when the HTTP MCP server is available; otherwise `pal` then `llmli`.
3. Keep docs and tests aligned with **current** tool names and command behavior.

## MCP tools (actual names)

Do not use outdated names like `retrieve` / `retrieve_bulk`. Current surface:

| Tool | Use |
|------|-----|
| `health` | DB, chroma transport, query health, HNSW audit |
| `list_silos` | Slugs, chunk counts, staleness (`check_staleness=True`) |
| `capabilities` | Supported file types |
| `query_personal_knowledge` | Primary retrieval → chunks (no LLM in MCP) |
| `multi_query_knowledge` | Parallel queries, merged chunks |
| `explain_retrieval` | Debug hybrid/vector signals |
| `recent_queries` | Audit past queries: text, silo scope, per-source-file chunk breakdown, and the calling client (`client=` filters by label/app/session) |
| `find_files` | Manifest-only path/date search |
| `read_document` | Read one indexed file in order, paged (`next_start_chunk`); index-only, never disk |
| `ask_image` | Re-read photos with the local vision model; `files=[...]` (≤4) in one call, or none to use the best matches |
| `add_silo` | Index path (`confirm=True`; `private=True` for local-only corpora) |
| `set_silo_privacy` | Flag a silo local-only, or clear it (`confirm=True`) |
| `trigger_reindex` | Incremental reindex (`confirm=True`; **not** right after `add_silo`) |
| `repair_silo` | Hard wipe + re-index silo |
| `update_file` / `remove_file` | Single-file maintenance |
| `watch_coverage` | Read-only daemon/bookmark diagnostics |
| `inspect_silo` | Per-file chunk counts |
| `session_context` | One-call bootstrap: roster + compact health + recommended actions |
| `mcp_runtime_status` | MCP/chroma runtime visibility (pid lock, process count, transport) |

MCP returns **chunks**; the host model answers. Local synthesis: `pal ask` / `llmli ask` (Ollama).
MCP tool docstrings follow: **Use when / Do not use when / Pairs with**.

### Two scoping rules that are enforced, not advisory

**Private silos.** A silo with `private: true` is skipped by every *unscoped*
`query_personal_knowledge`, `multi_query_knowledge`, and `find_files`, and by
automatic scope binding. It is reachable only when a caller passes that exact
`silo=`. Unscoped responses carry `excluded_private_silos` + `privacy_note` —
read them before reporting an absence. For a private corpus, prefer telling the
user to run `pal ask --in <slug>` over pulling values into a cloud context.
The tax ledger obeys the same rule (`tax.ledger.load_tax_ledger_rows`). An
endpoint started with `LLMLIBRARIAN_MCP_PRIVATE_READS=none` refuses private
silos even by exact slug and lists only a count, unless
`LLMLIBRARIAN_MCP_PRIVATE_READS_ALLOW` names specific slugs; writes are unaffected.

**Empty results name a next step.** Every MCP retrieval response with no chunks
carries `recommended_action {tool, args, reason}`; follow it rather than
rephrasing. A repeated identical call returns `repeat_of` / `repeat_notice`.

**Silos are machine-local.** The Mac and the Linux PC keep separate databases
over separate filesystems; the Obsidian vault syncs, the index does not. Every
registry row carries `host`, and `session_context` returns `host` +
`indexed_by_hosts`. A silo named in notes or memory but missing from
`list_silos` is **not on this machine** — report that, not "empty" and not
"broken index".

## Host runtime (`pc-stacks`) — Linux PC only

On TJ's Linux desktop, Chroma + MCP + watchers are **cold at login**. Before MCP tools or `:8765` health checks:

```bash
pc-stacks status
pc-stacks up llmlibrarian   # if cold
```

Canonical index: [`/home/tj/bin/README.md`](/home/tj/bin/README.md). Traceability: **PC Idle Quietdown** plan (Cursor plans, Jul 2025).

None of this exists on the Mac. There, the same three services are launchd user agents managed through `pal chroma|mcp|daemon`, and the macOS status app (`macos/`) shows their state. Do not run `pc-stacks` on Darwin and do not read its absence as a broken stack.

## Session-start checklist (MCP)

0. **Linux PC only:** confirm the stack is warm (`pc-stacks status` or `curl -fsS http://127.0.0.1:8765/healthz`); if not, `pc-stacks up llmlibrarian`. On the Mac there is no `pc-stacks` — services are launchd agents (`pal mcp status`, `pal chroma status`), and the roster is a different set of silos.
1. Prefer `session_context(check_staleness=True)` before retrieval.
2. If `is_stale: true` and `stale_file_count` is substantial → `trigger_reindex` before querying.
3. If `stale_file_count` is small (≤2–3) **and** `newest_source_mtime_iso` matches the silo `updated` timestamp → treat as index race noise; skip reindex.
4. `db_exists: false` → fix `LLMLIBRARIAN_DB` in the MCP launch env before any retrieval.
5. `health()` → `chroma_transport`: if `embedded` and MCP is up, CLI ingest may be blocked; use server mode (`LLMLIBRARIAN_CHROMA_HOST`, `pal chroma start`) — [docs/CHROMA_AND_STACK.md](docs/CHROMA_AND_STACK.md).

If retrieval returns **zero chunks** with no `error`, do **not** assume the KB is empty. Cross-check `session_context`/`list_silos` (`chunks_count`, `has_index_errors`, `has_ingest_failures`) and call `health`.

Use **`pal`** / **`llmli`** when MCP is unavailable or for flags not on tools (repair-ladder, rehydrate, trace, etc.).

**Orchestration:** [docs/orchestration-matrix.md](docs/orchestration-matrix.md). Ingest: `orchestration.ingest.run_ingest` → `ingest.run_add`.

## Canonical workflows

### Setup

```bash
uv venv && source .venv/bin/activate && uv sync
```

### Ingest

```bash
pal pull /path/to/folder
# llmli add /path/to/folder
```

With MCP + watchers: prefer server mode; writes via `add_silo` / `trigger_reindex` when MCP holds the DB.

### Query

```bash
pal ask --in <silo> "question"
pal ask --unified "question"
# Agent/shell retrieve (no Ollama): llmli query / pal query — see docs/cli-for-agents.md
llmli --json ls
llmli query --in <silo> "question"
llmli schema   # self-describing CLI surface
```

### Diagnose

```bash
pal ls --status
pal activity --window 7d   # what changed / was searched / needs attention (private silos: name and counts, no paths or query text)
pal inspect <silo> --top 20
llmli status --json
llmli repair-ladder
llmli rehydrate --dry-run
llmli --version   # commit + install path (stale global installs)
```

### Test

```bash
uv run pytest -q tests/unit tests/contract
```

**Agent CLI contract:** [docs/cli-for-agents.md](docs/cli-for-agents.md) — `--json`, confirm/`--dry-run`, MCP-parity `query`/`multi-query`/`read`/`find`, busy exit `3`.

## Command notes

- `pal` — operator CLI (pull, ask, ls, daemon, chroma service).
- `llmli` — engine CLI (scripting, repair, rehydrate, log).
- `pal sync` — refresh dev self-silo `__self__` when needed.
- **After `mcp_server.py` / `src/` changes: `pc-stacks redeploy llmlibrarian`.** systemd services keep serving the code they imported at startup — a process from last week outlives every fix since. `redeploy` restarts MCP + watchers (leaving `chroma run` up) and prints each unit's start time so you can confirm the running process is the one you just changed.
- **Claude Desktop MCP (.mcpb):** after `mcp_server.py` changes, `pal extension pack` when `LLMLIBRARIAN_MCP_PACK_CMD` is set. `pal ls --status` / `pal sync` warn on stale pack hash.
- **HTTP MCP auth fails closed.** `LLMLIBRARIAN_MCP_REQUIRE_AUTH` defaults to `true`; the process refuses to start HTTP MCP without `LLMLIBRARIAN_MCP_AUTH_TOKEN(S)`. `/healthz` stays open. Write tools are off unless `LLMLIBRARIAN_MCP_ENABLE_WRITE_TOOLS=true` **and** the caller token has the `write` scope. Bind defaults to `127.0.0.1`; public Funnel exposure is not supported. See `.env.mcp.example` and [docs/MCP_TAILSCALE_FUNNEL.md](docs/MCP_TAILSCALE_FUNNEL.md).
- **The watch fleet is a write client.** Every watcher calls `add_silo` at startup and `update_file` / `remove_file` per change, so turning write tools off — or leaving the caller token read-only, which a bare `LLMLIBRARIAN_MCP_AUTH_TOKEN` is by default (`LLMLIBRARIAN_MCP_AUTH_TOKEN_SCOPES` defaults to `read`) — stops **all** indexing, not just operator commands. `/healthz` still answers 200 throughout, so `pal mcp status` looks fine while the index silently goes stale. Give pal its own `write`-scoped entry in `LLMLIBRARIAN_MCP_AUTH_TOKENS` rather than widening the shared read token, and after changing either flag confirm with `pal ls --status` that silos are still being updated.
  - The failure mode this caused on 2026-11-15, **MacBook only**: watchers exited on the refusal, launchd's `KeepAlive` restarted them ~10s later, and 27 of them re-attempting six times a minute tripped the server's own 60/min rate limit, which kept the failure alive and wrote ~1.7 GB of one repeated line into `~/.pal/logs/*.stderr.log`. The **Linux PC** was never affected: its systemd units are capped by `StartLimitIntervalSec`/`StartLimitBurst`, which launchd has no equivalent of. Watchers now hold a failed startup open (`LLMLIBRARIAN_WATCH_FAIL_HOLD`, default 300s, supervised runs only — a foreground `pal pull --watch` still fails fast), and `render_launchd_plist` sets a `ThrottleInterval`. A log directory growing by the hundreds of MB is the signal to look for a crash loop, not a busy index.
- **stdio MCP: one exception, and it is not free.** The *plugin* ships no stdio entry — every client reaches the one HTTP server, because a stdio entry spawns a server per client and makes bugs unreproducible across sessions. The exception is this repo's root `.mcp.json`, which is stdio on purpose so a checkout opened in Claude Code can drive its own copy of the code under edit. That is tolerable only because it sets `LLMLIBRARIAN_CHROMA_HOST`/`PORT`: those processes are HTTP clients of the single `chroma run`, never second embedded writers. Drop those two variables and this is the corruption case.
  - The cost is real: on a dev machine those processes accumulate — nine live `llmLibrarian-mcp:stdio` processes were counted on the Mac at one point, one per session ever opened. Run `mcp_runtime_status` to see what is actually alive before concluding a fix did not take; a stale stdio server serves the code it imported at startup.
  - `.mcp.json` must stay **machine-portable**. It previously hardcoded `/home/tj/Desktop/llmLibrarian`, so every Mac session failed with `ENOENT` on a path that only exists on the Linux box. Paths in it go through `${LLMLIBRARIAN_HOME:-.}` / `${LLMLIBRARIAN_DB:-./my_brain_db}`; never commit an absolute home directory.
- `pal ask in <silo> "..."` → normalized to `--in`.

## Documentation policy

- User-facing narrative: README + [docs/GUIDE.md](docs/GUIDE.md).
- Behavior contracts: TECH, orchestration-matrix, CHROMA_AND_STACK.
- Remove stale implementation diaries from active guidance; do not resurrect one-off handoffs in AGENTS.

## Agent guardrails

- Run unit tests for touched behavior before finishing.
- Do not add broad config surfaces unless required.
- Keep changes focused and reversible.
- Do not call `trigger_reindex` immediately after `add_silo` (documented race / lock hazard).
