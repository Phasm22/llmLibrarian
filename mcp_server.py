import asyncio
import atexit
import errno
import logging
import os
import signal
import subprocess
import sys
import time
import traceback
from importlib.metadata import PackageNotFoundError, version as package_version
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

# ── MCP stdio guard ──────────────────────────────────────────────────────────
# This process communicates with the MCP client over stdout (JSON-RPC).
# Any non-JSON written to stdout corrupts the protocol stream.
# Suppress progress/warning output from HF Hub, tqdm, and transformers
# BEFORE any library imports that might trigger model loading.
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_VERBOSITY", "error")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
os.environ.setdefault("TRANSFORMERS_NO_ADVISORY_WARNINGS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("TQDM_DISABLE", "1")
# Long-lived MCP process: when another process bumps the Chroma write
# generation, exit so the MCP client restarts us with fresh ChromaDB state.
# Avoids the cross-process Rust HNSW SIGSEGV when on-disk segments are
# mutated under a cached PersistentClient.
os.environ.setdefault("LLMLIBRARIAN_EXIT_ON_STALE_GENERATION", "1")
# ─────────────────────────────────────────────────────────────────────────────

_ROOT = Path(__file__).resolve().parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

def _bootstrap_process_env() -> None:
    try:
        from env_bootstrap import bootstrap_llmlibrarian_env

        bootstrap_llmlibrarian_env(repo_root=_ROOT)
    except Exception:
        return


_bootstrap_process_env()


def _configure_reranker_for_transport(transport: str) -> None:
    """HTTP is opt-in and CPU-only; CLI/stdio retain their own policy."""
    if transport != "stdio":
        os.environ.setdefault("LLMLIBRARIAN_RERANK", "0")
        os.environ["LLMLIBRARIAN_RERANK_DEVICE"] = "cpu"


_configure_reranker_for_transport(
    os.environ.get("LLMLIBRARIAN_MCP_TRANSPORT", "stdio").strip().lower()
)

_logger = logging.getLogger("llmLibrarian.mcp")

import mcp_contract  # noqa: E402  (needs src/ on sys.path; stdlib-only)


def _looks_like_checkout(path: Path) -> bool:
    return (path / "cli.py").exists() and (path / "src").is_dir()


def _iter_editable_roots(site_root: Path) -> list[Path]:
    roots: list[Path] = []
    for pth_path in sorted(site_root.glob("*llmlibrarian*.pth")):
        try:
            for raw_line in pth_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith("import "):
                    continue
                candidate = Path(line).expanduser()
                if candidate.exists():
                    roots.append(candidate.resolve())
        except Exception:
            continue
    return roots


def _resolve_db_path() -> str:
    """Resolve DB path, falling back gracefully when env vars contain unresolved templates."""
    raw = os.environ.get("LLMLIBRARIAN_DB", "")
    # Detect unresolved Claude Desktop template variables like ${user.db_path}
    if raw and not raw.startswith("${"):
        return str(Path(raw).resolve())

    # Try to read from Claude Desktop extension settings file
    _settings_candidates = [
        Path.home() / "Library/Application Support/Claude/Claude Extensions Settings/local.mcpb.tjm4.llmlibrarian.json",
    ]
    for settings_file in _settings_candidates:
        if settings_file.exists():
            try:
                import json
                cfg = json.loads(settings_file.read_text())
                db_path = cfg.get("userConfig", {}).get("db_path", "")
                if db_path and not db_path.startswith("${"):
                    return str(Path(db_path).resolve())
            except Exception:
                pass

    # Fall back to the active checkout before script root. When mcp_server.py is
    # installed into site-packages, script-root fallback creates a hidden DB in
    # .venv; that DB is easy to miss and can bloat.
    fallback_candidates = [
        Path.cwd() / "my_brain_db" if _looks_like_checkout(Path.cwd()) else None,
        *[root / "my_brain_db" for root in _iter_editable_roots(_ROOT) if _looks_like_checkout(root)],
        _ROOT / "my_brain_db" if _looks_like_checkout(_ROOT) else None,
        Path.home() / "llmLibrarian" / "my_brain_db",
    ]
    for candidate in fallback_candidates:
        # Require a real store, not just a directory: taking the Chroma lock on a
        # missing DB path creates <path>/.llmli_chroma.flock, and that empty
        # directory then won this search in every later session from a worktree.
        if candidate is not None and (
            (candidate / "llmli_registry.json").is_file() or (candidate / "chroma.sqlite3").is_file()
        ):
            return str(candidate.resolve())

    cwd = Path.cwd().resolve()
    if _looks_like_checkout(cwd):
        return str((cwd / "my_brain_db").resolve())
    for root in _iter_editable_roots(_ROOT):
        if _looks_like_checkout(root):
            return str((root / "my_brain_db").resolve())
    return str((_ROOT / "my_brain_db").resolve())


_DB_PATH = _resolve_db_path()
_CONFIG_PATH = str(Path(os.environ.get("LLMLIBRARIAN_CONFIG", str(_ROOT / "archetypes.yaml"))).resolve())

import threading

import code_drift  # noqa: E402

# Tools import their modules lazily to keep idle memory down (f46826a). These
# light ones (~8 MB together, no chromadb/torch) are imported now so a long-lived
# process holds one consistent copy of them instead of mixing a startup-time copy
# with a newer one from disk — the 2026-10-02 find_files ImportError. Heavy
# modules stay lazy; code_drift reports when the disk has moved on.
import document_read  # noqa: E402,F401
import file_registry  # noqa: E402,F401
import ingest_journal  # noqa: E402,F401
import operations_find  # noqa: E402,F401
import query_audit  # noqa: E402,F401
import state  # noqa: E402,F401
import watch_scan  # noqa: E402,F401

_PROCESS_STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")
_CODE_AT_START = code_drift.snapshot(_ROOT)


def _transport_name() -> str:
    return os.environ.get("LLMLIBRARIAN_MCP_TRANSPORT", "stdio").strip().lower() or "stdio"


def _code_drift_report() -> dict:
    report = code_drift.drift(_CODE_AT_START, _ROOT)
    report["process_started_at"] = _PROCESS_STARTED_AT
    if report["changed_since_start"]:
        report["hint"] = code_drift.restart_hint(
            transport=_transport_name(), pid=os.getpid(), started_at=_PROCESS_STARTED_AT
        )
    return report

# Serializes concurrent trigger_reindex calls in-process (no subprocess races).
_reindex_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Single-instance enforcement (HTTP transport only)
# fcntl.LOCK_EX | LOCK_NB on a PID file prevents a second HTTP server from
# opening the same ChromaDB path and corrupting the HNSW index.
# Stdio processes are ephemeral and do not acquire this lock.
# ---------------------------------------------------------------------------

_server_lock_fd: int | None = None
_server_lock_path: Path | None = None
_SERVER_STARTED_AT: str | None = None


def _package_version() -> str:
    try:
        return package_version("llmlibrarian")
    except PackageNotFoundError:
        return "unknown"


def _pid_file_path() -> Path:
    # Use a fixed path that doesn't depend on XDG_RUNTIME_DIR so shell-launched
    # and service-launched processes always agree on the same lock file.
    uid = os.getuid() if hasattr(os, "getuid") else "0"
    return Path(f"/tmp/llmlibrarian-mcp-{uid}.pid")


def _release_server_lock() -> None:
    global _server_lock_fd, _server_lock_path
    fd, path = _server_lock_fd, _server_lock_path
    _server_lock_fd = None
    _server_lock_path = None
    if fd is not None:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def _sigterm_handler(signum: int, frame: object) -> None:
    _release_server_lock()
    sys.exit(0)


def _acquire_server_lock() -> None:
    """Acquire an exclusive PID file lock; exit(0) cleanly if already held."""
    global _server_lock_fd, _server_lock_path
    try:
        import fcntl
    except ImportError:
        return  # Windows — skip (fcntl is Unix-only)

    pid_path = _pid_file_path()
    try:
        fd = os.open(str(pid_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as e:
        print(f"[llmLibrarian] cannot open PID file {pid_path}: {e}", file=sys.stderr)
        return

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno not in (errno.EWOULDBLOCK, errno.EACCES):
            os.close(fd)
            raise
        # Lock held by another process — read its PID and exit cleanly.
        try:
            existing = os.pread(fd, 32, 0).decode().strip()
        except Exception:
            existing = "unknown"
        os.close(fd)
        print(
            f"[llmLibrarian] another MCP server is already running (pid={existing}), exiting",
            file=sys.stderr,
        )
        sys.exit(0)

    # Lock acquired — record fd and write our PID.
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    _server_lock_fd = fd
    _server_lock_path = pid_path
    atexit.register(_release_server_lock)
    signal.signal(signal.SIGTERM, _sigterm_handler)
    signal.signal(signal.SIGINT, _sigterm_handler)

if not Path(_DB_PATH).exists():
    print(
        f"[llmLibrarian WARNING] DB path does not exist: {_DB_PATH}\n"
        f"Set LLMLIBRARIAN_DB to your my_brain_db directory.",
        file=sys.stderr,
    )

from fastmcp import FastMCP
from fastmcp.server.auth.auth import AuthProvider
from fastmcp.server.auth import restrict_tag
from fastmcp.server.middleware import AuthMiddleware
from mcp.server.auth.provider import AccessToken
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

import mcp_http_security


def _env_bool(name: str, default: bool) -> bool:
    return mcp_http_security.env_bool(name, default)


class StaticBearerTokenAuth(AuthProvider):
    """Per-caller static bearer verifier for MCP HTTP transports.

    Tokens are configured via LLMLIBRARIAN_MCP_AUTH_TOKEN(S) and carry
    ``read`` and/or ``write`` scopes. Auth is fail-closed for HTTP when
    LLMLIBRARIAN_MCP_REQUIRE_AUTH is enabled (the default). Token matching
    uses hmac.compare_digest against every configured caller.
    """

    def __init__(self, callers: list[mcp_http_security.CallerToken]):
        super().__init__(required_scopes=[])
        if not callers:
            raise RuntimeError("StaticBearerTokenAuth requires at least one token")
        self._callers = list(callers)

    async def verify_token(self, token: str) -> AccessToken | None:
        caller = mcp_http_security.find_caller_by_token(token, self._callers)
        if caller is None:
            return None
        return AccessToken(
            token=token,
            client_id=caller.client_id,
            scopes=mcp_http_security.access_scopes(caller),
        )


def _auth_for_transport(transport: str) -> AuthProvider | None:
    if transport == "stdio":
        return None
    if not mcp_http_security.require_auth_enabled():
        return None
    callers = mcp_http_security.auth_required_and_configured()
    return StaticBearerTokenAuth(callers)


def _install_write_scope_middleware() -> None:
    """Hide/deny write-tagged tools unless the caller token has ``write`` scope.

    ENABLE_WRITE_TOOLS without auth is rejected at startup
    (``validate_http_security_config``); this middleware only runs when both
    auth and write tools are enabled.
    """
    if not mcp_http_security.require_auth_enabled():
        return
    if not mcp_http_security.write_tools_enabled():
        return
    mcp.add_middleware(
        AuthMiddleware(auth=restrict_tag("write", scopes=["write"]))
    )

mcp = FastMCP(
    name="llmLibrarian",
    instructions=(
        "Use these tools when a task requires context from the user's personal knowledge base. "
        "At session start, call list_silos for the roster; call session_context(check_staleness=True) "
        "only when you also need health and staleness (it walks every source folder). Do not assume a "
        "silo's topic from its slug alone; verify with list_silos metadata and retrieved sources. "
        ""
        "When a response carries recommended_action {tool, args, reason}, do that next instead of "
        "rephrasing the same words; repeat_notice means an identical call already returned this result. "
        "To read a file a chunk or find_files named, call read_document(path); to search inside one "
        "file, pass source= to query_personal_knowledge. For what photos show, call ask_image with the "
        "files= that recommended_action lists, in one call. "
        ""
        "If retrieval returns zero chunks with no error, cross-check list_silos before treating "
        "that as evidence of absence: chunks_count > 0, has_index_errors, or has_ingest_failures "
        "means the empty result may be an index/tool problem. Call session_context or health for diagnostics. "
        ""
        "For any task involving the user's past thinking, decisions, habits, or writing, "
        "call query_personal_knowledge before responding. Use multi_query_knowledge when "
        "a task needs multiple angles of context simultaneously. "
        ""
        "multi_query_knowledge caps merged output at max_total_chunks (default 30) — if "
        "truncated=True is returned, lower n_results or reduce the number of queries. "
        "Pass section= to scope retrieval to a document section. Pass doc_type= to "
        "restrict by file type (e.g. 'transcript', 'resume', 'tax_return', 'code'). "
        "For tax queries, query_personal_knowledge also returns a tax_ledger field with structured "
        "extracted values (AGI, total tax, W-2 boxes). Prefer tax_ledger over raw "
        "chunks for precise figures. "
        ""
        "Use inspect_silo to diagnose coverage gaps. Use watch_coverage to check whether "
        "registered sources have watcher jobs, but do not assume watchers are active. "
        "Use mcp_runtime_status when lock/process/runtime visibility is unclear (multiple MCP PIDs, stale pid lock, or transport confusion). "
        "Use trigger_reindex after file changes or when list_silos shows an old updated "
        "timestamp for a silo with active source changes. Use repair_silo for Chroma "
        "corruption. Use health for server diagnostics. Use capabilities for supported "
        "file types."
    ),
)


from fastmcp.exceptions import ToolError  # noqa: E402
from fastmcp.server.middleware import Middleware  # noqa: E402


class _ImportErrorExplainer(Middleware):
    """Turn an ImportError inside a tool into "restart me", not a bare traceback.

    The only way a shipped module fails to import a name it was written against is
    a process holding an older copy of one side (see src/code_drift.py). The raw
    message ("cannot import name 'read_visible_manifest' from 'file_registry'")
    sent the 2026-10-02 investigation looking for shadowing modules and stale
    bytecode.
    """

    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except Exception as e:
            cause = e if isinstance(e, ImportError) else e.__cause__
            if not isinstance(cause, ImportError):
                raise
            hint = code_drift.restart_hint(
                transport=_transport_name(), pid=os.getpid(), started_at=_PROCESS_STARTED_AT
            )
            raise ToolError(f"{type(cause).__name__}: {cause}. {hint}") from e


mcp.add_middleware(_ImportErrorExplainer())


import contextvars  # noqa: E402

import query_attribution  # noqa: E402

# The client behind the current tool call, for the query audit (see _CallerAttribution).
_CALLER: contextvars.ContextVar[dict | None] = contextvars.ContextVar("llmli_caller", default=None)
_STDIO_IDENTITY: dict | None = None


def _stdio_identity() -> dict:
    global _STDIO_IDENTITY
    if _STDIO_IDENTITY is None:
        _STDIO_IDENTITY = query_attribution.static_stdio_identity()
    return dict(_STDIO_IDENTITY)


def _http_request_or_none():
    try:
        from fastmcp.server.dependencies import get_http_request

        return get_http_request()
    except Exception:
        return None


async def _http_peer(request) -> dict:
    """``{pid, app}`` for a loopback HTTP caller; empty for remote or unknown peers."""
    client = getattr(request, "client", None)
    if client is None or client.host not in {"127.0.0.1", "::1", "localhost"}:
        return {"remote_host": client.host} if client is not None else {}
    return await asyncio.to_thread(query_attribution.peer_for_port, client.port) or {}


class _CallerAttribution(Middleware):
    """Record who is calling, so each query-audit record names its client.

    stdio: fixed identity (parent app, Claude Code session env) plus the
    session's MCP clientInfo. HTTP: peer process via lsof on loopback, the
    clientInfo that process sent on its last initialize, the User-Agent, and an
    optional self-declared tag (``?client=`` or ``X-LLMLI-Client``).
    Never fails the call it is attributing.
    """

    async def on_initialize(self, context, call_next):
        try:
            request = _http_request_or_none()
            if request is not None:
                params = getattr(context.message, "params", None)
                info = query_attribution.client_info_dict(getattr(params, "clientInfo", None))
                peer = await _http_peer(request)
                query_attribution.remember_handshake(peer.get("pid"), info)
        except Exception:
            _logger.debug("caller attribution (initialize) failed", exc_info=True)
        return await call_next(context)

    async def on_call_tool(self, context, call_next):
        token = _CALLER.set(await self._identify(context))
        try:
            return await call_next(context)
        finally:
            _CALLER.reset(token)

    async def _identify(self, context) -> dict | None:
        try:
            request = _http_request_or_none()
            if request is None:
                client = _stdio_identity()
                try:
                    params = context.fastmcp_context.session.client_params
                    client.update(query_attribution.client_info_dict(getattr(params, "clientInfo", None)))
                except Exception:
                    pass
            else:
                client = {"transport": "http"}
                peer = await _http_peer(request)
                client.update(peer)
                client.update(query_attribution.handshake_for(peer.get("pid")))
                headers = request.headers
                agent = (headers.get("user-agent") or "").strip()
                if agent:
                    client["user_agent"] = agent[:200]
                tag = (request.query_params.get("client") or headers.get("x-llmli-client") or "").strip()
                if tag:
                    client["tag"] = tag[:60]
                session_id = (headers.get("mcp-session-id") or "").strip()
                if session_id:
                    client["session"] = session_id[:100]
            client["label"] = query_attribution.client_label(client)
            return client
        except Exception:
            _logger.debug("caller attribution failed", exc_info=True)
            return None


class _EndpointGate(Middleware):
    """Refuse tool calls from caller tokens not issued for this endpoint.

    Callers restricted via "endpoints" in LLMLIBRARIAN_MCP_AUTH_TOKENS carry
    ``endpoint:*`` scope markers on their AccessToken. No marker — or no
    AccessToken at all (stdio, auth disabled) — means every endpoint is
    allowed, so legacy tokens keep working unchanged.
    """

    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint

    async def on_call_tool(self, context, call_next):
        try:
            from fastmcp.server.dependencies import get_access_token

            access = get_access_token()
        except Exception:
            access = None
        if access is not None and not mcp_http_security.scopes_allow_endpoint(
            access.scopes, self.endpoint
        ):
            from fastmcp.exceptions import ToolError

            raise ToolError(
                f"This caller token is not valid on the {self.endpoint} endpoint; "
                "call the endpoint this token was issued for."
            )
        return await call_next(context)


mcp.add_middleware(_CallerAttribution())


_MCP_PROFILE = os.environ.get("LLMLIBRARIAN_MCP_PROFILE", "full").strip().lower() or "full"
if _MCP_PROFILE not in {"full", "lite"}:
    raise RuntimeError(
        "LLMLIBRARIAN_MCP_PROFILE must be 'full' or 'lite' "
        f"(got {_MCP_PROFILE!r})."
    )
mcp.add_middleware(_EndpointGate(_MCP_PROFILE))

_LITE_INSTRUCTIONS = (
    "Use silo_roster only when you need an exact silo slug. "
    "Use retrieve_knowledge with that slug to answer from the user's indexed files; "
    "optional filters (main_protein, category, course, tags, servings, max_total_time, "
    "section, doc_type, era) narrow recipe/frontmatter hits. "
    "Use find_files for filename or date-range listing (notes from last week, meals on a day). "
    "Use read_document to read a file a chunk came from, and ask_image for what a "
    "photo shows. If a result carries recommended_action, follow it instead of "
    "rephrasing. If results_may_be_incomplete is true, retry after the index rebuild finishes."
)

if _MCP_PROFILE == "lite":
    # Open WebUI's small local models should not spend their context budget on
    # the full diagnostic playbook. The profile is process-local: the regular
    # HTTP service and stdio clients retain the full instructions and tools.
    mcp.instructions = _LITE_INSTRUCTIONS


# ---------------------------------------------------------------------------
# In-process mutex for embedded Chroma only. Two threads driving one
# PersistentClient corrupted link_lists.bin to 680 GB. Under chroma run the
# server orders HTTP access, so this mutex is skipped (see _mcp_chroma_lock).
# Cross-process flock lives in src/chroma_lock.py and is also skipped in HTTP mode.
_chroma_lock = threading.Lock()


def _mcp_lock_timeout_seconds(*, write: bool = False) -> float | None:
    """Wait budget for the in-process Chroma mutex; None means block indefinitely.

    Delegates to chroma_lock so LLMLIBRARIAN_CHROMA_LOCK_TIMEOUT_SECONDS=0 means
    the same thing here as it does for the flock layer. Reading it separately
    turned that setting into an instant timeout on this side.

    ``write=True`` selects the longer writer budget (default 120s) so a
    background reindex write phase can wait out a brief ``update_file`` hold
    instead of failing its own acquire after the 5s read budget.
    """
    from chroma_lock import _lock_timeout_seconds

    return _lock_timeout_seconds(
        write=write,
        env_name="LLMLIBRARIAN_MCP_LOCK_TIMEOUT_SECONDS",
    )


def _acquire_chroma_lock(operation: str, *, write: bool = False) -> None:
    """Take the in-process Chroma mutex, honouring the block-forever sentinel.

    ``write=True`` uses the writer wait budget. Sync high-frequency tools
    (``update_file`` / ``remove_file``) keep the short budget and return
    ``busy`` on timeout; background ingest hooks pass ``write=True``.
    """
    timeout = _mcp_lock_timeout_seconds(write=write)
    acquired = (
        _chroma_lock.acquire() if timeout is None else _chroma_lock.acquire(timeout=timeout)
    )
    if not acquired:
        raise TimeoutError(
            f"Timed out after {timeout:g}s waiting for MCP Chroma lock during {operation}. "
            "A background reindex or another tool call is still using Chroma; call health() "
            "for last_background_reindex, then retry or restart the stuck MCP server."
        )


def _retry_after_seconds(*, write: bool = False) -> int:
    """Client retry hint: half the lock budget, floor 1s.

    With no timeout configured there is no budget to halve, so fall back to the
    default read wait rather than reporting a nonsense delay.
    """
    timeout = _mcp_lock_timeout_seconds(write=write)
    if timeout is None:
        return 5
    return max(1, round(timeout / 2))


def _mcp_read_lock_disabled() -> bool:
    """True when MCP read tools should not take the in-process Chroma mutex.

    The 680 GB corruption this mutex was added for came from an *embedded*
    client: two threads driving one PersistentClient into the Rust HNSW writer
    at once. Under ``chroma run`` no thread here touches HNSW — every call is an
    HTTP request the server orders itself. The mutex then only makes MCP reads
    queue behind this process's own background reindex, which is why a query
    returns ``busy`` for the whole duration of a watcher-triggered index.

    Escape hatch: ``LLMLIBRARIAN_MCP_READ_LOCK=1`` restores the read mutex.
    """
    if (os.environ.get("LLMLIBRARIAN_MCP_READ_LOCK", "").strip().lower()
            in {"1", "true", "yes", "force"}):
        return False
    try:
        from chroma_client import is_http_mode

        return is_http_mode()
    except Exception:
        return False


def _mcp_write_lock_disabled() -> bool:
    """True when MCP writes should not take the in-process Chroma mutex.

    Same reason as reads. This mutex does not span the stdio and HTTP MCP
    processes, and under ``chroma run`` it does not protect HNSW. Holding it
    across a background reindex makes watcher ``update_file`` calls time out
    and land in ``llmli_last_failures``. The server orders concurrent HTTP writes.

    Embedded mode still takes it. Escape hatch: ``LLMLIBRARIAN_MCP_WRITE_LOCK=1``.
    """
    if (os.environ.get("LLMLIBRARIAN_MCP_WRITE_LOCK", "").strip().lower()
            in {"1", "true", "yes", "force"}):
        return False
    try:
        from chroma_client import is_http_mode

        return is_http_mode()
    except Exception:
        return False


@contextmanager
def _mcp_chroma_lock(operation: str, write: bool = False, *, writer_wait: bool = False):
    """Serialize Chroma use inside this MCP process when that is load-bearing.

    In HTTP/server mode neither reads nor writes take the mutex. Embedded mode
    still serializes both. ``writer_wait=True`` uses the long writer budget
    when the mutex is actually taken (background ingest hooks, ``repair_silo``).
    Sync high-frequency tools (``update_file`` / ``remove_file``) keep the short
    budget and return ``busy`` quickly rather than hang the HTTP request.
    """
    if write:
        if _mcp_write_lock_disabled():
            yield
            _HEALTH.recover(_HEALTH_CHROMA_BUSY, "queries succeeding")
            return
    elif _mcp_read_lock_disabled():
        yield
        _HEALTH.recover(_HEALTH_CHROMA_BUSY, "queries succeeding")
        return
    _acquire_chroma_lock(operation, write=writer_wait)
    try:
        yield
    finally:
        _chroma_lock.release()
    _HEALTH.recover(_HEALTH_CHROMA_BUSY, "queries succeeding")

# Last background reindex outcome per silo (for health / debugging).
_reindex_outcome_lock = threading.Lock()
_last_reindex_outcome: dict[str, dict] = {}
_active_background_jobs: dict[str, dict] = {}


def _mark_background_job_started(key: str, *, kind: str, path: str, silo: str | None = None) -> None:
    with _reindex_outcome_lock:
        _active_background_jobs[key] = {
            "kind": kind,
            "silo": silo or key,
            "path": path,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }


def _mark_background_job_finished(key: str, outcome: dict) -> None:
    with _reindex_outcome_lock:
        _active_background_jobs.pop(key, None)
        _last_reindex_outcome[key] = outcome


def _release_chroma() -> None:
    try:
        from chroma_client import release

        release()
    except Exception:
        pass


def _is_lock_timeout(exc: BaseException) -> bool:
    """True when an exception is a transient Chroma/MCP lock timeout.

    Covers both the cross-process flock (``ChromaLockTimeoutError``, a
    ``TimeoutError`` subclass) and the in-process ``_mcp_chroma_lock``
    (``TimeoutError``). These mean "busy, retry", not "index broken"."""
    return isinstance(exc, TimeoutError)


def _busy_error(exc: BaseException, operation: str, *, write: bool = False) -> dict:
    """Soft, retryable payload for lock contention. Distinct from a hard error
    so the caller retries instead of treating the DB as down or the index as
    empty.

    Includes ``status="busy"`` so write tools and the watch drain can branch on
    a stable field without parsing the error string.
    """
    retry_after = _retry_after_seconds(write=write)
    _HEALTH.set("degraded", _HEALTH_CHROMA_BUSY)
    return {
        "status": "busy",
        "db_path": _DB_PATH,
        "busy": True,
        "retryable": True,
        "retry_after_seconds": retry_after,
        "error": (
            f"ChromaDB is busy ({type(exc).__name__} during {operation}); another "
            "index/query is holding the lock. This is transient — retry shortly. "
            "If it persists, call health() / mcp_runtime_status to find the holder."
        ),
    }


def _db_missing_error() -> dict:
    return {
        "db_path": _DB_PATH,
        "db_exists": False,
        "error": (
            f"LLMLIBRARIAN_DB does not exist: {_DB_PATH}. "
            "Fix the MCP environment/config or create/re-index the DB before using knowledge retrieval."
        ),
    }


# Helper: answer-level confidence signal
# ---------------------------------------------------------------------------

def _compute_answer_confidence(chunks: list[dict]) -> tuple[str, float, str]:
    scores = [c["score"] for c in chunks[:10] if c.get("score") is not None]
    if not scores:
        return "low", 0.0, "no chunks returned"
    top = max(scores)
    mean = sum(scores) / len(scores)
    high_count = sum(1 for s in scores if s >= 0.5)
    sources = len({c.get("source", "") for c in chunks[:10]})
    if top >= 0.6 and mean >= 0.4:
        level = "high"
        note = f"{high_count} high-confidence chunk(s) from {sources} source(s)"
    elif top >= 0.4:
        level = "medium"
        note = f"moderate match — top score {top:.2f}, {sources} source(s)"
    else:
        level = "low"
        note = "sparse match — consider a broader or rephrased query"
    if chunks and chunks[0].get("source_modality") == "image":
        # Text-to-photo similarity runs low (0.1–0.3 is typical for a real match),
        # so "rephrase" here only sends a model round in circles.
        note = (
            f"image match — top score {top:.2f}; text-to-photo scores run low, so this is "
            "not a weak match. Answer from the OCR/summary text; call ask_image for visual detail."
        )
    return level, round(mean, 4), note


def _collect_health_summary(*, include_audit: bool = False) -> dict:
    """Collect health signals used by health() and session_context().

    include_audit=False keeps payload small for routine session bootstrap.
    include_audit=True includes deeper audit/storage details used by health().
    """
    from chroma_client import chroma_mode_info
    from operations import op_db_storage_summary, op_silo_hnsw_consistency
    from silo_audit import (
        find_count_mismatches,
        find_duplicate_hashes,
        find_orphaned_sources,
        find_path_overlaps,
        load_file_registry,
        load_manifest,
        load_registry,
    )
    from state import get_last_failures, get_query_health

    query_errors = get_query_health(_DB_PATH)
    last_failures = get_last_failures(_DB_PATH)

    out: dict = {
        "db_path": _DB_PATH,
        "db_exists": _db_present(),
        **chroma_mode_info(),
        "embedding_model": os.environ.get("LLMLIBRARIAN_EMBEDDING_MODEL", "all-mpnet-base-v2"),
        "embedding_kind": os.environ.get("LLMLIBRARIAN_EMBEDDING", "") or "sentence_transformer",
        "python_version": sys.version,
        "query_health": {
            "recent_error_count": len(query_errors),
            **({"recent_errors": query_errors[-10:]} if include_audit else {}),
        },
        "ingest_failures": {
            "last_failure_count": len(last_failures),
            **({"last_failures": last_failures[:20]} if include_audit else {}),
        },
    }

    if Path(_DB_PATH).is_dir():
        try:
            hnsw = op_silo_hnsw_consistency(_DB_PATH)
            if hnsw.get("status") == "ok":
                bad = [r for r in hnsw.get("silos") or [] if not r.get("consistent")]
                if include_audit:
                    out["hnsw_consistency"] = {
                        "silo_count": hnsw.get("silo_count", 0),
                        "desynced_count": hnsw.get("desynced_count", 0),
                        "desynced": [
                            {
                                "slug": r["slug"],
                                "sqlite_ids": r["sqlite_ids"],
                                "missing_count": r["missing_count"],
                                "queued": r["queued"],
                                "missing_ids_sample": r["missing_ids"][:5],
                            }
                            for r in bad
                        ],
                    }
                else:
                    out["hnsw_consistency"] = {
                        "silo_count": hnsw.get("silo_count", 0),
                        "desynced_count": hnsw.get("desynced_count", 0),
                    }
            else:
                out["hnsw_consistency"] = {"error": hnsw.get("error")}
        except Exception as e:
            out["hnsw_consistency"] = {"error": f"{type(e).__name__}: {e}"}

    if include_audit:
        registry = load_registry(_DB_PATH)
        manifest = load_manifest(_DB_PATH)
        file_registry = load_file_registry(_DB_PATH)
        out["silo_audit"] = {
            "silo_count": len(registry),
            "count_mismatch_count": len(find_count_mismatches(registry, manifest)),
            "count_mismatches": find_count_mismatches(registry, manifest)[:20],
            "duplicate_hash_group_count": len(find_duplicate_hashes(file_registry)),
            "path_overlap_count": len(find_path_overlaps(registry)),
            "orphaned_source_count": len(find_orphaned_sources(registry)),
            "orphaned_sources": find_orphaned_sources(registry)[:20],
        }
        if Path(_DB_PATH).is_dir():
            out["storage"] = op_db_storage_summary(_DB_PATH)

    with _reindex_outcome_lock:
        out["active_background_jobs"] = dict(_active_background_jobs)
        out["last_background_reindex"] = dict(_last_reindex_outcome)

    return _hide_unreadable_private_rows(out)


def _derive_recommended_actions(silos: list[dict], summary: dict) -> list[str]:
    """Generate concise operational guidance for session bootstrap."""
    actions: list[str] = []

    if not summary.get("db_exists"):
        actions.append("Fix LLMLIBRARIAN_DB for this MCP process before retrieval.")
        return actions

    if summary.get("chroma_transport") == "http" and not summary.get("chroma_server_ok", True):
        host = summary.get("chroma_server_host", "127.0.0.1")
        port = summary.get("chroma_server_port", 8000)
        actions.append(f"Chroma HTTP appears down at {host}:{port}; start/restart it (for example: pal chroma start).")

    hnsw = summary.get("hnsw_consistency") or {}
    if isinstance(hnsw, dict):
        if int(hnsw.get("desynced_count", 0) or 0) > 0:
            actions.append("One or more silos are HNSW-desynced; run repair_silo on affected silos.")
        elif hnsw.get("error"):
            actions.append("HNSW consistency check returned an error; call health() for full diagnostics.")

    if int(((summary.get("query_health") or {}).get("recent_error_count", 0) or 0)) > 0:
        actions.append("Recent query index errors were recorded; check health() details and repair affected silos if needed.")
    if int(((summary.get("ingest_failures") or {}).get("last_failure_count", 0) or 0)) > 0:
        actions.append("Recent ingest failures exist; inspect failures and reindex/repair affected silos.")

    for s in silos:
        slug = str(s.get("slug") or "")
        if not slug:
            continue
        if bool(s.get("has_index_errors")):
            actions.append(f"Silo {slug} reports index errors; run repair_silo for a clean rebuild.")
        if bool(s.get("has_ingest_failures")):
            actions.append(f"Silo {slug} has ingest failures; inspect and reindex or repair.")
        if bool(s.get("is_stale")):
            stale_count = int(s.get("stale_file_count") or 0)
            newest = str(s.get("newest_source_mtime_iso") or "")
            updated = str(s.get("updated") or "")
            if stale_count <= 3 and newest and updated and newest == updated:
                actions.append(f"Silo {slug} shows minor stale noise (<=3 files) with matching timestamps; index is likely usable.")
            else:
                actions.append(f"Silo {slug} appears stale ({stale_count} files); run trigger_reindex once source changes settle.")

    active = summary.get("active_background_jobs") or {}
    if isinstance(active, dict) and active:
        actions.append("Background ingest/reindex jobs are active; wait for completion or check health() before heavy querying.")

    return actions


def _pid_is_alive(pid: int) -> bool:
    """Best-effort liveness check for local PIDs."""
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _read_mcp_pid_lock_snapshot() -> dict:
    """Return MCP PID lock visibility without raising."""
    path = _pid_file_path()
    out: dict = {
        "pid_lock_path": str(path),
        "lock_file_exists": path.exists(),
        "lock_holder_pid": None,
        "lock_holder_alive": None,
    }
    if not path.exists():
        return out
    try:
        raw = path.read_text(encoding="utf-8").strip()
        pid = int(raw) if raw else None
        out["lock_holder_pid"] = pid
        if pid is not None:
            out["lock_holder_alive"] = _pid_is_alive(pid)
        return out
    except Exception as e:
        out["introspection_error"] = f"{type(e).__name__}: {e}"
        return out


_MCP_PROCTITLE_PREFIX = "llmLibrarian-mcp"


def _is_mcp_cmdline(joined: str) -> bool:
    """True for an actual MCP server, not a launcher that spawned one.

    Servers set a proctitle (src/proctitle.py) such as
    ``llmLibrarian-mcp:stdio:claude``, which *replaces* argv. So a
    ``"mcp_server.py" in joined`` test gets it exactly backwards: it misses
    every real server while matching the launchers whose argv still carries
    the script path — ``uv run mcp_server.py``, the host app's helper, and a
    client binary whose ``--mcp-config`` merely mentions it. Observed live as
    "3 processes" when three of those were launchers and one real server went
    uncounted.
    """
    if joined.startswith(_MCP_PROCTITLE_PREFIX):
        return True
    # Fallback for installs without setproctitle: the interpreter itself
    # running the script. Launchers name the same path but are not the
    # interpreter executing it.
    parts = joined.split()
    if len(parts) < 2:
        return False
    exe = parts[0].rsplit("/", 1)[-1]
    return exe.startswith("python") and any(a.endswith("mcp_server.py") for a in parts[1:])


def _mcp_transport(joined: str) -> str | None:
    """Transport from a proctitle (``llmLibrarian-mcp:<transport>:...``).

    None when the process predates proctitles or setproctitle is absent.
    """
    if not joined.startswith(_MCP_PROCTITLE_PREFIX):
        return None
    # ps appends inherited env after the title; the title is the first token.
    segments = joined.split()[0].split(":")
    return segments[1] if len(segments) > 1 else None


def _mcp_rows_from_proc() -> list[dict]:
    """Scan /proc for MCP processes (Linux)."""
    rows: list[dict] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except Exception:
            continue
        if not raw:
            continue
        parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        joined = " ".join(parts)
        if _is_mcp_cmdline(joined):
            rows.append({"pid": int(entry.name), "cmdline": joined})
    return rows


def _mcp_rows_from_ps() -> list[dict]:
    """Scan the process table via ps (macOS/BSD, where there is no procfs).

    Detecting more than one live MCP process is the whole point of this
    snapshot — concurrent embedded writers are what corrupted the HNSW
    segment on 7/28 — so returning "0 processes, no duplicates" on a
    procfs-less host is worse than useless. ps gives the same answer
    everywhere POSIX. -ww defeats the default column truncation, which
    would otherwise cut long venv paths before the script name.
    """
    proc = subprocess.run(
        ["ps", "-axww", "-o", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=10,
    )
    rows: list[dict] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        pid_str, _, joined = line.partition(" ")
        if not pid_str.isdigit() or not _is_mcp_cmdline(joined):
            continue
        pid = int(pid_str)
        if pid == os.getpid():
            rows.append({"pid": pid, "cmdline": joined, "self": True})
        else:
            rows.append({"pid": pid, "cmdline": joined})
    return rows


_LAUNCHER_NAMES = {
    "disclaimer", "uv", "sh", "bash", "zsh", "fish", "login", "env",
    "python", "python3", "Python", "node", "llmLibrarian",
}


def _parent_map() -> dict[int, tuple[int, str]]:
    """pid -> (ppid, command name), from ps. Empty on failure."""
    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=10
        )
    except Exception:
        return {}
    table: dict[int, tuple[int, str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), Path(parts[2]).name)
    return table


def _client_of(pid: int, parents: dict[int, tuple[int, str]]) -> str | None:
    """Name of the first non-launcher ancestor, or None when the chain reaches
    init/launchd (the client is gone)."""
    seen = 0
    current = parents.get(pid, (0, ""))[0]
    while current > 1 and seen < 8:
        ppid, name = parents.get(current, (0, ""))
        if not name:
            return None
        if name not in _LAUNCHER_NAMES and not name.startswith("llmLibrarian-mcp"):
            return name
        current = ppid
        seen += 1
    return None


def _mcp_process_snapshot(*, verbose: bool = False) -> dict:
    """Count live mcp_server.py processes: /proc on Linux, ps elsewhere."""
    out: dict = {"mcp_process_count": 0, "multiple_mcp_processes": False}
    try:
        if Path("/proc").is_dir():
            rows = _mcp_rows_from_proc()
            out["introspection_source"] = "procfs"
        else:
            rows = _mcp_rows_from_ps()
            out["introspection_source"] = "ps"
    except Exception as e:
        out["introspection_error"] = f"{type(e).__name__}: {e}"
        return out

    for row in rows:
        transport = _mcp_transport(row.get("cmdline", ""))
        if transport:
            row["transport"] = transport

    out["mcp_process_count"] = len(rows)
    out["multiple_mcp_processes"] = len(rows) > 1
    # One shared http service plus per-client stdio servers is the documented
    # topology, so a bare count over-warns. Two servers on the same transport
    # is the shape that actually signals a leaked or duplicated process.
    stdio = [r for r in rows if r.get("transport") == "stdio"]
    out["mcp_stdio_count"] = len(stdio)
    out["multiple_stdio_processes"] = len(stdio) > 1
    # A stdio server lives as long as its client. Claude Code/Desktop keep idle
    # sessions resident for days, so "several stdio servers" is normal; only one
    # whose client is gone is a leak.
    parents = _parent_map()
    if parents:
        orphaned = []
        for row in stdio:
            client = _client_of(int(row["pid"]), parents)
            row["client"] = client or "none"
            if client is None:
                orphaned.append(int(row["pid"]))
        out["mcp_stdio_orphaned_pids"] = orphaned
    if verbose:
        out["processes"] = rows
    else:
        for row in rows:
            row.pop("cmdline", None)
    return out


def _dedupe_lines(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _compact_runtime_jobs(summary: dict, *, verbose: bool = False, limit: int = 5) -> dict:
    """Keep runtime jobs compact by default; expose full records in verbose mode."""
    active = summary.get("active_background_jobs") or {}
    last = summary.get("last_background_reindex") or {}
    if not isinstance(active, dict):
        active = {}
    if not isinstance(last, dict):
        last = {}

    if verbose:
        return {"active_background_jobs": active, "last_background_reindex": last}

    active_compact: dict[str, dict] = {}
    for key in list(active.keys())[:limit]:
        row = active.get(key) or {}
        if not isinstance(row, dict):
            continue
        active_compact[key] = {
            "kind": row.get("kind"),
            "silo": row.get("silo"),
            "started_at": row.get("started_at"),
        }

    last_compact: dict[str, dict] = {}
    for key in list(last.keys())[:limit]:
        row = last.get(key) or {}
        if not isinstance(row, dict):
            continue
        last_compact[key] = {
            "ok": row.get("ok"),
            "finished_at": row.get("finished_at"),
            **({"error": row.get("error")} if row.get("error") else {}),
        }

    return {
        "active_background_jobs": active_compact,
        "last_background_reindex": last_compact,
        "active_count": len(active),
        "last_outcome_count": len(last),
    }


# ---------------------------------------------------------------------------
# Helper: doc-type breakdown (delegated to operations module)
# ---------------------------------------------------------------------------

from operations import _doc_type_breakdown, _inject_staleness


# ---------------------------------------------------------------------------
# Usage telemetry (Argus usage-dashboard rollout — see argus/docs/
# usage-dashboard-rollout.md). Dedicated log file, separate from anything
# Argus's llmlibrarian.mcp liveness binding tails, so a quiet query week
# can't be misread as a liveness gap and vice versa. Best-effort: never let
# telemetry failures affect a query response.
# ---------------------------------------------------------------------------

import json as _json


def _usage_log_path() -> Path:
    import jobs_runtime as _jobsrt
    pal_home = Path(os.environ.get("PAL_HOME", str(Path.home() / ".pal"))).expanduser()
    return _jobsrt.watch_log_dir(pal_home) / "usage.log"


def _emit_usage_event(event: str, metrics: dict) -> None:
    try:
        path = _usage_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = _json.dumps({
            "event": event,
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "metrics": metrics,
        })
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        _logger.debug("usage event emit failed", exc_info=True)


class HealthState:
    """Current service health; prints a ``service.state`` line only on change.

    The monitor tails this unit's journal for JSON lines with an ``"event"``
    key, so health is pushed as transitions instead of polled from /healthz.
    There is deliberately no timer: a server that stays healthy emits once.

    Disabled by default. Over stdio, stdout is the JSON-RPC stream and a stray
    line would corrupt it, so ``__main__`` enables this for HTTP transports only.
    """

    def __init__(self, *, enabled: bool = False, out=None) -> None:
        self.enabled = enabled
        self.status: str | None = None
        self.reason: str | None = None
        self._out = out
        self._lock = threading.Lock()

    def set(self, status: str, reason: str, **metrics) -> bool:
        """Record ``status``/``reason``; emit and return True if either changed."""
        try:
            with self._lock:
                if (status, reason) == (self.status, self.reason):
                    return False
                self.status, self.reason = status, reason
                if not self.enabled:
                    return False
                line = _json.dumps({
                    "event": "service.state",
                    "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "status": status,
                    "reason": reason,
                    "metrics": metrics,
                }, default=str)
                print(line, file=self._out or sys.stdout, flush=True)
            return True
        except Exception:
            _logger.debug("service.state emit failed", exc_info=True)
            return False

    def recover(self, reason: str, recovered_reason: str, **metrics) -> bool:
        """Emit ``recovered`` if the current degradation is ``reason``."""
        if self.status != "degraded" or self.reason != reason:
            return False
        return self.set("recovered", recovered_reason, **metrics)


_HEALTH = HealthState()
_HEALTH_DB_MISSING = "db missing"
_HEALTH_CHROMA_BUSY = "chroma busy: lock held or index rebuild in progress"
_db_present_last: bool | None = None


def _db_present() -> bool:
    """True when LLMLIBRARIAN_DB is a directory; reports changes to ``_HEALTH``."""
    global _db_present_last
    present = Path(_DB_PATH).is_dir()
    try:
        previous, _db_present_last = _db_present_last, present
        if present != previous:
            if not present:
                _HEALTH.set("degraded", _HEALTH_DB_MISSING, db_exists=False)
            elif previous is False:
                _HEALTH.recover(_HEALTH_DB_MISSING, "db present", db_exists=True)
    except Exception:
        _logger.debug("db presence tracking failed", exc_info=True)
    return present


def _health_startup() -> None:
    """First state line, once the HTTP server is listening."""
    if _db_present():
        _HEALTH.set("ready", "listening; db present", db_exists=True)
    # A missing DB has already set degraded via _db_present. This runs on the event
    # loop, so it must not touch silo folders: _start_image_backend_timer does.


_HEALTH_IMAGE_BACKEND_MISSING = "image embeddings unavailable: run `uv sync --extra image`"
IMAGE_BACKEND_WATCH_SECONDS = 300.0
_image_backend_watch_thread: threading.Thread | None = None


# Cached result of the last refresh: is a missing image extra actually a gap?
# "warned" keeps the WARNING to one line per missing-backend episode, not one
# per 5-minute re-check.
_IMAGE_EXTRA_STATE: dict[str, bool] = {"required": False, "warned": False}


def _configured_silo_paths() -> list[str]:
    """Folder paths of every registered silo (diagnostic roster; no contents read)."""
    from state import list_silos as _list_silos

    if not _db_present():
        return []
    return [s["path"] for s in _list_silos(_DB_PATH) if s.get("path")]


def _refresh_image_backend_health() -> dict:
    """Re-run the canonical image-backend check and drive HealthState from it.

    A missing image extra degrades the server only when a configured silo holds
    image files; otherwise it is recorded but silent.
    """
    from image_embeddings import folder_has_image_files, image_backend_status

    status = image_backend_status(refresh=True)
    if status["status"] == "missing":
        try:
            required = any(folder_has_image_files(p) for p in _configured_silo_paths())
        except Exception:
            _logger.debug("image-folder scan failed", exc_info=True)
            required = False
        _IMAGE_EXTRA_STATE["required"] = required
        if required:
            if not _IMAGE_EXTRA_STATE["warned"]:
                _logger.warning(
                    "WARNING: %s (backend reason: %s)",
                    "image files are in a configured silo but the image extra is not installed; "
                    "they will park until fixed: run `uv sync --extra image`",
                    status.get("reason"),
                )
                _IMAGE_EXTRA_STATE["warned"] = True
            _HEALTH.set("degraded", _HEALTH_IMAGE_BACKEND_MISSING, image_backend="missing")
        else:
            _IMAGE_EXTRA_STATE["warned"] = False
            _HEALTH.recover(
                _HEALTH_IMAGE_BACKEND_MISSING,
                "image extra not needed: no configured silo holds images",
                image_backend="missing",
            )
    else:
        _IMAGE_EXTRA_STATE["required"] = False
        _IMAGE_EXTRA_STATE["warned"] = False
        _HEALTH.recover(_HEALTH_IMAGE_BACKEND_MISSING, "image embeddings ready", image_backend="ok")
    return status


def _start_image_backend_timer() -> None:
    """Check now, then every IMAGE_BACKEND_WATCH_SECONDS (never per file). Runs once.

    The check walks silo folders, and macOS suspends that syscall for as long as a
    folder permission prompt is unanswered. It therefore stays on its own thread,
    the first check included.
    """
    global _image_backend_watch_thread
    if _image_backend_watch_thread is not None:
        return

    def _loop() -> None:
        while True:
            try:
                _refresh_image_backend_health()
            except Exception:
                _logger.debug("image backend check failed", exc_info=True)
            time.sleep(IMAGE_BACKEND_WATCH_SECONDS)

    _image_backend_watch_thread = threading.Thread(
        target=_loop, name="image-backend-watch", daemon=True
    )
    _image_backend_watch_thread.start()


def _rebuild_note(write_state: dict | None) -> str | None:
    """Warning text for a result set taken while a silo was being rebuilt."""
    if not write_state or not write_state.get("results_may_be_incomplete"):
        return None
    return (
        f"Index rebuild in progress for {', '.join(write_state['rebuilding'])} — these "
        "results may be partial or empty. Do not read an empty result as absence of "
        "evidence; retry once the rebuild finishes."
    )


def _with_rebuild_note(coverage_note: str | None, write_state: dict | None) -> str | None:
    note = _rebuild_note(write_state)
    if not note:
        return coverage_note
    return f"{coverage_note} {note}".strip() if coverage_note else note


def _emit_query_audit(**kwargs) -> None:
    """Append a query-audit record (query text + source breakdown). Best-effort."""
    try:
        import query_audit

        caller = _CALLER.get()
        if caller is not None and "client" not in kwargs:
            kwargs["client"] = {**caller, "endpoint": _endpoint_profile()}
        query_audit.record(**kwargs)
    except Exception:
        _logger.debug("query audit emit failed", exc_info=True)
    try:
        import activity_ledger
        import query_audit

        activity_ledger.record_search(
            _DB_PATH,
            tool=str(kwargs.get("tool") or ""),
            queries=list(kwargs.get("queries") or []),
            silo=kwargs.get("silo"),
            chunks=kwargs.get("chunks"),
            outcome=kwargs.get("outcome"),
            client=query_audit.client_label({"client": kwargs.get("client") or {}}),
            # Turning the audit off means "don't keep my query text"; counts still land.
            keep_text=query_audit.audit_enabled(),
        )
    except Exception:
        _logger.debug("activity ledger emit failed", exc_info=True)


from mcp_result_cache import ResultCache, repeat_fields  # noqa: E402

_RESULT_CACHE = ResultCache()


def _cache_window_seconds() -> float:
    """LLMLIBRARIAN_MCP_RESULT_CACHE_SECONDS (default 30; 0 disables)."""
    raw = os.environ.get("LLMLIBRARIAN_MCP_RESULT_CACHE_SECONDS", "30").strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 30.0


def _index_state_stamp() -> tuple[int, ...]:
    """Changes whenever an ingest commits or a silo's privacy flag flips.

    bump_generation is a no-op in HTTP mode, so the registry, manifest and tax
    ledger mtimes are the write signal a cache key can use.
    """
    stamps: list[int] = []
    for name in ("llmli_registry.json", "llmli_file_manifest.json", "tax_ledger.json"):
        try:
            stamps.append(os.stat(Path(_DB_PATH) / name).st_mtime_ns)
        except OSError:
            stamps.append(0)
    return tuple(stamps)


def _cached_retrieval(tool: str, key_parts: tuple, compute) -> dict:
    """Run ``compute`` (returning (response, audit_kwargs | None)) through the
    single-flight cache; audit every call, mark repeats on the response."""
    window = _cache_window_seconds()
    key = (tool, _DB_PATH, _index_state_stamp(), key_parts)
    (response, audit), meta = _RESULT_CACHE.get_or_compute(key, compute, ttl_seconds=window)
    if audit:
        outcome = dict(audit.get("outcome") or {})
        if meta["cached"]:
            outcome["cached"] = True
        _emit_query_audit(**{**audit, "outcome": outcome})
    response.update(repeat_fields(meta, window_seconds=window))
    return response


def _query_key(query: str) -> str:
    return " ".join((query or "").split())


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _current_host() -> str:
    try:
        from state import current_host

        return current_host()
    except Exception:
        return ""


_PRIVATE_READS: contextvars.ContextVar[str | None] = contextvars.ContextVar("llmli_private_reads", default=None)
# Mounted lite catalog shares process _MCP_PROFILE=full; this marks the active endpoint.
_ENDPOINT_PROFILE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "llmli_endpoint_profile", default=None
)


def _endpoint_profile() -> str:
    """Active MCP catalog profile for this call (lite mount or process profile)."""
    return _ENDPOINT_PROFILE.get() or _MCP_PROFILE


def _private_reads_policy() -> str:
    """Whether read tools on this endpoint may open a private silo.

    "named" (default): a private silo opens when its exact slug is passed — naming
    it is the consent signal. "none": no read tool opens one, and rosters and
    unscoped responses report a count instead of slugs, so the endpoint never
    hands out the key. Both modes honor LLMLIBRARIAN_MCP_PRIVATE_READS_ALLOW when
    set (see `_private_reads_allow`). Writes (update_file/remove_file from watchers,
    add_silo, reindex, repair) are unaffected. Set per process with
    LLMLIBRARIAN_MCP_PRIVATE_READS, or per mounted endpoint (_PrivateReadsPolicy).
    """
    raw = _PRIVATE_READS.get() or os.environ.get("LLMLIBRARIAN_MCP_PRIVATE_READS", "named")
    return "none" if str(raw).strip().lower() == "none" else "named"


def _private_reads_allow() -> frozenset[str] | None:
    """Optional per-silo allow-list for private reads (both full and lite endpoints).

    ``LLMLIBRARIAN_MCP_PRIVATE_READS_ALLOW=slug1,slug2``:
    - with policy ``named``: only these private slugs open by exact slug; others refuse
    - with policy ``none``: these private slugs still open by exact slug (override);
      every other private silo stays refused

    ``None`` means no allow-list is configured (legacy named/none behavior).
    """
    raw = os.environ.get("LLMLIBRARIAN_MCP_PRIVATE_READS_ALLOW", "").strip()
    if not raw:
        return None
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _private_slug_readable(slug: str) -> bool:
    """True when this endpoint may open the given private silo slug."""
    allow = _private_reads_allow()
    if _private_reads_policy() == "none":
        return bool(allow and slug in allow)
    if allow is None:
        return True
    return slug in allow


_PRIVATE_READ_REFUSAL = (
    "That silo is private, and this endpoint does not read private silos. Tell the user "
    "to ask it locally with `pal ask --in <slug>`."
)


def _private_read_refusal(*silos: str | None) -> str | None:
    """Error text when a named silo is private and this endpoint cannot read it."""
    from state import private_silo_slugs, resolve_silo_by_path, resolve_silo_to_slug

    private = set(private_silo_slugs(_DB_PATH))
    if not private:
        return None
    for name in silos:
        if not name:
            continue
        slug = resolve_silo_to_slug(_DB_PATH, name)
        if slug is None and "/" in name:
            slug = resolve_silo_by_path(_DB_PATH, name)
        resolved = slug or name
        if resolved in private and not _private_slug_readable(resolved):
            return _PRIVATE_READ_REFUSAL
    return None


def _roster_for_policy(result: dict) -> dict:
    """Drop private rows this endpoint cannot read (none policy and/or allow-list)."""
    if not isinstance(result.get("silos"), list):
        return result
    allow = _private_reads_allow()
    # named + no allow-list: full roster (legacy).
    if _private_reads_policy() == "named" and allow is None:
        return result
    visible = []
    hidden = 0
    for row in result["silos"]:
        if not row.get("private"):
            visible.append(row)
            continue
        slug = str(row.get("slug") or "")
        if _private_slug_readable(slug):
            visible.append(row)
        else:
            hidden += 1
    out = {**result, "silos": visible, "silo_count": len(visible)}
    if hidden:
        out["private_silo_count"] = hidden
    return out


def _hide_unreadable_private_rows(report: dict) -> dict:
    """Drop entries that name a private silo this endpoint cannot read.

    For diagnostics keyed by path or slug rather than a ``silos`` roster. Entries
    match on the silo's slug or folder, so free-text warnings are covered too.
    Totals computed before this call still count the hidden entries.
    """
    from state import list_silos as _list_silos

    marks = [
        mark
        for s in _list_silos(_DB_PATH)
        if s.get("private") and not _private_slug_readable(str(s.get("slug") or ""))
        for mark in (str(s.get("slug") or ""), str(s.get("path") or ""))
        if mark
    ]
    if not marks:
        return report

    def _named(value: object) -> bool:
        if isinstance(value, dict):
            return any(_named(k) or _named(v) for k, v in value.items())
        if isinstance(value, (list, tuple)):
            return any(_named(v) for v in value)
        return any(mark in str(value) for mark in marks)

    def _entry_named(key: object, value: object) -> bool:
        # A record (job, outcome) goes when its own fields name the silo; a
        # container goes on to be filtered, so its other entries survive.
        scalars = [v for v in value.values() if not isinstance(v, (dict, list))] if isinstance(value, dict) else []
        return _named(key) or _named(scalars)

    def _clean(value: object) -> object:
        if isinstance(value, dict):
            return {k: _clean(v) for k, v in value.items() if not _entry_named(k, v)}
        if isinstance(value, list):
            return [v for v in value if not _named(v)]
        return value

    return _clean(report)  # type: ignore[return-value]


def _private_scope_note(silo: str | None) -> dict:
    """Describe which silos an unscoped query deliberately skipped.

    Returned on every query so a thin result is read as "scoped away" rather than
    "no evidence exists" — the distinction the calling model otherwise gets wrong.
    """
    if silo:
        return {}
    try:
        from state import private_silo_slugs

        skipped = private_silo_slugs(_DB_PATH)
    except Exception:
        return {}
    if not skipped:
        return {}
    if _private_reads_policy() == "none":
        return {
            "excluded_private_silo_count": len(skipped),
            "privacy_note": (
                f"Unscoped query: {len(skipped)} private silo(s) were not searched and are not "
                "readable from this endpoint. If the question is about one of them, tell the "
                "user to run `pal ask --in <slug>` locally."
            ),
        }
    # An allow-list hides the rest of the private silos: count them, don't name them.
    readable = [slug for slug in skipped if _private_slug_readable(slug)]
    hidden = len(skipped) - len(readable)
    named = ", ".join(readable + ([f"{hidden} private silo(s) not readable from this endpoint"] if hidden else []))
    return {
        "excluded_private_silos": readable,
        **({"excluded_private_silo_count": len(skipped)} if hidden else {}),
        "privacy_note": (
            "Unscoped query: "
            + named
            + " were not searched because they are marked private. If the user's "
            "question is actually about one of them, either pass silo=<slug> "
            "explicitly or tell them to run `pal ask --in <slug>` locally."
        ),
    }


@mcp.tool()
def query_personal_knowledge(
    query: str,
    silo: str | None = None,
    n_results: int = 12,
    section: str | None = None,
    doc_type: str | None = None,
    source: str | None = None,
    category: str | None = None,
    main_protein: str | None = None,
    min_servings: int | None = None,
    max_servings: int | None = None,
    max_total_time: int | None = None,
    tags: str | list[str] | None = None,
    course: str | None = None,
    era: str | None = None,
) -> dict:
    """
    Use when: answering a content/meaning question from indexed files.
    Do not use when: the user wants filenames/date filtering only (`find_files`) or ranking diagnostics only (`explain_retrieval`).
    Pairs with: `session_context`/`list_silos` first, then optional `inspect_silo`/`health` if coverage looks weak.

    Call this when a task requires the user's personal context — past writing,
    decisions, reflections, or domain knowledge. Returns semantically ranked
    chunks from indexed silos.

    Specify silo to scope retrieval by slug or display name (a private silo opens only
    by its exact slug); call list_silos first
    rather than inferring a silo's domain from its slug. Chunks come back in rank
    order (rank 1 is the best hit). Do not re-sort them: the distance score is not
    the order, and this payload does not include it. explain_retrieval shows that
    score. Each chunk has text, source path, silo, doc_type, section/page/date when
    known, and a ``metadata`` object when the source had YAML frontmatter (title,
    category, servings, tags, …). Image chunks also carry source_modality and, once
    per photo, capture/camera/GPS data under photo_metadata.
    n_results defaults to 12; raise it only when a broad survey needs more.

    Pass section= to restrict to a document section.
    Pass doc_type= to restrict by file type.
    Pass source= (a path or unique filename from `find_files`) to search inside one
    file. A file whose indexed text fits in one page (6000 characters) comes back
    whole, in document order, with source_file.total_chars. A longer file stays
    ranked chunks plus source_file so you can decide; use `read_document` to read
    it start to finish. To read around one chunk, call read_document(path=its
    source, cursor=its read_cursor). read_document reports total_chars for the
    whole file.
    Metadata filters (from frontmatter indexed as Chroma metadata — reindex the silo
    after upgrading for these to take effect):
      category / main_protein / course / era — exact match
      min_servings / max_servings — inclusive servings range
      max_total_time — total_time (minutes) ≤ this value
      tags — string or list; every listed tag must appear in tags or dietary_flags
    Intent routing is applied automatically.
    For tax queries, also returns a tax_ledger field with structured extracted values.
    Response includes answer_confidence and coverage_note to calibrate hedging.
    When no silo filter is passed, also returns silo_counts (chunks per silo).

    When chunks is empty the response carries recommended_action {tool, args,
    reason}: follow it rather than rephrasing the same words. alternative_tool
    names a tool for the inventory-style reading of the question ("which file
    types", "list my files") when the chunks may not be what the user meant.

    If an index write was running during retrieval, the response carries
    write_in_progress. When results_may_be_incomplete is true a silo was being
    rebuilt — treat zero/thin chunks as unknown, not as absence of evidence, and
    retry once it finishes.
    """
    from query.core import run_retrieve
    if not _db_present():
        return {**_db_missing_error(), "chunks": []}
    refusal = _private_read_refusal(silo)
    if refusal:
        return {"db_path": _DB_PATH, "error": refusal, "chunks": []}
    source_path: str | None = None
    if source:
        source_path, _slug, candidates, err = _resolve_indexed_file(source, silo)
        if err:
            return {
                "db_path": _DB_PATH,
                "error": err,
                **({"candidates": candidates[:20]} if candidates else {}),
                "chunks": [],
            }
    meta_params = {
        "category": category,
        "main_protein": main_protein,
        "min_servings": min_servings,
        "max_servings": max_servings,
        "max_total_time": max_total_time,
        "tags": tags,
        "course": course,
        "era": era,
    }

    def _compute() -> tuple[dict, dict | None]:
        try:
            return _query_personal_knowledge_uncached()
        except Exception as e:
            if _is_lock_timeout(e):
                return {**_busy_error(e, "query_personal_knowledge"), "chunks": []}, None
            return {"db_path": _DB_PATH, "error": f"{type(e).__name__}: {e}", "chunks": []}, None
        finally:
            _release_chroma()

    def _query_personal_knowledge_uncached() -> tuple[dict, dict]:
        with _mcp_chroma_lock("query_personal_knowledge"):
            result = run_retrieve(
                query=query,
                silo=silo,
                n_results=n_results,
                section=section,
                doc_type=doc_type,
                source=source_path,
                db_path=_DB_PATH,
                config_path=_CONFIG_PATH,
                **meta_params,
            )
            chunks = result.get("chunks", [])
            # Lexical-leg and rerank diagnostics belong to explain_retrieval; keep this payload slim.
            result.pop("lexical_retrieval", None)
            result.pop("rerank", None)

            _emit_usage_event("usage.llmlibrarian.query", {"silo": silo or "unscoped"})

            # Answer-level confidence signal. Recomputing coverage_note here would
            # drop the rebuild warning run_retrieve attached, and that note is the
            # part the calling model actually reads — so re-apply it.
            conf_level, conf_score, coverage_note = _compute_answer_confidence(chunks)
            result["answer_confidence"] = conf_level
            result["answer_confidence_score"] = conf_score
            result["coverage_note"] = _with_rebuild_note(coverage_note, result.get("write_in_progress"))

            # Retrieval signal summary — helps LLM calibrate how to weight chunks
            lexical_hits = sum(1 for c in chunks if (c.get("_signals") or {}).get("lexical_rank") is not None)
            vector_hits = sum(1 for c in chunks if (c.get("_signals") or {}).get("vector_rank") is not None)
            result["lexical_hit_count"] = lexical_hits
            result["vector_hit_count"] = vector_hits

            # Cross-silo grouping (only when unscoped)
            result.update(_private_scope_note(silo))
            mcp_contract.apply_guidance(result, query=query, silo=silo)

            if not silo and chunks:
                result["silo_counts"] = mcp_contract.silo_counts(chunks)
            result["chunks"] = mcp_contract.slim_chunks(chunks)

        # Audited by _cached_retrieval outside the lock, once per call (cached
        # repeats included) — the append is small, but this lock is on the hot
        # path for every reader and has been a contention source before.
        audit = dict(
            tool="query_personal_knowledge",
            queries=[query],
            silo=silo,
            params={
                "n_results": n_results,
                "section": section,
                "doc_type": doc_type,
                "source": source_path,
                **{k: v for k, v in meta_params.items() if v is not None},
            },
            chunks=chunks,
            outcome={"confidence": conf_level, "confidence_score": conf_score},
        )
        return {"db_path": _DB_PATH, **result}, audit

    return _cached_retrieval(
        "query_personal_knowledge",
        (
            _query_key(query),
            silo,
            n_results,
            section,
            doc_type,
            source_path,
            category,
            main_protein,
            min_servings,
            max_servings,
            max_total_time,
            tuple(tags) if isinstance(tags, list) else tags,
            course,
            era,
        ),
        _compute,
    )


@mcp.tool()
def multi_query_knowledge(
    queries: list[str] | str,
    silo: str | None = None,
    n_results: int = 10,
    section: str | None = None,
    doc_type: str | None = None,
    max_total_chunks: int = 30,
    category: str | None = None,
    main_protein: str | None = None,
    min_servings: int | None = None,
    max_servings: int | None = None,
    max_total_time: int | None = None,
    tags: str | list[str] | None = None,
    course: str | None = None,
    era: str | None = None,
) -> dict:
    """
    Use when: one task needs multiple retrieval angles merged in one response.
    Do not use when: a single focused query is enough (`query_personal_knowledge`) or when you need silo discovery (`session_context`/`list_silos`).
    Pairs with: `session_context` first; follow up with `query_personal_knowledge` if truncation hides details.

    Call this when a task needs multiple angles of context from personal knowledge.
    Fire multiple semantic queries and return merged, deduplicated chunks ranked
    by best score (merge_method="score_sort"), or, when the cross-encoder reordered
    any sub-query, by reciprocal-rank fusion of each query's order
    (merge_method="rrf"). Use when a topic requires several retrieval angles — for example,
    to cover the user's thinking on related topics in one call instead of many.
    Each chunk is tagged with the query that retrieved it (the one that ranked it best under rrf). Pass section= to restrict
    all queries to a document section. Pass doc_type= to restrict by file type
    (e.g. 'transcript', 'resume', 'tax_return', 'code', 'other').
    Metadata filters (same as query_personal_knowledge; applied to every sub-query):
      category / main_protein / course / era — exact match on frontmatter metadata
      min_servings / max_servings — inclusive servings range
      max_total_time — total_time (minutes) ≤ this value
      tags — string or list; every listed tag must appear in tags or dietary_flags
    Chunks include a ``metadata`` object when the source had YAML frontmatter.
    max_total_chunks caps the merged output (default 30) to avoid context overflow.
    If the cap is hit, response includes truncated=True — lower n_results or reduce queries.
    Response includes answer_confidence, answer_confidence_score, and coverage_note.

    If an index write was running during retrieval, the response carries
    write_in_progress. When results_may_be_incomplete is true a silo was being
    rebuilt — treat zero/thin chunks as unknown, not as absence of evidence, and
    retry once it finishes.
    """
    from query.core import run_retrieve
    if isinstance(queries, str):
        queries = [queries]
    if not _db_present():
        return {**_db_missing_error(), "queries": queries, "total_chunks": 0, "chunks": []}
    refusal = _private_read_refusal(silo)
    if refusal:
        return {"db_path": _DB_PATH, "queries": queries, "error": refusal, "total_chunks": 0, "chunks": []}
    meta_params = {
        "category": category,
        "main_protein": main_protein,
        "min_servings": min_servings,
        "max_servings": max_servings,
        "max_total_time": max_total_time,
        "tags": tags,
        "course": course,
        "era": era,
    }

    def _compute() -> tuple[dict, dict]:
        from query.multi_merge import merge_query_results

        per_query: list[tuple[str, list[dict]]] = []
        reranked = False
        errors: list[str] = []
        busy = False
        write_states: list[dict] = []
        deterministic_intent: str | None = None
        for q in queries:
            try:
                with _mcp_chroma_lock("multi_query_knowledge"):
                    res = run_retrieve(
                        query=q,
                        silo=silo,
                        n_results=n_results,
                        section=section,
                        doc_type=doc_type,
                        db_path=_DB_PATH,
                        config_path=_CONFIG_PATH,
                        **meta_params,
                    )
                if res.get("write_in_progress"):
                    write_states.append(res["write_in_progress"])
                if res.get("deterministic_intent") and not deterministic_intent:
                    deterministic_intent = res["deterministic_intent"]
                per_query.append((q, res.get("chunks", [])))
                reranked = reranked or (res.get("rerank") or {}).get("status") == "applied"
            except Exception as e:
                if _is_lock_timeout(e):
                    busy = True
                    _HEALTH.set("degraded", _HEALTH_CHROMA_BUSY)
                errors.append(f"{q!r}: {type(e).__name__}: {e}")
        all_chunks, truncated, merge_method = merge_query_results(
            per_query, max_total_chunks, reranked=reranked
        )

        # Feature 6: answer-level confidence on merged results
        conf_level, conf_score, coverage_note = _compute_answer_confidence(all_chunks)

        # A rebuild seen by any sub-query taints the merged set.
        from ingest_journal import merge_write_states

        merged_write_state = merge_write_states(write_states)
        coverage_note = _with_rebuild_note(coverage_note, merged_write_state)

        _emit_usage_event(
            "usage.llmlibrarian.query",
            {"silo": silo or "unscoped", "query_count": len(queries)},
        )
        audit = dict(
            tool="multi_query_knowledge",
            queries=queries,
            silo=silo,
            params={
                "n_results": n_results,
                "max_total_chunks": max_total_chunks,
                "section": section,
                "doc_type": doc_type,
                **{k: v for k, v in meta_params.items() if v is not None},
            },
            chunks=all_chunks,
            outcome={
                "confidence": conf_level,
                "confidence_score": conf_score,
                "truncated": truncated,
                **({"errors": errors} if errors else {}),
            },
        )

        _release_chroma()
        response = {
            "db_path": _DB_PATH,
            "queries": queries,
            "total_chunks": len(all_chunks),
            "truncated": truncated,
            "merge_method": merge_method,
            "answer_confidence": conf_level,
            "answer_confidence_score": conf_score,
            "coverage_note": coverage_note,
            "chunks": mcp_contract.slim_chunks(all_chunks),
            **_private_scope_note(silo),
            **({"write_in_progress": merged_write_state} if merged_write_state else {}),
            **({"retryable": True} if (merged_write_state or {}).get("results_may_be_incomplete") else {}),
            **({"errors": errors} if errors else {}),
            **(
                {"busy": True, "retryable": True, "retry_after_seconds": _retry_after_seconds()}
                if busy and not all_chunks
                else {}
            ),
            **({"deterministic_intent": deterministic_intent} if deterministic_intent else {}),
        }
        response = mcp_contract.apply_guidance(response, query=" ; ".join(queries), silo=silo)
        return response, audit

    return _cached_retrieval(
        "multi_query_knowledge",
        (
            tuple(_query_key(q) for q in queries),
            silo,
            n_results,
            section,
            doc_type,
            max_total_chunks,
            category,
            main_protein,
            min_servings,
            max_servings,
            max_total_time,
            tuple(tags) if isinstance(tags, list) else tags,
            course,
            era,
        ),
        _compute,
    )


@mcp.tool()
def recent_queries(
    limit: int = 20,
    silo: str | None = None,
    contains: str | None = None,
    since: str | None = None,
    tool: str | None = None,
    summary_only: bool = False,
    client: str | None = None,
) -> dict:
    """
    Use when: auditing what was already retrieved — which queries ran, against which silo, and which files answered them.
    Do not use when: you need the chunk text itself (`query_personal_knowledge`) or live index health (`session_context`/`health`).
    Pairs with: `inspect_silo` to check whether a silo mixes documents, `explain_retrieval` to re-debug a specific query.

    Reads the local query-audit trail written by `query_personal_knowledge` and
    `multi_query_knowledge`. Each record carries the query text, the silo scope,
    the call parameters, and a per-source-file breakdown of the chunks returned —
    which is how you spot a prior answer that pulled from the wrong document in a
    multi-document silo, or one that hit max_total_chunks and truncated.

    Filters: silo (exact slug), contains (substring over query text, source
    filenames, and silo), since ('30m', '24h', '7d', or an ISO timestamp),
    tool ('query_personal_knowledge' or 'multi_query_knowledge'), client
    (substring over the caller label, e.g. 'Claude Code', 'AnythingLLM', or a
    Claude Code session id). Each record's `client` block names who asked.
    Pass summary_only=True for roll-up counts without individual records.

    Returns records oldest-first plus a summary with call counts, silo mix,
    most-hit source files, and how many calls came back empty or truncated.
    """
    try:
        import query_audit

        records = query_audit.read_records(
            limit=limit,
            silo=silo,
            contains=contains,
            since=since,
            tool=tool,
            client=client,
        )
        summary = query_audit.summarize_records(records)
        payload = {
            "log_path": str(query_audit.audit_log_path()),
            "audit_enabled": query_audit.audit_enabled(),
            "summary": summary,
        }
        if not summary_only:
            payload["records"] = records
        if not records and not query_audit.audit_log_path().exists():
            payload["note"] = (
                "No audit log yet — it is created on the first query after this "
                "build is running. Check mcp_runtime_status if you expected history."
            )
        return payload
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "records": [], "summary": {}}


@mcp.tool()
def explain_retrieval(
    query: str,
    silo: str | None = None,
    n_results: int = 20,
) -> dict:
    """
    Use when: debugging retrieval quality (hybrid/vector signal breakdown).
    Do not use when: generating user-facing answers; use `query_personal_knowledge`.
    Pairs with: `query_personal_knowledge`, `inspect_silo`, `health`.

    Return a structured breakdown of how retrieval results were ranked for a query.
    Useful for diagnosing missed results, unexpected rankings, or low confidence answers
    before deciding to re-query with different parameters.

    Returns:
    - retrieval_method: 'hybrid' (vector + BM25 lexical RRF) or 'vector_only'; may carry
      '+image_rrf', or be 'dual_stream_rrf' / 'image_vector'
    - lexical_terms: terms the lexical leg searched, terms it dropped and why
      (no_match, too_common), and its status
    - lexical_hit_count: chunks with lexical_rank set (exact-text match)
    - vector_only_chunk_count: chunks with no lexical_rank (semantic-only in this result set)
    - chunk_with_vector_rank_count: chunks that participated in vector ranking (includes hybrid rows)
    - vector_hit_count: deprecated alias for vector_only_chunk_count
    - ranked_chunks: each chunk with its _signals (vector_rank, lexical_rank, rrf_score),
      score, source, and a short text preview
    - signal_summary: plain-text explanation of what signals fired and why
    """
    from query.core import run_retrieve
    if not _db_present():
        return {**_db_missing_error(), "query": query, "ranked_chunks": []}
    refusal = _private_read_refusal(silo)
    if refusal:
        return {"db_path": _DB_PATH, "query": query, "error": refusal, "ranked_chunks": []}
    try:
        with _mcp_chroma_lock("explain_retrieval"):
            result = run_retrieve(
                query=query,
                silo=silo,
                n_results=n_results,
                db_path=_DB_PATH,
                config_path=_CONFIG_PATH,
            )
            chunks = result.get("chunks", [])
            method = result.get("retrieval_method", "unknown")

            lexical_hits = [c for c in chunks if (c.get("_signals") or {}).get("lexical_rank") is not None]
            vector_only_hits = [c for c in chunks if (c.get("_signals") or {}).get("lexical_rank") is None]
            with_vector_rank = sum(
                1 for c in chunks if (c.get("_signals") or {}).get("vector_rank") is not None
            )

            ranked_chunks = []
            for c in chunks:
                sig = c.get("_signals") or {}
                ranked_chunks.append({
                    "rank": c.get("rank"),
                    "score": c.get("score"),
                    "source": c.get("source", ""),
                    "silo": c.get("silo", ""),
                    "text_preview": (c.get("text") or "")[:200],
                    "vector_rank": sig.get("vector_rank"),
                    "lexical_rank": sig.get("lexical_rank"),
                    "rrf_score": sig.get("rrf_score"),
                })

            # Build human-readable signal summary from the path actually taken.
            lexical = result.get("lexical_retrieval") or {}
            lexical_terms = {
                k: lexical[k]
                for k in ("status", "terms_extracted", "terms_used", "terms_dropped", "scope_size", "candidates", "error")
                if k in lexical
            }
            dropped = lexical.get("terms_dropped") or {}
            dropped_note = (
                " Dropped terms: " + ", ".join(f"{t} ({why})" for t, why in dropped.items()) + "."
                if dropped
                else ""
            )
            if lexical_hits:
                summary_parts = [
                    f"Hybrid retrieval fired: {len(lexical_hits)} chunk(s) had BM25 lexical matches (lexical_rank set) "
                    f"on terms {lexical.get('terms_used') or '?'}; "
                    f"{with_vector_rank} chunk(s) have vector_rank (semantic ranking); "
                    f"{len(vector_only_hits)} chunk(s) are semantic-only in this set (no lexical_rank).{dropped_note}",
                ]
                top_lex = lexical_hits[0]
                summary_parts.append(
                    f"Top lexical hit (rank {top_lex['rank']}): {top_lex.get('source','?')} "
                    f"— score {top_lex.get('score')}"
                )
            else:
                status = lexical.get("status")
                if status == "no_terms":
                    reason = "no lexical terms were extracted from the query (all stopwords or too short)."
                elif status == "no_discriminative_terms":
                    reason = "every extracted term matched nothing or was too common to rank on."
                elif status == "error":
                    reason = f"the lexical lookup failed ({lexical.get('error')})."
                elif status == "ranked":
                    reason = "lexical matches existed but none survived into the final result set."
                else:
                    reason = "the lexical leg did not run for this query."
                summary_parts = [
                    f"No lexical contribution: {reason}{dropped_note} "
                    f"All {len(chunks)} chunk(s) matched semantically."
                ]

            guidance = mcp_contract.apply_guidance(
                {
                    "chunks": chunks,
                    "deterministic_intent": result.get("deterministic_intent"),
                    "write_in_progress": result.get("write_in_progress"),
                    "recommended_action": result.get("recommended_action"),
                },
                query=query,
                silo=silo,
            )
            return {
                "db_path": _DB_PATH,
                "query": query,
                "intent": result.get("intent"),
                **({"deterministic_intent": result["deterministic_intent"]} if result.get("deterministic_intent") else {}),
                **{k: guidance[k] for k in ("recommended_action", "alternative_tool") if guidance.get(k)},
                "retrieval_method": method,
                "lexical_terms": lexical_terms,
                **({"rerank": result["rerank"]} if result.get("rerank") else {}),
                "lexical_hit_count": len(lexical_hits),
                "vector_only_chunk_count": len(vector_only_hits),
                "chunk_with_vector_rank_count": with_vector_rank,
                "vector_hit_count": len(vector_only_hits),
                "signal_summary": " ".join(summary_parts),
                "ranked_chunks": ranked_chunks,
            }
    except Exception as e:
        if _is_lock_timeout(e):
            return {**_busy_error(e, "explain_retrieval"), "ranked_chunks": []}
        return {"db_path": _DB_PATH, "error": f"{type(e).__name__}: {e}", "ranked_chunks": []}
    finally:
        _release_chroma()


@mcp.tool()
def watch_coverage() -> dict:
    """
    Use when: checking whether pal bookmarks map to daemon watch jobs/services.
    Do not use when: diagnosing index corruption/staleness (`session_context`, `health`, `trigger_reindex`, `repair_silo`).
    Pairs with: `list_silos` for source-to-silo sanity checks.

    Read-only: pal bookmarks (~/.pal/registry.json) vs indexed silos vs derived watch jobs.
    Returns bookmark rows (path, resolved_path, silo_slug, path_exists, indexed, would_watch),
    watch_jobs (what `pal daemon` would sync), service unit file presence when daemon is installed,
    warnings (skipped bookmarks), and indexed_not_bookmarked (llmli silos with no matching bookmark path).
    Does not start watchers or modify launchd/systemd.
    Unrelated to ChromaDB health: for corrupt/zero-chunk index issues use `repair_silo`; for stale content after edits use `trigger_reindex`.
    """
    from operations import op_watch_coverage
    return _hide_unreadable_private_rows(op_watch_coverage(_DB_PATH))


@mcp.tool()
def list_silos(check_staleness: bool = False, verbose: bool = False) -> dict:
    """
    Use when: you need a live roster of registered silos before retrieval.
    Do not use when: you also need health diagnostics/action guidance — use `session_context`.
    Pairs with: `query_personal_knowledge`, `multi_query_knowledge`, `trigger_reindex`.

    List all indexed silos. Returns db_path (the database this server is using),
    db_exists (false means LLMLIBRARIAN_DB is misconfigured), silo_count, and
    a silos array with slug, display name, path, file count, chunk count, last-indexed
    timestamp, and doc_type_breakdown (counts by category: pdf/code/docx/xlsx/pptx/other).
    Use slugs with `query_personal_knowledge`/`multi_query_knowledge` to scope queries.
    Pass check_staleness=True to also get is_stale, stale_file_count, and
    newest_source_mtime_iso per silo (walks source directory — may be slow for large silos).
    exclude_patterns shared by most silos is listed once as default_exclude_patterns;
    pass verbose=True for per-silo exclude_patterns and language_stats.

    Each row carries private and host. private=true means the silo is excluded
    from every unscoped query: it is reachable only by passing that exact slug as
    silo=. Treat those corpora as local-only — retrieve from them when the user
    asks for that silo by name, and otherwise point them at `pal ask --in <slug>`
    rather than pulling the contents into this conversation.

    host is the machine that indexed the silo. Silos are machine-local — this
    roster is the only authority on what exists here. A silo named in notes,
    logs, or memory but absent from this list does not exist on this machine.
    """
    if not _db_present():
        return {**_db_missing_error(), "silo_count": 0, "silos": []}
    from operations import op_list_silos
    return mcp_contract.slim_roster(
        _roster_for_policy(op_list_silos(_DB_PATH, check_staleness=check_staleness)), verbose=verbose
    )


@mcp.tool()
def session_context(check_staleness: bool = True, include_audit: bool = False) -> dict:
    """
    Use when: starting a personal-knowledge task and you need one bootstrap call.
    Do not use when: you only need a quick silo roster (`list_silos`) or deep diagnostics (`health`).
    Pairs with: `query_personal_knowledge` / `multi_query_knowledge` after reviewing actions.

    Returns:
    - silo roster (same shape as list_silos)
    - compact health summary (or richer summary when include_audit=True)
    - recommended_actions derived from stale/index/error signals
    - ready_for_retrieval boolean to help agents gate first query
    """
    if not _db_present():
        return {
            **_db_missing_error(),
            "silo_count": 0,
            "silos": [],
            "recommended_actions": ["Fix LLMLIBRARIAN_DB for this MCP process before retrieval."],
            "ready_for_retrieval": False,
        }

    from operations import op_list_silos

    silos_result = op_list_silos(_DB_PATH, check_staleness=check_staleness)
    hidden_private = 0
    if isinstance(silos_result, dict):
        silos_result = _roster_for_policy(silos_result)
        hidden_private = int(silos_result.get("private_silo_count") or 0)
    silos = silos_result.get("silos", []) if isinstance(silos_result, dict) else []
    if isinstance(silos_result, dict):
        silos_result = mcp_contract.slim_roster(silos_result, verbose=include_audit)
    summary = _collect_health_summary(include_audit=include_audit)
    actions = _derive_recommended_actions(silos, summary)
    hnsw = summary.get("hnsw_consistency") or {}
    hnsw_desynced = int(hnsw.get("desynced_count", 0) or 0) if isinstance(hnsw, dict) else 0
    ready_for_retrieval = bool(
        summary.get("db_exists")
        and (summary.get("chroma_transport") != "http" or summary.get("chroma_server_ok", True))
        and hnsw_desynced == 0
    )

    private_silos = [s.get("slug") for s in silos if s.get("private")]
    hosts = sorted({str(s.get("host") or "") for s in silos if s.get("host")})

    return {
        **silos_result,
        "health_summary": summary,
        "recommended_actions": actions,
        "ready_for_retrieval": ready_for_retrieval,
        "host": _current_host(),
        "indexed_by_hosts": hosts,
        "private_silos": private_silos,
        "scope_policy": (
            "This roster is the whole of what exists on this machine ("
            + _current_host()
            + "). Silos are machine-local; a silo mentioned in notes or memory but "
            "absent here is not reachable from this session — say so rather than "
            "reporting it as empty. "
            + (
                "Private silos ("
                + ", ".join(private_silos)
                + ") are skipped by every unscoped query and require an explicit "
                "silo=; prefer sending the user to `pal ask --in <slug>` for them."
                if private_silos
                else (
                    f"{hidden_private} private silo(s) exist on this machine and are not "
                    "readable from this endpoint; send the user to `pal ask --in <slug>`."
                    if hidden_private
                    else "No silos are marked private."
                )
            )
        ),
    }


@mcp.tool()
def inspect_silo(silo: str, top: int = 50) -> dict:
    """
    Use when: diagnosing coverage inside one silo (file-level chunk distribution).
    Do not use when: you need content retrieval (`query_personal_knowledge`) or stale diagnostics (`session_context`/`health`).
    Pairs with: `query_personal_knowledge` and `repair_silo`.

    Show per-file chunk counts for a silo. Returns total chunks (registry vs ChromaDB),
    a registry_match flag, and a files list sorted by chunk count descending.
    Useful to diagnose zero-chunk files (likely failed to parse), detect duplicate content,
    or verify coverage after indexing. top= limits how many files are returned (default 50).
    """
    if not _db_present():
        return _db_missing_error()
    refusal = _private_read_refusal(silo)
    if refusal:
        return {"db_path": _DB_PATH, "error": refusal}
    from operations import op_inspect_silo
    try:
        with _mcp_chroma_lock("inspect_silo"):
            result = op_inspect_silo(_DB_PATH, silo, top=top)
        return result
    except Exception as e:
        if _is_lock_timeout(e):
            return _busy_error(e, "inspect_silo")
        return {"db_path": _DB_PATH, "error": f"{type(e).__name__}: {e}"}
    finally:
        _release_chroma()


@mcp.tool()
def find_files(
    silos: list[str] | str | None = None,
    name_glob: str | None = None,
    date_start: str | None = None,
    date_end: str | None = None,
    date_field: str | None = "either",
    include_chunk_count: bool = False,
    limit: int = 50,
) -> dict:
    """
    Use when: the user asks for files by filename/date rather than document meaning.
    Do not use when: you need content-based answers (`query_personal_knowledge`/`multi_query_knowledge`).
    Pairs with: `read_document(path)` to read a hit; `query_personal_knowledge(query, source=path)` to search inside one.

    Find files by name and/or date against the manifest — no embeddings, no LLM.
    Use this for filename/date lookups like "today's journal entry" or "files from May 2026"
    where the user wants the *file*, not content discussion. Returns each hit with both
    name_date (parsed from filename) and mtime, plus a date_source field showing which
    one matched the filter ("name_date" | "mtime" | "both"). Filename precedence is the
    default because mtime is unreliable across syncs/restores. Set include_chunk_count=True
    to also report chunks per file (touches ChromaDB; otherwise this is metadata-only).
    Pass date_start / date_end as ISO strings (YYYY-MM-DD); same value for both means
    a single-day query. date_field accepts "name_date", "mtime", or "either" (default).
    """
    from datetime import date as _date

    from operations_find import op_find_files

    if not _db_present():
        return _db_missing_error()

    def _parse(raw: str | None) -> _date | None:
        if not raw:
            return None
        return _date.fromisoformat(raw)

    try:
        lo = _parse(date_start)
        hi = _parse(date_end)
    except ValueError as e:
        return {"db_path": _DB_PATH, "error": f"invalid date: {e}"}

    # Small models sent silos="journallinker-3bca8314" (a string) and
    # date_field=None; both failed schema validation nine times on 2026-10-03.
    if isinstance(silos, str):
        silos = [silos]
    date_field = date_field or "either"
    if date_field not in ("name_date", "mtime", "either"):
        return {"db_path": _DB_PATH, "error": f"invalid date_field: {date_field}"}
    if silos:
        from state import resolve_silo_to_slug

        unknown = [name for name in silos if not resolve_silo_to_slug(_DB_PATH, name)]
        if unknown:
            roster_tool = "silo_roster" if _endpoint_profile() == "lite" else "list_silos"
            return {
                "db_path": _DB_PATH,
                "error": f"unknown silo(s): {', '.join(unknown)}",
                "files": [],
                "recommended_action": {
                    "tool": roster_tool,
                    "args": {},
                    "reason": (
                        f"Copy the exact slug from {roster_tool}; do not retype or guess it."
                    ),
                },
            }
    refusal = _private_read_refusal(*(silos or []))
    if refusal:
        return {"db_path": _DB_PATH, "error": refusal, "files": []}

    try:
        if include_chunk_count:
            with _mcp_chroma_lock("find_files"):
                result = op_find_files(
                    _DB_PATH,
                    silos=silos,
                    name_glob=name_glob,
                    date_start=lo,
                    date_end=hi,
                    date_field=date_field,  # type: ignore[arg-type]
                    include_chunk_count=True,
                    limit=int(limit),
                )
        else:
            result = op_find_files(
                _DB_PATH,
                silos=silos,
                name_glob=name_glob,
                date_start=lo,
                date_end=hi,
                date_field=date_field,  # type: ignore[arg-type]
                include_chunk_count=False,
                limit=int(limit),
            )
        if isinstance(result, dict) and result.get("files"):
            # find_files used to end here; with no tool that takes a path, the
            # 2026-10-02 client reached for Open-WebUI's own KB tools instead.
            # Wording stays valid on both profiles (lite uses retrieve_knowledge).
            result["next_step"] = (
                "read_document(path) reads a file; pass source=path on your "
                "retrieval tool to search inside one."
            )
        return result
    except Exception as e:
        if _is_lock_timeout(e):
            return _busy_error(e, "find_files")
        return {"db_path": _DB_PATH, "error": f"{type(e).__name__}: {e}"}
    finally:
        if include_chunk_count:
            _release_chroma()


@mcp.tool(tags={"write"})
def trigger_reindex(silo: str, confirm: bool = False) -> dict:
    """
    Use when: a registered silo is stale after source-file edits.
    Do not use when: immediately after `add_silo` or when fixing corruption (`repair_silo`).
    Pairs with: `session_context`/`list_silos` to validate staleness first.

    Re-index a registered silo from its source path in a background thread.
    Only works on already-registered silos — cannot add new paths.
    Requires confirm=True to proceed (safety guard against accidental calls).
    Returns immediately; the reindex runs in-process (uses the shared ChromaDB client,
    no concurrent-write crash risk). Concurrent calls are serialized via a lock.
    Check list_silos() for updated timestamp after completion.
    This updates indexed chunks from files; it is not `repair_silo` (no wipe) and not `watch_coverage` (not about pal bookmarks/daemons).

    IMPORTANT: Do NOT call immediately after add_silo. add_silo already runs its own
    full index in a background thread — a redundant trigger_reindex will queue a second
    reindex that can corrupt the HNSW index and cause lock contention.
    Only call when list_silos shows a stale timestamp AND source files have changed.
    """
    if not _db_present():
        return {"status": "error", **_db_missing_error()}
    if not confirm:
        return {
            "status": "not_started",
            "message": "Pass confirm=True to start the reindex. This will re-crawl the silo's source folder.",
        }

    from state import list_silos as _list_silos, resolve_silo_to_slug

    slug = resolve_silo_to_slug(_DB_PATH, silo)
    if slug is None:
        return {"status": "error", "error": f"silo not found: {silo!r}"}

    all_silos = _list_silos(_DB_PATH)
    info = next((s for s in all_silos if s.get("slug") == slug), None)
    if not info:
        return {"status": "error", "error": f"silo registry entry missing for slug: {slug}"}

    source_path = info.get("path", "")
    if not source_path:
        return {"status": "error", "error": "silo has no registered source path"}

    if not Path(source_path).exists():
        return {"status": "error", "error": f"source path does not exist: {source_path}"}

    def _run_reindex() -> None:
        err: str | None = None
        _write_lock_held = False
        _mark_background_job_started(slug, kind="trigger_reindex", silo=slug, path=source_path)
        try:
            def _acquire_for_write() -> None:
                nonlocal _write_lock_held
                if _mcp_write_lock_disabled():
                    return
                _acquire_chroma_lock("trigger_reindex", write=True)
                _write_lock_held = True

            with _reindex_lock:
                from ingest import run_add

                # Drop the cached singleton PersistentClient before run_add
                # opens its own writer_client. Two live PersistentClients on
                # the same persist dir corrupt the HNSW segment writer
                # (chroma_client.py:148).
                _release_chroma()
                run_add(
                    path=source_path,
                    db_path=_DB_PATH,
                    incremental=True,
                    _pre_write_hook=_acquire_for_write,
                )
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            _logger.exception("trigger_reindex failed silo=%s path=%s", slug, source_path)
            traceback.print_exc(file=sys.stderr)
        finally:
            if _write_lock_held:
                _chroma_lock.release()
            finished = datetime.now(timezone.utc).isoformat()
            rec = {
                "silo": slug,
                "path": source_path,
                "finished_at": finished,
                "ok": err is None,
                **({"error": err} if err else {}),
            }
            _mark_background_job_finished(slug, rec)
            _release_chroma()

    t = threading.Thread(target=_run_reindex, daemon=True)
    t.start()
    return {
        "status": "started",
        "silo": slug,
        "display_name": info.get("display_name", slug),
        "path": source_path,
        "message": (
            "Reindex running in background thread (in-process, serialized). "
            "Call list_silos() after a few minutes to see the updated timestamp. "
            "Call health() for last_background_reindex status after completion."
        ),
    }


@mcp.tool(tags={"write"})
def repair_silo(silo: str, confirm: bool = False) -> dict:
    """
    Use when: index corruption/zero-chunk inconsistencies are suspected.
    Do not use when: routine freshness updates are needed (`trigger_reindex`).
    Pairs with: `session_context`/`health` before and after repair.

    Hard-wipe and fully re-index a silo to fix ChromaDB index corruption or 0-chunk inconsistencies.
    Runs inside this process (safe even when the MCP server has the DB open).
    Equivalent to `llmli repair <silo> --yes` but avoids the concurrent-write crash that happens
    when a second process opens the same ChromaDB path.
    Requires confirm=True to proceed (safety guard).
    This is synchronous — it blocks until complete (may take a few minutes for large silos).
    Unrelated to pal auto-watch: for bookmarks/daemon job coverage use `watch_coverage` (read-only).
    """
    if not _db_present():
        return {"status": "error", **_db_missing_error()}
    if not confirm:
        return {
            "status": "not_started",
            "message": "Pass confirm=True to start the repair. This wipes and fully re-indexes the silo.",
        }

    from operations import op_repair_silo
    try:
        with _mcp_chroma_lock("repair_silo", write=True, writer_wait=True):
            try:
                result = op_repair_silo(_DB_PATH, silo, verbose=False)
            finally:
                # Only drop the singleton after we actually held/used Chroma.
                # Releasing on a lock-acquire timeout would clear the client out
                # from under the holder (background reindex / peer write).
                _release_chroma()
        if result.get("status") == "completed":
            result["message"] = (
                f"Repair complete. {result['files_indexed']} file(s) re-indexed, "
                f"{result['failures']} failure(s)."
            )
        return result
    except Exception as e:
        if _is_lock_timeout(e):
            return _busy_error(e, "repair_silo", write=True)
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}


def _resolve_silo_under_path(silo: str, path: str) -> tuple[str | None, str | None, dict | None]:
    """Resolve silo slug and validate that path is inside the silo's registered source.

    Returns (slug, abs_path, error_dict). If error_dict is non-None, return it as the tool result.
    """
    from pathlib import Path as _Path
    from state import list_silos as _list_silos, resolve_silo_to_slug

    if not _db_present():
        return (None, None, {"status": "error", **_db_missing_error()})
    slug = resolve_silo_to_slug(_DB_PATH, silo)
    if slug is None:
        return (None, None, {"status": "error", "error": f"silo not found: {silo!r}"})
    info = next((s for s in _list_silos(_DB_PATH) if s.get("slug") == slug), None)
    if not info:
        return (None, None, {"status": "error", "error": f"silo registry entry missing for slug: {slug}"})
    silo_root = info.get("path") or ""
    if not silo_root:
        return (None, None, {"status": "error", "error": "silo has no registered source path"})
    abs_p = _Path(path).expanduser().resolve()
    silo_root_p = _Path(silo_root).resolve()
    try:
        abs_p.relative_to(silo_root_p)
    except ValueError:
        # No absolute paths in the response: this server can bind 0.0.0.0.
        msg = "path is not under silo source (outside the registered folder)"
        return (None, None, {
            "status": "error",
            "reason": "path_outside_silo",
            "message": msg,
            "error": msg,
            "retryable": False,
        })
    return (slug, str(abs_p), None)


IMAGE_BACKEND_UNAVAILABLE_MESSAGE = (
    "image embeddings unavailable; run `uv sync --extra image` in the project checkout"
)


def _is_image_path(path: str) -> bool:
    from image_embeddings import IMAGE_SUFFIXES

    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def _image_backend_missing() -> bool:
    """Cached capability check (see image_embeddings.image_backend_status)."""
    from image_embeddings import image_backend_status

    return image_backend_status()["status"] != "ok"


def _image_backend_unavailable_response(slug: str) -> dict:
    """Non-retrying: the caller parks the file until the backend returns or it changes."""
    return {
        "status": "error",
        "reason": "image_backend_unavailable",
        "message": IMAGE_BACKEND_UNAVAILABLE_MESSAGE,
        "error": IMAGE_BACKEND_UNAVAILABLE_MESSAGE,  # kept for existing readers
        "retryable": False,
        "silo": slug,
    }


def _index_error_response(slug: str, message: str | None = None) -> dict:
    """Generic per-file failure. Carries no path and no traceback."""
    text = message or "file could not be indexed; see the server log"
    return {
        "status": "error",
        "reason": "index_error",
        "message": text,
        "error": text,  # kept for existing readers
        "retryable": True,
        "silo": slug,
    }


@mcp.tool(tags={"write"})
def update_file(silo: str, path: str, confirm: bool = False) -> dict:
    """
    Use when: applying a single-file change inside an existing silo (watcher-style delta).
    Do not use when: onboarding/updating a full folder (`add_silo`) or fixing corruption (`repair_silo`).
    Pairs with: `remove_file` and `watch_coverage`.

    Re-index a single file in an already-registered silo. Used by `pal pull --watch`
    to push individual file changes through the shared Chroma client without
    spawning a separate writer process. Synchronous: blocks until the file is indexed.
    Path must resolve to a location under the silo's registered source folder.
    Requires confirm=True (safety guard, mirrors trigger_reindex / repair_silo).
    """
    if not confirm:
        return {
            "status": "not_started",
            "message": "Pass confirm=True to update the file.",
        }
    slug, abs_path, err = _resolve_silo_under_path(silo, path)
    if err:
        return err
    # Checked before the write lock: a missing backend must not hold it.
    if _is_image_path(abs_path) and _image_backend_missing():
        return _image_backend_unavailable_response(slug)
    try:
        with _mcp_chroma_lock("update_file", write=True):
            try:
                from activity_ledger import origin as activity_origin
                from ingest import update_single_file

                with activity_origin("mcp"):
                    status, resolved = update_single_file(
                        abs_path,
                        db_path=_DB_PATH,
                        silo_slug=slug,
                        allow_cloud=True,  # path was already validated under the registered silo root
                    )
            finally:
                # Release only after a successful acquire. A timed-out waiter
                # must not clear the singleton from under the lock holder.
                _release_chroma()
        if status == "unavailable":
            return _image_backend_unavailable_response(slug)
        if status == "error":
            return _index_error_response(slug)
        return {"status": status, "silo": slug, "path": resolved}
    except Exception as e:
        if _is_lock_timeout(e):
            return {
                **_busy_error(e, "update_file"),
                "silo": slug,
                "path": abs_path,
            }
        _logger.exception("update_file failed silo=%s path=%s", slug, abs_path)
        from state import append_last_failures

        # The ledger keeps the full text (local); the response does not.
        append_last_failures(_DB_PATH, [{"path": abs_path, "error": f"{type(e).__name__}: {e}"}])
        return {**_index_error_response(slug), "error": type(e).__name__}


@mcp.tool(tags={"write"})
def remove_file(silo: str, path: str, confirm: bool = False) -> dict:
    """
    Use when: deleting one file from an already-registered silo.
    Do not use when: deleting/rebuilding an entire silo (`repair_silo` / remove+add flow).
    Pairs with: `update_file` and `watch_coverage`.

    Remove a single file's chunks and manifest entry from an already-registered silo.
    Used by `pal pull --watch` for delete events. Synchronous.
    Path must resolve to a location under the silo's registered source folder.
    Requires confirm=True (safety guard).
    """
    if not confirm:
        return {
            "status": "not_started",
            "message": "Pass confirm=True to remove the file.",
        }
    slug, abs_path, err = _resolve_silo_under_path(silo, path)
    if err:
        return err
    try:
        with _mcp_chroma_lock("remove_file", write=True):
            try:
                from activity_ledger import origin as activity_origin
                from ingest import remove_single_file

                with activity_origin("mcp"):
                    status, resolved = remove_single_file(
                        abs_path,
                        db_path=_DB_PATH,
                        silo_slug=slug,
                    )
            finally:
                _release_chroma()
        return {"status": status, "silo": slug, "path": resolved}
    except Exception as e:
        if _is_lock_timeout(e):
            return {
                **_busy_error(e, "remove_file"),
                "silo": slug,
                "path": abs_path,
            }
        _logger.exception("remove_file failed silo=%s path=%s", slug, abs_path)
        from state import append_last_failures

        append_last_failures(_DB_PATH, [{"path": abs_path, "error": f"{type(e).__name__}: {e}"}])
        return {**_index_error_response(slug, message="file could not be removed; see the server log"),
                "error": type(e).__name__}


@mcp.tool(tags={"write"})
def add_silo(
    path: str,
    silo: str | None = None,
    display_name: str | None = None,
    allow_cloud: bool = False,
    exclude_patterns: list[str] | None = None,
    full: bool = False,
    image_vision: bool | None = None,
    workers: int | None = None,
    embedding_workers: int | None = None,
    private: bool = False,
    confirm: bool = False,
) -> dict:
    """
    Use when: indexing a new file/folder or refreshing a silo from its source path.
    Do not use when: you only need stale refresh after edits (`trigger_reindex`) or corruption repair (`repair_silo`).
    Pairs with: `session_context`/`list_silos` before and after indexing.

    Index a file or folder as a new silo (or update an existing one). Equivalent to `llmli add <path>`.
    Requires confirm=True, like every other tool that writes: it is the one that
    indexes an arbitrary filesystem path. pal passes it explicitly.
    silo: optional slug override (default: basename, slugified).
    display_name: optional human-readable name override.
    allow_cloud: set True to allow OneDrive/iCloud/Dropbox paths (blocked by default).
    full: set True to force a full non-incremental reindex (default: incremental).
    image_vision: set True to summarize images with the multimodal model. Persisted on
      the silo, so later calls inherit it unless overridden; None keeps the stored value
      (False for a new silo).
    workers / embedding_workers: per-run concurrency overrides; None uses the defaults.
    private: set True for corpora that must never surface unasked (tax, medical,
      credentials-adjacent). A private silo is skipped by every unscoped query and
      is only retrievable by passing its exact slug as silo=.
    Returns immediately; indexing runs in a background thread (same process, serialized via lock).
    Call list_silos() or health() after a minute or two to confirm completion.

    IMPORTANT: Do NOT call trigger_reindex immediately after add_silo.
    add_silo already runs background indexing; a second immediate reindex can
    create lock contention and increase corruption risk.
    """
    from pathlib import Path as _Path

    if not confirm:
        return {
            "status": "not_started",
            "message": "Pass confirm=True to start add_silo.",
        }

    p = _Path(path).resolve()
    if not p.exists():
        return {"status": "error", "error": f"path does not exist: {path}"}
    if not p.is_dir() and not p.is_file():
        return {"status": "error", "error": f"path must be a file or directory: {path}"}

    # Pre-derive a key for outcome tracking (best-guess slug; real slug written by thread)
    outcome_key = silo if silo else p.name

    warnings: list[str] = []
    if image_vision is not True:
        try:
            from state import get_silo_image_vision_enabled, resolve_silo_by_path
            from watch_scan import image_share, vision_off_warning

            existing = resolve_silo_by_path(_DB_PATH, p)
            stored = get_silo_image_vision_enabled(_DB_PATH, existing) if existing else None
            if not stored:
                warning = vision_off_warning(*image_share(p))
                if warning:
                    warnings.append(warning)
        except Exception:
            _logger.debug("add_silo image pre-check failed", exc_info=True)

    def _run_add() -> None:
        err: str | None = None
        files_ok = 0
        n_failures = 0
        final_slug: str | None = None
        _write_lock_held = False
        _mark_background_job_started(outcome_key, kind="add_silo", path=str(p), silo=silo)
        try:
            def _acquire_for_write() -> None:
                nonlocal _write_lock_held
                if _mcp_write_lock_disabled():
                    return
                _acquire_chroma_lock("add_silo", write=True)
                _write_lock_held = True

            with _reindex_lock:
                from orchestration.ingest import IngestRequest, run_ingest
                from state import resolve_silo_by_path, resolve_silo_to_slug

                _release_chroma()
                # [] means "no extras this run", not "clear persisted excludes".
                # Normalize so older clients that send [] cannot widen a silo.
                requested_excludes = exclude_patterns or None
                result = run_ingest(
                    IngestRequest(
                        path=str(p),
                        db_path=_DB_PATH,
                        forced_silo_slug=silo,
                        display_name=display_name,
                        allow_cloud=allow_cloud,
                        incremental=not full,
                        exclude_patterns=requested_excludes,
                        image_vision_enabled=image_vision,
                        workers=workers,
                        embedding_workers=embedding_workers,
                        pre_write_hook=_acquire_for_write,
                    )
                )
                files_ok = result.files_indexed
                n_failures = result.failures
                final_slug = (
                    resolve_silo_to_slug(_DB_PATH, silo) if silo
                    else resolve_silo_by_path(_DB_PATH, p)
                )
                if private and final_slug:
                    # Set after ingest: the registry entry does not exist until
                    # run_ingest writes it, and a private silo that spent its
                    # first minutes unflagged is queryable in that window.
                    from state import set_silo_private

                    set_silo_private(_DB_PATH, final_slug, True)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            _logger.exception("add_silo failed path=%s", p)
            traceback.print_exc(file=sys.stderr)
        finally:
            if _write_lock_held:
                _chroma_lock.release()
            finished = datetime.now(timezone.utc).isoformat()
            rec: dict = {
                "silo": final_slug or outcome_key,
                "path": str(p),
                "finished_at": finished,
                "ok": err is None,
                "files_indexed": files_ok,
                "failures": n_failures,
                **({"error": err} if err else {}),
            }
            _mark_background_job_finished(outcome_key, rec)
            _release_chroma()

    t = threading.Thread(target=_run_add, daemon=True)
    t.start()
    return {
        "status": "started",
        "path": str(p),
        "message": (
            "Indexing running in background thread (in-process, serialized). "
            "Call list_silos() after a minute or two to confirm the silo appears. "
            "Call health() to check last_background_reindex status after completion."
        ),
        **({"warnings": warnings} if warnings else {}),
    }


@mcp.tool(tags={"write"})
def set_silo_privacy(silo: str, private: bool, confirm: bool = False) -> dict:
    """
    Use when: marking a corpus local-only, or lifting that mark.
    Do not use when: you only need to read the current state — `list_silos` reports private per silo.
    Pairs with: `list_silos` before and after.

    Set or clear a silo's private flag. Private silos are excluded from every
    unscoped `query_personal_knowledge`, `multi_query_knowledge`, and `find_files`,
    and from automatic scope binding; they are reachable only when a caller passes
    that exact slug as silo=.

    Pass confirm=True to apply. Clearing the flag (private=False) widens what an
    unscoped query can return, so confirm that with the user first.
    """
    from state import is_silo_private, resolve_silo_to_slug, set_silo_private

    if not _db_present():
        return _db_missing_error()
    slug = resolve_silo_to_slug(_DB_PATH, silo)
    if not slug:
        return {"status": "error", "error": f"silo not found: {silo}"}
    current = is_silo_private(_DB_PATH, slug)
    if current == private:
        return {"status": "unchanged", "silo": slug, "private": current}
    if not confirm:
        return {
            "status": "not_applied",
            "silo": slug,
            "private": current,
            "would_set": private,
            "message": (
                f"Pass confirm=True to set private={private} on {slug}."
                + ("" if private else " This exposes the silo to unscoped queries.")
            ),
        }
    set_silo_private(_DB_PATH, slug, private)
    return {"status": "ok", "silo": slug, "private": private}


@mcp.tool()
def mcp_runtime_status(verbose: bool = False) -> dict:
    """
    Use when: lock/process/runtime visibility is unclear for MCP or Chroma.
    Do not use when: you need content retrieval (`query_personal_knowledge`) or per-file coverage (`inspect_silo`).
    Pairs with: `session_context` for bootstrap and `health` for deep diagnostics.

    Returns a compact operator snapshot for agents:
    - mcp_http: pid lock visibility + mcp_server process multiplicity
    - chroma: transport and server reachability
    - jobs: active background jobs and last reindex outcomes
    - health_counts: query/ingest/HNSW counts
    - recommended_actions: short operational guidance
    """
    summary = _collect_health_summary(include_audit=False)
    mcp_lock = _read_mcp_pid_lock_snapshot()
    proc = _mcp_process_snapshot(verbose=verbose)

    mcp_http: dict = {**mcp_lock, **proc}
    chroma = {
        "transport": summary.get("chroma_transport"),
        "server_ok": summary.get("chroma_server_ok"),
        "host": summary.get("chroma_server_host"),
        "port": summary.get("chroma_server_port"),
    }
    jobs = _compact_runtime_jobs(summary, verbose=verbose)
    hnsw = summary.get("hnsw_consistency") or {}
    health_counts = {
        "query_error_count": int(((summary.get("query_health") or {}).get("recent_error_count", 0) or 0)),
        "ingest_failure_count": int(((summary.get("ingest_failures") or {}).get("last_failure_count", 0) or 0)),
        "hnsw_desynced_count": int((hnsw.get("desynced_count", 0) if isinstance(hnsw, dict) else 0) or 0),
    }

    actions = _derive_recommended_actions([], summary)
    # Deliberately keyed on the stdio count, not the total: one shared http
    # service alongside per-client stdio servers is the supported topology, so
    # warning on the total fires on a healthy stack. Two stdio servers is the
    # shape that means a client spawned a duplicate or a stale one was never
    # reaped.
    orphaned = mcp_http.get("mcp_stdio_orphaned_pids") or []
    if orphaned:
        actions.append(
            f"{len(orphaned)} stdio MCP server(s) lost their client and were never reaped "
            f"(pids {', '.join(map(str, orphaned))}); stop them."
        )
    elif bool(mcp_http.get("multiple_stdio_processes")) and "mcp_stdio_orphaned_pids" not in mcp_http:
        actions.append(
            "Multiple stdio MCP servers detected and their clients could not be checked; "
            "stop any orphans, or point clients at the shared http service."
        )
    drift = _code_drift_report()
    if drift["changed_since_start"]:
        actions.append(drift["hint"])
    if bool(mcp_http.get("lock_file_exists")) and mcp_http.get("lock_holder_pid") and not bool(mcp_http.get("lock_holder_alive")):
        actions.append("MCP PID lock file points to a dead process; restart MCP service to refresh lock state.")
    actions = _dedupe_lines(actions)

    out: dict = {
        "db_path": _DB_PATH,
        "db_exists": bool(summary.get("db_exists")),
        "mcp_http": mcp_http,
        "chroma": chroma,
        "jobs": jobs,
        "health_counts": health_counts,
        "code_drift": drift,
        "recommended_actions": actions,
    }
    if verbose:
        out["summary_raw"] = summary
    return out


@mcp.tool()
def health() -> dict:
    """
    Use when: you need deep diagnostics (transport, query errors, ingest failures, HNSW, storage).
    Do not use when: you only need a routine session bootstrap (`session_context`).
    Pairs with: `session_context`, `repair_silo`, `trigger_reindex`.

    Diagnostic check. Returns db_path, db_exists, embedding model, Python version,
    and on-disk Chroma layout stats (including HNSW link_lists.bin bloat detection).
    Call this first if tools are failing, the disk is filling, or Python keeps spawning.
    code_drift.changed_since_start=true means the code on disk moved after this
    process started; restart it before debugging anything else.
    """
    summary = _collect_health_summary(include_audit=True)
    summary["code_drift"] = _code_drift_report()
    from image_embeddings import image_backend_status

    summary["image_backend"] = image_backend_status()["status"]  # additive
    return summary


@mcp.tool()
def capabilities() -> str:
    """
    Use when: checking supported file types/extractors or smoke-testing MCP connectivity.
    Do not use when: diagnosing runtime/index health (`session_context`/`health`).
    Pairs with: `add_silo`.

    Return a plain-text report of all supported file types and extractors.
    No Ollama call required. Useful as a connectivity smoke test.
    """
    from ingest import get_capabilities_text
    return get_capabilities_text()


def silo_roster() -> dict:
    """Use when: choosing an exact silo slug on a small-context client.
    Do not use when: you need index diagnostics or staleness details.
    Pairs with: `retrieve_knowledge`.

    Return the compact, machine-local silo roster: exact slug, display name,
    and indexed chunk count. Entries are sorted by slug for stable output.
    """
    if not _db_present():
        return {**_db_missing_error(), "silo_count": 0, "silos": []}

    from state import list_silos as _list_silos

    registered = [entry for entry in _list_silos(_DB_PATH) if entry.get("slug")]
    # Private silos stay off the roster unless the operator allow-listed them:
    # listing a private slug hands the model the consent key retrieve_knowledge
    # accepts. LLMLIBRARIAN_MCP_PRIVATE_READS_ALLOW is the deliberate exception
    # (e.g. expose journal but not tax on an Open-WebUI endpoint).
    allow = _private_reads_allow()
    silos: list[dict] = []
    for entry in registered:
        slug = str(entry.get("slug") or "")
        if entry.get("private"):
            if allow is None or slug not in allow or not _private_slug_readable(slug):
                continue
        row = {
            "slug": slug,
            "display_name": str(entry.get("display_name") or slug),
            "chunks_count": int(entry.get("chunks_count") or 0),
        }
        if entry.get("private"):
            row["private"] = True
        silos.append(row)
    silos.sort(key=lambda entry: entry["slug"])
    out: dict = {
        "db_exists": True,
        "silo_count": len(silos),
        "silos": silos,
    }
    listed_private = {row["slug"] for row in silos if row.get("private")}
    hidden = sum(
        1
        for entry in registered
        if entry.get("private") and str(entry.get("slug") or "") not in listed_private
    )
    if hidden:
        out["private_silos_hidden"] = hidden
        out["privacy_note"] = (
            f"{hidden} private silo(s) are not listed. If the user's question is about "
            + (
                "one of them, ask the user for its exact slug."
                if _private_reads_policy() == "named" and allow is None
                else "one of them, tell the user to run `pal ask --in <slug>` locally; "
                "this endpoint does not read those private silos."
            )
        )
    return out


def _compact_lite_chunk(chunk: dict, rank: int = 1) -> dict:
    """Keep answer evidence a small model needs to cite and filter.

    rank is the list position. The distance score is omitted so a caller cannot
    re-sort the list out of retrieval order.
    """
    out = {
        "rank": rank,
        "text": str(chunk.get("text") or ""),
        "source": str(chunk.get("source") or ""),
        "section": str(chunk.get("section") or ""),
        "doc_type": str(chunk.get("doc_type") or "other"),
    }
    for field in ("page", "line_start", "mtime_iso", "silo", "read_cursor"):
        value = chunk.get(field)
        if value not in (None, ""):
            out[field] = value
    for field in ("source_modality", "summary_status", "needs_vision_enrichment"):
        value = chunk.get(field)
        if value is not None:
            out[field] = value
    meta = chunk.get("metadata")
    if isinstance(meta, dict) and meta:
        out["metadata"] = dict(meta)
    photo_metadata = chunk.get("photo_metadata")
    if isinstance(photo_metadata, dict) and photo_metadata:
        out["photo_metadata"] = dict(photo_metadata)
    return out


def _compact_lite_retrieval(result: dict, *, silo: str) -> dict:
    """Project shared retrieval output without hiding an in-flight rebuild."""
    chunks = result.get("chunks", []) if isinstance(result, dict) else []
    out: dict = {
        "query": result.get("query") if isinstance(result, dict) else None,
        "silo": silo,
        "chunks": [
            _compact_lite_chunk(chunk, position)
            for position, chunk in enumerate(chunks, start=1)
            if isinstance(chunk, dict)
        ],
    }
    write_state = result.get("write_in_progress") if isinstance(result, dict) else None
    if write_state is not None:
        out["write_in_progress"] = write_state
    if isinstance(result, dict):
        incomplete = result.get("results_may_be_incomplete")
        if isinstance(write_state, dict):
            incomplete = incomplete or write_state.get("results_may_be_incomplete")
        out["results_may_be_incomplete"] = bool(incomplete)
    if isinstance(result, dict) and result.get("retryable"):
        out["retryable"] = True
    if isinstance(result, dict) and result.get("image_search"):
        out["image_search"] = result["image_search"]
    if isinstance(result, dict):
        # An empty chunk list with no reason attached is what sent the 2026-10-02
        # client into a rephrase loop; keep whatever explains it.
        for field in ("recommended_action", "note", "error", "source_file"):
            if result.get(field):
                out[field] = result[field]
        if result.get("whole_file"):
            out["whole_file"] = True
    return out


def retrieve_knowledge(
    query: str,
    silo: str,
    n_results: int = 8,
    source: str | None = None,
    section: str | None = None,
    doc_type: str | None = None,
    category: str | None = None,
    main_protein: str | None = None,
    min_servings: int | None = None,
    max_servings: int | None = None,
    max_total_time: int | None = None,
    tags: str | list[str] | None = None,
    course: str | None = None,
    era: str | None = None,
) -> dict:
    """Use when: answering from one known silo on a small-context client.
    Do not use when: you need diagnostics, broad discovery, or more than twelve chunks.
    Pairs with: `silo_roster`, `find_files` for filename/date listing, `read_document`.

    Retrieve compact source chunks for the exact silo slug. Defaults to eight
    chunks so a one-file cookbook can still surface a hybrid-ranked hit;
    request up to twelve when needed. Pass source= (a path or filename in that
    silo) to search inside one file.

    Optional frontmatter filters match query_personal_knowledge (reindex the silo
    after upgrading for these to take effect):
      category / main_protein / course / era — exact match
      min_servings / max_servings — inclusive servings range
      max_total_time — total_time (minutes) ≤ this value
      tags — string or list; every listed tag must appear in tags or dietary_flags
      section / doc_type — document section or file type
    """
    if not _db_present():
        return {**_db_missing_error(), "chunks": []}
    if isinstance(n_results, bool) or not isinstance(n_results, int) or not 1 <= n_results <= 12:
        return {
            "error": "n_results must be an integer from 1 through 12 for retrieve_knowledge.",
            "chunks": [],
        }

    from state import list_silos as _list_silos

    registered_slugs = {
        str(entry.get("slug"))
        for entry in _list_silos(_DB_PATH)
        if entry.get("slug")
    }
    if silo not in registered_slugs:
        return {
            "error": (
                f"Unknown silo slug: {silo!r}. Call silo_roster and use one of its exact slugs."
            ),
            "chunks": [],
        }
    refusal = _private_read_refusal(silo)
    if refusal:
        return {"error": refusal, "chunks": []}

    from query.core import run_retrieve

    source_path: str | None = None
    if source:
        source_path, _slug, _candidates, err = _resolve_indexed_file(source, silo)
        if err:
            return {"error": err, "chunks": []}

    meta_params = {
        "category": category,
        "main_protein": main_protein,
        "min_servings": min_servings,
        "max_servings": max_servings,
        "max_total_time": max_total_time,
        "tags": tags,
        "course": course,
        "era": era,
    }

    def _compute() -> tuple[dict, dict | None]:
        try:
            with _mcp_chroma_lock("retrieve_knowledge"):
                result = run_retrieve(
                    query=query,
                    silo=silo,
                    n_results=n_results,
                    section=section,
                    doc_type=doc_type,
                    source=source_path,
                    db_path=_DB_PATH,
                    config_path=_CONFIG_PATH,
                    **meta_params,
                )
                chunks = result.get("chunks", [])
                _emit_usage_event(
                    "usage.llmlibrarian.query",
                    {"silo": silo, "profile": "lite"},
                )

            mcp_contract.apply_guidance(result, query=query, silo=silo, profile="lite")
            confidence, confidence_score, _coverage_note = _compute_answer_confidence(chunks)
            audit = dict(
                tool="retrieve_knowledge",
                queries=[query],
                silo=silo,
                params={
                    "n_results": n_results,
                    "section": section,
                    "doc_type": doc_type,
                    **({"source": source_path} if source_path else {}),
                    **{k: v for k, v in meta_params.items() if v is not None},
                },
                chunks=chunks,
                outcome={"confidence": confidence, "confidence_score": confidence_score},
            )
            return _compact_lite_retrieval(result, silo=silo), audit
        except Exception as e:
            if _is_lock_timeout(e):
                return {**_busy_error(e, "retrieve_knowledge"), "chunks": []}, None
            return {"db_path": _DB_PATH, "error": f"{type(e).__name__}: {e}", "chunks": []}, None
        finally:
            _release_chroma()

    return _cached_retrieval(
        "retrieve_knowledge",
        (
            _query_key(query),
            silo,
            n_results,
            source_path,
            section,
            doc_type,
            category,
            main_protein,
            min_servings,
            max_servings,
            max_total_time,
            tuple(tags) if isinstance(tags, list) else tags,
            course,
            era,
        ),
        _compute,
    )


_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".heic", ".heif", ".tif", ".tiff"}


