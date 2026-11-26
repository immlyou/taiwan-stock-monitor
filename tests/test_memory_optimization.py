"""記憶體優化：DataCache 上限 / LRU / 過期刪除、載入時間窗、float32 白名單、JSON 輸出。"""
from __future__ import annotations

import json
import pickle

import numpy as np
import pandas as pd
import pytest

import core.data_loader as dl
from core.data_loader import DataCache, DataLoader, shrink_frame


@pytest.fixture
def fresh_cache():
    """建立獨立的 DataCache 實例（不污染全域單例），測試後還原。"""
    saved = DataCache._instance
    DataCache._instance = None
    try:
        cache = DataCache()
        yield cache
    finally:
        DataCache._instance = saved


def _frame(rows: int = 100, cols: int = 10, start: str = "2020-01-01") -> pd.DataFrame:
    idx = pd.date_range(start, periods=rows, freq="D")
    return pd.DataFrame(np.random.default_rng(0).random((rows, cols)) * 100, index=idx,
                        columns=[f"S{i}" for i in range(cols)])


# ── DataCache ────────────────────────────────────────────────
class TestDataCacheLimits:
    def test_entry_limit_evicts_least_recently_used(self, fresh_cache):
        fresh_cache.configure(max_bytes=0, max_entries=3)
        for k in ("a", "b", "c"):
            fresh_cache.set(k, _frame(5, 2))
        assert fresh_cache.get("a") is not None  # a 變成最近使用
        fresh_cache.set("d", _frame(5, 2))       # 應淘汰 b（最久未用）
        keys = fresh_cache.get_stats()["cached_keys"]
        assert keys == ["c", "a", "d"]
        assert fresh_cache.get("b") is None
        assert fresh_cache.get_stats()["evictions"] == 1

    def test_byte_limit_evicts_and_tracks_total(self, fresh_cache):
        one = _frame(1000, 10)                    # 80 KB 資料 + 8 KB index
        size = int(one.memory_usage(index=True).sum())
        fresh_cache.configure(max_bytes=size * 2 + 10, max_entries=0)
        fresh_cache.set("x", one)
        fresh_cache.set("y", one.copy())
        fresh_cache.set("z", one.copy())
        stats = fresh_cache.get_stats()
        assert stats["cached_keys"] == ["y", "z"]
        assert stats["total_bytes"] == size * 2
        assert stats["total_bytes"] <= fresh_cache.max_bytes

    def test_single_oversized_entry_is_kept(self, fresh_cache):
        fresh_cache.configure(max_bytes=10, max_entries=0)
        df = _frame(50, 5)
        fresh_cache.set("big", df)
        assert fresh_cache.get("big") is df

    def test_replacing_key_does_not_double_count(self, fresh_cache):
        fresh_cache.configure(max_bytes=0, max_entries=0)
        df = _frame(100, 4)
        fresh_cache.set("k", df)
        fresh_cache.set("k", df)
        assert fresh_cache.get_stats()["total_bytes"] == int(df.memory_usage(index=True).sum())
        fresh_cache.clear_key("k")
        assert fresh_cache.get_stats()["total_bytes"] == 0

    def test_has_expired_actually_deletes(self, fresh_cache, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr("time.time", lambda: clock[0])
        fresh_cache.set("k", _frame(5, 2))
        assert fresh_cache.has("k", max_age=60)
        clock[0] += 61
        assert not fresh_cache.has("k", max_age=60)
        # 真的被刪除：不再佔用記憶體，max_age=0 也查不到
        assert "k" not in fresh_cache.get_stats()["cached_keys"]
        assert fresh_cache.get("k") is None
        assert fresh_cache.get_stats()["total_bytes"] == 0
        assert fresh_cache.get_stats()["expirations"] == 1

    def test_global_ttl_expires_on_get_and_purge(self, fresh_cache, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr("time.time", lambda: clock[0])
        fresh_cache.configure(default_ttl=30)
        fresh_cache.set("a", _frame(5, 2))
        fresh_cache.set("b", _frame(5, 2))
        clock[0] += 31
        assert fresh_cache.get("a") is None
        assert fresh_cache.purge_expired() == 1           # b
        assert fresh_cache.get_stats()["total_items"] == 0

    def test_global_ttl_purges_unqueried_entries_on_set(self, fresh_cache, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr("time.time", lambda: clock[0])
        fresh_cache.configure(default_ttl=30)
        fresh_cache.set("stale", _frame(5, 2))
        clock[0] += 31
        fresh_cache.set("fresh", _frame(5, 2))
        assert fresh_cache.get_stats()["cached_keys"] == ["fresh"]

    def test_loaders_share_download_locks_with_global_cache(self):
        a, b = DataLoader(), DataLoader()
        assert a._download_lock_for("close") is b._download_lock_for("close")
        c = DataLoader(use_global_cache=False)
        assert c._download_lock_for("close") is not a._download_lock_for("close")

    def test_non_dataframe_values_supported(self, fresh_cache):
        fresh_cache.set("_active_stocks_30", ["2330", "2317"])
        assert fresh_cache.get("_active_stocks_30") == ["2330", "2317"]
        assert fresh_cache.get_stats()["total_bytes"] > 0

    def test_singleton_still_shared(self):
        assert DataCache() is DataCache()


# ── shrink_frame ─────────────────────────────────────────────
class TestShrinkFrame:
    def test_window_keeps_recent_years_only(self):
        df = _frame(365 * 5, 3, start="2020-01-01")
        out = shrink_frame("close", df, window_years=2, use_float32=False)
        span_days = (out.index.max() - out.index.min()).days
        assert 725 <= span_days <= 731
        assert out.index.max() == df.index.max()
        pd.testing.assert_frame_equal(out, df.loc[out.index])

    def test_window_disabled_returns_same_object(self):
        df = _frame(400, 3)
        assert shrink_frame("close", df, window_years=0, use_float32=False) is df

    def test_window_skips_exempt_and_non_datetime(self):
        df = _frame(365 * 4, 2)
        assert shrink_frame("benchmark", df, window_years=1, use_float32=False) is df
        cats = pd.DataFrame({"stock_id": ["2330"], "name": ["台積電"]})
        assert shrink_frame("categories", cats, window_years=1, use_float32=True) is cats

    def test_float32_only_whitelisted_keys(self):
        df = _frame(10, 3)
        assert (shrink_frame("pe_ratio", df, window_years=0, use_float32=True).dtypes == "float32").all()
        # 價格資料集永不降精度（漲跌停等門檻比較對 bit 級差異敏感）
        assert (shrink_frame("close", df, window_years=0, use_float32=True).dtypes == "float64").all()
        # 成交股數可能超過 2^24，不可降精度
        assert (shrink_frame("volume", df, window_years=0, use_float32=True).dtypes == "float64").all()
        assert (shrink_frame("market_value", df, window_years=0, use_float32=True).dtypes == "float64").all()

    @pytest.mark.parametrize("key", sorted(dl.FLOAT32_EXCLUDED_PRICE_KEYS))
    def test_price_keys_never_downcast(self, key):
        prices = pd.DataFrame({"2330": [1085.0, 23.45, 0.01, 4999.5]},
                              index=pd.date_range("2026-01-01", periods=4))
        assert key not in dl.FLOAT32_SAFE_KEYS
        assert shrink_frame(key, prices, window_years=0, use_float32=True) is prices

    def test_float32_ratio_precision_and_halves_memory(self):
        ratios = pd.DataFrame({"2330": [18.25, 23.45, 0.01, 4999.5]},
                              index=pd.date_range("2026-01-01", periods=4))
        out = shrink_frame("pe_ratio", ratios, window_years=0, use_float32=True)
        np.testing.assert_allclose(out["2330"].astype("float64"), ratios["2330"], rtol=1e-6)
        assert out.memory_usage(index=False).sum() == ratios.memory_usage(index=False).sum() / 2

    def test_float32_mixed_columns(self):
        df = pd.DataFrame({"a": [1.5, 2.5], "flag": [1, 0]}, index=pd.date_range("2026-01-01", periods=2))
        out = shrink_frame("pe_ratio", df, window_years=0, use_float32=True)
        assert out["a"].dtype == "float32" and out["flag"].dtype == df["flag"].dtype


# ── DataLoader 整合：本地 pickle 模式套用瘦身，磁碟檔不受影響 ────────────
def test_loader_applies_window_and_float32(tmp_path, monkeypatch):
    df = _frame(365 * 4, 4, start="2022-01-01")
    for key in ("pe_ratio", "close"):
        with open(tmp_path / dl.DATA_FILES[key], "wb") as f:
            pickle.dump(df, f)
    fname = dl.DATA_FILES["pe_ratio"]

    monkeypatch.setattr(dl, "DATA_WINDOW_YEARS", 1.0)
    monkeypatch.setattr(dl, "DATA_FLOAT32", True)
    loader = DataLoader(data_dir=tmp_path, use_global_cache=False)
    loader._use_finlab_api = False
    out = loader.get("pe_ratio")
    assert len(out) < len(df) / 3
    assert (out.dtypes == "float32").all()
    close = loader.get("close")
    assert len(close) < len(df) / 3 and (close.dtypes == "float64").all()
    # 原始 pickle 未被改寫
    with open(tmp_path / fname, "rb") as f:
        assert len(pickle.load(f)) == len(df)


def test_loader_defaults_keep_full_history(tmp_path, monkeypatch):
    df = _frame(365 * 4, 2, start="2022-01-01")
    with open(tmp_path / dl.DATA_FILES["close"], "wb") as f:
        pickle.dump(df, f)
    monkeypatch.setattr(dl, "DATA_WINDOW_YEARS", 0.0)
    monkeypatch.setattr(dl, "DATA_FLOAT32", False)
    loader = DataLoader(data_dir=tmp_path, use_global_cache=False)
    loader._use_finlab_api = False
    out = loader.get("close")
    assert len(out) == len(df) and (out.dtypes == "float64").all()


# ── API JSON：float32 不可帶出二進位雜訊 ───────────────────────
def test_safe_json_response_float32_clean():
    from api.response import SafeJSONResponse

    payload = {
        "scalar": np.float32(23.45),
        "arr": np.array([1085.1, np.nan], dtype=np.float32),
        "f64": np.float64(0.1),
        "nan32": np.float32("nan"),
    }
    body = json.loads(SafeJSONResponse(payload).body)
    assert body == {"scalar": 23.45, "arr": [1085.1, None], "f64": 0.1, "nan32": None}


@pytest.mark.parametrize("flag,expect_heavy", [("1", False), ("TRUE", False), ("", True)])
def test_skip_heavy_preload_controls_heavy_warmups(monkeypatch, flag, expect_heavy):
    """SKIP_HEAVY_PRELOAD 開啟：只做資料集＋遺珠預熱，不跑 XGBoost/評分表等重型預熱。"""
    import asyncio
    import threading

    import api_server

    gems_done = threading.Event()
    heavy_calls: list[str] = []

    class WarmCache:
        def has(self, _key, max_age=0):
            return True

    class FakeScanner:
        def scan(self, _loader):
            gems_done.set()
            return {"scan_date": "test", "composite_top20": []}

    monkeypatch.setenv("SKIP_HEAVY_PRELOAD", flag)
    monkeypatch.setattr("core.data_loader.DataCache", WarmCache)
    monkeypatch.setattr("core.hidden_gems.HiddenGemsScanner", FakeScanner)
    monkeypatch.setattr("api.routers.strategy.warm_xgboost", lambda: heavy_calls.append("xgb"))
    monkeypatch.setattr("core.stock_score.calculate_score_table", lambda _l: heavy_calls.append("score"))
    monkeypatch.setattr("core.intelligence.calculate_score_history",
                        lambda _l, _s, days: heavy_calls.append("hist"))
    monkeypatch.setattr("api.routers.reports.warm_morning_report", lambda: heavy_calls.append("report"))
    monkeypatch.setattr("api.routers.radar.warm_radar", lambda: heavy_calls.append("radar"))
    monkeypatch.setattr("core.scheduler.start_scheduler", lambda: None)
    monkeypatch.setattr("core.scheduler.shutdown_scheduler", lambda: None)

    async def run():
        async with api_server._lifespan(api_server.app):
            assert gems_done.wait(timeout=5)
            await asyncio.sleep(0.2)

    asyncio.run(run())
    if expect_heavy:
        assert heavy_calls[0] == "xgb" and "radar" in heavy_calls
    else:
        assert heavy_calls == []
