# 記憶體優化（2026-11-26）

## 環境變數

| 變數 | 預設 | 作用 |
|---|---|---|
| `DATA_CACHE_MAX_MB` | `3072` | 全域 `DataCache` 總量上限（MB，以 DataFrame 陣列 bytes 估算），超過時依 LRU 淘汰；`0` = 不限 |
| `DATA_CACHE_MAX_ENTRIES` | `256` | `DataCache` 條目數上限；`0` = 不限 |
| `DATA_CACHE_TTL` | `0` | 條目絕對存活秒數，`get()/has()` 時過期即刪除；`0` = 不強制 |
| `DATA_WINDOW_YEARS` | `0`（全部） | 載入時只保留最近 N 年（以各資料集最新日期往回算）。磁碟快取仍存完整資料，改回 0 即可還原 |
| `DATA_FLOAT32` | `0` | `1` = 白名單資料集（價格、本益比/淨值比/殖利率、營收年增/月增、外資持股比率、大戶持股佔比）轉 float32 |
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
- float32 白名單刻意排除成交股數、市值、營收金額、法人買賣超股數、持股股數、融資券餘額、大盤指數（可能超過 2^24 或需 8 位以上有效位數）。
- `SafeJSONResponse` 對 numpy float32 以最短十進位表示輸出（`23.45` 而非 `23.450000762939453`）；但程式自行 `float(x)` / `.tolist()` 後的值仍會帶 float32 雜訊，開啟 `DATA_FLOAT32` 後若前端顯示多餘小數，需在該端點 round。
- 開啟 `DATA_FLOAT32=1` 時，`tests/test_finlab_cache.py` 兩個以 `df.equals()` 比對 float64 的測試會失敗（dtype 不同、數值相同），屬預期。

## DataCache 行為

- `OrderedDict` LRU：`get()` 命中移到尾端；`set()` 後超過 bytes / 條目上限時淘汰最久未用者（剛寫入的條目受保護；單一條目超過上限時保留並 log warning）。
- `has(key, max_age)` 與 `get()`（受 `DATA_CACHE_TTL`）發現過期時會真正刪除條目並扣回 bytes，不再只是回傳 False。
- `purge_expired(max_age)` 可主動清掃；`get_stats()` 新增 `total_mb / max_mb / max_entries / evictions / expirations`。

## Streamlit 快取去重

舊做法：19 個頁面函式用 `st.cache_data` 回傳全市場大表（或其 dict）。`st.cache_data` 會把回傳值 pickle 存一份、每次命中再反序列化一份複本，且與 `DataCache` 內那份並存。
`core.data_loader.load_data()` 也以 `use_cache=False` 另行讀檔、再被 `st.cache_data` 存一份。

新做法：

- 回傳原始 loader 大表的函式改 `st.cache_resource(max_entries=1)` → 直接共用 `DataCache` 內的同一物件，不複製。
- 回傳衍生結果的函式維持 `st.cache_data`，全部加上 `max_entries`。
- `core.data_loader` 的 `load_data/load_stock_info/load_benchmark` 改 `st.cache_resource(ttl=3600, max_entries=64)`，`load_data` 走全域快取。
- 所有「重新整理」按鈕在 `st.cache_data.clear()` 後也呼叫 `st.cache_resource.clear()`。
- 共用物件不可原地修改（目前各頁未發現 `inplace=True` 或對回傳大表的欄位賦值）。

估算（全歷史 float64，各頁都開過一次）：舊做法 `st.cache_data` 內約 4.7 GB 的 pickled 複本（依各頁載入的資料集大小加總），加上每次 rerun 的反序列化暫存複本；新做法額外複本約 0。此為依資料集大小加總的估算，未實測 Streamlit 程序。

## 量測

```bash
python scripts/memory_benchmark.py                       # 預設 5 組設定
python scripts/memory_benchmark.py --configs "0:0,3:1"    # window:float32
```

每組設定在獨立子程序以本地 pickle 載入 `api_server.py` 預熱的 15 個資料集，不連線 FinLab、不影響正在執行的 API。

2026-11-26 在 Mac mini（本機 pickle，最新資料 2026-11-25）實測：

| DATA_WINDOW_YEARS | DATA_FLOAT32 | DataCache MB | 相對基準 | 峰值 RSS MB | close 列數 |
|---|---|---|---|---|---|
| 全部 | 0 | 1018.3 | — | 702.7 | 4816 |
| 3 | 0 | 175.9 | −83% | 416.7 | 726 |
| 全部 | 1 | 706.4 | −31% | 791.0 | 4816 |
| 3 | 1 | 126.3 | −88% | 381.0 | 726 |
| 2 | 1 | 84.7 | −92% | 352.5 | 486 |

- DataCache MB（陣列實際 bytes）是主要指標。macOS 會壓縮閒置記憶體，RSS 增量不可靠，所以只列峰值 RSS。
- 只開 float32、不開時間窗時，轉型瞬間 float64 與 float32 兩份並存，峰值 RSS 反而較高；搭配時間窗後，裁切先做，峰值就會下降。
- 根目錄全部 63 個 pickle 以 float64 全量載入約 1.94 GB；API 只預熱其中 15 個（約 1.0 GB）。
