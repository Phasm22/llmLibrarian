"""Drop cached embedding/rerank models after a stretch without use.

The MCP server is resident for days but queried in bursts. Keeping the text
embedder (~180 MB), OpenCLIP (~600 MB) and any reranker loaded between bursts
costs ~400 MB of idle memory; reloading from the local HF cache takes a few
seconds on the next query. Callers mark use with ``touch()``; the server runs
``start_idle_reaper`` to unload once nothing has touched a model for
LLMLIBRARIAN_MODEL_IDLE_UNLOAD_SECONDS (default 900; 0 disables).

Kept dependency-free so the model modules can import it cheaply.
"""
from __future__ import annotations

import gc
import logging
import os
import sys
import threading
import time
from typing import Callable

_DEFAULT_IDLE_SECONDS = 900.0

_logger = logging.getLogger("llmLibrarian.model_idle")
_last_used = time.monotonic()


def touch() -> None:
    global _last_used
    _last_used = time.monotonic()


def idle_seconds() -> float:
    return time.monotonic() - _last_used


def idle_timeout_seconds() -> float:
    raw = os.environ.get("LLMLIBRARIAN_MODEL_IDLE_UNLOAD_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_IDLE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _DEFAULT_IDLE_SECONDS


def unload_models() -> int:
    """Clear every model cache that has been imported; return how many models were dropped.

    Callers that still hold a model keep it alive until they finish; only the
    cache's reference goes away, so an in-flight query is never interrupted.
    """
    dropped = 0
    embeddings = sys.modules.get("embeddings")
    if embeddings is not None:
        with embeddings._ef_cache_lock:
            dropped += len(embeddings._ef_cache)
            embeddings._ef_cache.clear()
    # Clients retain the effective EF for parallel ingest; those references and
    # Chroma's class-level SentenceTransformer cache must also be dropped.
    # Active callers still hold their own collection/model references.
    clients = sys.modules.get("chroma_client")
    if clients is not None:
        with clients._lock:
            for client in clients._clients.values():
                client._effective_efs.clear()
    st_module = sys.modules.get(
        "chromadb.utils.embedding_functions.sentence_transformer_embedding_function"
    )
    if st_module is not None:
        st_module.SentenceTransformerEmbeddingFunction.models.clear()
    image_embeddings = sys.modules.get("image_embeddings")
    if image_embeddings is not None:
        dropped += len(image_embeddings._IMAGE_ADAPTER_CACHE)
        image_embeddings._IMAGE_ADAPTER_CACHE.clear()
    reranker = sys.modules.get("reranker")
    if reranker is not None:
        with reranker._cache_lock:
            dropped += len(reranker._model_cache)
            reranker._model_cache.clear()
    if not dropped:
        return 0
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None:
        try:
            if torch.backends.mps.is_available():
                torch.mps.empty_cache()
            elif torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
    return dropped


_DEFAULT_RESTART_ABOVE_MB = 3072.0
_DEFAULT_WATCH_RESTART_ABOVE_MB = 600.0
_DEFAULT_WATCH_MIN_UPTIME_SECONDS = 1800.0
_DEFAULT_MIN_UPTIME_SECONDS = 3600.0
_STARTED = time.monotonic()
RESTART_EXIT_CODE = 75  # EX_TEMPFAIL: non-zero, so systemd (Restart=on-failure) or launchd (KeepAlive) brings the server back


def restart_above_bytes() -> float:
    """Idle footprint (RSS + swap) above which the server restarts itself; 0 disables.

    LLMLIBRARIAN_MCP_RESTART_ABOVE_MB, default 3072. A fresh HTTP server loads its models at startup
    and idles at ~2.6 GB (2026-11-30), under a 4 GB MemoryMax.
    """
    raw = os.environ.get("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "").strip()
    try:
        mb = float(raw) if raw else _DEFAULT_RESTART_ABOVE_MB
    except ValueError:
        mb = _DEFAULT_RESTART_ABOVE_MB
    return max(mb, 0.0) * 1024 * 1024


def watch_restart_min_uptime_seconds() -> float:
    """Floor on a watch daemon's uptime before the memory guard may restart it.

    LLMLIBRARIAN_WATCH_RESTART_MIN_UPTIME_SECONDS, default 1800. Restarting a
    watcher is cheap (it re-reconciles against the manifest on start), but the
    generated unit carries StartLimitBurst=3 / StartLimitIntervalSec=300, so
    restarts must stay far rarer than that.
    """
    raw = os.environ.get("LLMLIBRARIAN_WATCH_RESTART_MIN_UPTIME_SECONDS", "").strip()
    try:
        secs = float(raw) if raw else _DEFAULT_WATCH_MIN_UPTIME_SECONDS
    except ValueError:
        secs = _DEFAULT_WATCH_MIN_UPTIME_SECONDS
    return max(secs, 0.0)


def watch_restart_above_bytes() -> float:
    """Idle footprint above which a watch daemon restarts itself; 0 disables.

    LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB, default 600. A watcher is idle almost
    always and already carries ~440 MB of private memory ~37 s after startup,
    before any ingest (measured 2026-12-16), so the budget sits above that
    floor and catches genuine growth on top of it rather than firing every
    cycle. ``unload_models`` cannot hand memory back to the OS, so restarting
    is the only way to return it; restarting an idle watcher is cheap, since it
    re-reconciles against the manifest on start.
    """
    raw = os.environ.get("LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB", "").strip()
    try:
        mb = float(raw) if raw else _DEFAULT_WATCH_RESTART_ABOVE_MB
    except ValueError:
        mb = _DEFAULT_WATCH_RESTART_ABOVE_MB
    return max(mb, 0.0) * 1024 * 1024


def _macos_footprint_bytes() -> int:
    """This process's physical footprint: what Activity Monitor calls Memory.

    It counts compressed and swapped pages, so it matches VmRSS + VmSwap.
    Resident size does not: an idle watcher shows 16 MB of its ~42 MB.
    """
    import ctypes

    class _RUsageInfoV0(ctypes.Structure):
        # struct rusage_info_v0, <sys/resource.h>
        _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
            (name, ctypes.c_uint64)
            for name in (
                "ri_user_time",
                "ri_system_time",
                "ri_pkg_idle_wkups",
                "ri_interrupt_wkups",
                "ri_pageins",
                "ri_wired_size",
                "ri_resident_size",
                "ri_phys_footprint",
                "ri_proc_start_abstime",
                "ri_proc_exit_abstime",
            )
        ]

    try:
        proc_pid_rusage = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage
        proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        proc_pid_rusage.restype = ctypes.c_int
        info = _RUsageInfoV0()
        if proc_pid_rusage(os.getpid(), 0, ctypes.byref(info)) != 0:
            return 0
    except (OSError, AttributeError):
        return 0
    return int(info.ri_phys_footprint)


def footprint_bytes() -> int:
    """This process's resident plus swapped-out memory (0 where unavailable)."""
    if sys.platform == "darwin":
        return _macos_footprint_bytes()
    total = 0
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmSwap:")):
                    total += int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return 0
    return total


_reaper_heartbeat: float | None = None


def start_memory_guard(
    is_busy: Callable[[], bool] = lambda: False,
    idle_after: float | None = None,
    stop: threading.Event | None = None,
    restart: Callable[[], None] | None = None,
    footprint: Callable[[], int] = footprint_bytes,
    poll: float = 60.0,
    min_uptime: float | None = None,
    budget: Callable[[], float] = restart_above_bytes,
) -> threading.Thread | None:
    """Restart the server when it sits idle above its memory budget.

    Unloading models does not hand memory back to the OS (a standalone load +
    unload of the text embedder left the footprint at 843 MB), so a server
    resident for days ratchets up with every load/unload cycle; under a
    MemoryMax without MemorySwapMax that went quietly to swap (10 GB after
    9 days, 2026-11-30). Once no model has been used for ``idle_after``
    seconds (the unload timeout), nothing is busy, and RSS + swap is above
    ``restart_above_bytes()``, it calls ``restart`` (default: exit with
    RESTART_EXIT_CODE so systemd's Restart=on-failure brings a fresh process
    back) at a moment nobody is waiting on a model.

    Its own thread on purpose: it takes no locks and never calls
    unload_models, so a stuck reaper cannot stop it. It also warns once when
    the reaper has stopped cycling. It never restarts a process younger than
    ``min_uptime`` (LLMLIBRARIAN_MCP_RESTART_MIN_UPTIME_SECONDS, default 3600),
    so a budget set below the startup footprint costs one restart an hour,
    not a loop. Returns None when the budget is 0.
    """
    if min_uptime is None:
        try:
            min_uptime = float(os.environ.get("LLMLIBRARIAN_MCP_RESTART_MIN_UPTIME_SECONDS", "") or _DEFAULT_MIN_UPTIME_SECONDS)
        except ValueError:
            min_uptime = _DEFAULT_MIN_UPTIME_SECONDS
    if budget() <= 0:
        return None
    limit = idle_timeout_seconds() if idle_after is None else idle_after
    if limit <= 0:
        limit = _DEFAULT_IDLE_SECONDS
    stop = stop or threading.Event()

    def _loop() -> None:
        warned_stuck = False
        while not stop.wait(poll):
            beat = _reaper_heartbeat
            if beat is not None and not warned_stuck and time.monotonic() - beat > 5 * max(poll, 60.0):
                _logger.warning("model idle reaper has not cycled for %.0fs; it may be stuck",
                                time.monotonic() - beat)
                warned_stuck = True
            if idle_seconds() < limit or time.monotonic() - _STARTED < min_uptime:
                continue
            try:
                if is_busy():
                    continue
                used, limit_bytes = footprint(), budget()
            except Exception:
                _logger.exception("memory guard check failed")
                continue
            if limit_bytes > 0 and used > limit_bytes:
                _logger.warning("idle footprint %.0f MB exceeds %.0f MB; restarting to return memory",
                                used / 2**20, limit_bytes / 2**20)
                (restart or _restart_process)()
                return

    thread = threading.Thread(target=_loop, name="memory-guard", daemon=True)
    thread.start()
    return thread


def _restart_process() -> None:
    # The llmLibrarian loggers have no handler under uvicorn, so the warning above never reached the
    # journal: eight planned restarts (2026-12-25..2027-01-01) showed up only as bare status=75 exits.
    print("[llmLibrarian] memory guard: planned restart (exit 75) to return idle memory", file=sys.stderr, flush=True)
    logging.shutdown()
    os._exit(RESTART_EXIT_CODE)


def start_idle_reaper(
    is_busy: Callable[[], bool] = lambda: False,
    timeout: float | None = None,
    stop: threading.Event | None = None,
) -> threading.Thread | None:
    """Start a daemon thread that unloads models once idle for ``timeout`` seconds.

    ``is_busy`` lets the server defer while a background ingest holds a model
    between embed calls. Returns None when unloading is disabled.
    """
    limit = idle_timeout_seconds() if timeout is None else timeout
    if limit <= 0:
        return None
    poll = min(limit, 60.0)
    stop = stop or threading.Event()

    def _loop() -> None:
        global _reaper_heartbeat
        while not stop.wait(poll):
            _reaper_heartbeat = time.monotonic()
            if idle_seconds() < limit:
                continue
            try:
                if is_busy():
                    continue
                dropped = unload_models()
            except Exception:
                _logger.exception("idle model unload failed")
                continue
            if dropped:
                _logger.info("unloaded %d idle model(s) after %.0fs without use", dropped, limit)

    thread = threading.Thread(target=_loop, name="model-idle-reaper", daemon=True)
    thread.start()
    return thread