def _resolve_indexed_file(
    file: str,
    silo: str | None,
    *,
    suffixes: set[str] | None = None,
) -> tuple[str | None, str | None, list[str], str | None]:
    """Map a filename or path to an indexed file. Returns (path, slug, candidates, error).

    Only files present in the manifest resolve, so a caller can never reach a file
    the index does not already hold. Private silos resolve only by exact slug: an
    unscoped call, a display name, or a folder path does not open one.
    """
    from file_registry import read_visible_manifest
    from state import private_silo_slugs

    wanted = (file or "").strip()
    if not wanted:
        return None, None, [], "file is required"
    target_slug = (silo or "").strip()
    manifest = read_visible_manifest(_DB_PATH, silo=target_slug or None) or {}
    silos = manifest.get("silos") or {}
    # Naming means the exact slug: silo= may also be a path, and a path is not
    # consent for a private silo.
    private = set(private_silo_slugs(_DB_PATH))

    matches: list[tuple[str, str]] = []
    roots: dict[str, str] = {}
    for slug, entry in silos.items():
        if target_slug and slug != target_slug and (entry or {}).get("path") != target_slug:
            continue
        if slug in private and (slug != target_slug or not _private_slug_readable(slug)):
            continue
        roots[slug] = str((entry or {}).get("path") or "")
        for path in ((entry or {}).get("files") or {}):
            if suffixes is not None and Path(path).suffix.lower() not in suffixes:
                continue
            if path == wanted or Path(path).name == wanted or Path(path).name.lower() == wanted.lower():
                matches.append((path, slug))
    kind = "indexed image" if suffixes == _IMAGE_SUFFIXES else "indexed file"
    if not matches:
        return None, None, [], f"no {kind} matches {file!r}" + (f" in silo {silo!r}" if silo else "")
    if len(matches) > 1 and target_slug:
        # "README.md" in a repo silo means the one at its root, not every
        # docs/*/README.md beneath it.
        at_root = [(path, slug) for path, slug in matches if roots.get(slug) and str(Path(path).parent) == roots[slug]]
        if len(at_root) == 1:
            return at_root[0][0], at_root[0][1], [], None
    if len(matches) > 1:
        return None, None, sorted(path for path, _slug in matches), f"multiple {kind}s match; pass a full path"
    return matches[0][0], matches[0][1], [], None


