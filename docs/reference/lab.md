# 研究空間（`lab/`）介面與報告契約

> - Created: 2026-11-20
> - Last Updated: 2026-12-02

---

> 依 [ADR-0011](../adr/0011-co-locate-lab-workspace-with-unidirectional-dependency.md)。程式位於 `lab/`，相依方向固定為 `lab` → `shiro_mlops`；操作步驟見 [如何執行一次 lab 研究](../how-to/run-lab-study.md)。

§1–§5 描述現行行為。§6 是 M11 的契約草案，尚未實作。

## 1. 凍結資料（`src/shiro_mlops/freeze.py`）

依 [ADR-0018 §2.2–§2.3](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md#22-凍結資料)。凍結資料是同一凍結時刻、與正式 schema 相同的唯讀 SQLite 檔，經平台的 repository 與 runner 讀取，研究與 serving 共用同一套查詢。

**凍結指令**：`uv run python -m shiro_mlops.freeze`，不接受參數。

- **凍結時刻**：執行當下的台灣時間，取到秒；讀取交易開始前取得。PostgreSQL 上在一個 `REPEATABLE READ READ ONLY` 交易內讀完所有表，只取 `created_at <= 凍結時刻` 的列（`schema_migration` 全取）。
- **存放**：一律寫進主機主 checkout 的 `DATA_DIR/lab/freezes/`（主 checkout 由 `git rev-parse --git-common-dir` 求得），在連結工作樹執行也一樣：連結工作樹在 PR 合併後會被移除。檔名為 `<凍結時刻>.sqlite`（例：`2026-12-02T10:15:30.sqlite`），清單為同名的 `.json`。
- **不可覆寫**：同一凍結時刻的檔案已存在時拋 `FileExistsError`，原檔與清單不變。先寫同目錄的暫存檔，再以 hard link 放到定位，中斷不會在目標路徑留下殘缺檔。
- **schema**：凍結檔取執行程式的 schema（基線 DDL 加全部遷移）。資料庫記錄的遷移與程式不同時拋 `FreezeSchemaError`，不寫任何檔案；請在與部署版本一致的工作樹執行。
- 執行後印出凍結檔路徑與 SHA-256。

**範圍**（`FROZEN_TABLES`，擴充以修改這份清單的 PR 進行）：

| 資料表 | `raw_payload` |
| :--- | :--- |
| `raw_taipower_load`、`raw_cwa_station_observation`、`raw_cwa_township_forecast`、`issued_forecast`、`issued_forecast_step`、`schema_migration` | 無此欄 |
| `raw_cwa_forecast_release` | 以 NULL 表示，凍結檔在此欄放寬 NOT NULL |
| `raw_taipower_regional_supply_demand_snapshot` | 保留 |

其餘資料表（`raw_cwa_observation_batch`、台電電力供需與機組快照、`legacy_cwa_weather`、`worktree_update`）在凍結檔中存在但為空。

**清單**（`FreezeManifest`，`read_freeze_manifest(path)` 讀取）：

| 鍵 | 內容 |
| :--- | :--- |
| `frozen_at` | 凍結時刻，台灣時間、無時區的 ISO 字串 |
| `git_revision` | 執行凍結的 checkout 的 HEAD |
| `schema_migrations` | 遷移 id，依序 |
| `row_counts` | 每張凍結資料表的列數 |
| `sha256` | 凍結檔的 SHA-256，凍結資料的身分 |
| `excluded_tables` | 不凍結的資料表 |
| `excluded_columns` | 凍結資料表中以 NULL 表示的欄位，`{表: [欄位]}` |

**讀取**：`open_freeze(path) -> TaskRuntime` 先依清單驗證檔案的 SHA-256，不符時拋 `FreezeChecksumError`；再以 SQLite `mode=ro` 開啟，回傳包著同一個 `TimeSeriesRepository` 的 `TaskRuntime`，寫入時拋錯。對同一組 `(as_of, known_by)`，`load_training_data`、`check_task_ready`、`predict_task` 讀凍結資料與讀原庫的結果相等。

**區域供需快照**：`open_freeze_regional_supply_demand(path) -> TaipowerRegionalSupplyDemandRepository` 以與 `open_freeze` 相同的驗證與唯讀方式開啟，供 §1.1 推算權重；ML 任務不讀區域供需快照，所以它不在 `TaskRuntime` 裡。

**研究的讀法**：研究以 `open_freeze` 取得 runtime，再以 `load_training_data(task, runtime, as_of=訓練截止)` 取得訓練資料；訓練截止通常取清單的 `frozen_at`。訓練資料照平台規則：負載與觀測天氣取最終值，任務設定 `training.policies.max_training_hours` 時只含訓練窗內的歷史。研究需要更長的歷史時，以 `replace_training` 移除上限後再讀，報告須註明。

**代表點與權重是讀取時的研究變數**：同一份凍結資料保存各代表點自己的觀測與預報，候選天氣以 `replace_training(task, weather=build_weather_spec(...))` 換掉任務的代表點與權重後再讀，不必另凍一份資料。`lab.origins` 的 `--reference-points`／`--weights` 走同一條路（`with_weather`），驗證規則與任務設定相同；三點加權只在各點同一整點皆有觀測時才有值，候選的訓練列數可能少於基線（`training_row_count`）。

**邊界**：`lab/`（`lab/tests/` 除外，它要建立被凍結的來源資料庫）只能經由 `open_freeze` 與 `open_freeze_regional_supply_demand` 讀資料，不得 import 或建構 `TimeSeriesRepository`、建立 engine，或讀取資料庫連線設定；由 `scripts/check_conventions.py lab-data-access` 在 CI 檢查。

## 1.1 代表點權重（`lab/regional_weights.py`）

`regional_load_shares(snapshots, *, start, end) -> RegionalLoadShares` 以區域供需快照計算 `source_time` 落在 `[start, end)` 的北中南東用電占比，供 TICKET-303 推算氣象代表點權重。

- **有效樣本**：與逐時實際負載推算相同（`complete_region_loads`）：四區齊全的 `source_time` 才計入，同一 `source_time` 多次擷取只算一次。期間內沒有有效樣本時拋 `ValueError`。
- **占比**：各區在有效樣本的用電加總除以四區總和。
- **權重**：`reference_point_weights(region_points=REGION_REFERENCE_POINTS, *, decimals=None)` 將北部、中部、南部對應臺北、臺中、高雄；東部占比依三點比例分配，等同三區占比重新正規化。指定 `decimals` 時逐一四捨五入，差額歸給最大權重，使總和恰為 1。

CLI：`uv run --package lab python -m lab.regional_weights --freeze <凍結檔> --start <ISO> --end <ISO> [--decimals 3]`，讀凍結資料的區域供需快照，輸出凍結檔、期間、有效樣本數、四區占比、權重，以及可直接傳給 `lab.origins` 的 `weather arguments: --reference-points ... --weights ...`。

## 2. 滾動起點回測（`lab/backtest.py`）

依 [ADR-0018 §2.3](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md#23-讀取與一致性)。`rolling_origin_backtest(task, data, origins, horizon_hours, *, runtime, mode=BacktestMode.STANDARD, min_history_hours=None) -> BacktestReport`：`runtime` 為 `open_freeze` 的結果，`data` 為同一份凍結資料的 `load_training_data`（§1）。

| 項目 | 標準模式（`BacktestMode.STANDARD`） | 「氣象已知」模式（`BacktestMode.WEATHER_KNOWN`） |
| :--- | :--- | :--- |
| 起點 | 模擬的發布時刻 T，對齊已發布預報的排程（每小時第 15 分，`ISSUE_MINUTE`，[Dagster 排程第 6 項](dagster-schedules.md)） | 同左 |
| 負載起點 | `known_by=T` 下最新已知的小時（知悉時間），落後 T 超過 `stale_anchor_max_lag_hours` 即拒絕，與 serving 相同 | 同左 |
| lookback 負載 | `known_by=T` 下已知的小時 | 同左 |
| 天氣 | 照 serving 規則：經 runner `predict_task` 以預報版本、預報版本回退與降級解析 | 目標時段的觀測天氣，以正式的觀測氣象對齊規則（2 小時內向後對齊）填入後交給預測輸入關卡 |
| 提前時數 | 從 T 起算：提前 k 小時的目標為 `floor(T) + k`（`target_hours(T, horizon_hours)`），不足一小時算一小時，與預報實績相同 | 同左 |
| 用途 | 研究報告的回測結果、評估閘門 | 只作診斷，報告須標明模式 |

- **起點**：`origins` 須為每小時第 15 分的整分時刻，否則拋 `ValueError`；正規化後不得重複，重複時拋 `ValueError`：重複的起點會在每項指標重複計入，`predictions` 卻只保留一筆。
- **訓練**：每個起點訓練一次，負載與觀測天氣截斷為 `datetime <= 負載起點`，取 `data` 的最終值（ADR-0018 §2.1），`validation_start = 負載起點 + 1h`（驗證集為空）。
- **預報**：標準模式以訓練好的模型呼叫 `predict_task(task, model, runtime, as_of=T, horizon_hours=從負載起點到最後一個目標小時的時數)`，serving 的知悉時間篩選、負載起點規則、預測輸入關卡與天氣解析都不經回測改寫；負載起點落後 T 時，負載起點與 T 之間的小時同樣遞迴預報，但不計分。「氣象已知」模式以同一套 lookback 負載與觀測天氣經 `admit_prediction_inputs`（[ML 任務設定 §2](ml-tasks.md#2-任務類型介面taskstypes)）建構 `PredictionData`。標準模式只接受讀預報天氣的任務類型，其餘拋 `ValueError`。
- **目標**：實際負載取 `data` 的最終值，事後推算的小時同樣有效。
- **起點有效性**：依序檢查，任一不合格拋 `OriginRejectedError`（`ValueError` 子類別，`check` 屬性為條件名稱）並指出起點與條件；預測輸入關卡與 runner 的拒絕以 `raise ... from error` 包裝，原例外保留於 `__cause__`：
  1. `forecast storage`（只限標準模式）：T 之前已有氣象署預報版本入庫（`CWAWeatherStore.first_forecast_known_at()`）。標準模式可用的起點因此限於預報開始入庫之後。
  2. `load anchor`：`known_by=T` 下有負載小時，且未落後 T 超過 `stale_anchor_max_lag_hours`。
  3. `minimum history`：`datetime <= 負載起點` 的有效負載小時數達 `min_history_hours`（預設取任務設定 `training.policies.min_training_hours`）。
  4. `lookback load completeness`：任務類型 `history_coverage` 要求的 lookback 負載完整；訊息附 lookback 內第一個缺負載的小時（`first missing: ...`）。由預測輸入關卡判定。
  5. `horizon weather completeness`：標準模式為 serving 的天氣解析連降級都無法補上的值；「氣象已知」模式為對齊後仍缺值的觀測天氣。由預測輸入關卡判定，訊息指出第一個缺值的目標小時。
  6. `horizon load completeness`：目標小時的實際負載有值。由回測判定。

`BacktestReport` 欄位：

| 欄位 | 說明 |
| :--- | :--- |
| `overall_mape` | 所有起點、所有提前時數合併的 MAPE（`evaluate_forecast`） |
| `mape_by_horizon` | 提前時數 `1..horizon_hours` 各自的 MAPE |
| `predictions` | 每個起點的預報值序列（依提前時數排序，從 T 起算） |
| `origins`、`horizon_hours` | 正規化後的起點清單與視界 |
| `min_history_hours`、`min_history_overridden` | 實際使用的最低累積與是否由呼叫端覆寫 |
| `params` | 所用任務參數 |
| `backtest_mode` | 回測模式（`BacktestMode`） |
| `forecast_modes` | 每個起點的預報運行狀態（`ForecastMode.NORMAL`／`DEGRADED`）；「氣象已知」模式不讀預報，一律為 `None` |

起點盤點（不訓練模型）：

| 介面 | 行為 |
| :--- | :--- |
| `screen_origins(task, data, horizon_hours, *, runtime, mode=BacktestMode.STANDARD, min_history_hours=None)` | 以上述起點有效性條件逐一檢查凍結資料內每個發布時刻（第一個負載小時起，到最後一個目標小時仍有負載為止，每小時第 15 分），回傳 `OriginScreening`：`eligible` 為 `rolling_origin_backtest` 會接受的全部起點，`rejected` 為其餘起點的 `RejectedOrigin(origin, check, reason)`，`check` 為第一個不合格的條件。標準模式以不訓練的替身模型走完 `predict_task` 的讀取與關卡 |
| `eligible_origins(task, data, horizon_hours, *, runtime, mode=..., min_history_hours=None)` | `screen_origins(...).eligible` |
| `origin_runs(origins)` | 將排序後的起點分組為相隔一小時的連續區間 `(first, last)` |
| `split_search_and_eval_origins(eligible, *, horizon_hours, eval_calendar_days, hour_step)` | 只取小時為 `hour_step` 倍數的起點；最後 `eval_calendar_days` 個日曆日為評估起點，搜尋起點為 `<= 第一個評估起點 - horizon_hours` 者，並以 `verify_non_overlapping_target_windows` 驗證；沒有可用的評估或搜尋起點，或 `hour_step` 不在 1–24、`eval_calendar_days`、`horizon_hours` 小於 1 時拋 `ValueError` |
| `training_row_count(task, data, origin)` | 遞迴回歸任務以 `origin` 以前的歷史訓練的列數（缺任一 lag 或天氣的列已剔除），用於揭露加權天氣嚴格缺值的訓練列損失 |

CLI：`uv run --package lab python -m lab.origins <task_id> --freeze <凍結檔> [--mode standard|weather_known] [--reference-points ... --weights ...] [--horizon-hours 24] [--eval-days 7] [--hour-step 6] [--explain]`，以清單的 `frozen_at` 為訓練截止讀取訓練資料，輸出凍結檔、訓練截止、回測模式、合格起點數、日曆日數、連續區間、建議的搜尋／評估切分，以及評估起點是否涵蓋 `--eval-days` 個日曆日（`sufficient: yes|no`）。`--explain` 另將被拒絕的起點依連續起點與 `check` 分組，每組輸出 `rejected: <first> .. <last> (<n> h): <check>` 與該組最後一個起點的拒絕原因（`latest reason:`）。

`candidate.beats(baseline)`：起點清單、視界與回測模式相同時，`overall_mape` 嚴格較低即為贏；任一不同時拋 `ValueError`。研究報告的回測結果以標準模式為準；「氣象已知」模式的數字是觀測天氣下的條件式數字，不代表正式 serving 誤差，也不是其上界或下界，只作診斷。

## 3. 搜尋起點與評估起點

- 超參數搜尋的 objective 只在搜尋起點上計算整體 MAPE；是否採用只比較基線與最佳候選在評估起點上的 `BacktestReport`。
- `verify_non_overlapping_target_windows(search_origins, eval_origins, horizon_hours)`：評估起點須全部晚於搜尋起點，且兩組的目標時段不得有任何共同小時；違反時拋 `ValueError`。
- 評估起點不足以代表負載型態時（門檻由研究主題定義並寫入報告），只交付探索報告，不修改任務設定 TOML。

## 4. MLflow 隔離

lab 的 run 記錄於 experiment `lab/<topic>`；不得呼叫 model registry 的任何寫入操作。MLflow 不可用時記錄警告並繼續。

## 5. 研究報告（`lab/<YYYY-MM-DD>-<topic>/README.md`）

固定段落依序為：問題、凍結資料、回測設定、基線、候選、結論、是否採用。回測設定段須寫明回測模式；以「氣象已知」模式得到的數字須標明只作診斷（§2）。採用時在任務設定 TOML 參數旁註解連回報告。

重現紀錄欄位（不依賴 MLflow 可用）：

| 欄位 | 內容 |
| :--- | :--- |
| Git revision | 產生報告數字的 commit SHA |
| 凍結資料 | 凍結檔路徑（code span）、清單的 `frozen_at` 與 `sha256` |
| 訓練截止 | 傳給 `load_training_data` 的 `as_of`；移除訓練窗上限時註明 |
| 回測模式 | `standard` 或 `weather_known` |
| 基線參數 | 任務設定 TOML 路徑與完整 `[training.params]` |
| 候選參數 | 最佳候選完整參數，含與任務設定不同的代表點與權重 |
| 起點 | 搜尋起點與評估起點完整清單 |
| 視界 | `horizon_hours` |
| 最低累積 | `min_history_hours`、是否覆寫與理由 |
| 搜尋設定 | 搜尋空間、seed、trial 數 |
| 分組誤差 | 搜尋與評估起點的 `1..horizon_hours` 各分組 MAPE，以及降級起點數（`forecast_modes`） |

不進版控的路徑（凍結檔、`*.ipynb`）以 code span 引用，不用 Markdown 連結。

`lab/2026-11-08-dhf-hyperparameter-search/` 與 `lab/2026-11-17-dhf-weather-calendar/` 兩份報告使用已移除的訓練表快照，保留為歷史紀錄，不依本節改寫。

## 6. M11 契約草案（尚未實作）

本節是 M11 的目標契約，依 [ADR-0018](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md)、[ADR-0019](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md) 與 [ADR-0020](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md)。現行行為仍以 §1–§5 與 [ML 任務 reference](ml-tasks.md) 為準。

- **名稱與數值是草案**：標「提議」的指令、檔名、鍵名、資料表、欄位、規則代碼與大小上限可以在實作票調整。其餘內容是已定案的契約；ADR 的決策與 [ADR-0020 §5](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#5-notes) 的英文命名結論不變。
- **落地**：每張實作票在同一個 PR 把它實作的部分搬到 §6.11 所列的 reference，並從本節刪除；本節清空時 M11 的契約即全部落地。

### 6.3 成品與宣告

成品是一個目錄：一份宣告檔（提議：`declaration.json`，取代現行的 `metadata.json`）加上任務類型的原生模型檔。成品的身分是模型目錄的 SHA-256（現行 `model_directory_sha256` 的定義）。

| 節 | 內容（鍵名為提議） | 規則 |
| :--- | :--- | :--- |
| 1. 身分 | `format_version`、`task_id`、`output_contract`、`task_type` | 成品綁定具體的 ML 任務，不能用於另一個輸出契約相同的任務 |
| 2. 特徵配方 | `features`：特徵種類與參數的清單 | 只能引用任務類型能解譯的種類；估計器超參數不在配方裡 |
| 3. 輸入 | `inputs`：序列、天氣欄位、氣象代表點與權重、天氣模式（`forecast`／`observed`） | 只能引用輸入目錄的項目 |
| 4. 任務類型參數 | `task_type_params` | schema 由任務類型定義；只放模型的操作點，例如預警機率門檻、異常門檻分位數 |
| 5. 最大時程 | `max_horizon_hours` | 不得短於輸出契約承諾的範圍 |
| 6. 訓練截止 | `training_cutoff` | 由寫入函式取訓練資料的最後一個目標小時，不由呼叫端傳入 |
| 7. 出處 | `provenance.origin`：出處種類，`platform` 或 `handoff` | 見下 |

- **研究出處**（`origin = "handoff"`）：凍結資料的 SHA-256 與凍結時刻、`source_revision`（commit SHA）、研究主題目錄 `lab/<YYYY-MM-DD>-<topic>/`。訓練截止不得晚於凍結時刻。
- **平台出處**（`origin = "platform"`）：訓練的 `as_of` 與平台程式的 commit。commit 取自最新一筆工作樹更新紀錄（[資料契約 §3.5](data-contracts.md#35-工作樹更新紀錄-worktree_update) 的 `WorktreeUpdateStore.latest_commit()`），因為程式改由工作樹執行，映像不再代表程式版本。
- **不宣告的項目**：lookback 與 `history_coverage` 由任務類型從配方推出。高負載門檻的定義屬於輸出契約，宣告不能改。
- **寫入函式**：格式的寫入與讀取都在 `src/`。工作樹有未提交的變更時，寫入函式拒絕寫出 `handoff` 出處的成品。只能靠釘選上線的任務類型，訓練程式放在 `lab/` 的常設模組（與 `lab/backtest.py` 同層，受 `lab/tests` 保護），呼叫 `src/` 的特徵程式與寫入函式。
- **三份清單**：特徵詞彙、輸入目錄、輸出契約各是 `src/` 的具名清單，內容與「只增不改」的規則見[三層形狀契約說明](../explanation/three-layer-handoff-shape-contract.md)。

### 6.4 可服務檢查

`check_servability(directory, task) -> ServabilityReport`，`src/` 的純函式。`lab/` 交付前呼叫它作為預檢；平台對交付包、每次平台訓練的結果、退回的目標，以及 API 啟動與熱替換時的現役模型執行它，只有平台的結果算數。報告同時有 JSON 與人看的文字，每條違規帶規則代碼、宣告中的路徑與說明。

分三段，前一段有違規就不進下一段；靜態檢查一次列出全部違規。

| 段 | 規則代碼（提議） | 違規情形 |
| :--- | :--- | :--- |
| 靜態 | `servability-sha256-mismatch` | 目錄雜湊與預期值不符；不符時不解析任何檔案內容 |
| 靜態 | `servability-file-not-allowed` | 任務類型的檔案白名單以外的檔案、子目錄或符號連結 |
| 靜態 | `servability-size-exceeded` | 總大小超過上限（提議 200 MB）；壓縮格式以解壓後的大小計 |
| 靜態 | `servability-declaration-schema` | 宣告不符合它的 `format_version` 的 schema，或 `format_version` 不受支援 |
| 靜態 | `servability-task-mismatch` | 宣告的 `task_id` 不是受檢的 ML 任務 |
| 靜態 | `servability-task-type-unregistered` | 任務類型未註冊 |
| 靜態 | `servability-output-contract-mismatch` | 宣告的輸出契約與任務設定不同，或任務類型不能產出它 |
| 靜態 | `servability-feature-kind-unsupported` | 配方引用了任務類型不能解譯的特徵種類 |
| 靜態 | `servability-input-not-in-catalog` | 輸入宣告引用了輸入目錄以外的項目 |
| 靜態 | `servability-task-type-params-schema` | 任務類型參數不符合任務類型的 schema |
| 靜態 | `servability-horizon-too-short` | 最大時程短於輸出契約承諾的範圍 |
| 靜態 | `servability-training-cutoff-after-freeze` | 訓練截止晚於凍結時刻 |
| 靜態 | `servability-source-revision-not-on-dev` | 交付紀錄的祖先檢查未通過；只有平台的正式檢查會判，預檢不判 |
| 載入 | `servability-load-failed` | 任務類型的推論端無法載入 |
| 試推論 | `servability-inference-failed` | 以合成輸入經預測輸入關卡預測時拋出例外 |
| 試推論 | `servability-output-shape` | 列數不等於時程、有缺值或型別不符 |
| 試推論 | `servability-output-field-not-in-contract` | 產出了輸出契約以外的欄位 |
| 試推論 | `servability-nondeterministic` | 同一輸入兩次預測的結果不同 |

試推論的合成輸入由 `src/` 依成品推導出的輸入需求生成，不用真實資料。

**信任邊界的強制**（[ADR-0020 §2.7](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#27-信任邊界不載入可執行格式)）：

- 允許的載入呼叫：`json.loads`、`np.load(..., allow_pickle=False)`、`lgb.Booster(model_file=...)`。新格式隨任務類型的 PR 加進這份清單、[ML 任務 reference](ml-tasks.md) 的格式清單與黃金 fixture。
- 靜態測試以 AST 限定 `src/shiro_mlops/tasks/types/` 只能經允許清單讀檔，並攔下 `src/` 使用 MLflow flavor 的 `log_model`／`load_model`。
- 執行期測試在載入期間以 `sys.addaudithook` 攔截 `pickle.find_class`。兩道測試都不掃 `lab/`。
- 現行 `load_model_with_sha256` 先解析後算雜湊，改為在同一把 shared lock 內先比對雜湊再解析。

### 6.5 評估閘門

評分器在 `src/`，每個輸出契約一個；閘門、標準回測（§2）與監控共用。各契約的核心指標、naive 基準與評分器版本已實作，見 [ML 任務設定 §5](ml-tasks.md#5-輸出契約tasksoutput_contractspy)。

- **對手**：平台訓練的結果比目前的平台模型；交付包比目前的現役模型；沒有對手時比 naive 基準。有對手時 naive 基準的分數仍列在報告裡，不參與判定。
- **評估窗**：起點晚於雙方訓練截止中較晚者、目標小時已有實際值，只取最近 14 天；每個提前時數至少要有 7 天的配對，不足判 `inconclusive`。輸入以 `known_by=T` 照標準模式取用。
- **共同起點與可用率**：核心指標只在雙方都通過預測輸入關卡的起點上計算；候選模型通過關卡的起點比例低於對手即落敗。雙方被拒的起點都列在報告裡。
- **勝出**：平台訓練的結果在相對容忍幅度內即勝出（任務設定 `[gate]`，預設 5%），打平選較新的；交付包必須嚴格優於對手。
- **判定值**：`passed`、`failed`、`inconclusive`。`inconclusive` 由每日排程重評，對手是重評當下要取代的對象，第一次有足夠資料的評估即為終局；`failed` 是終局。核心指標在評估窗內無法計算時（例如沒有任何高負載的小時）判 `inconclusive`，不判 `failed`。
- **鍵與對手**：每筆判定記下候選與對手的 SHA-256，以及評分器的版本。
  - `failed` 以候選為準，不論對手是誰都是終局；相同位元組重新交付時沿用既有判定。
  - `passed` 只對判定當時的對手與評分器版本有效。釘選要生效時對手或版本已經不同的，對目前的現役模型重評一次；仍須嚴格優於，落敗即終局。
  - 平台訓練結果的 `passed` 在對手已不是目前的平台模型時無效，隔天的訓練再和正確的對手比。
- **平台訓練**：驗證窗固定 14 天，取代 `training.policies.validation_fraction`。可服務檢查未通過算 run 失敗；`failed` 與 `inconclusive` 不算 run 失敗，`{task_id}__model` 的 metadata 與 MLflow 記下判定、雙方分數與評估窗。
- **lab 預覽**：`lab/` 可以用 `open_freeze` 的 runtime 在凍結資料上執行同一個評分器，對手由研究者指定；預覽不算判定。對手成品以 `src/` 的唯讀載入函式依 SHA 從平台存放區取得，SHA 由 `handoff status` 查出，不複製、也不讓 `lab/` 讀資料庫。

### 6.6 交付、存放與保留

主機上的 CLI（提議：`uv run python -m shiro_mlops.handoff <子命令>`）：

| 子命令 | 行為 |
| :--- | :--- |
| `submit <dir>` | fetch 後檢查宣告的 `source_revision` 是 `origin/dev` 的祖先；把成品複製進存放區並重新雜湊；寫一筆交付紀錄，記下祖先檢查的結果。可服務檢查與閘門不在這個指令裡執行 |
| `status <sha>` | 印出人看的報告並輸出 JSON：可服務檢查的違規、閘門判定、雙方核心指標、評估窗、naive 基準、雙方被拒的起點、已待定的天數、是否曾經生效，以及這個 ML 任務目前可以退回的 SHA。研究者把報告貼進釘選的 PR |
| `delete <sha>` | 只刪除從未生效、而且不是待定的交付包；其餘情況拒絕 |

評估由 Dagster sensor 撿起尚未評估的交付，在它啟動的 run 裡先做可服務檢查、再跑閘門；期望狀態指到、但 `passed` 判定已過時的交付包，也由它重評；API 不解析沒有生效紀錄的成品。run 的逾時靠 run monitoring（[GitHub #426](https://github.com/shiroki9979/shiro-mlops/issues/426)）。

| 成品 | 位置 | 保留 |
| :--- | :--- | :--- |
| 交付包 | `DATA_DIR/handoffs/<task_id>/<sha256>/` | 曾經生效過的永久保留，連同它引用的凍結資料；待定的保留；其餘只能以 `delete` 刪除 |
| 平台模型 | `DATA_DIR/models/<task_id>/<sha256>/` | 目前的平台模型與被釘選的那一份不刪；曾經是現役模型的，不再服務滿 30 天後自動清理；從未服務過的，被取代時立即刪除 |

存放的細節：

- **凍結資料不搬運**：凍結檔留在主機的 `DATA_DIR/lab/freezes/`。`submit` 確認被引用的凍結檔在那裡而且 SHA-256 相符，否則拒絕。前提是凍結 CLI 一律寫進主機的 `DATA_DIR`，而不是連結工作樹自己的 `data/`；連結工作樹在 PR 合併後會被移除。
- **凍結資料的刪除**：提供明確的刪除指令，被任何保留中的交付包引用的凍結檔拒絕刪除。
- **判定與報告全部保留**：它們是資料庫的 append-only 列，不清理。
- **平台模型的清理**：每日一次的 Dagster job 依生效紀錄執行，刪除前確認該 SHA 不是目前的平台模型、現役模型或期望狀態指到的 SHA。
- **既有模型目錄的搬遷**：既有模型接軌時，在模型存放的 exclusive lock 內把 `DATA_DIR/models/<task_id>/` 搬成 `models/<task_id>/<sha256>/`。接軌只登記已是新成品格式的模型；仍是舊格式的任務視為冷啟動，第一次以新格式訓練的結果和 naive 基準比。
- **新相依**：新任務類型的套件進根 `pyproject.toml` 的正式相依與 `uv.lock`；相依雜湊改變時由主機更新指令重建映像。API 與 Dagster 的相依在 M11 不拆開，因為兩邊都要載入同一批成品。

### 6.7 任務設定與期望狀態

任務設定 `tasks/<task_id>.toml` 的位置、`output_contract`、`[training]` 與頂層欄位、映像相依的檢查已落地，見 [ML 任務 §1](ml-tasks.md#1-任務設定-schemataskstask_idtoml)。`serving/` 與 `tasks/` 一樣在 repo 根目錄，由同一個設定項 `REPO_ROOT` 解析。

`tasks/<task_id>.toml` 還要加入 `[gate]`：`tolerance` 是平台訓練結果的相對容忍幅度，預設 `0.05`。目前沒有 `[training]` 的任務設定載入失敗；`serving/` 能宣告 `pinned_model` 之後，這類任務設定才能載入，只能靠釘選上線。

`serving/<task_id>.toml`（熱生效）：

| 欄位 | 規則 |
| :--- | :--- |
| `pinned_model` | 選填，64 字元小寫十六進位的 SHA-256；省略表示沒有釘選 |
| `auto_train` | 必填布林；`false` 時 `{task_id}__training_schedule` 以 `SkipReason` 略過，手動執行 `{task_id}__training_job` 不受影響 |

離線測試（`uv run pytest tests/`）另外檢查：

- `tasks/` 與 `serving/` 的 `task_id` 一對一。
- 沒有 `[training]` 的 ML 任務必須有 `pinned_model`，且不得 `auto_train = true`。

### 6.8 平台紀錄

六張 append-only 資料表，依 [ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md) 以 migration 加入，連同拒絕修改與刪除的 trigger（`src/shiro_mlops/core/schema_migrations.py` 的 `_reject_row_changes`）。工作樹更新紀錄 `worktree_update` 已落地，見[資料契約 §3.5](data-contracts.md#35-工作樹更新紀錄-worktree_update)；下表其餘五張的表名與欄位為提議。

| 資料表 | 一列代表 | 主要欄位 |
| :--- | :--- | :--- |
| `model_handoff`（交付紀錄） | 一次 `submit` | `task_id`、`model_sha256`、`source_revision`、祖先檢查的結果、交付時間 |
| `servability_report` | 一次可服務檢查 | `task_id`、`model_sha256`、出處種類、是否通過、違規清單（JSON）、平台 commit、檢查時間 |
| `gate_verdict` | 一次閘門評估 | `task_id`、候選 SHA、對手 SHA（比 naive 基準時為空）、判定值、評分器版本、雙方與 naive 基準的核心指標、評估窗、雙方被拒的起點、容忍幅度、評估時間 |
| `activation`（生效紀錄） | 現役模型的一次更替 | `task_id`、`model_sha256`、出處種類、依據、依據所引用的紀錄、平台 commit、生效時間 |
| `model_load`（載入紀錄） | API 的一次載入嘗試 | `task_id`、`model_sha256`、結果、失敗原因、時間 |

- **依據**有三個值：`gate`（引用一筆 `passed` 的判定）、`rollback`（引用該 SHA 先前的生效紀錄）、`grandfathered`（既有模型接軌，沒有判定）。解除釘選時寫入平台模型的生效紀錄，依據沿用讓它成為平台模型的那一筆。
- **平台模型是哪一份**：取下列三種事件中最近的一筆：平台訓練結果的 `passed` 判定（對手仍是當時的平台模型）、出處種類為 `platform` 的 `rollback` 生效、`grandfathered`。
- **平台 commit** 取自 `WorktreeUpdateStore.latest_commit()`。已發布預報以發布時刻對照 `worktree_update` 對回平台版本，不另加欄位。

### 6.9 核對與生效

reconciler 是一個 Dagster sensor，每 30–60 秒讀一次 `serving/` 與平台紀錄，決定每個 ML 任務的現役模型應該是哪一份，驗證通過才寫一筆 `activation`。

| 期望 | 生效條件 |
| :--- | :--- |
| `pinned_model` 是交付包，沒有生效過 | 成品在存放區且雜湊相符；有對目前的現役模型仍然有效的 `passed` 判定，過時的先重評（§6.5）；可服務檢查通過 |
| `pinned_model` 在同一個 `task_id` 下生效過（退回） | 成品在存放區且雜湊相符；重新做可服務檢查並通過。不看判定，也不分出處種類 |
| 沒有 `pinned_model` | 平台模型；它成為平台模型時已通過閘門，不再過閘門 |

拒絕時不寫 `activation`，舊的現役模型繼續服務。拒絕理由的代碼（提議）：

| 代碼 | 情形 |
| :--- | :--- |
| `reconcile-model-not-stored` | SHA 不在這個 ML 任務的存放區，包括已被清理的平台模型 |
| `reconcile-sha256-mismatch` | 重新雜湊的結果與目錄名不符 |
| `reconcile-not-servable` | 可服務檢查未通過 |
| `reconcile-no-passing-verdict` | 沒有生效過，也沒有 `passed` 的判定（尚未評估、`failed` 或 `inconclusive`） |
| `reconcile-stale-verdict` | `passed` 的判定已過時（對手或評分器版本不同），等待重評；重評通過後生效 |
| `reconcile-pin-required` | 只能靠釘選上線的 ML 任務沒有 `pinned_model` |

對外介面：

- API 輪詢最新的 `activation`，SHA 與目前載入的不同時先做可服務檢查再原子替換，未通過就保留舊的。API 啟動時對最新的 `activation` 做可服務檢查，未通過就啟動失敗。每一次載入嘗試，不論成功或失敗，都寫一筆 `model_load`。
- `issued_forecast` 讀同一筆 `activation`，不再直接讀模型目錄。
- `POST /tasks/{task_id}/predict` 的回應帶 `model_sha256`；`/tasks/{task_id}/ready` 帶 `desired_sha` 與 `serving_sha`，期望未生效時仍回 200。
- `make smoke-check` 在期望未生效時判 FAIL。主機端檢查已落地，見[資料契約 §3.5](data-contracts.md#35-工作樹更新紀錄-worktree_update)。

### 6.10 監控

- 釘選期間 `{task_id}__monitoring` 照常評估平台模型，報告標明評估對象。
- 平台模型已贏過釘選的交付包時，報告明白顯示。
- 平台訓練連續 3 天沒有勝出判 `WARNING`；期望未生效判 `WARNING`，附 reconciler 的拒絕理由。
- 有 `activation` 而 API 逾時沒有成功載入（依 `model_load`）判 `WARNING`。
- 釘選的是平台出處時，報告標明這一點、訓練截止距今多久，以及待命的平台模型是否已換了一份。
- 健康判定規則由輸出契約定義（[ADR-0019 §2.4](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md#24-輸出契約是-ml-任務的身分)）；已實作，見 [ML 任務設定 §5](ml-tasks.md#5-輸出契約tasksoutput_contractspy)。
- **現役模型本身的健康**：監控以輸出契約的評分器，在最近的評估窗上重播現役模型（與閘門相同的 `known_by` 規則），套用 `[health]` 判定。動態視界預報另以預報實績（已發布預報帶 `model_sha256`）計算現役模型的核心指標。
- **新舊**：報告一律列出現役模型的訓練截止距今多久，不分出處種類。
- **釘選本身不判 `WARNING`**：釘選是經過審查的決定，也不會到期；`WARNING` 只來自健康判定、連續未勝出、期望未生效與 API 未載入。

### 6.11 落地位置

| 草案 | 落地的文件 |
| :--- | :--- |
| §6.3–§6.6 中 `lab/` 呼叫的介面 | 本文件 §1–§5 改寫 |
| §6.3 成品與宣告、三份清單、§6.4、§6.5 的評分器、§6.7 的任務設定 | [ml-tasks.md](ml-tasks.md) |
| §6.8 的資料表 | [data-contracts.md](data-contracts.md) |
| §6.6 的 sensor、§6.9 的 reconciler、平台模型的清理、訓練與監控排程的變更 | [dagster-schedules.md](dagster-schedules.md) |
| §6.9 的回應欄位與就緒檢查、回應裡固定形狀的 `inputs` 物件 | [rest-api.md](rest-api.md) |
| 止損與合回的步驟（主機更新已落地於[如何更新地端主機的部署](../how-to/update-host-deployment.md)） | [github-rulesets.md](github-rulesets.md)、[issue-tracker.md](../agents/issue-tracker.md) |
