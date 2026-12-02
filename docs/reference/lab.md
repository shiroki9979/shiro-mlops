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
- **預報**：標準模式以 `platform_artifact` 宣告訓練好的模型，呼叫 `predict_task(task, model, runtime, as_of=T, horizon_hours=從負載起點到最後一個目標小時的時數)`，serving 依宣告讀取輸入，serving 的知悉時間篩選、負載起點規則、預測輸入關卡與天氣解析都不經回測改寫；負載起點落後 T 時，負載起點與 T 之間的小時同樣遞迴預報，但不計分。「氣象已知」模式以同一套 lookback 負載與觀測天氣經 `admit_prediction_inputs`（[ML 任務設定 §2](ml-tasks.md#2-任務類型介面taskstypes)）建構 `PredictionData`。標準模式只接受讀預報天氣的任務類型，其餘拋 `ValueError`。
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
| `overall_mape` | 輸出契約 `load_curve` 的評分器（[ML 任務設定 §5](ml-tasks.md#5-輸出契約tasksoutput_contractspy)）：提前時數 `1..horizon_hours` 各自的 MAPE 等權平均；每個起點都預測全部提前時數，所以等於所有起點、所有提前時數合併的 MAPE |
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
| `screen_origins(task, data, horizon_hours, *, runtime, mode=BacktestMode.STANDARD, min_history_hours=None)` | 以上述起點有效性條件逐一檢查凍結資料內每個發布時刻（第一個負載小時起，到最後一個目標小時仍有負載為止，每小時第 15 分），回傳 `OriginScreening`：`eligible` 為 `rolling_origin_backtest` 會接受的全部起點，`rejected` 為其餘起點的 `RejectedOrigin(origin, check, reason)`，`check` 為第一個不合格的條件。標準模式以不預測的替身模型走完 `predict_task` 的讀取與關卡；替身的宣告取自對整份訓練資料訓練一次的模型 |
| `eligible_origins(task, data, horizon_hours, *, runtime, mode=..., min_history_hours=None)` | `screen_origins(...).eligible` |
| `origin_runs(origins)` | 將排序後的起點分組為相隔一小時的連續區間 `(first, last)` |
| `split_search_and_eval_origins(eligible, *, horizon_hours, eval_calendar_days, hour_step)` | 只取小時為 `hour_step` 倍數的起點；最後 `eval_calendar_days` 個日曆日為評估起點，搜尋起點為 `<= 第一個評估起點 - horizon_hours` 者，並以 `verify_non_overlapping_target_windows` 驗證；沒有可用的評估或搜尋起點，或 `hour_step` 不在 1–24、`eval_calendar_days`、`horizon_hours` 小於 1 時拋 `ValueError` |
| `training_row_count(task, data, origin)` | 遞迴回歸任務以 `origin` 以前的歷史訓練的列數（缺任一 lag 或天氣的列已剔除），用於揭露加權天氣嚴格缺值的訓練列損失 |

CLI：`uv run --package lab python -m lab.origins <task_id> --freeze <凍結檔> [--mode standard|weather_known] [--reference-points ... --weights ...] [--horizon-hours 24] [--eval-days 7] [--hour-step 6] [--explain]`，以清單的 `frozen_at` 為訓練截止讀取訓練資料，輸出凍結檔、訓練截止、回測模式、合格起點數、日曆日數、連續區間、建議的搜尋／評估切分，以及評估起點是否涵蓋 `--eval-days` 個日曆日（`sufficient: yes|no`）。`--explain` 另將被拒絕的起點依連續起點與 `check` 分組，每組輸出 `rejected: <first> .. <last> (<n> h): <check>` 與該組最後一個起點的拒絕原因（`latest reason:`）。

`candidate.beats(baseline)`：起點清單、視界與回測模式相同時，`overall_mape` 嚴格較低即為贏；任一不同時拋 `ValueError`。研究報告的回測結果以標準模式為準；「氣象已知」模式的數字是觀測天氣下的條件式數字，不代表正式 serving 誤差，也不是其上界或下界，只作診斷。

## 2.1 交付包（`lab/handoff.py`）

依 [ADR-0019 §2.2、§2.7](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md) 與 [ADR-0020 §2.1](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md)。研究在凍結資料上訓練、寫出交付包，交付前自己先做預檢與預覽閘門；交付包的提交、正式檢查與閘門見 [ML 任務設定 §10](ml-tasks.md#10-交付handoffpytaskshandoff_evaluationpy)。

| 介面 | 行為 |
| :--- | :--- |
| `train_handoff(task, freeze, directory, *, study_directory, hold_out_gate_window=True, checkout=None) -> DeclaredModel` | 以 `open_freeze(freeze)` 與清單的 `frozen_at` 呼叫 `load_training_data`，以 `fit_task` 訓練 `task` 的配方，再以 `write_handoff_artifact` 寫進 `directory`。代表點與權重取自 `task` 的 `[training.weather]`（`with_weather` 或 `replace_training` 換過的配方照樣適用）。研究出處記下清單的 `sha256` 與 `frozen_at`、`checkout`（預設為目前目錄的工作樹）的 `HEAD`，以及 `study_directory`（`lab/<YYYY-MM-DD>-<topic>`）。工作樹有未提交變更時拋 `UncommittedChangesError`，不寫任何檔案 |
| `precheck(directory, task) -> ServabilityReport` | `check_servability`（[ML 任務設定 §7](ml-tasks.md#7-可服務檢查tasksservabilitypy)），不判 `servability-source-revision-not-on-dev`：研究主題的 PR 合併前，`source_revision` 本來就不在 `dev` 上。預檢通過不代表正式檢查通過；只有平台的結果算數 |
| `preview_gate(task, candidate, freeze, *, opponent=None) -> GateEvaluation` | 以凍結資料的 runtime、`as_of = frozen_at`，對 `candidate` 目錄的交付包執行平台的 `evaluate_gate`（[ML 任務設定 §8](ml-tasks.md#8-評估閘門tasksgatepy)），以交付包的規則判定：嚴格較好才通過，不套用 `[gate] tolerance`。`opponent=None` 為輸出契約的 naive 基準。不寫任何紀錄；預覽不算判定 |
| `stored_contender(task, sha256, *, roots=None) -> Contender` | 主機存放的模型：依序在 `roots`（預設 `host_model_roots()`：主 checkout 的 `DATA_DIR/models` 與 `DATA_DIR/handoffs`）找 `<root>/<task_id>/<sha256>/`，以 `load_model_with_sha256` 先比對雜湊再唯讀載入，不複製；都沒有時拋 `ModelNotStoredError`。現役模型的 SHA-256 以 `python -m shiro_mlops.handoff serving <task_id>` 查出，已提交的交付包以 `handoff status` 查出 |
| `package_contender(directory) -> Contender` | 尚未提交的另一份交付包，以目錄的 SHA-256 命名 |

- **保留評估窗**：`hold_out_gate_window=True`（預設）與平台訓練相同，最後 `VALIDATION_WINDOW`（14 天）的負載不參與擬合，訓練截止為最後一個負載小時往前 14 天；交付後評估窗內已有實際負載，閘門當下就能判定。`False` 時擬合到最後一個負載小時，閘門要等凍結之後累積 14 天的新負載。研究報告須寫明所選。
- **預覽與正式閘門相同**：同一份資料、同一組對手下，預覽與平台閘門算出相同的核心指標。正式閘門的 `as_of` 是評估 run 的時刻、對手是當時的現役模型，所以兩者的評估窗與結果可以不同。
- **邊界**：`lab/`（`lab/tests/` 除外）只能經 `src/` 的寫入函式（`write_handoff_artifact`）產生成品，不得 import `shiro_mlops.tasks.declaration`、使用 `declaration.json` 或 `DECLARATION_FILE`、呼叫 `save_model`、`store_directory` 或任何 `.save(...)` 方法；由 `scripts/check_conventions.py lab-artifact-writes` 在 CI 檢查。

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

### 6.4 可服務檢查

`check_servability`、規則代碼、成品檔案白名單與大小上限、信任邊界的兩道測試，以及 `load_model_with_sha256` 先比對雜湊再解析，已實作，見 [ML 任務設定 §7](ml-tasks.md#7-可服務檢查tasksservabilitypy)。尚未落地的部分：

- **呼叫端**：平台訓練的結果與交付包的正式檢查已接上（[ML 任務設定 §10](ml-tasks.md#10-交付handoffpytaskshandoff_evaluationpy)，交付包以交付紀錄的祖先檢查判 `servability-source-revision-not-on-dev`）；API 啟動與熱替換時的檢查已落地，見 [REST API §2](rest-api.md#2-就緒狀態檢查)；`lab/` 交付前的預檢見 §2.1。退回的目標由其實作票接上；只有平台的結果算數。

### 6.6 交付、存放與保留

交付指令 `python -m shiro_mlops.handoff`（`submit`、`status`、`serving`、`delete`、`delete-freeze`）、交付包的評估 sensor 與 run、凍結檔的存在與雜湊檢查、凍結檔的刪除，以及交付包「待定或生效過的保留、其餘只能以 `delete` 刪除」已實作，見 [ML 任務設定 §10](ml-tasks.md#10-交付handoffpytaskshandoff_evaluationpy) 與 [Dagster 排程](dagster-schedules.md)。兩種成品的路徑規則、平台模型的內容定址存放與既有模型接軌已落地，見 [ML 任務設定 §4](ml-tasks.md#4-模型存放tasksmodel_storepy)。尚未落地的部分：

| 成品 | 位置 | 保留 |
| :--- | :--- | :--- |
| 平台模型 | `DATA_DIR/models/<task_id>/<sha256>/` | 目前的平台模型與被釘選的那一份不刪；曾經是現役模型的，不再服務滿 30 天後自動清理；從未服務過的，被取代時立即刪除 |

- **判定與報告全部保留**：它們是資料庫的 append-only 列，不清理。
- **平台模型的清理**：每日一次的 Dagster job 依生效紀錄執行，刪除前確認該 SHA 不是目前的平台模型、現役模型或期望狀態指到的 SHA。
- **冷啟動任務的第一次閘門**：接軌時仍是舊格式的任務沒有平台模型，第一次以新格式訓練的結果和 naive 基準比。
- **新相依**：新任務類型的套件進根 `pyproject.toml` 的正式相依與 `uv.lock`；相依雜湊改變時由主機更新指令重建映像。API 與 Dagster 的相依在 M11 不拆開，因為兩邊都要載入同一批成品。

### 6.7 任務設定與期望狀態

任務設定 `tasks/<task_id>.toml`（含 `[gate]`）見 [ML 任務 §1](ml-tasks.md#1-任務設定-schemataskstask_idtoml)；期望狀態檔 `serving/<task_id>.toml` 的 schema、熱生效、`auto_train` 與一對一的離線測試見 [ML 任務 §9.1](ml-tasks.md#91-期望狀態檔servingtask_idtoml)。尚未落地的部分：

- 目前沒有 `[training]` 的任務設定載入失敗；只能靠釘選上線的規則落地之後，這類任務設定才能載入。
- 離線測試另外檢查：沒有 `[training]` 的 ML 任務必須有 `pinned_model`，且不得 `auto_train = true`。

### 6.8 平台紀錄

六張 append-only 資料表，依 [ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md) 以 migration 加入，連同拒絕修改與刪除的 trigger（`src/shiro_mlops/core/schema_migrations.py` 的 `_reject_row_changes`），已全部落地：工作樹更新紀錄 `worktree_update`、生效紀錄 `activation`、可服務檢查報告 `servability_report`、閘門判定 `gate_verdict`、載入紀錄 `model_load` 與交付紀錄 `model_handoff`，見[資料契約 §3.5–§3.10](data-contracts.md#35-工作樹更新紀錄-worktree_update)；平台模型的推導見 [ML 任務設定 §8.4](ml-tasks.md#84-平台模型與平台訓練)。

### 6.9 核對與生效

reconciler（`serving_reconciler` sensor，每 30 秒）、沒有釘選與釘選交付包的生效條件、解除釘選、拒絕理由的代碼與 smoke check 已落地，見 [ML 任務設定 §9](ml-tasks.md#9-期望狀態與核對tasksserving_statepytasksreconcilerpy) 與 [Dagster 排程](dagster-schedules.md)；API 的輪詢與熱替換、啟動時的可服務檢查、回應的 `model_sha256`、就緒檢查的 `desired_sha` 與 `serving_sha`，以及 smoke check 比對 `serving_sha` 與最新一筆生效紀錄，見 [REST API §2](rest-api.md#2-就緒狀態檢查) 與 [Dagster 排程](dagster-schedules.md)。尚未落地的部分：

| 期望 | 生效條件 |
| :--- | :--- |
| `pinned_model` 在同一個 `task_id` 下生效過（退回） | 成品在存放區且雜湊相符；重新做可服務檢查並通過。不看判定，也不分出處種類。生效紀錄的依據為 `rollback`，引用該 SHA 先前的生效紀錄；平台出處的退回同時讓它重新成為平台模型 |

| 代碼（提議） | 情形 |
| :--- | :--- |
| `reconcile-pin-required` | 只能靠釘選上線的 ML 任務沒有 `pinned_model` |

`reconcile-model-not-stored` 也涵蓋已被清理的平台模型。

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
| §6.3–§6.6 中 `lab/` 呼叫的介面（已落地：§1、§2.1） | 本文件 §1–§5 改寫 |
| §6.3 成品與宣告、三份清單、§6.4 的呼叫端、§6.5 的評分器、§6.7 的任務設定 | [ml-tasks.md](ml-tasks.md) |
| §6.8 的資料表 | [data-contracts.md](data-contracts.md) |
| §6.6 的 sensor、§6.9 的 reconciler、平台模型的清理、訓練與監控排程的變更 | [dagster-schedules.md](dagster-schedules.md) |
| 回應裡固定形狀的 `inputs` 物件 | [rest-api.md](rest-api.md) |
| 止損與合回的步驟（已落地：[GitHub rulesets §2.2](github-rulesets.md#22-止損的短路與合回-dev)、[issue-tracker.md](../agents/issue-tracker.md#branches)、[如何更新地端主機的部署 §7](../how-to/update-host-deployment.md#7-止損直接進-main-的-pr)；預報檢視的跨版相容見[資料契約 §6.3](data-contracts.md#63-跨版相容)） | [github-rulesets.md](github-rulesets.md)、[issue-tracker.md](../agents/issue-tracker.md) |
