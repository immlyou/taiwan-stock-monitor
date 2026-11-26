"""記憶體優化複核修正：

1. float32 不可影響漲停判斷（價格資料集永不降精度）
2. 遺珠預熱必須寫入 /scanner/hidden-gems 端點快取
3. DataCache 移除條目時通知 listener；Streamlit 端據此清除 cache_resource
4. MCP client 備援只在連線層失敗時發生，不掩蓋 HTTP 錯誤、不重送 POST
"""
from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import core.data_loader as dl
from core.backtest.engine import BacktestEngine
from core.data_loader import DataCache, shrink_frame


@pytest.fixture
def fresh_cache():
    saved = DataCache._instance
    DataCache._instance = None
    try:
        yield DataCache()
    finally:
        DataCache._instance = saved


# ── 1. 漲停判斷：float32 路徑與 float64 一致 ─────────────────────────────
def _limit_boundary_cases():
    """以 0.05 元為步進的前收盤，產生「剛好漲停 / 差一檔 / 多一檔」的價格組合。"""
    prevs, curs = [], []
    for p100 in range(100, 200000, 35):
        prev = p100 / 100
        lim = round(prev * 1.1, 2)
        for c in (lim, round(lim - 0.01, 2), round(lim + 0.01, 2), round(prev * 0.9, 2)):
            prevs.append(prev)
            curs.append(c)
    return np.array(prevs), np.array(curs)


def _decisions(engine, prev_close: pd.Series, today: pd.Series):
    return [engine._check_price_limit(sid, today[sid], prev_close)[:2] for sid in today.index]


def test_float32_would_flip_limit_up_decisions():
    """前提證明：若把價格降成 float32，確實會在邊界翻轉漲停判斷（所以必須排除）。"""
    prevs, curs = _limit_boundary_cases()
    f64 = (curs - prevs) / prevs >= 0.10
    p32, c32 = prevs.astype(np.float32).astype(np.float64), curs.astype(np.float32).astype(np.float64)
    f32 = (c32 - p32) / p32 >= 0.10
    assert (f64 != f32).sum() > 0


def test_limit_up_decisions_identical_with_float32_enabled():
    """DATA_FLOAT32 開啟時，經 shrink_frame 的價格資料與 float64 原始資料漲跌停判斷完全一致。"""
    prevs, curs = _limit_boundary_cases()
    ids = [f"S{i}" for i in range(len(prevs))]
    close = pd.DataFrame([prevs, curs], columns=ids, index=pd.date_range("2026-11-24", periods=2))

    shrunk = shrink_frame("close", close, window_years=0, use_float32=True)
    assert (shrunk.dtypes == "float64").all()

    engine = BacktestEngine()
    expected = _decisions(engine, close.iloc[0], close.iloc[1])
    actual = _decisions(engine, shrunk.iloc[0], shrunk.iloc[1])
    assert actual == expected
    # 有涵蓋到漲停與跌停兩種邊界
    assert any(not can_buy for can_buy, _ in expected)
    assert any(not can_sell for _, can_sell in expected)


def test_check_price_limit_computes_in_float64_for_float32_inputs():
    """呼叫端若傳入 numpy float32，計算仍以 float64 進行（與傳入等值 float64 時一致）。"""
    engine = BacktestEngine()
    prev = pd.Series({"X": np.float32(1.4)}, dtype=np.float32)
    cur = np.float32(1.54)
    got = engine._check_price_limit("X", cur, prev)[:2]
    want = engine._check_price_limit("X", float(cur), pd.Series({"X": float(prev["X"])}))[:2]
    assert got == want


# ── 2. 遺珠預熱暖到端點快取 ─────────────────────────────────────────────
def test_hidden_gems_warmup_populates_endpoint_cache(monkeypatch):
    from core.cache import reset_cache_for_testing
    from api.routers import scanner as scanner_router

    monkeypatch.delenv("REDIS_URL", raising=False)
    reset_cache_for_testing()
    scans: list[int] = []

    class CountingScanner:
        def scan(self, _loader):
            scans.append(1)
            return {"scan_date": "2026-11-26", "total_scanned": 1, "composite_top20": [{"stock_id": "2330"}]}

    monkeypatch.setattr("core.hidden_gems.HiddenGemsScanner", CountingScanner)
    try:
        scanner_router.warm_hidden_gems()
        assert len(scans) == 1
        # 預熱後第一次「請求」（FastAPI 以無參數呼叫端點）直接命中快取，不再掃描
        first = asyncio.run(scanner_router.scanner_hidden_gems())
        assert len(scans) == 1
        assert first["composite_top20"] == [{"stock_id": "2330"}]
    finally:
        reset_cache_for_testing()


