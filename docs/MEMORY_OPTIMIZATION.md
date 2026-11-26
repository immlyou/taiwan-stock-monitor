# 記憶體優化（2026-11-26）

## 環境變數

| 變數 | 預設 | 作用 |
|---|---|---|
| `DATA_CACHE_MAX_MB` | `3072` | 全域 `DataCache` 總量上限（MB，以 DataFrame 陣列 bytes 估算），超過時依 LRU 淘汰；`0` = 不限 |
| `DATA_CACHE_MAX_ENTRIES` | `256` | `DataCache` 條目數上限；`0` = 不限 |
| `DATA_CACHE_TTL` | `0` | 條目絕對存活秒數，`get()/has()` 時過期即刪除；`0` = 不強制 |
| `DATA_WINDOW_YEARS` | `0`（全部） | 載入時只保留最近 N 年（以各資料集最新日期往回算）。磁碟快取仍存完整資料，改回 0 即可還原 |
| `DATA_FLOAT32` | `0` | `1` = 白名單資料集（本益比/淨值比/殖利率、營收年增/月增、外資持股比率、大戶持股佔比）轉 float32；**價格（close/open/high/low/adj_close）永遠維持 float64** |
| `SKIP_HEAVY_PRELOAD` | 未設 | `1/true/yes/on` = 啟動只預熱資料集與遺珠掃描，跳過 XGBoost/評分表/20 日評分歷史/晨報/雷達 |

`DATA_WINDOW_YEARS`、`DATA_FLOAT32` 預設關閉，維持既有行為；建議 API 設定：

```env
DATA_WINDOW_YEARS=3     # XGBoost 推論需 ~332 交易日、XGBoost 回測預設 ~570 交易日（約 2.4 年）、雷達回測 180 日
DATA_FLOAT32=1
DATA_CACHE_MAX_MB=1024
SKIP_HEAVY_PRELOAD=1    # 選用：降低啟動峰值，重型端點改為首次請求時計算
```

注意：

- 時間窗以各資料集自己的最新日期往回算（不同資料集左界可能差一兩天）；非 DatetimeIndex 的資料集不裁切。Streamlit 個股頁的 5 年視圖在窗口 < 5 時會被截短。
- `DATA_WINDOW_YEARS < 3` 會讓 XGBoost 回測（預設 8 期 × 20 日）資料不足而回錯誤；自訂起始日很早的回測需要全歷史（設 0）。
- 價格資料集不降精度（`FLOAT32_EXCLUDED_PRICE_KEYS`）：實測以 0.05 元步進的前收盤枚舉「剛好漲停 / 差一檔 / 多一檔」，float32 會讓約 9,600 組的 `change_pct >= 10%` 判斷翻轉。回測 `_check_price_limit` 也改以 Python float（float64）計算，呼叫端傳入 numpy float32 也不會以單精度運算。測試：`tests/test_memory_review_fixes.py`。
- float32 白名單刻意排除成交股數、市值、營收金額、法人買賣超股數、持股股數、融資券餘額、大盤指數（可能超過 2^24 或需 8 位以上有效位數）。
- `SafeJSONResponse` 對 numpy float32 以最短十進位表示輸出（`23.45` 而非 `23.450000762939453`）；但程式自行 `float(x)` / `.tolist()` 後的值仍會帶 float32 雜訊，開啟 `DATA_FLOAT32` 後若前端顯示多餘小數，需在該端點 round。
- 開啟 `DATA_FLOAT32=1` 時，`tests/test_finlab_cache.py` 若比對的是白名單資料集，以 `df.equals()` 比對 float64 會失敗（dtype 不同、數值相同），屬預期。

## DataCache 行為

- `OrderedDict` LRU：`get()` 命中移到尾端；`set()` 後超過 bytes / 條目上限時淘汰最久未用者（剛寫入的條目受保護；單一條目超過上限時保留並 log warning）。
- `has(key, max_age)` 與 `get()`（受 `DATA_CACHE_TTL`）發現過期時會真正刪除條目並扣回 bytes，不再只是回傳 False。
- 條目被移除（LRU 淘汰、過期、被新物件取代、`clear`/`clear_key`）時通知 `add_removal_listener()` 註冊的回呼；回呼在釋放快取鎖後執行，失敗只記 log。
- `purge_expired(max_age)` 可主動清掃；`get_stats()` 新增 `total_mb / max_mb / max_entries / evictions / expirations`。

