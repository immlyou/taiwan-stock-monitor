#!/usr/bin/env python
"""記憶體 benchmark：比較 DATA_WINDOW_YEARS / DATA_FLOAT32 設定下載入 API 預熱資料集的用量。

每個設定在獨立子程序中執行（互不影響、也不碰正在執行的 :8000 API），
以本地 pickle 載入 api_server.py 預熱的同一組資料集，回報：
  - DataCache 內 DataFrame 總量（MB）
  - 程序 RSS 增量 / 峰值（MB）

用法：
    python scripts/memory_benchmark.py                 # 預設 4 組設定
    python scripts/memory_benchmark.py --configs "0:0,3:1"   # 自訂 window:float32
    python scripts/memory_benchmark.py --keys close,volume   # 自訂資料集
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 與 api_server.py lifespan 的 preload_keys 一致
API_PRELOAD_KEYS = [
    'close', 'open', 'high', 'low', 'volume',
    'pe_ratio', 'pb_ratio', 'dividend_yield',
    'revenue_yoy', 'market_value', 'categories',
    'foreign_investors', 'investment_trust', 'dealer',
    'taiex_price',
]

DEFAULT_CONFIGS = [(0.0, False), (3.0, False), (0.0, True), (3.0, True), (2.0, True)]


def _rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1048576
    except ImportError:
        import resource
        # 無 psutil 時退回峰值（macOS 單位 bytes、Linux KB）
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / 1048576 if sys.platform == 'darwin' else r / 1024


def _peak_mb() -> float:
    import resource
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 1048576 if sys.platform == 'darwin' else r / 1024


def child(keys: list[str]) -> None:
    sys.path.insert(0, str(ROOT))
    import gc

    import pandas  # noqa: F401 — 先載入函式庫，讓基準 RSS 不含 import 成本
    from core.data_loader import DataCache, DataLoader

    gc.collect()
    base = _rss_mb()
    t0 = time.perf_counter()
    loader = DataLoader()
    loader._use_finlab_api = False  # 強制本地 pickle，不打 FinLab
    rows = {}
    for k in keys:
        try:
            df = loader.get(k)
            rows[k] = len(df)
        except Exception as e:  # noqa: BLE001
            rows[k] = f"ERR {e}"
    gc.collect()
    stats = DataCache().get_stats()
    print(json.dumps({
        'cache_mb': stats['total_mb'],
        'rss_delta_mb': round(_rss_mb() - base, 1),
        'peak_rss_mb': round(_peak_mb(), 1),
        'load_s': round(time.perf_counter() - t0, 2),
        'close_rows': rows.get('close'),
        'evictions': stats['evictions'],
    }))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--child', action='store_true')
    ap.add_argument('--keys', default=','.join(API_PRELOAD_KEYS))
    ap.add_argument('--configs', default='', help='window:float32 以逗號分隔，例如 "0:0,3:1"')
    args = ap.parse_args()
    keys = [k for k in args.keys.split(',') if k]

    if args.child:
        child(keys)
        return

    configs = DEFAULT_CONFIGS
    if args.configs:
        configs = []
        for item in args.configs.split(','):
            w, f = item.split(':')
            configs.append((float(w), f.strip() in ('1', 'true', 'yes')))

    env_base = dict(os.environ)
    env_base['PYTHONPATH'] = os.pathsep.join(p for p in sys.path if p)
    env_base['DATA_CACHE_MAX_MB'] = '0'  # benchmark 量的是資料本身，不讓上限干擾

    print(f"{'window_years':>12} {'float32':>7} {'cache_MB':>9} {'RSS_delta_MB':>12} "
          f"{'peak_RSS_MB':>11} {'close_rows':>10} {'load_s':>6}")
    results = []
    for window, f32 in configs:
        env = dict(env_base, DATA_WINDOW_YEARS=str(window), DATA_FLOAT32='1' if f32 else '0')
        out = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), '--child', '--keys', ','.join(keys)],
            env=env, cwd=str(ROOT), capture_output=True, text=True, check=False,
        )
        line = (out.stdout.strip().splitlines() or ['{}'])[-1]
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            print(f"child failed ({window}, {f32}):\n{out.stderr[-2000:]}")
            continue
        results.append((window, f32, r))
        print(f"{window or '全部':>12} {str(f32):>7} {r['cache_mb']:>9} {r['rss_delta_mb']:>12} "
              f"{r['peak_rss_mb']:>11} {r['close_rows']:>10} {r['load_s']:>6}")

    if results and results[0][0] == 0 and not results[0][1]:
        base = results[0][2]['cache_mb'] or 1
        print('\n相對基準（全歷史 float64）的 DataCache 用量：')
        for window, f32, r in results[1:]:
            print(f"  window={window or '全部'} float32={f32}: {r['cache_mb']} MB "
                  f"(-{100 * (1 - r['cache_mb'] / base):.0f}%)")


if __name__ == '__main__':
    main()