def _resolve_indexed_image(file: str, silo: str | None) -> tuple[str | None, list[str], str | None]:
    """Map a filename or path to an indexed image. Returns (path, candidates, error).

    The vision call reads bytes off disk, so an unindexed path must never reach
    it — that would turn a retrieval tool into arbitrary local file read.
    """
    path, _slug, candidates, err = _resolve_indexed_file(file, silo, suffixes=_IMAGE_SUFFIXES)
    return path, candidates, err


@mcp.tool()
def read_document(
    path: str,
    silo: str | None = None,
    start_chunk: int = 0,
    max_chars: int = 6000,
    cursor: str | None = None,
) -> dict:
    """
    Use when: you have a file path (from `find_files`, a chunk's source, or the user) and need to read that file, not search for an answer.
    Do not use when: you are looking for which file answers a question (`query_personal_knowledge`), or searching inside one file for a passage (`query_personal_knowledge` with source=).
    Pairs with: `find_files` before it; call again with cursor=next_cursor to keep reading.

    Returns the file's indexed text in document order, up to max_chars (default
    6000, max 20000), with overlapping chunk seams removed. total_chars is the
    seam-trimmed length of the whole file, so you can tell whether one more call
    finishes it. path may be a full path
    or a bare filename if it is unique. When more remains, next_cursor is set: pass
    it back as cursor to continue with nothing skipped or repeated. A retrieval
    chunk's read_cursor, passed as cursor with that chunk's source, starts one
    chunk before the hit. If that lead-in does not leave room for the hit, the
    page is the hit itself. Reads the index, not the disk, so PDFs and
    images come back as their extracted text. A private silo's file opens only when
    its exact slug is passed as silo.
    """
    from document_read import read_indexed_document

    if not _db_present():
        return {**_db_missing_error(), "text": ""}
    resolved, slug, candidates, err = _resolve_indexed_file(path, silo)
    if err:
        out: dict = {"error": err, "text": ""}
        if candidates:
            out["candidates"] = candidates[:20]
        else:
            out["recommended_action"] = {
                "tool": "find_files",
                "args": {"name_glob": f"*{Path(path).name}*"},
                "reason": "The path is not in the index. Find the indexed file name first.",
            }
        return out
    try:
        from chroma_client import get_client
        from constants import LLMLI_COLLECTION

        with _mcp_chroma_lock("read_document"):
            collection = get_client(_DB_PATH).get_or_create_collection(name=LLMLI_COLLECTION)
            result = read_indexed_document(
                collection,
                silo=str(slug),
                source=str(resolved),
                start_chunk=start_chunk,
                cursor=cursor,
                max_chars=max_chars,
            )
        if result.get("error"):
            if result.get("cursor_stale"):
                result["recommended_action"] = {
                    "tool": "read_document",
                    "args": {"path": str(resolved), **({"silo": silo} if silo else {})},
                    "reason": "The file changed since this cursor was issued. Read it again from the start.",
                }
            return result
        _emit_query_audit(
            tool="read_document",
            queries=[str(resolved)],
            silo=slug,
            params={"start_chunk": start_chunk, "cursor": cursor, "max_chars": max_chars},
            chunks=[{"source": resolved, "silo": slug}] * max(0, result["end_chunk"] - result["start_chunk"]),
            outcome={},
        )
        if not result["total_chunks"]:
            result["recommended_action"] = {
                "tool": "inspect_silo",
                "args": {"silo": slug},
                "reason": "The file is in the manifest but has no indexed chunks (likely failed to parse).",
            }
        return result
    except Exception as e:
        if _is_lock_timeout(e):
            return {**_busy_error(e, "read_document"), "text": ""}
        return {"error": f"{type(e).__name__}: {e}", "text": ""}
    finally:
        _release_chroma()