def test_hidden_gems_endpoint_through_http_hits_warm_cache(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.cache import reset_cache_for_testing
    from api.routers import scanner as scanner_router

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("STOCK_API_KEY", raising=False)
    reset_cache_for_testing()
    scans: list[int] = []

    class CountingScanner:
        def scan(self, _loader):
            scans.append(1)
            return {"scan_date": "2026-11-26", "composite_top20": []}

    monkeypatch.setattr("core.hidden_gems.HiddenGemsScanner", CountingScanner)
    app = FastAPI()
    app.include_router(scanner_router.router)
    app.dependency_overrides = {}
    try:
        scanner_router.warm_hidden_gems()
        from api.deps import verify_api_key
        app.dependency_overrides[verify_api_key] = lambda: None
        resp = TestClient(app).get("/scanner/hidden-gems")
        assert resp.status_code == 200
        assert resp.json()["scan_date"] == "2026-11-26"
        assert len(scans) == 1
    finally:
        reset_cache_for_testing()


# ── 3. DataCache 移除通知 + Streamlit 同步 ────────────────────────────────
def _df(n=5):
    return pd.DataFrame(np.ones((n, 2)), index=pd.date_range("2026-01-01", periods=n))


class TestRemovalListener:
    def test_lru_eviction_notifies(self, fresh_cache):
        events: list[list[str]] = []
        fresh_cache.add_removal_listener(events.append)
        fresh_cache.configure(max_bytes=0, max_entries=2)
        fresh_cache.set("a", _df())
        fresh_cache.set("b", _df())
        fresh_cache.set("c", _df())
        assert events == [["a"]]

    def test_expiry_and_replacement_notify(self, fresh_cache, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr("time.time", lambda: clock[0])
        events: list[list[str]] = []
        fresh_cache.add_removal_listener(events.append)
        df = _df()
        fresh_cache.set("k", df)
        fresh_cache.set("k", df)            # 同一物件重設：不算取代
        assert events == []
        fresh_cache.set("k", _df())         # 新物件取代舊表
        assert events == [["k"]]
        clock[0] += 100
        assert not fresh_cache.has("k", max_age=60)
        assert events[-1] == ["k"]

    def test_clear_and_clear_key_notify(self, fresh_cache):
        events: list[list[str]] = []
        fresh_cache.add_removal_listener(events.append)
        fresh_cache.set("a", _df())
        fresh_cache.set("b", _df())
        fresh_cache.clear_key("a")
        fresh_cache.clear_key("missing")    # 不存在：不通知
        fresh_cache.clear()
        assert events == [["a"], ["b"]]

    def test_listener_runs_outside_lock_and_failures_are_contained(self, fresh_cache):
        import threading

        seen: list[bool] = []

        def other_thread_reads(_keys):
            # 若 listener 在持鎖狀態下執行，另一執行緒的 get() 會卡住直到 timeout
            t = threading.Thread(target=lambda: seen.append(fresh_cache.get("b") is not None))
            t.start()
            t.join(timeout=2)
            assert not t.is_alive()

        def boom(_keys):
            raise RuntimeError("listener failure")

        fresh_cache.add_removal_listener(boom)
        fresh_cache.add_removal_listener(other_thread_reads)
        fresh_cache.configure(max_bytes=0, max_entries=1)
        fresh_cache.set("a", _df())
        fresh_cache.set("b", _df())         # 淘汰 a
        assert seen == [True]
        assert fresh_cache.get_stats()["cached_keys"] == ["b"]

    def test_listener_registered_once(self, fresh_cache):
        events: list[list[str]] = []
        fresh_cache.add_removal_listener(events.append)
        fresh_cache.add_removal_listener(events.append)
        fresh_cache.set("a", _df())
        fresh_cache.clear_key("a")
        assert events == [["a"]]


class TestStreamlitSync:
    def _patch_streamlit(self, monkeypatch, runtime_exists: bool):
        import streamlit
        import streamlit.runtime

        cleared: list[int] = []
        monkeypatch.setattr(streamlit.runtime, "exists", lambda: runtime_exists)
        monkeypatch.setattr(streamlit.cache_resource, "clear", lambda: cleared.append(1))
        monkeypatch.setattr(dl, "HAS_STREAMLIT", True)
        monkeypatch.setattr(dl, "st", streamlit, raising=False)
        return cleared

    def test_eviction_clears_cache_resource_in_streamlit(self, fresh_cache, monkeypatch):
        cleared = self._patch_streamlit(monkeypatch, runtime_exists=True)
        dl.install_streamlit_cache_sync(fresh_cache)
        dl.install_streamlit_cache_sync(fresh_cache)  # 冪等
        fresh_cache.configure(max_bytes=0, max_entries=1)
        fresh_cache.set("close", _df())
        assert cleared == []
        fresh_cache.set("volume", _df())    # 淘汰 close → Streamlit 不可再持有舊表
        assert cleared == [1]

    def test_no_streamlit_runtime_is_noop(self, fresh_cache, monkeypatch):
        cleared = self._patch_streamlit(monkeypatch, runtime_exists=False)
        dl.install_streamlit_cache_sync(fresh_cache)
        fresh_cache.set("close", _df())
        fresh_cache.clear_key("close")
        assert cleared == []

    def test_old_frame_released_after_eviction(self, fresh_cache, monkeypatch):
        """模擬 st.cache_resource：淘汰後外層快取被清空，舊表可被回收（不會雙份常駐）。"""
        import gc
        import weakref

        outer_cache: dict[str, pd.DataFrame] = {}

        import streamlit
        import streamlit.runtime
        monkeypatch.setattr(streamlit.runtime, "exists", lambda: True)
        monkeypatch.setattr(streamlit.cache_resource, "clear", outer_cache.clear)
        monkeypatch.setattr(dl, "HAS_STREAMLIT", True)
        monkeypatch.setattr(dl, "st", streamlit, raising=False)
        dl.install_streamlit_cache_sync(fresh_cache)

        fresh_cache.configure(max_bytes=0, max_entries=1)
        old = _df(1000)
        ref = weakref.ref(old)
        fresh_cache.set("close", old)
        outer_cache["close"] = fresh_cache.get("close")
        del old
        fresh_cache.set("volume", _df())    # 淘汰 close
        gc.collect()
        assert outer_cache == {}
        assert ref() is None


# ── 4. MCP client：安全備援 ────────────────────────────────────────────────
@pytest.fixture
def mcp_module(monkeypatch):
    import types

    import httpx

    try:
        import mcp.server.fastmcp  # noqa: F401
    except ImportError:
        # 測試環境未安裝 mcp 套件時，以最小 stub 取代 FastMCP（只測 HTTP helper，不跑協定）
        class _FakeFastMCP:
            def __init__(self, *_a, **_kw):
                pass

            def tool(self, *_a, **_kw):
                return lambda fn: fn

            def run(self):  # pragma: no cover
                raise RuntimeError("stub")

        fastmcp = types.ModuleType("mcp.server.fastmcp")
        fastmcp.FastMCP = _FakeFastMCP
        monkeypatch.setitem(sys.modules, "mcp", types.ModuleType("mcp"))
        monkeypatch.setitem(sys.modules, "mcp.server", types.ModuleType("mcp.server"))
        monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fastmcp)

    root = Path(__file__).resolve().parents[1] / "openclaw_skill"
    monkeypatch.syspath_prepend(str(root))

    def load(**env):
        for k in ("STOCK_API_URL", "STOCK_FALLBACK_URL", "STOCK_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        sys.modules.pop("mcp_server", None)
        return importlib.import_module("mcp_server")

    calls: list[tuple[str, str]] = []

    def install(mod, handler):
        real = httpx.AsyncClient

        def factory(*a, **kw):
            kw["transport"] = httpx.MockTransport(lambda req: (calls.append((req.method, str(req.url))),
                                                              handler(req))[1])
            return real(*a, **kw)

        monkeypatch.setattr(mod.httpx, "AsyncClient", factory)

    yield load, install, calls
    sys.modules.pop("mcp_server", None)


def test_mcp_defaults_local_without_fallback(mcp_module):
    load, _, _ = mcp_module
    mod = load()
    assert mod.API_URL == "http://127.0.0.1:8000"
    assert mod._candidate_urls() == ["http://127.0.0.1:8000"]


def test_mcp_falls_back_only_on_connect_error(mcp_module):
    import httpx

    load, install, calls = mcp_module
    mod = load(STOCK_FALLBACK_URL="https://cloud.example.com")

    def handler(req):
        if req.url.host == "127.0.0.1":
            raise httpx.ConnectError("refused", request=req)
        return httpx.Response(200, json={"ok": True})

    install(mod, handler)
    data = asyncio.run(mod._get("/health"))
    assert data == {"ok": True, "_api_base": "https://cloud.example.com"}
    assert [u for _, u in calls] == ["http://127.0.0.1:8000/health", "https://cloud.example.com/health"]


@pytest.mark.parametrize("status", [401, 403, 422, 500])
def test_mcp_http_errors_not_masked_by_fallback(mcp_module, status):
    import httpx

    load, install, calls = mcp_module
    mod = load(STOCK_FALLBACK_URL="https://cloud.example.com")
    install(mod, lambda req: httpx.Response(status, json={"detail": "x"}))
    with pytest.raises(httpx.HTTPStatusError) as ei:
        asyncio.run(mod._get("/stock/2330"))
    assert ei.value.response.status_code == status
    assert len(calls) == 1  # 沒有改送備援


def test_mcp_post_not_resent_after_read_timeout(mcp_module):
    import httpx

    load, install, calls = mcp_module
    mod = load(STOCK_FALLBACK_URL="https://cloud.example.com")

    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    install(mod, handler)
    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(mod._post("/alerts/check", {"x": 1}))
    assert calls == [("POST", "http://127.0.0.1:8000/alerts/check")]


def test_mcp_explicit_cloud_url_respected(mcp_module):
    load, _, _ = mcp_module
    mod = load(STOCK_API_URL="https://cloud.example.com/")
    assert mod._candidate_urls() == ["https://cloud.example.com"]
