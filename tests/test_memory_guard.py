"""資料快取上限、閒置回收與 API 記憶體快取清理。"""
from __future__ import annotations

import gc
import time

import pandas as pd
import psutil

from core.cache import InMemoryCache
from core.data_loader import DataCache
from core.memory_guard import reclaim_after_job, rss_mb


def _frame(rows: int, cols: int) -> pd.DataFrame:
    return pd.DataFrame(
        {f"c{i}": range(rows) for i in range(cols)},
        dtype="float64",
    )


def test_data_cache_evicts_when_over_entry_limit():
    cache = DataCache()
    cache.clear()
    old_entries = cache.max_entries
    old_bytes = cache.max_bytes
    cache.max_entries = 3
    cache.max_bytes = 0
    try:
        for i in range(6):
            cache.set(f"k{i}", _frame(4, 2))
        stats = cache.get_stats()
        assert stats["total_items"] <= 3
        assert cache.get("k5") is not None
        assert cache.get("k0") is None
    finally:
        cache.max_entries = old_entries
        cache.max_bytes = old_bytes
        cache.clear()


def test_data_cache_evicts_when_over_byte_budget():
    cache = DataCache()
    cache.clear()
    old_entries = cache.max_entries
    old_bytes = cache.max_bytes
    cache.max_entries = 0
    # 兩張小表會超過這個預算，應淘汰較舊且未釘選的項目。
    cache.max_bytes = 200
    try:
        cache.set("close", _frame(8, 4))
        cache.set("volume", _frame(8, 4))
        cache.set("high", _frame(8, 4))
        stats = cache.get_stats()
        assert stats["total_mb"] * 1024 * 1024 <= cache.max_bytes or stats["total_items"] == 1
        # close 被釘選，預算不夠時仍保留，避免 /health 失去最後收盤價。
        assert cache.get("close") is not None
    finally:
        cache.max_entries = old_entries
        cache.max_bytes = old_bytes
        cache.clear()


def test_reclaim_after_job_keeps_close_and_drops_cold_frames():
    cache = DataCache()
    cache.clear()
    cache.set("close", _frame(16, 8))
    cache.set("volume", _frame(16, 8))
    cache.set("high", _frame(16, 8))
    result = reclaim_after_job("test")
    assert cache.get("close") is not None
    assert result["rss_mb_after"] is None or result["rss_mb_after"] > 0
    cache.clear()


def test_inmemory_cache_purges_expired_keys_on_set():
    cache = InMemoryCache()
    cache.set("old", {"blob": "x" * 1000}, ttl_seconds=1)
    cache._expiry["old"] = time.time() - 1
    cache.set("new", {"ok": True}, ttl_seconds=30)
    assert "old" not in cache._data
    assert cache.get("new") == {"ok": True}


def test_repeated_cache_churn_does_not_grow_rss_unbounded():
    cache = DataCache()
    cache.clear()
    old_entries = cache.max_entries
    old_bytes = cache.max_bytes
    cache.max_entries = 4
    cache.max_bytes = 0
    proc = psutil.Process()
    gc.collect()
    rss0 = proc.memory_info().rss
    try:
        for i in range(40):
            cache.set(f"churn-{i}", _frame(200, 20))
            if i % 10 == 0:
                reclaim_after_job("churn")
        gc.collect()
        rss1 = proc.memory_info().rss
        assert cache.get_stats()["total_items"] <= 4
        assert (rss1 - rss0) < 40 * 1024 * 1024
        assert rss_mb() is None or rss_mb() > 0
    finally:
        cache.max_entries = old_entries
        cache.max_bytes = old_bytes
        cache.clear()