_ASK_IMAGE_MAX_FILES = 4


def _locate_images(question: str, silo: str | None, top_k: int) -> list[str]:
    """Best-matching indexed images for a question, best first (privacy-filtered
    by run_retrieve like any query)."""
    from query.core import run_retrieve

    try:
        with _mcp_chroma_lock("ask_image"):
            result = run_retrieve(
                query=question,
                silo=silo,
                n_results=max(8, top_k * 4),
                db_path=_DB_PATH,
                config_path=_CONFIG_PATH,
            )
    finally:
        _release_chroma()
    ranked: list[str] = []
    for chunk in result.get("chunks") or []:
        source = str(chunk.get("source") or "")
        if source and Path(source).suffix.lower() in _IMAGE_SUFFIXES and source not in ranked:
            ranked.append(source)
        if len(ranked) >= top_k:
            break
    return ranked


@mcp.tool()
def ask_image(
    file: str | None = None,
    question: str = "",
    silo: str | None = None,
    files: list[str] | None = None,
    top_k: int = 2,
) -> dict:
    """
    Use when: the user asks about a visual detail the stored summary/OCR does not
    cover ("what car is this", "what does the label say", "how many people").
    Do not use when: a text query over summaries suffices (`query_personal_knowledge`).
    Pairs with: `query_personal_knowledge`, whose recommended_action lists the
    best-matching images — pass all of them as files= in one call.

    Re-reads original images with the local vision model and answers the question.
    - files=[...]: up to 4 indexed images, sent together in one vision call; the
      answer says which image shows what. Prefer this over one call per image.
    - file="IMG_9383.jpeg": one image (filename or absolute path).
    - neither: the top_k (default 2) images best matching the question in silo are
      found and inspected together.
    Each image adds ~20 s or more of local vision time; keep the list short.
    All files must already be indexed. silo disambiguates filenames, and is
    required (exact slug) to reach a private silo's images.
    Runs locally against LLMLIBRARIAN_VISION_MODEL; nothing leaves the machine.
    """
    asked = (question or "").strip()
    if not asked:
        return {"status": "error", "error": "question is required"}
    top_k = max(1, min(_ASK_IMAGE_MAX_FILES, int(top_k or 2)))

    wanted: list[str] = list(files or [])
    if file:
        wanted.insert(0, file)
    located = False
    if not wanted:
        if not _db_present():
            return {"status": "error", **_db_missing_error()}
        try:
            wanted = _locate_images(asked, silo, top_k)
        except Exception as e:
            if _is_lock_timeout(e):
                return {"status": "error", **_busy_error(e, "ask_image")}
            return {"status": "error", "error": f"{type(e).__name__}: {e}"}
        located = True
        if not wanted:
            return {
                "status": "error",
                "error": "no indexed image matches this question" + (f" in silo {silo!r}" if silo else ""),
                "recommended_action": {
                    "tool": "find_files",
                    "args": {"name_glob": "*.jp*g", **({"silos": [silo]} if silo else {})},
                    "reason": "List the silo's images and pass the right ones as files=.",
                },
            }

    paths: list[str] = []
    for name in list(dict.fromkeys(wanted))[:_ASK_IMAGE_MAX_FILES]:
        path, candidates, err = _resolve_indexed_image(name, silo)
        if err:
            out: dict = {"status": "error", "error": err}
            if candidates:
                out["candidates"] = candidates
            return out
        paths.append(str(path))

    images: list[tuple[bytes, str]] = []
    for path in paths:
        try:
            images.append((Path(path).read_bytes(), path))
        except OSError as e:
            return {"status": "error", "error": f"cannot read {path}: {e}"}
    try:
        import processors

        if len(images) == 1:
            answer, model = processors.answer_image_question(images[0][0], images[0][1], asked)
        else:
            answer, model = processors.answer_images_question(images, asked)
    except Exception as e:
        return {"status": "error", "error": f"{type(e).__name__}: {e}", "source_files": paths}
    out = {
        "status": "ok",
        "question": asked,
        "answer": answer,
        "vision_model": model,
        "source_files": paths,
    }
    if len(paths) == 1:
        out["source_file"] = paths[0]
    if located:
        out["located_by"] = "best matches for the question"
    return out


