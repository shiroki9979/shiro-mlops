# 研究空間（`lab/`）介面與報告契約

> - Created: 2026-11-20
> - Last Updated: 2027-01-01

---

> 依 [ADR-0011](../adr/0011-co-locate-lab-workspace-with-unidirectional-dependency.md)。程式位於 `lab/`，相依方向固定為 `lab` → `shiro_mlops`；操作步驟見 [如何執行一次 lab 研究](../how-to/run-lab-study.md)。

## 1. 凍結資料（`src/shiro_mlops/freeze.py`）

依 [ADR-0018 §2.2–§2.3](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md#22-凍結資料)。凍結資料是同一凍結時刻、與正式 schema 相同的唯讀 SQLite 檔，經平台的 repository 與 runner 讀取，研究與 serving 共用同一套查詢。

**凍結指令**：`uv run python -m shiro_mlops.freeze [--allow-unverified]`。

- **開頭先匯入**：已啟用匯入的 stack（[資料契約 §9.6](data-contracts.md#96-設定與進入點)）先匯入原始回應，再凍結。它經由排程操作共用的 run 開頭匯入（`shiro_mlops.raw_import.run_start`），同一把鎖，連不到時同樣短暫重試；沒有期限，等匯入做完。全量比對依[每日全量比對](dagster-schedules.md#run-開頭的匯入)的規則，日期取開始匯入時的台灣日期，讀的來源是下一項的 `FROZEN_SOURCES`。鏡像寫在主 checkout 的 `DATA_DIR/raw-responses`。匯入只更新擷取資料，不推算逐時負載：剛補進來的區域供需快照，要等下一次 `hourly_actual_load_job` 才反映到 `raw_taipower_load`。
- **未驗證時拒絕**：只看凍結讀的來源（`FROZEN_SOURCES`）：台電區域供需、氣象署觀測與兩種氣象署預報。任一未驗證時以結束碼 1 結束，不寫任何檔案，訊息列出未驗證的來源、各自的狀態與強制用的旗標。全台供需快照與機組發電的狀態不影響凍結。
- **強制凍結**：帶 `--allow-unverified` 時以已提交的資料凍結，清單以 `unverified_sources` 標明，並在 stderr 印出一行警告。以它訓練的模型交付包不得交付（[ML 任務設定 §10.1](ml-tasks.md#101-指令python--m-shiro_mlopshandoff)）。來源都已驗證時，帶不帶旗標結果相同。
- **未啟用匯入**：不匯入、不拒絕，清單不標未驗證。資料庫卻有匯入狀態的列時，表示這個 stack 會匯入，只是執行的目錄沒有它的設定，所以在 stderr 印出一行警告，仍照常凍結。設定取自執行目錄的 `.env`：在連結工作樹執行時，要有和主 checkout 相同的設定。
- **凍結時刻**：執行當下的台灣時間，取到秒；匯入結束之後、讀取交易開始前取得。PostgreSQL 上在一個 `REPEATABLE READ READ ONLY` 交易內讀完所有表，只取 `created_at <= 凍結時刻` 的列（`schema_migration` 全取）。
- **存放**：一律寫進主機主 checkout 的 `DATA_DIR/lab/freezes/`（主 checkout 由 `git rev-parse --git-common-dir` 求得），在連結工作樹執行也一樣：連結工作樹在 PR 合併後會被移除。檔名為 `<凍結時刻>.sqlite`（例：`2026-12-02T10:15:30.sqlite`），清單為同名的 `.json`。
- **不可覆寫**：同一凍結時刻的檔案已存在時拋 `FileExistsError`，原檔與清單不變。先寫同目錄的暫存檔，再以 hard link 放到定位，中斷不會在目標路徑留下殘缺檔。
- **schema**：凍結檔取執行程式的 schema（基線 DDL 加全部遷移）。資料庫記錄的遷移與程式不同時拋 `FreezeSchemaError`，不寫任何檔案；請在與部署版本一致的工作樹執行。`issued_forecast` 與 `issued_forecast_step` 的形狀以清單的 `schema_migrations` 分辨：含 `0016_add_issued_forecast_task_id` 的凍結帶 `task_id`，此前的凍結沒有這一欄，檔案與身分都不改。
- 執行後印出凍結檔路徑與 SHA-256。

**範圍**（`FROZEN_TABLES`，擴充以修改這份清單的 PR 進行）：

| 資料表 | `raw_payload` |
| :--- | :--- |
| `raw_taipower_load`、`raw_cwa_station_observation`、`raw_cwa_township_forecast`、`issued_forecast`、`issued_forecast_step`、`schema_migration` | 無此欄 |
| `raw_cwa_forecast_release` | 以 NULL 表示 |
| `raw_taipower_regional_supply_demand_snapshot` | 保留 |

其餘資料表（`raw_cwa_observation_batch`、台電電力供需與機組快照、匯入帳本、匯入狀態、最近一次匯入的結局與推算記號、`legacy_cwa_weather`、`worktree_update` 等平台紀錄表）在凍結檔中存在但為空。

**清單**（`FreezeManifest`，`read_freeze_manifest(freeze)` 讀取）：

| 鍵 | 內容 |
| :--- | :--- |
| `frozen_at` | 凍結時刻，台灣時間、無時區的 ISO 字串 |
| `git_revision` | 執行凍結的 checkout 的 HEAD |
| `schema_migrations` | 遷移 id，依序 |
| `row_counts` | 每張凍結資料表的列數 |
| `sha256` | 凍結檔的 SHA-256，凍結資料的身分 |
| `excluded_tables` | 不凍結的資料表 |
| `excluded_columns` | 凍結資料表中以 NULL 表示的欄位，`{表: [欄位]}` |
| `unverified_sources` | 選填，只有未驗證的凍結才有：`{來源識別碼: 狀態}`。狀態為 `unreachable`、`inconsistent`，或 `import_failed`（匯入無法執行：缺資料層的 key、資料庫連不上或中途斷線，或讀寫帳本與狀態時資料庫出錯）。沒有這個鍵的清單視為已驗證，包括加入它之前的清單 |

`open_freeze`、回測與其他讀法不看 `unverified_sources`，未驗證的凍結照常可讀。

**讀取**：`open_freeze(freeze) -> TaskRuntime` 先依清單驗證檔案的 SHA-256，不符時拋 `FreezeChecksumError`；再以 SQLite `mode=ro` 開啟，回傳包著同一個 `TimeSeriesRepository` 的 `TaskRuntime`，寫入時拋錯。對同一組 `(as_of, known_by)`，`load_training_data`、`check_task_ready`、`predict_task` 讀凍結資料與讀原庫的結果相等。

**區域供需快照**：`open_freeze_regional_supply_demand(freeze) -> TaipowerRegionalSupplyDemandRepository` 以與 `open_freeze` 相同的驗證與唯讀方式開啟，供 §1.1 推算權重；ML 任務不讀區域供需快照，所以它不在 `TaskRuntime` 裡。

**研究的讀法**：研究以 `open_freeze` 取得 runtime，再以 `load_training_data(task, runtime, as_of=訓練截止)` 取得訓練資料；訓練截止通常取清單的 `frozen_at`。訓練資料照平台規則：負載與觀測天氣取最終值，任務設定 `training.policies.max_training_hours` 時只含訓練窗內的歷史。研究需要更長的歷史時，以 `replace_training` 移除上限後再讀，報告須註明。

**代表點與權重是讀取時的研究變數**：同一份凍結資料保存各代表點自己的觀測與預報，候選天氣以 `replace_training(task, weather=build_weather_spec(...))` 換掉任務的代表點與權重後再讀，不必另凍一份資料。`lab.origins` 的 `--reference-points`／`--weights` 走同一條路（`with_weather`），驗證規則與任務設定相同；三點加權只在各點同一整點皆有觀測時才有值，候選的訓練列數可能少於基線（`training_row_count`）。

**邊界**：`lab/`（`lab/tests/` 除外，它要建立被凍結的來源資料庫）只能經由 `open_freeze` 與 `open_freeze_regional_supply_demand` 讀資料，不得 import 或建構 `TimeSeriesRepository`、建立 engine，或讀取資料庫連線設定；由 `scripts/check_conventions.py lab-data-access` 在 CI 檢查。

### 1.1 代表點權重（`lab/regional_weights.py`）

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
| 負載起點 | 由 serving 的 [`ServingAnchor`](ml-tasks.md#預報時刻與負載起點servinganchor) 取得：`known_by=T` 下最新已知的小時（知悉時間），落後 T 超過 `stale_anchor_max_lag_hours` 即拒絕 | 同左 |
| lookback 負載 | 由 `ServingAnchor` 讀取 `known_by=T` 下已知的小時 | 同左 |
| 天氣 | 照 serving 規則：經 `ServingAnchor.prepare` 以預報版本、預報版本回退與降級解析 | 目標時段的觀測天氣，以正式的觀測氣象對齊規則（2 小時內向後對齊）填入後交給預測輸入關卡 |
| 提前時數 | 從 T 起算：提前 k 小時的目標為 `floor(T) + k`（`target_hours(T, horizon_hours)`），不足一小時算一小時，與預報實績相同 | 同左 |
| 用途 | 研究報告的回測結果、評估閘門 | 只作診斷，報告須標明模式 |

- **起點**：`origins` 須為每小時第 15 分的整分時刻，否則拋 `ValueError`；正規化後不得重複，重複時拋 `ValueError`：重複的起點會在每項指標重複計入，`predictions` 卻只保留一筆。
- **訓練**：每個起點訓練一次，負載與觀測天氣截斷為 `datetime <= 負載起點`，取 `data` 的最終值（ADR-0018 §2.1），`validation_start = 負載起點 + 1h`（驗證集為空）。
- **預報**：輸入需求由任務設定推出（`task_serving_inputs(task)`，[ML 任務設定 §6.2](ml-tasks.md#62-寫入與讀取)），時數為負載起點到最後一個目標小時（`ServingAnchor.hours_through`）。標準模式在起點檢查時以 `ServingAnchor.prepare` 準備輸入，知悉時間篩選、負載起點規則、預測輸入關卡與天氣解析都不經回測改寫；訓練後以 `platform_artifact` 宣告模型，再以 `predict_prepared` 直接用同一份輸入預測，不讀第二次，模型宣告的輸入與準備好的不同時拋 `ValueError`。負載起點落後 T 時，負載起點與 T 之間的小時同樣遞迴預報，但不計分。「氣象已知」模式以 `ServingAnchor.load_history` 的 lookback 負載與觀測天氣經 `admit_prediction_inputs`（[ML 任務設定 §2](ml-tasks.md#2-任務類型介面task_types)）建構 `PredictionData`。標準模式只接受讀預報天氣的任務類型，其餘拋 `ValueError`。
- **到得了的提前時數與 serving、閘門的差異**：serving 從負載起點起最多預測 168 小時，負載起點每落後 T 一小時，到得了的最後一個提前時數就少一（`ServingAnchor.last_lead_hour`），評估閘門只評到那裡（[ML 任務設定 §8](ml-tasks.md#8-評估閘門ml_tasksgatepy)）。回測不截斷也不拒絕：`horizon_hours` 的每個提前時數都預測並計分。例如負載起點落後 1 小時，`horizon_hours=168` 的回測從負載起點預測 169 小時，提前 168 小時是 serving 與閘門都到不了的。接近 168 小時的回測因此可能包含閘門不計的提前時數。
- **目標**：實際負載取 `data` 的最終值，事後推算的小時同樣有效。
- **起點有效性**：依序檢查，任一不合格拋 `OriginRejectedError`（`ValueError` 子類別，`check` 屬性為條件名稱）並指出起點與條件；預測輸入關卡與 runner 的拒絕以 `raise ... from error` 包裝，原例外保留於 `__cause__`：
  1. `forecast storage`（只限標準模式）：T 之前已有氣象署預報版本入庫（`CWAWeatherStore.first_forecast_known_at()`）。標準模式可用的起點因此限於預報開始入庫之後。
  2. `load anchor`：`known_by=T` 下有負載小時，且未落後 T 超過 `stale_anchor_max_lag_hours`。由 `ServingAnchor.resolve` 判定，訊息在起點與條件之後接上它的原因，`__cause__` 為 `MissingLoadHistoryError` 或 `StaleLoadAnchorError`。
  3. `minimum history`：`datetime <= 負載起點` 的有效負載小時數達 `min_history_hours`（預設取任務設定 `training.policies.min_training_hours`）。
  4. `lookback load completeness`：任務類型 `history_coverage` 要求的 lookback 負載完整；訊息附 lookback 內第一個缺負載的小時（`first missing: ...`）。由預測輸入關卡判定；一個缺值小時會讓多少起點不合格，見 [ML 任務設定 §2 的負載缺口的影響時間](ml-tasks.md#負載缺口的影響時間)。
  5. `horizon weather completeness`：標準模式為 serving 的天氣解析連降級都無法補上的值；「氣象已知」模式為對齊後仍缺值的觀測天氣。由預測輸入關卡判定，訊息指出第一個缺值的目標小時。
  6. `horizon load completeness`：目標小時的實際負載有值。由回測判定。

`BacktestReport` 欄位：

| 欄位 | 說明 |
| :--- | :--- |
| `overall_mape` | 輸出契約 `load_curve` 的評分器（[ML 任務設定 §5](ml-tasks.md#5-輸出契約contractsoutput_contractspy)）：提前時數 `1..horizon_hours` 各自的 MAPE 等權平均；每個起點都預測全部提前時數，所以等於所有起點、所有提前時數合併的 MAPE |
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
| `screen_origins(task, data, horizon_hours, *, runtime, mode=BacktestMode.STANDARD, min_history_hours=None)` | 以上述起點有效性條件逐一檢查凍結資料內每個發布時刻（第一個負載小時起，到最後一個目標小時仍有負載為止，每小時第 15 分），回傳 `OriginScreening`：`eligible` 為 `rolling_origin_backtest` 會接受的全部起點，`rejected` 為其餘起點的 `RejectedOrigin(origin, check, reason)`，`check` 為第一個不合格的條件。標準模式同樣以 `ServingAnchor.prepare` 走完 serving 的讀取與關卡；輸入需求取自任務設定，盤點不訓練任何模型 |
| `eligible_origins(task, data, horizon_hours, *, runtime, mode=..., min_history_hours=None)` | `screen_origins(...).eligible` |
| `origin_runs(origins)` | 將排序後的起點分組為相隔一小時的連續區間 `(first, last)` |
| `split_search_and_eval_origins(eligible, *, horizon_hours, eval_calendar_days, hour_step)` | 只取小時為 `hour_step` 倍數的起點；最後 `eval_calendar_days` 個日曆日為評估起點，搜尋起點為 `<= 第一個評估起點 - horizon_hours` 者，並以 `verify_non_overlapping_target_windows` 驗證；沒有可用的評估或搜尋起點，或 `hour_step` 不在 1–24、`eval_calendar_days`、`horizon_hours` 小於 1 時拋 `ValueError` |
| `training_row_count(task, data, origin)` | 遞迴回歸任務以 `origin` 以前的歷史訓練的列數（缺任一 lag 或天氣的列已剔除），用於揭露加權天氣嚴格缺值的訓練列損失 |

CLI：`uv run --package lab python -m lab.origins <task_id> --freeze <凍結檔> [--mode standard|weather_known] [--reference-points ... --weights ...] [--horizon-hours 24] [--eval-days 7] [--hour-step 6] [--explain]`，以清單的 `frozen_at` 為訓練截止讀取訓練資料，輸出凍結檔、訓練截止、回測模式、合格起點數、日曆日數、連續區間、建議的搜尋／評估切分，以及評估起點是否涵蓋 `--eval-days` 個日曆日（`sufficient: yes|no`）。`--explain` 另將被拒絕的起點依連續起點與 `check` 分組，每組輸出 `rejected: <first> .. <last> (<n> h): <check>` 與該組最後一個起點的拒絕原因（`latest reason:`）。

`candidate.beats(baseline)`：起點清單、視界與回測模式相同時，`overall_mape` 嚴格較低即為贏；任一不同時拋 `ValueError`。研究報告的回測結果以標準模式為準；「氣象已知」模式的數字是觀測天氣下的條件式數字，不代表正式 serving 誤差，也不是其上界或下界，只作診斷。

### 2.1 交付包（`lab/handoff.py`）

依 [ADR-0019 §2.2、§2.7](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md) 與 [ADR-0020 §2.1](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md)。研究在凍結資料上訓練、寫出交付包，交付前自己先做預檢與預覽閘門；交付包的提交、正式檢查與閘門見 [ML 任務設定 §10](ml-tasks.md#10-交付handoffpyml_taskshandoff_evaluationpy)。

| 介面 | 行為 |
| :--- | :--- |
| `train_handoff(task, freeze, directory, *, study_directory, hold_out_gate_window=True, checkout=None) -> DeclaredModel` | 以 `open_freeze(freeze)` 與清單的 `frozen_at` 呼叫 `load_training_data`，以 `fit_task` 訓練 `task` 的配方，再以 `write_handoff_artifact` 寫進 `directory`。代表點與權重取自 `task` 的 `[training.weather]`（`with_weather` 或 `replace_training` 換過的配方照樣適用）。研究出處記下清單的 `sha256` 與 `frozen_at`、`checkout`（預設為目前目錄的工作樹）的 `HEAD`，以及 `study_directory`（`lab/<YYYY-MM-DD>-<topic>`）。工作樹有未提交變更時拋 `UncommittedChangesError`，不寫任何檔案 |
| `precheck(directory, task) -> ServabilityReport` | `check_servability`（[ML 任務設定 §7](ml-tasks.md#7-可服務檢查ml_tasksservabilitypy)），不判 `servability-source-revision-not-on-dev`：研究主題的 PR 合併前，`source_revision` 本來就不在 `dev` 上。預檢通過不代表正式檢查通過；只有平台的結果算數 |
| `preview_gate(task, candidate, freeze, *, opponent=None) -> GateEvaluation` | 以凍結資料的 runtime、`as_of = frozen_at`，對 `candidate` 目錄的交付包執行平台的 `evaluate_gate`（[ML 任務設定 §8](ml-tasks.md#8-評估閘門ml_tasksgatepy)），以交付包的規則判定：嚴格較好才通過，不套用 `[gate] tolerance`。`opponent=None` 為輸出契約的 naive 基準。不寫任何紀錄；預覽不算判定 |
| `stored_contender(task, sha256, *, roots=None) -> Contender` | 主機存放的模型：依序在 `roots`（預設 `host_model_roots()`：主 checkout 的 `DATA_DIR/models` 與 `DATA_DIR/handoffs`）找 `<root>/<task_id>/<sha256>/`，以 `load_model_with_sha256` 先比對雜湊再唯讀載入，不複製；都沒有時拋 `ModelNotStoredError`。現役模型的 SHA-256 以 `python -m shiro_mlops.handoff serving <task_id>` 查出，已提交的交付包以 `handoff status` 查出 |
| `package_contender(directory) -> Contender` | 尚未提交的另一份交付包，以目錄的 SHA-256 命名 |

- **保留評估窗**：`hold_out_gate_window=True`（預設）與平台訓練相同，最後 `VALIDATION_WINDOW`（14 天）的負載不參與擬合，訓練截止為最後一個負載小時往前 14 天；交付後評估窗內已有實際負載，閘門當下就能判定。`False` 時擬合到最後一個負載小時，閘門要等凍結之後累積 14 天的新負載。研究報告須寫明所選。
- **預覽與正式閘門相同**：同一份資料、同一組對手下，預覽與平台閘門算出相同的核心指標。正式閘門的 `as_of` 是評估 run 的時刻、對手是當時的現役模型，所以兩者的評估窗與結果可以不同。
- **邊界**：`lab/`（`lab/tests/` 除外）只能經 `src/` 的寫入函式（`write_handoff_artifact`）產生成品，不得 import `shiro_mlops.contracts.declaration`、使用 `declaration.json` 或 `DECLARATION_FILE`、呼叫 `save_model`、`store_directory` 或任何 `.save(...)` 方法；由 `scripts/check_conventions.py lab-artifact-writes` 在 CI 檢查。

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
