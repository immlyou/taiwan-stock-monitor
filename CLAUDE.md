# CLAUDE.md

台股戰情中心：以 FinLab API 為資料來源的 Streamlit 台股分析與選股系統。回覆與程式註解一律使用繁體中文。

## 工作區注意事項

- 此目錄是 `17-taiwan-stock-monitor` 的 Git worktree（分支 `claude/stoic-ardinghelli`），進度落後於 `main`。修改前先確認要在哪個分支上工作；跨機同步只用 Git 分支／提交。
- 開發前先執行 `source /Users/chris-m4/Developer/Codex-Migration/2026-09-25-macbook/environment.sh`。
- `.env` 內含 `FINLAB_API_TOKEN`，不可提交或在回覆中顯示其內容。
- 不要自行啟動 launchd 排程、每日更新或部署（Railway / Streamlit Cloud），除非使用者明確要求。

## 常用指令

```sh
.venv/bin/pip install -r requirements.txt      # 安裝依賴（.venv 為 Python 3.12；部署用 runtime.txt 指定 3.11）
.venv/bin/streamlit run app/main.py             # 啟動，預設 http://localhost:8501
.venv/bin/python scripts/daily_update.py        # 從 FinLab 下載 / 更新根目錄的 *.pickle
.venv/bin/python -m pytest                      # 全部測試（pytest 目前未裝在此 .venv，需先安裝）
.venv/bin/python -m pytest tests/test_risk.py -k <name>   # 單一測試
.venv/bin/python -m pytest -m "not slow"        # 略過慢速測試
```

## 架構

- `config.py`：集中設定，包括 `DATA_FILES`（資料鍵 → pickle 檔名）、交易成本、漲跌幅限制、流動性門檻、回測預設、`STRATEGY_PARAMS` / `STRATEGY_PRESETS`、`CACHE_TTL`、`STREAMLIT_CONFIG`。新增資料來源時，要同時更新 `DATA_FILES` 與 `core/data_loader.py` 的 `FINLAB_DATA_MAPPING`。
- `core/data_loader.py`：用 `get_loader()` 取得單例載入器。它有兩種模式：本地模式讀取專案根目錄的 `*.pickle`（檔名格式 `類別#欄位.pickle`）；雲端模式則透過 FinLab API 載入。只要找不到 `price#收盤價.pickle` 或設了 headless 環境變數，`is_streamlit_cloud()` 就會切到雲端模式。此 worktree 沒有 pickle 檔，因此預設會走 API。
- `core/cache_warmer.py`：首頁啟動時預熱快取（`warmup_on_startup`）。改動時要注意雲端部署的記憶體限制。
- `core/strategies/`：選股策略都繼承 `BaseStrategy`（`base.py`），必須實作 `get_default_params()` 等抽象方法，並回傳 `StrategyResult`。目前有 value / growth / momentum / composite / custom 五種，另有 `CombinedStrategy`。
- `core/backtest/`：`engine.py` 的 `BacktestEngine` 處理換股日期、手續費／交易稅、漲跌停與流動性限制；`metrics.py` 計算績效指標。
- `core/` 其他模組：指標（`indicators.py`）、風險（`risk.py`）、投資組合最佳化、即時報價與 TWSE API、警報／通知、新聞與社群（PTT、Dcard）掃描、預測追蹤。
- `app/main.py` 是首頁；`app/pages/N_名稱.py` 是 Streamlit 多頁面，數字前綴決定排序。新頁面要沿用 `app/components/` 的共用元件：`sidebar.render_sidebar`、`theme`（`inject_professional_theme`、`COLORS`、`DEFAULT_PLOTLY_LAYOUT`），跨頁狀態則用 `session_manager`（`init_session_state`、`get_state` / `set_state`）。
- `scripts/`：每日更新、晨報掃描、警報檢查、預測驗證、備份，以及 `setup_launchd.sh`（macOS 排程）。
- `data/*.json`：執行期產生的篩選、預測與驗證結果。使用者個人資料（自選股、警報、投資組合、交易日誌、`saved_strategies.json`）已被 `.gitignore` 排除。

## 慣例

- 各模組以 `sys.path.insert(0, 專案根目錄)` 匯入 `config` 與 `core`，新檔案沿用相同方式。
- 資料以 pandas DataFrame 表示，index 為日期、columns 為股票代碼（例如 `'2330'`）。
- 讀取資料的函式用 `@st.cache_data(ttl=CACHE_TTL[...])` 快取。
- 測試用 `tests/conftest.py` 的模擬資料 fixture（`sample_close` 等），不要依賴真實 pickle 或網路。
- 部署：`Procfile`、`railway.toml`（健康檢查路徑 `/_stcore/health`）、`runtime.txt`。