_FULL_TOOL_NAMES = (
    *mcp_http_security.READ_TOOL_NAMES,
    *mcp_http_security.WRITE_TOOL_NAMES,
)


def _lite_tools() -> tuple:
    # keep the catalog tiny: filters live as optional params on retrieve_knowledge;
    # find_files covers date/filename listing that retrieval cannot.
    return (
        ("silo_roster", silo_roster),
        ("retrieve_knowledge", retrieve_knowledge),
        ("find_files", find_files),
        ("read_document", read_document),
        ("ask_image", ask_image),
    )


def _apply_write_tool_policy() -> None:
    """Default HTTP/stdio catalog is read-only unless write tools are enabled.

    Write tools stay registered for the process-local lite profile replacement
    path only when the full catalog is active; lite never exposes them.
    """
    if mcp_http_security.write_tools_enabled():
        return
    for name in mcp_http_security.WRITE_TOOL_NAMES:
        try:
            mcp.local_provider.remove_tool(name)
        except Exception:
            pass


def _apply_mcp_profile() -> None:
    """Replace the public tool catalog for the process-local lite profile."""
    if _MCP_PROFILE != "lite":
        return
    for name in _FULL_TOOL_NAMES:
        try:
            mcp.local_provider.remove_tool(name)
        except Exception:
            pass
    for name, fn in _lite_tools():
        mcp.tool(name=name)(fn)


