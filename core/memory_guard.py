"""Process memory helpers for the long-running API.

Railway bills this service almost entirely on RAM. Background jobs can leave a
large native high-water mark even after Python objects are freed, and the
dataset cache previously had no size bound. These helpers:

- report RSS
- ask glibc to return free pages (`malloc_trim`)
- drop cold dataset-cache entries after a job, keeping `close` pinned so
  `/health` and `/ready` can still read it without a download
"""
from __future__ import annotations

import ctypes
import gc
import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Idle target after a background job. `close` is pinned separately and may
# itself exceed this on a full-history market frame; the cap still stops the
# rest of the cache from accumulating without bound.
_DEFAULT_IDLE_CACHE_MB = 256.0
_PINNED_KEYS = ("close",)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def rss_mb() -> Optional[float]:
    """Current process RSS in MB, or None if it cannot be read."""
    try:
        import psutil

        return psutil.Process().memory_info().rss / (1024 * 1024)
    except Exception:
        return None


def malloc_trim() -> bool:
    """Best-effort return of free heap pages to the OS. Linux/glibc only."""
    try:
        libc = ctypes.CDLL("libc.so.6")
        trim = getattr(libc, "malloc_trim", None)
        if trim is None:
            return False
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        trim(0)
        return True
    except Exception:
        return False


def reclaim_after_job(job_name: str = "") -> Dict[str, Any]:
    """Run after a scheduler job: collect, shrink the dataset cache, trim heap."""
    before = rss_mb()
    gc.collect()

    idle_mb = _env_float("MEMORY_IDLE_CACHE_MB", _DEFAULT_IDLE_CACHE_MB)
    evicted = 0
    cache_mb = None
    try:
        from core.data_loader import DataCache

        cache = DataCache()
        evicted = cache.evict_to_budget(idle_mb, pinned=_PINNED_KEYS)
        cache_mb = cache.get_stats().get("total_mb")
    except Exception:
        logger.exception("資料快取回收失敗")

    trimmed = malloc_trim()
    gc.collect()
    after = rss_mb()
    result = {
        "job": job_name,
        "rss_mb_before": None if before is None else round(before, 1),
        "rss_mb_after": None if after is None else round(after, 1),
        "cache_mb": cache_mb,
        "evicted": evicted,
        "malloc_trim": trimmed,
    }
    if before is not None and after is not None and (before - after) >= 32:
        logger.info(
            "記憶體回收 %s：RSS %.1f → %.1f MB，快取 %.1f MB，淘汰 %d 筆",
            job_name or "job",
            before,
            after,
            cache_mb or 0.0,
            evicted,
        )
    else:
        logger.debug("記憶體回收 %s：%s", job_name or "job", result)
    return result


def memory_snapshot() -> Dict[str, Any]:
    """Small health payload. Never raises."""
    snap: Dict[str, Any] = {"rss_mb": None, "cache_mb": None, "cached_datasets": None}
    rss = rss_mb()
    if rss is not None:
        snap["rss_mb"] = round(rss, 1)
    try:
        from core.data_loader import DataCache

        stats = DataCache().get_stats()
        snap["cache_mb"] = stats.get("total_mb")
        snap["cached_datasets"] = stats.get("total_items")
        snap["cache_max_mb"] = stats.get("max_mb")
    except Exception:
        pass
    return snap