## Streamlit 快取去重

舊做法：19 個頁面函式用 `st.cache_data` 回傳全市場大表（或其 dict）。`st.cache_data` 會把回傳值 pickle 存一份、每次命中再反序列化一份複本，且與 `DataCache` 內那份並存。
`core.data_loader.load_data()` 也以 `use_cache=False` 另行讀檔、再被 `st.cache_data` 存一份。

新做法：

- 回傳原始 loader 大表的函式改 `st.cache_resource(max_entries=1)` → 直接共用 `DataCache` 內的同一物件，不複製。
- 回傳衍生結果的函式維持 `st.cache_data`，全部加上 `max_entries`。
- `core.data_loader` 的 `load_data/load_stock_info/load_benchmark` 改 `st.cache_resource(ttl=3600, max_entries=64)`，`load_data` 走全域快取。
- 所有「重新整理」按鈕在 `st.cache_data.clear()` 後也呼叫 `st.cache_resource.clear()`。
- **與 DataCache 淘汰同步**：`core.data_loader` 在 Streamlit 程序中（`streamlit.runtime.exists()`）註冊 removal listener，DataCache 一旦放掉某張表就 `st.cache_resource.clear()`，Streamlit 不再持有超出 DataCache 的舊表引用（否則舊表無法回收、重載後變雙份）。下次頁面執行再從 DataCache 取回同一物件。本專案 `st.cache_resource` 只快取 loader 大表／loader 物件，整批清除無副作用；API 程序即使裝了 streamlit 也不觸發。若 log 頻繁出現「已清除 st.cache_resource」，代表 `DATA_CACHE_MAX_MB` 低於 Streamlit 頁面所需，應調高。
- 共用物件不可原地修改（目前各頁未發現 `inplace=True` 或對回傳大表的欄位賦值）。

估算（全歷史 float64，各頁都開過一次）：舊做法 `st.cache_data` 內約 4.7 GB 的 pickled 複本（依各頁載入的資料集大小加總），加上每次 rerun 的反序列化暫存複本；新做法額外複本約 0。此為依資料集大小加總的估算，未實測 Streamlit 程序。

## 量測

```bash
python scripts/memory_benchmark.py                       # 預設 5 組設定
python scripts/memory_benchmark.py --configs "0:0,3:1"    # window:float32
```

每組設定在獨立子程序以本地 pickle 載入 `api_server.py` 預熱的 15 個資料集，不連線 FinLab、不影響正在執行的 API。

2026-11-26 在 Mac mini（本機 pickle，最新資料 2026-11-25）實測（價格維持 float64 之後）：

| DATA_WINDOW_YEARS | DATA_FLOAT32 | DataCache MB | 相對基準 | 峰值 RSS MB | close 列數 |
|---|---|---|---|---|---|
| 全部 | 0 | 1018.3 | — | 544.3 | 4816 |
| 3 | 0 | 175.9 | −83% | 425.7 | 726 |
| 全部 | 1 | 912.3 | −10% | 1062.0 | 4816 |
| 3 | 1 | 157.4 | −85% | 416.6 | 726 |
| 2 | 1 | 105.4 | −90% | 369.9 | 486 |

價格不再降精度後，float32 的額外節省從 −31% 降到 −10%（全歷史）；主要節省仍來自時間窗（window=3 單獨即 −83%）。

- DataCache MB（陣列實際 bytes）是主要指標。macOS 會壓縮閒置記憶體，RSS 增量不可靠，所以只列峰值 RSS。
- 只開 float32、不開時間窗時，轉型瞬間 float64 與 float32 兩份並存，峰值 RSS 反而較高；搭配時間窗後，裁切先做，峰值就會下降。
- 根目錄全部 63 個 pickle 以 float64 全量載入約 1.94 GB；API 只預熱其中 15 個（約 1.0 GB）。

## 遺珠掃描預熱

`api_server` 啟動預熱改呼叫 `api.routers.scanner.warm_hidden_gems()`：透過 decorated endpoint（`_refresh_cache=True`）計算並寫入 `cached_response`，cache key 與 HTTP 請求相同，預熱後第一次 `GET /scanner/hidden-gems` 直接命中、不再重掃。端點加上 `singleflight=True`，預熱期間進來的請求會等待同一次計算。