class _PrivateReadsPolicy(Middleware):
    """Pin the private-reads policy for every tool call on one endpoint."""

    def __init__(self, policy: str) -> None:
        self.policy = policy

    async def on_call_tool(self, context, call_next):
        token = _PRIVATE_READS.set(self.policy)
        try:
            return await call_next(context)
        finally:
            _PRIVATE_READS.reset(token)


class _LiteEndpointPolicy(Middleware):
    """Pin private-reads + endpoint profile for the mounted lite catalog."""

    def __init__(self, private_reads: str) -> None:
        self.private_reads = private_reads

    async def on_call_tool(self, context, call_next):
        t_reads = _PRIVATE_READS.set(self.private_reads)
        t_profile = _ENDPOINT_PROFILE.set("lite")
        try:
            return await call_next(context)
        finally:
            _PRIVATE_READS.reset(t_reads)
            _ENDPOINT_PROFILE.reset(t_profile)


def _build_lite_server() -> FastMCP:
    """A second, lite catalog served from this process (LLMLIBRARIAN_MCP_LITE_PATH).

    Shares models, locks and the result cache with the full endpoint, so a small
    client gets a few-KB catalog without a second ~400 MB-1.3 GB process, and
    the watchers keep the full endpoint they write through. Its private-reads
    policy defaults to "none" (LLMLIBRARIAN_MCP_LITE_PRIVATE_READS): this is the
    endpoint meant for Open-WebUI, which is told in prose not to ask about tax.
    Use LLMLIBRARIAN_MCP_PRIVATE_READS_ALLOW to expose specific private silos.
    """
    lite = FastMCP("llmLibrarian-lite", instructions=_LITE_INSTRUCTIONS)
    lite.add_middleware(_ImportErrorExplainer())
    policy = os.environ.get("LLMLIBRARIAN_MCP_LITE_PRIVATE_READS", "none").strip().lower() or "none"
    lite.add_middleware(_LiteEndpointPolicy("none" if policy == "none" else "named"))
    lite.add_middleware(_CallerAttribution())
    lite.add_middleware(_EndpointGate("lite"))
    for name, fn in _lite_tools():
        lite.tool(name=name)(fn)
    if mcp.auth is not None:
        lite.auth = mcp.auth
    return lite


