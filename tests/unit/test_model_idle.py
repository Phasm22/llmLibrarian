import sys
import threading
import time
import types

import model_idle


def _fake_modules(monkeypatch):
    emb = types.SimpleNamespace(_ef_cache={("", "m", "cpu", None): object()}, _ef_cache_lock=threading.Lock())
    img = types.SimpleNamespace(_IMAGE_ADAPTER_CACHE={"default": object()})
    rr = types.SimpleNamespace(_model_cache={}, _cache_lock=threading.Lock())
    monkeypatch.setitem(sys.modules, "embeddings", emb)
    monkeypatch.setitem(sys.modules, "image_embeddings", img)
    monkeypatch.setitem(sys.modules, "reranker", rr)
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    return emb, img


def test_unload_clears_every_imported_cache(monkeypatch):
    emb, img = _fake_modules(monkeypatch)
    assert model_idle.unload_models() == 2
    assert emb._ef_cache == {} and img._IMAGE_ADAPTER_CACHE == {}
    assert model_idle.unload_models() == 0


def test_timeout_env(monkeypatch):
    monkeypatch.delenv("LLMLIBRARIAN_MODEL_IDLE_UNLOAD_SECONDS", raising=False)
    assert model_idle.idle_timeout_seconds() == 900.0
    monkeypatch.setenv("LLMLIBRARIAN_MODEL_IDLE_UNLOAD_SECONDS", "0")
    assert model_idle.start_idle_reaper() is None
    monkeypatch.setenv("LLMLIBRARIAN_MODEL_IDLE_UNLOAD_SECONDS", "junk")
    assert model_idle.idle_timeout_seconds() == 900.0


def test_reaper_waits_for_idle_and_not_busy(monkeypatch):
    emb, _img = _fake_modules(monkeypatch)
    busy = {"on": True}
    stop = threading.Event()
    model_idle.touch()
    thread = model_idle.start_idle_reaper(is_busy=lambda: busy["on"], timeout=0.05, stop=stop)
    try:
        time.sleep(0.3)
        assert emb._ef_cache, "must not unload while a background job is running"
        busy["on"] = False
        deadline = time.time() + 2
        while emb._ef_cache and time.time() < deadline:
            time.sleep(0.05)
        assert emb._ef_cache == {}
    finally:
        stop.set()
        thread.join(timeout=1)


def test_getters_mark_use(monkeypatch):
    import embeddings

    monkeypatch.setattr(model_idle, "_last_used", 0.0)
    monkeypatch.setitem(embeddings._ef_cache, ("", "all-mpnet-base-v2", "cpu", None), object())
    monkeypatch.setenv("LLMLIBRARIAN_EMBEDDING_DEVICE", "cpu")
    monkeypatch.delenv("LLMLIBRARIAN_EMBEDDING", raising=False)
    monkeypatch.delenv("LLMLIBRARIAN_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("LLMLIBRARIAN_EMBEDDING_BATCH_SIZE", raising=False)
    embeddings.get_embedding_function(batch_size=1)
    assert model_idle.idle_seconds() < 5


def test_unload_drops_client_and_chroma_model_references(monkeypatch):
    _fake_modules(monkeypatch)
    ef_cache = {"llmli": object()}
    st_cache = {"model": object()}
    monkeypatch.setitem(sys.modules, "chroma_client", types.SimpleNamespace(
        _lock=threading.Lock(), _clients={"db": types.SimpleNamespace(_effective_efs=ef_cache)}
    ))
    monkeypatch.setitem(sys.modules,
        "chromadb.utils.embedding_functions.sentence_transformer_embedding_function",
        types.SimpleNamespace(SentenceTransformerEmbeddingFunction=types.SimpleNamespace(models=st_cache)))
    model_idle.unload_models()
    assert not ef_cache
    assert not st_cache


def test_footprint_tracks_memory_use():
    before = model_idle.footprint_bytes()
    assert before > 0
    block = bytearray(b"\x01") * (64 * 1024 * 1024)
    grown = model_idle.footprint_bytes() - before
    del block
    assert 48 * 1024 * 1024 < grown < 96 * 1024 * 1024


def test_restart_threshold_env(monkeypatch):
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "100")
    assert model_idle.restart_above_bytes() == 100 * 1024 * 1024
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "0")
    assert model_idle.restart_above_bytes() == 0
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "junk")
    assert model_idle.restart_above_bytes() == 3072 * 1024 * 1024