# URL path the lite catalog is served at ("/lite/mcp"), set only once it is
# mounted, so /healthz reports what this process serves rather than what the
# env file says now.
_LITE_URL_PATH: str | None = None


def _http_app_with_lite(*, path: str, lite_mount: str, stateless_http: bool, transport: str):
    """The full app at ``path`` plus the lite app at ``lite_mount + path``."""
    global _LITE_URL_PATH
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount

    http_transport = "http" if transport in {"http", "streamable-http"} else transport
    main_app = mcp.http_app(path=path, stateless_http=stateless_http, transport=http_transport)
    lite_app = _build_lite_server().http_app(path=path, stateless_http=stateless_http, transport=http_transport)

    @asynccontextmanager
    async def lifespan(app):
        async with main_app.lifespan(app):
            async with lite_app.lifespan(app):
                yield

    mount = "/" + lite_mount.strip("/")
    _LITE_URL_PATH = mount + "/" + path.lstrip("/")
    return Starlette(routes=[Mount(mount, app=lite_app), Mount("/", app=main_app)], lifespan=lifespan)


_apply_mcp_profile()
_apply_write_tool_policy()
# Write-scope AuthMiddleware is installed at HTTP serve time (see __main__),
# not at import — otherwise list_tools() in-process would hide write tools
# whenever auth defaults on and no request token is present.

# Shared limiters for HTTP routes (read_cheap 60/min, read_heavy 10/min).
_HTTP_RATE_LIMITERS = mcp_http_security.default_cost_class_limiters()


@mcp.resource("silos://list")
def resource_silos() -> str:
    """Read-only JSON snapshot of all registered silos. May be stale — call list_silos tool for live data."""
    import json
    if not _db_present():
        return json.dumps({**_db_missing_error(), "silos": []}, indent=2)
    from state import list_silos as _list_silos
    roster = _roster_for_policy({"silos": _list_silos(_DB_PATH)})
    return json.dumps({
        "last_updated": datetime.now(timezone.utc).isoformat(),
        **roster,
    }, indent=2)


@mcp.resource("silos://{slug}")
def get_silo(slug: str) -> str:
    """
    Fetch live silo metadata by slug (e.g. silos://much-thinks, silos://hot_seat).
    Returns JSON with silo details: slug, display_name, path, file_count, chunk_count,
    last_indexed, and doc_type_breakdown. Resolved dynamically at request time.
    """
    import json
    if not _db_present():
        return json.dumps(_db_missing_error(), indent=2)
    from state import list_silos as _list_silos
    all_silos = _list_silos(_DB_PATH)
    silo_info = next((s for s in all_silos if s.get("slug") == slug), None)
    if silo_info is None or (silo_info.get("private") and not _private_slug_readable(slug)):
        raise ValueError(f"silo not found: {slug}")
    return json.dumps(silo_info, indent=2)


_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "localhost"})
# A reverse proxy on this machine (Funnel, tailscale serve, nginx) connects from
# loopback, so the peer address alone cannot prove the caller is local.
_PROXY_FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip")


def _caller_is_loopback(request: Request) -> bool:
    """True only for a direct loopback connection with no proxy forwarding header.

    Decided per request from the peer address, not from the bind host: a server
    bound to 0.0.0.0 with auth on still answers remote callers, and they must not
    receive the DB path. Missing peer info fails closed (treated as remote).
    """
    client = request.client
    host = (client.host if client else "").strip().lower()
    if host.startswith("::ffff:"):
        host = host[len("::ffff:"):]
    if host not in _LOOPBACK_PEERS:
        return False
    return not any(request.headers.get(h) for h in _PROXY_FORWARDING_HEADERS)


@mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
async def healthz(request: Request) -> Response:
    """Simple liveness check for process supervisors and reverse proxies.

    /healthz stays unauthenticated on purpose. The DB path — a home-directory
    layout — goes only to direct loopback callers; every other caller gets
    ``db_path_withheld: true``, whether or not auth is on. Public exposure
    (Funnel / port forwards) is not supported; prefer 127.0.0.1 and a bearer token.
    """
    body = {
        "ok": True,
        "service": "llmLibrarian-mcp",
        "version": _package_version(),
        "transport": _transport_name(),
        "db_exists": _db_present(),
        "started_at": _SERVER_STARTED_AT,
    }
    # Additive. "ok" | "missing": the cached capability, not a live probe.
    from image_embeddings import image_backend_status

    # Off the loop: an expired or not-yet-filled cache probes by importing torch.
    body["image_backend"] = (await asyncio.to_thread(image_backend_status))["status"]
    # Additive. True when "missing" matters: configured silos hold image files;
    # False until the first background scan finishes.
    body["image_backend_required"] = bool(_IMAGE_EXTRA_STATE["required"])
    if _LITE_URL_PATH:
        body["lite_path"] = _LITE_URL_PATH
    if _caller_is_loopback(request):
        body["db_path"] = _DB_PATH
    else:
        # Said explicitly so chroma_client's embedded-write guard fails closed
        # instead of reading a missing field as an older server.
        body["db_path_withheld"] = True
    return JSONResponse(body)


def _authorized_for_http_route(request: Request) -> bool:
    """Bearer check for non-MCP HTTP routes when auth is required."""
    if not mcp_http_security.require_auth_enabled():
        return True
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth or not auth.lower().startswith("bearer "):
        return False
    token = auth[7:].strip()
    try:
        callers = mcp_http_security.load_caller_tokens()
    except RuntimeError:
        return False
    return mcp_http_security.find_caller_by_token(token, callers) is not None


def _caller_scopes_for_request(request: Request) -> set[str]:
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if not auth or not auth.lower().startswith("bearer "):
        return set()
    token = auth[7:].strip()
    try:
        callers = mcp_http_security.load_caller_tokens()
    except RuntimeError:
        return set()
    caller = mcp_http_security.find_caller_by_token(token, callers)
    return set(caller.scopes) if caller else set()


@mcp.custom_route("/v1/capabilities", methods=["GET"], include_in_schema=False)
async def v1_capabilities(request: Request) -> Response:
    """Service manifest: tools, scopes, rate limits (service-endpoint standard)."""
    if not _authorized_for_http_route(request):
        body, status, headers = mcp_http_security.error_v1(
            code="unauthorized",
            message="bearer token required for /v1/capabilities",
            http_status=401,
            retryable=False,
            hint="set Authorization: Bearer <token> from LLMLIBRARIAN_MCP_AUTH_TOKEN(S)",
            trace_id=request.headers.get("x-trace-id"),
        )
        return JSONResponse(body, status_code=status, headers=headers)

    # Read the registered catalog directly (bypass AuthMiddleware filtering).
    registered = await mcp.local_provider.list_tools()
    scopes = _caller_scopes_for_request(request)
    tool_names = []
    for tool in registered:
        name = tool.name
        if name in mcp_http_security.WRITE_TOOL_NAMES and "write" not in scopes:
            # Write tools may be registered when ENABLE_WRITE_TOOLS=true, but a
            # read-scoped caller should not see them in the manifest either.
            continue
        tool_names.append(name)
    host = os.environ.get("LLMLIBRARIAN_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    payload = mcp_http_security.capabilities_manifest(
        version=_package_version(),
        tool_names=tool_names,
        write_tools_enabled_flag=mcp_http_security.write_tools_enabled(),
        require_auth=mcp_http_security.require_auth_enabled(),
        host=host,
    )
    return JSONResponse(payload)


def _known_auth_tokens() -> list[str]:
    """Configured bearer values used as rate-limit identities (never raw unknowns)."""
    try:
        return [c.token for c in mcp_http_security.load_caller_tokens()]
    except RuntimeError:
        return []


async def _receive_http_body(receive, *, max_bytes: int = 1_000_000) -> bytes:
    """Buffer an ASGI HTTP request body (capped) so we can classify MCP calls."""
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body") or b""
        total += len(chunk)
        if total <= max_bytes:
            chunks.append(chunk)
        if not message.get("more_body"):
            break
    return b"".join(chunks)


class _HttpRateLimitMiddleware:
    """ASGI middleware: 429 + Retry-After + error/v1 when a caller exceeds the window.

    /healthz is exempt. Keyed by a verified bearer token when present, else
    client host — unknown Authorization values must not mint new buckets.
    Enforces the advertised cost classes: read_heavy tools (RAG/vision) at
    10/min, everything else at read_cheap 60/min.
    """

    def __init__(
        self,
        app,
        limiters: mcp_http_security.CostClassRateLimiters | None = None,
    ):
        self.app = app
        self.limiters = limiters or _HTTP_RATE_LIMITERS

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if path == "/healthz" or path.endswith("/healthz"):
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers") or []
        }
        client = scope.get("client")
        client_host = client[0] if client else None
        key = mcp_http_security.rate_limit_key_from_authorization(
            headers.get("authorization"),
            client_host,
            known_tokens=_known_auth_tokens(),
        )

        body_bytes = b""
        cost_class = "read_cheap"
        method = (scope.get("method") or "GET").upper()
        if method in {"POST", "PUT", "PATCH"}:
            body_bytes = await _receive_http_body(receive)
            tool_name = mcp_http_security.mcp_tool_name_from_jsonrpc(body_bytes)
            cost_class = mcp_http_security.tool_cost_class(tool_name)

            # Replay the buffered body once, then forward to the real channel:
            # streamable-HTTP/SSE responses keep awaiting receive() for
            # http.disconnect, and an always-ready replay starves the event
            # loop (every HTTP MCP request hangs, server pegs a core).
            original_receive = receive
            replayed = False

            async def replay_receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                return await original_receive()

            receive = replay_receive

        retry_after = self.limiters.check(key, cost_class)
        if retry_after is None:
            await self.app(scope, receive, send)
            return

        body, status, extra_headers = mcp_http_security.error_v1(
            code="rate_limited",
            message=(
                f"llmlibrarian MCP: {cost_class} rate limit exceeded "
                f"({mcp_http_security.RATE_LIMITS.get(cost_class, {}).get('per_caller_per_min', '?')}/min)"
            ),
            http_status=429,
            retryable=True,
            retry_after_s=retry_after,
            hint="wait retry_after_s or use a cheaper tool from /v1/capabilities",
            trace_id=headers.get("x-trace-id"),
        )
        raw = _json.dumps(body).encode("utf-8")
        response_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode("ascii")),
        ]
        for hk, hv in extra_headers.items():
            response_headers.append((hk.lower().encode("latin-1"), hv.encode("latin-1")))
        await send({"type": "http.response.start", "status": status, "headers": response_headers})
        await send({"type": "http.response.body", "body": raw})


def _client_app_name() -> str | None:
    """Best-effort name of the MCP client that spawned this stdio server (see query_attribution)."""
    return query_attribution.client_app_name()



def _wrap_http_app(app):
    """Attach HTTP rate limiting. Path prefixes are routing only, not auth."""
    return _HttpRateLimitMiddleware(app, _HTTP_RATE_LIMITERS)


def _serve_http(transport: str) -> None:
    """Run an HTTP transport, reporting health transitions on stdout."""
    # Off stdio, stdout is free for health events; see HealthState.
    _HEALTH.enabled = True
    # Default loopback. Off-loopback bind is explicit for LAN/tailnet only —
    # Tailscale Funnel / public port forwards are not supported.
    host = os.environ.get("LLMLIBRARIAN_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("LLMLIBRARIAN_MCP_PORT", "8765"))
    # Path is a mount route only; obscurity is not a security control.
    path = os.environ.get("LLMLIBRARIAN_MCP_PATH", "/mcp")
    log_level = os.environ.get("LLMLIBRARIAN_MCP_LOG_LEVEL", "warning")
    stateless_http = _env_bool("LLMLIBRARIAN_MCP_STATELESS_HTTP", True)
    lite_mount = os.environ.get("LLMLIBRARIAN_MCP_LITE_PATH", "").strip()
    # Fail closed on unsafe combos before binding.
    mcp_http_security.validate_http_security_config(host)
    if host.strip() in {"0.0.0.0", "::", "*"}:
        print(
            "[llmLibrarian] WARNING: LLMLIBRARIAN_MCP_HOST binds all interfaces. "
            "Public exposure (Funnel/port-forward) is not supported; prefer "
            "127.0.0.1 plus an explicit LAN/tailnet bind only when needed. "
            "Auth is required — never rely on a secret URL path.",
            file=sys.stderr,
        )
    try:
        import uvicorn

        if lite_mount and transport in {"http", "streamable-http"}:
            app = _http_app_with_lite(
                path=path, lite_mount=lite_mount, stateless_http=stateless_http, transport=transport
            )
        else:
            app = mcp.http_app(
                path=path,
                stateless_http=stateless_http,
                transport="http" if transport in {"http", "streamable-http"} else transport,
            )
        app = _wrap_http_app(app)

        class _HealthReportingServer(uvicorn.Server):
            """uvicorn binds after the app lifespan starts, so ``ready``
            waits for ``started`` rather than going in the lifespan."""

            async def startup(self, sockets=None) -> None:
                await super().startup(sockets=sockets)
                if self.started:
                    _health_startup()
                    _start_image_backend_timer()

            async def shutdown(self, sockets=None) -> None:
                _HEALTH.set("stopping", "graceful shutdown")
                await super().shutdown(sockets=sockets)

        # Same server settings FastMCP.run applies on the HTTP path.
        server = _HealthReportingServer(uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=log_level,
            lifespan="on",
            timeout_graceful_shutdown=0,
        ))
        server.run()
        if not server.started:
            _HEALTH.set("error", "startup failed")
            sys.exit(3)
        _HEALTH.set("stopping", "graceful shutdown")
    except SystemExit as e:
        if _HEALTH.status == "error":
            pass  # already reported, e.g. "startup failed"
        elif e.code in (0, None):
            _HEALTH.set("stopping", "graceful shutdown")
        else:
            _HEALTH.set("error", f"exited with status {e.code}")
        raise
    except KeyboardInterrupt:
        _HEALTH.set("stopping", "graceful shutdown")
        raise
    except BaseException as e:
        _HEALTH.set("error", f"fatal: {type(e).__name__}")
        raise


if __name__ == "__main__":
    transport = os.environ.get("LLMLIBRARIAN_MCP_TRANSPORT", "stdio").strip().lower()
    try:
        from proctitle import set_process_title

        if transport == "stdio":
            set_process_title("mcp", "stdio", _client_app_name())
        else:
            set_process_title(
                "mcp",
                "http" if transport in {"http", "streamable-http"} else transport,
                os.environ.get("LLMLIBRARIAN_MCP_PORT", "8765"),
            )
    except Exception:
        pass

    if transport not in {"stdio", "http", "sse", "streamable-http"}:
        raise RuntimeError(
            "LLMLIBRARIAN_MCP_TRANSPORT must be one of: "
            "stdio, http, sse, streamable-http"
        )

    # Acquire single-instance lock for persistent HTTP server processes.
    # Stdio processes are ephemeral (one per Claude Desktop conversation) and
    # must not acquire this lock — they'd block each other needlessly.
    if transport != "stdio":
        _acquire_server_lock()
        _SERVER_STARTED_AT = datetime.now(timezone.utc).isoformat()

    # Resident for days but queried in bursts: free the embedding models
    # between bursts, except while a background ingest is still using them.
    from model_idle import start_idle_reaper, start_memory_guard

    start_idle_reaper(is_busy=lambda: bool(_active_background_jobs))
    # Long-lived servers only: a stdio process lives for one conversation.
    if transport != "stdio":
        start_memory_guard(is_busy=lambda: bool(_active_background_jobs))

    auth_provider = _auth_for_transport(transport)
    if auth_provider is not None:
        mcp.auth = auth_provider
    if transport != "stdio":
        _install_write_scope_middleware()

    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        _serve_http(transport)