def test_guard_restarts_when_idle_footprint_over_budget(monkeypatch):
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "1")
    busy = {"on": True}
    restarted = threading.Event()
    stop = threading.Event()
    model_idle.touch()
    thread = model_idle.start_memory_guard(is_busy=lambda: busy["on"], idle_after=0.05, stop=stop,
                                           restart=restarted.set, footprint=lambda: 5 * 1024 * 1024, poll=0.02, min_uptime=0)
    try:
        time.sleep(0.3)
        assert not restarted.is_set(), "must not restart while a background job is running"
        busy["on"] = False
        assert restarted.wait(2), "idle and over budget: must restart"
    finally:
        stop.set()
        thread.join(timeout=1)


def test_guard_waits_for_model_idle(monkeypatch):
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "1")
    restarted = threading.Event()
    stop = threading.Event()
    model_idle.touch()
    thread = model_idle.start_memory_guard(idle_after=60, stop=stop, restart=restarted.set,
                                           footprint=lambda: 5 * 1024 * 1024, poll=0.02, min_uptime=0)
    try:
        assert not restarted.wait(0.3), "a model was just used: must not restart"
    finally:
        stop.set()
        thread.join(timeout=1)


def test_guard_does_not_restart_under_budget(monkeypatch):
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "100")
    restarted = threading.Event()
    stop = threading.Event()
    thread = model_idle.start_memory_guard(idle_after=0.01, stop=stop, restart=restarted.set,
                                           footprint=lambda: 5 * 1024 * 1024, poll=0.02, min_uptime=0)
    try:
        assert not restarted.wait(0.3)
    finally:
        stop.set()
        thread.join(timeout=1)


def test_guard_disabled_at_zero_budget(monkeypatch):
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "0")
    assert model_idle.start_memory_guard() is None


def test_guard_respects_min_uptime(monkeypatch):
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "1")
    restarted = threading.Event()
    stop = threading.Event()
    thread = model_idle.start_memory_guard(idle_after=0.01, stop=stop, restart=restarted.set,
                                           footprint=lambda: 5 * 1024 * 1024, poll=0.02, min_uptime=3600)
    try:
        assert not restarted.wait(0.3), "younger than min_uptime: must not restart"
    finally:
        stop.set()
        thread.join(timeout=1)


def test_watch_budget_env(monkeypatch):
    monkeypatch.delenv("LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB", raising=False)
    assert model_idle.watch_restart_above_bytes() == 600.0 * 1024 * 1024
    monkeypatch.setenv("LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB", "250")
    assert model_idle.watch_restart_above_bytes() == 250.0 * 1024 * 1024
    monkeypatch.setenv("LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB", "junk")
    assert model_idle.watch_restart_above_bytes() == 600.0 * 1024 * 1024
    # A watch budget must not be read from, or disabled by, the MCP knob.
    monkeypatch.delenv("LLMLIBRARIAN_WATCH_RESTART_ABOVE_MB", raising=False)
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "0")
    assert model_idle.watch_restart_above_bytes() == 600.0 * 1024 * 1024


def test_memory_guard_uses_injected_budget(monkeypatch):
    """A watcher passes its own budget; the MCP knob must not govern it."""
    monkeypatch.setenv("LLMLIBRARIAN_MCP_RESTART_ABOVE_MB", "0")  # would disable the guard
    calls: list[int] = []
    stop = threading.Event()
    model_idle.touch()
    thread = model_idle.start_memory_guard(
        idle_after=0.01,
        stop=stop,
        restart=lambda: calls.append(1),
        footprint=lambda: 700 * 2**20,
        poll=0.05,
        min_uptime=0.0,
        budget=lambda: 600.0 * 2**20,
    )
    try:
        assert thread is not None, "injected budget must override the disabled MCP knob"
        deadline = time.time() + 2
        while not calls and time.time() < deadline:
            time.sleep(0.05)
        assert calls, "guard must restart once idle footprint exceeds the injected budget"
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=1)


def test_memory_guard_disabled_by_zero_budget():
    assert model_idle.start_memory_guard(budget=lambda: 0.0) is None


def test_watch_min_uptime_env(monkeypatch):
    monkeypatch.delenv("LLMLIBRARIAN_WATCH_RESTART_MIN_UPTIME_SECONDS", raising=False)
    assert model_idle.watch_restart_min_uptime_seconds() == 1800.0
    monkeypatch.setenv("LLMLIBRARIAN_WATCH_RESTART_MIN_UPTIME_SECONDS", "30")
    assert model_idle.watch_restart_min_uptime_seconds() == 30.0
    monkeypatch.setenv("LLMLIBRARIAN_WATCH_RESTART_MIN_UPTIME_SECONDS", "junk")
    assert model_idle.watch_restart_min_uptime_seconds() == 1800.0
