# ML 任務設定與任務類型介面

> - Created: 2026-11-20
> - Last Updated: 2027-01-01

---

> 依 [ADR-0009](../adr/0009-decouple-ml-tasks-via-task-config-and-task-types.md)、[ADR-0010](../adr/0010-persist-models-in-native-non-executable-formats.md) 與 [ADR-0019](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md)。契約在 `src/shiro_mlops/contracts/`，任務類型在 `src/shiro_mlops/task_types/`，其餘 ML 任務流程在 `src/shiro_mlops/ml_tasks/`；任務設定在 repo 根目錄的 `tasks/`，不隨映像發布。

## 套件分層

平台程式分成三層，相依只往契約走，由 `tests/unit/test_task_type_import_boundary.py` 掃描直接 import 強制。規則只管 `src/`；`lab/` 與 `tests/` 仍可直接 import 特定任務類型。

| 層 | 套件 | 內容 |
| :--- | :--- | :--- |
| 契約 | `contracts/` | 宣告、輸入目錄、輸出契約、`TaskType` 介面與它的資料型別、特徵詞彙 |
| 任務類型 | `task_types/` | 三個任務類型、共用的 LightGBM helper 與 registry |
| ML 任務流程 | `ml_tasks/` | 任務設定、已部署任務、runner、評估閘門、模型版本與存放、可服務檢查、reconciler、監控、保留等 |

特徵轉換（`features/transformers.py`）與評估函式（`models/evaluator.py`）留在原處，不屬於任何一層；任務類型可以 import 它們。

三條規則：

1. `contracts` 不 import `task_types` 或 `ml_tasks`。
2. `task_types` 只 import `contracts`、特徵轉換、評估函式，以及 `core` 的常數與時間工具。任務類型不 import 資料層、SQLAlchemy、Dagster、Feast。
3. 除了 registry，`src/` 沒有模組 import 特定任務類型的模組。

列名的例外只有兩處：registry import 三個任務類型；輸入目錄 import 氣象代表點目錄（資料層）。輸出契約仍不得 import 資料層。

## 1. 任務設定 Schema（`tasks/<task_id>.toml`）

任務設定放在 repo 根目錄的 `tasks/`，位置由設定項 `REPO_ROOT` 決定（預設為相對路徑 `.`，即從 repo 根目錄執行；compose 設為 `/workspace`）。API 與 Dagster 的映像只裝正式相依，執行的是掛載的工作樹（§1.1），所以沿用已註冊的任務類型新增 ML 任務時不必改 `src/`、不必重建映像，步驟見[如何新增 ML 任務](../how-to/add-ml-task.md)。

以標準函式庫 `tomllib` 讀取，兩階段 Pydantic 驗證：先驗證共通欄位與 `[training]` 的共通欄位，再以 `[training].task_type` 的 `params_model` 驗證 `[training.params]`、輸出契約（§5）的 `health_model` 驗證 `[health]`；任務類型不能產出任務設定指名的輸出契約時拒絕。Dagster code location 載入與 API 啟動時即載入全部任務設定；任何錯誤皆拋出 `TaskDefinitionError(path, detail)`，`detail` 指出欄位路徑（如 `stale_anchor_max_lag_hours`、`training.params.rolling_windows`）。未知欄位一律拒絕。任務集合不熱載入：任一份任務設定無效，API 與 Dagster 都啟動失敗；設定的變更在重啟 API、重新載入 Dagster 的 code location 之後生效。

| 欄位 | 型別 | 規則 |
| :--- | :--- | :--- |
| `task_id` | string | 小寫英數與底線；必須等於檔名（不含 `.toml`），不支援改名 |
| `subject` | string | 預測對象識別碼，例如 `nationwide` |
| `target` | `"hourly_actual_load"` | 目標序列來源；目前只有全台逐時實際負載（`raw_taipower_load`，`source = 'regional_snapshot_sum'`） |
| `output_contract` | string | 必須為已定義的輸出契約（§5），且 `training.task_type` 的 `output_contracts` 包含它；ML 任務的身分，不隨模型更換 |
| `stale_anchor_max_lag_hours` | 正整數 | 負載起點過舊門檻（[REST API §2](rest-api.md#2-就緒狀態檢查)）。這是 serving 的規則，所以在頂層，不在 `[training]` |
| `schedule.monitoring` | cron string | 監控排程（`Asia/Taipei`，[Dagster 排程](dagster-schedules.md)）；五個欄位，只接受數字、`*`、範圍、步進與逗號清單，超出欄位範圍即拒絕 |
| `health` | table | 依輸出契約的 `health_model` 驗證（§5）；健康判定門檻的唯一來源，判定規則屬於輸出契約 |
| `gate.tolerance` | 0 ≤ x < 1，選填 | 評估閘門（§8）給平台訓練結果的相對容忍幅度，預設 `0.05`；省略 `[gate]` 即用預設值 |
| `training` | table，選填 | 平台訓練的欄位，見下表。沒有這張表的 ML 任務是只能靠釘選上線的任務：不產生 `{task_id}__features`、`{task_id}__model` 與訓練排程，監控排程照常產生；沒有平台模型，只能由釘選的模型服務；它的期望狀態檔必須有 `pinned_model`，且不得 `auto_train = true`（§9.1）。API 回報的任務類型取自載入的成品宣告 |
| `downstream` | table，選填 | 這個 ML 任務加入哪些平台紀錄，見下表。省略整張表時各欄位皆為預設值 |

`[downstream]`：

| 欄位 | 型別 | 規則 |
| :--- | :--- | :--- |
| `downstream.issued_forecast` | 布林，選填 | 這個 ML 任務加入已發布預報，預設 `false`。只有 `output_contract` 為 `load_curve` 的任務可以設為 `true`；其他契約設為 `true` 時驗證失敗，並指出契約不符。加入的任務由任務資產工廠產生 `{task_id}__issued_forecast`、`{task_id}__issued_forecast_job`、`{task_id}__issued_forecast_schedule`，以及 `{task_id}__forecast_track_record`、`{task_id}__forecast_track_record_job` 與 `{task_id}__forecast_track_record_schedule`（[Dagster 排程](dagster-schedules.md)） |
| `downstream.forecast_view` | 布林，選填 | 預報檢視呈現這個 ML 任務，預設 `false`。設為 `true` 時必須同時 `issued_forecast = true`，否則驗證失敗。所有任務設定中最多一個可為 `true`；兩份以上時載入失敗並列出衝突的任務，API 與 Dagster 都啟動失敗。離線測試檢查 repo 內的設定檔符合這條規則。沒有任何任務指名時，預報檢視的匯出不註冊、不執行（[Dagster 排程](dagster-schedules.md)第 8 項） |

`[training]`：

| 欄位 | 型別 | 規則 |
| :--- | :--- | :--- |
| `training.task_type` | string | 必須為已註冊的任務類型（§2），且能產出 `output_contract` |
| `training.schedule` | cron string | 訓練排程（`Asia/Taipei`，[Dagster 排程](dagster-schedules.md)）；規則同 `schedule.monitoring` |
| `training.weather.reference_points` | list[string] | 必須引用 CWA 擷取目錄中的 alias，不得重複 |
| `training.weather.weights` | list[float] | 與 `reference_points` 一一對應的權重，每個大於 0、總和為 1（容許 `1e-6` 浮點誤差）；只有一個代表點時可省略（權重為 1），多個代表點時必填 |
| `training.weather.fields` | list[`temperature` \| `relative_humidity`] | 訓練觀測與預報皆提供的氣象欄位，不得重複；可只列其中一個 |
| `training.policies.min_training_hours` | 正整數 | 最低累積門檻（[Dagster 排程](dagster-schedules.md)的「最低累積」） |
| `training.policies.max_training_hours` | 正整數，選填 | 訓練窗上限：訓練只讀取 `as_of` 所在整點往前這麼多小時的目標序列（以時間長度計，窗內缺漏的小時不補讀更早的資料）；不得小於 `min_training_hours`。省略時讀取全部歷史 |
| `training.params` | table | 依任務類型驗證；為特徵配方與模型超參數的唯一來源 |

驗證窗固定為最後 14 天（`runner.VALIDATION_WINDOW`），與評估閘門的評估窗一致，不可設定，`training.policies` 沒有調整驗證窗的欄位。最低累積須足以在 14 天驗證窗之前留下擬合列。

`recursive_regression` 的 `[training.params]`：`lags`（正整數 list，至少一個）、`rolling_windows`（正整數 list，至少一個）、`day_off`（布林，預設 `false`；開啟時加入以各小時日期判定的 `is_day_off`）、`[training.params.model]` 的 `n_estimators`（正整數）、`learning_rate`（正數）、`num_leaves`（≥ 2）；objective、metric 與 random seed 由任務類型固定。

`direct_classification` 的 `[training.params]`：`lags`、`rolling_windows`（規則同上，但皆相對於錨點）、`day_off`（布林，預設 `false`；開啟時加入以目標小時日期判定的 `is_day_off`）、`alert_probability`（0 < x < 1，必填；預警機率門檻，平台訓練時寫入宣告的 `task_type_params`）、`[training.params.model]`（同上）；objective（`binary`）與 random seed 由任務類型固定。高負載門檻是輸出契約的標籤定義（§5），不是 `[training.params]`。

`unsupervised_reconstruction` 的 `[training.params]`：`window_hours`（整數 ≥ 6，時間窗長度）、`threshold_quantile`（0 < x < 1，判定門檻取驗證期校準日重建誤差的分位數；平台訓練時寫入宣告的 `task_type_params`）、`[training.params.model]` 的 `hidden_layer_sizes`（一至三個正整數，淺層）、`alpha`（≥ 0）、`learning_rate_init`（正數）、`max_iter`（正整數）；激活函數（隱藏層 `relu`、輸出層 `identity`）、solver `adam` 與 random seed 由任務類型固定。

動態視界預報任務設定 `tasks/dynamic_horizon_forecast.toml`：`output_contract = "load_curve"`、`subject = "nationwide"`、`stale_anchor_max_lag_hours = 3`、`schedule.monitoring = "0 * * * *"`、`[gate]` `tolerance = 0.05`、`[health]` `max_mape = 10.0`、`[downstream]` `issued_forecast = true`、`forecast_view = true`；`[training]` `task_type = "recursive_regression"`、`schedule = "0 0 * * *"`、氣象代表點 `Taipei`、`min_training_hours = 672`、`lags = [1, 2, 24, 48, 168]`、`rolling_windows = [6, 24]`、LightGBM `n_estimators = 100`、`learning_rate = 0.05`、`num_leaves = 31`。

高負載預警任務設定 `tasks/high_load_alert.toml`：`output_contract = "high_load_alert"`、`subject = "nationwide"`、`stale_anchor_max_lag_hours = 3`、`schedule.monitoring = "5 * * * *"`、`[gate]` `tolerance = 0.05`、`[health]` `min_precision = 0.5`、`min_recall = 0.5`、`min_f1 = 0.5`；`[training]` `task_type = "direct_classification"`、`schedule = "30 0 * * *"`、氣象代表點 `Taipei`、`min_training_hours = 1344`、`max_training_hours = 9432`、`lags = [1, 2, 24, 168]`、`rolling_windows = [6, 24]`、`alert_probability = 0.5`、LightGBM `n_estimators = 200`、`learning_rate = 0.05`、`num_leaves = 31`。每一筆訓練標籤之前都需要輸出契約的完整 28 日門檻窗（672 小時），再加上 672 小時的訓練列，故最低累積為 1344 小時。每個錨點展開 168 列，訓練列隨歷史成長，因此訓練窗上限為 393 日（9432 小時）：365 日的標籤，加上第一個標籤之前的 28 日門檻窗，讓一年中每個季節的尖峰都在訓練標籤內。動態視界預報與用電型態異常偵測每小時只產生一列或一個時間窗，不設上限。

用電型態異常偵測任務設定 `tasks/load_pattern_anomaly.toml`：`output_contract = "anomaly_flag"`、`subject = "nationwide"`、`stale_anchor_max_lag_hours = 3`、`schedule.monitoring = "0 * * * *"`、`[gate]` `tolerance = 0.05`、`[health]` `min_recall = 0.8`、`max_false_positive_rate = 0.05`；`[training]` `task_type = "unsupervised_reconstruction"`、`schedule = "0 1 * * *"`、氣象代表點 `Taipei`（`temperature`、`relative_humidity`）、`min_training_hours = 672`、`window_hours = 24`、`threshold_quantile = 0.99`、`hidden_layer_sizes = [32, 8, 32]`、`alpha = 0.0001`、`learning_rate_init = 0.001`、`max_iter = 500`。

每份任務設定都有一份同名的期望狀態檔 `serving/<task_id>.toml`（§9.1）；離線測試檢查 `tasks/` 與 `serving/` 的 `task_id` 一對一。下架以同一個 PR 刪除這兩份檔案（§9.4）。

### 1.1 映像只提供相依

API 與 Dagster 的映像只安裝根專案的正式相依，不含 `src/`；容器以 `PYTHONPATH=/workspace/src` 執行掛載的工作樹。映像建置時寫入 `uv export --frozen --no-dev --no-emit-workspace --package shiro-mlops --no-header` 輸出的 SHA-256（`IMAGE_DEPENDENCIES_SHA256_FILE` 指向的檔案）。API 啟動與 Dagster 載入 code location 時以工作樹重算，不一致就啟動失敗並要求重建映像；`make smoke-check` 先做同樣的檢查，不一致時只回報這一項 `FAIL`。dev extras 與 `lab/` 的相依不在匯出內，變動不會擋下啟動。不在映像內執行（沒有這個設定項）時不檢查。程式在 `src/shiro_mlops/core/image_dependencies.py`。

新任務類型需要的套件加進根 `pyproject.toml` 的正式相依與 `uv.lock`；相依雜湊因此改變，主機更新指令（`make host-update`）重建映像。API 與 Dagster 共用同一份相依，因為兩邊都要載入同一批成品。

## 2. 任務類型介面（`task_types/`）

任務類型為純計算 adapter，不接觸 repository；介面與資料型別在 `contracts/task_type.py`，以 `task_types/__init__.py` 的明確 registry（`TASK_TYPES`、`get_task_type(name)`）依名稱對應。這個 registry 只把任務類型名稱對應到程式，與 MLflow Model Registry 無關，不記錄模型版本。

任務類型與 MLflow 的 flavor 只部分對應：flavor 只規定模型的保存與載入慣例，任務類型另承載特徵與標籤建構、估計器、訓練、評估指標、推論與輸出（[ADR-0009](../adr/0009-decouple-ml-tasks-via-task-config-and-task-types.md)）。

- `name`、`params_model`：registry 名稱與 `[training.params]` 的 Pydantic model。
- `output_contracts`：任務類型能產出的輸出契約名稱（§5）；`TaskModel.predict` 的輸出欄位即契約 item 的欄位。回應的 item 型別由輸出契約建立，不由任務類型提供（[REST API §4](rest-api.md#4-通用任務推論)）。
- `requirements(params) -> InputRequirements(weather, lookback_hours, history_coverage)`：預測時使用預報（`FORECAST`）或觀測（`OBSERVED`）天氣，以及 runner 有界讀取歷史所需的小時數。`history_coverage`（必填、無預設值，型別為 `HistoryCoverage(window_hours, min_valid_hours) | None`；漏寫時建構 `InputRequirements` 即拋出 `TypeError`，不會靜默跳過檢查）要求錨點往前 `window_hours`（`(anchor - window_hours, anchor]`）內至少 `min_valid_hours` 個有實際負載的小時（`HistoryCoverage.complete(window_hours)` 表示每小時都要有）；不足時預測輸入關卡拋出 `InsufficientLoadHistoryError`，`/tasks/{task_id}/ready` 與 predict 皆回 503，任務類型不會收到歷史不足的 `PredictionData`（見下方預測輸入關卡）。明寫 `history_coverage=None` 表示刻意不檢查負載 lookback 完整性，任務類型須在旁以註解說明原因（例如容許缺口、自行跳過受影響的時間窗）。
- `train(params, data: TrainingData) -> Trained(model, metrics)`：負責特徵、標籤、fit 與評估；`metrics` 是診斷，輸出契約的健康判定依名稱讀取（§5）。`TrainingData` 含 `load`（`datetime`、`subject`、`load_mw`）、`weather`（`datetime` 與 `training.weather.fields`，一律為觀測天氣）與 `validation_start`；target 時間 `>= validation_start` 者為驗證列，任務類型不得自行切分。
- `load(directory, declaration) -> TaskModel`：每個已註冊的任務類型都寫出成品格式（§6），推論端的行為完全由宣告決定；另提供 `feature_kinds`（能解譯的特徵種類）、`task_type_params_model`（宣告 `task_type_params` 的 schema）與 `serving_requirements(declaration) -> InputRequirements`（由宣告的特徵配方與最大時程推出 lookback 與 `history_coverage`），其模型提供 `recipe() -> ModelRecipe`（任務類型、特徵配方、天氣模式與欄位、日曆、任務類型參數）供寫入函式組成宣告。`requirements(params)` 只用於平台訓練與研究空間試驗 `[training.params]` 的配方。載入時原生檔的特徵須恰為宣告配方推出的欄位（LightGBM 依 Booster 的特徵名稱、AutoEncoder 依 `model.npz` 的 `feature_names` 與其順序），否則拋 `ValueError` 並列出兩邊的欄位；配方或天氣欄位的清單順序只在決定輸入列排列時有意義（`unsupervised_reconstruction`）。`TaskModel.predict(data: PredictionData) -> DataFrame`、`TaskModel.save(directory)`。`PredictionData` 含 `anchor`、`load_history`、`weather`、`horizon_hours`，一律經預測輸入關卡交付：負載 lookback 完整性（依 `history_coverage`）與 `FORECAST` 任務目標時段的天氣欄位完整由關卡保證；負載起點新鮮則是 serving 的 runner 依請求時刻挑選起點時的規則，不在關卡內（滾動起點回測的起點由研究指定）。任務類型不得以常數補值；`load_history` 只含 `(anchor - lookback_hours, anchor]` 的列。`FORECAST` 任務的 `weather` 為錨點之後的預報（或降級來源）；`OBSERVED` 任務的 `weather` 為 `[anchor - lookback_hours, anchor]` 內的測站觀測，`horizon_hours` 表示評分最近幾個結束小時（[REST API §4](rest-api.md#4-通用任務推論)），`None` 表示評分 `load_history` 內所有完整時間窗。

已註冊任務類型：

- `recursive_regression`：LightGBM 單步模型遞迴展開（ADR-0003 僅適用此類型）；成品為 `declaration.json` 與 `model.txt`。特徵種類 `calendar`、`load_lag`、`load_rolling` 必填，`day_off`、`weather` 選填；任務類型參數為空物件；天氣模式只接受 `forecast`；載入時 Booster 的特徵名稱須恰為配方推出的欄位，否則拒絕。`lookback_hours = max(load_lag.hours, load_rolling.windows)`（平台訓練時即 `max(lags, rolling_windows)`）；輸入需求宣告 `history_coverage = HistoryCoverage.complete(lookback_hours)`，負載起點往前 lookback 內缺任一小時的實際負載時由預測輸入關卡回報不可用（503），不以缺值推演 lag 或滾動窗，與滾動起點回測的起點有效性第 4 項相同（[研究空間 §2](lab.md#2-滾動起點回測labbacktestpy)）；負載缺口因此同樣使已發布預報留下缺口，而且在缺口結束後再持續 `lookback_hours - 1` 個負載起點（[負載缺口的影響時間](#負載缺口的影響時間)）；產出負載曲線契約，預測輸出 `datetime`、`predicted_load_mw`；評估為驗證列上的 one-step-ahead MAPE／RMSE／MAE；驗證列為空時不回報任何指標（不得以 `0.0` 佔位），負載曲線的健康判定因缺少 `mape` 而為 `WARNING`。
- `direct_classification`：直接策略二元分類，產出高負載預警契約；成品為 `declaration.json` 與 `model.txt`。特徵種類 `calendar`、`anchor_load`、`anchor_load_lag`、`anchor_load_rolling`、`anchor_high_load_threshold`、`lead_hours` 必填，`day_off`、`weather` 選填；任務類型參數 `{"alert_probability"}`（0 < x < 1，預警機率門檻，改它不必重訓）；天氣模式只接受 `forecast`；可預測的最長領先時數取宣告的 `max_horizon_hours`。每個錨點（有實際負載的小時）與領先時數 `k = 1..168` 組成一列：特徵為錨點當下已知的 `anchor_load_mw`、`load_mw_lag_{L}`（錨點前 `L` 小時的負載）、`load_mw_rolling_mean_{W}`／`load_mw_rolling_std_{W}`（含錨點的前 `W` 小時）與 `threshold_mw`，目標小時的日曆特徵與天氣，以及 `lead_hours = k`；單一 `LGBMClassifier` 涵蓋整個視界，不串接任何預報輸出。高負載門檻 `threshold_mw` 為輸出契約的標籤定義（§5）：區間 `(anchor - 28 日, anchor]` 內全台逐時實際負載的 P90（線性內插），只使用錨點當下已知的資料；門檻窗內缺少任一小時的實際負載（28 日須完整 672 小時）時，該錨點不產生門檻與訓練列。`requirements()` 以同一規則宣告 `history_coverage = HistoryCoverage.complete(672)`，預測時歷史不足由預測輸入關卡回報不可用（503），一個缺值小時的影響約 28 日（[負載缺口的影響時間](#負載缺口的影響時間)）。標籤為目標小時實際負載 `>` 錨點門檻；觀測天氣缺漏的目標小時直接捨棄。特徵欄以 float32 保存（訓練與預測相同），目標負載與標籤比較使用 float64，預測輸出的 `threshold_mw` 亦為 float64 值。訓練標籤只有單一類別時拒絕訓練。`lookback_hours = 672 + max(lags, rolling_windows)`。預測輸出與天氣列逐列對齊（每個預報小時一列、順序相同）：`datetime`、`is_high_load`（`probability >= alert_probability`）、`probability`、`threshold_mw`；目標小時超出領先 1–`max_horizon_hours` 小時時拋出錯誤。評估為驗證列（目標小時 `>= validation_start`）上以 `alert_probability` 為界的 precision／recall／F1；驗證列為空時不回報任何指標，高負載預警的健康判定因缺少指標而為 `WARNING`。
- `unsupervised_reconstruction`：淺層 MLP AutoEncoder（sklearn `MLPRegressor`，以輸入重建輸入）對滑動窗評分，偵測用電型態異常，產出異常旗標契約；訓練不需標籤。成品為 `declaration.json` 與 `model.npz`。特徵種類 `load_window`（`hours` 即 `window_hours`）、`weekend_window`、`window_end_cycle` 必填，`weather_window` 選填（其 `fields` 的順序即輸入列中天氣的排列）；任務類型參數 `{"threshold_quantile"}`（0 < x < 1；`model.npz` 保存校準窗的重建誤差，載入時以此分位數算出門檻，改它不必重訓）；天氣模式只接受 `observed`；`lookback_hours = window_hours + max_horizon_hours`。
  - **輸入**：`requirements()` 為 `OBSERVED` 天氣，`lookback_hours = window_hours + 168`，足以為最多 168 個結束小時各組一個完整時間窗；明寫 `history_coverage = None`，負載缺小時不使任務不可用，只跳過有缺口的時間窗。每個時間窗為結束小時（含）往前 `window_hours` 個連續小時：逐時全台實際負載、逐時 `training.weather.fields` 測站觀測、逐時週末旗標，加上結束小時的 hour-of-day 與 day-of-week sin/cos 編碼。觀測天氣最多向前補兩小時；負載缺小時或天氣缺口更長的時間窗不訓練也不評分。各特徵以訓練窗的平均與標準差標準化（訓練窗內為常數的特徵以 1 代替標準差；以最大值等於最小值判定，不以標準差是否為 0 判定，因為重複的浮點數其標準差只是接近 0 的捨入誤差）。
  - **分數與門檻**：`anomaly_score` 為時間窗負載部分（標準化後）的平均平方重建誤差；天氣與日曆只作為判斷條件，不計入分數。結束小時 `>= validation_start` 的時間窗為驗證窗，其餘為訓練窗。驗證窗依結束小時的日曆日由第一個驗證日起交錯分組：第 1、3、5… 個驗證日為校準日，第 2、4、6… 個為保留日；門檻為校準窗重建誤差的 `threshold_quantile` 分位數，`is_anomaly = anomaly_score > threshold`。以整日交錯而非前後對切，使驗證期短於一週時兩組仍分布於相同的平日與週末。沒有訓練窗或校準窗時無法設定門檻，拒絕訓練（`ValueError`）；驗證窗只落在單一日曆日（保留組為空）時只回報 `threshold` 與窗數，異常旗標的健康判定因缺少 `recall`／`false_positive_rate` 而為 `WARNING`。
  - **評估（寫入 MLflow）**：於乾淨保留窗注入三種合成異常並計算門檻下召回率：`recall_sudden_drop`（最後 6 小時負載降 20%）、`recall_pattern_swap`（窗內負載循環位移半個時間窗，24 小時窗即 12 小時）、`recall_level_shift`（整窗負載升 10%），`recall` 為三者平均；`false_positive_rate` 為乾淨保留窗被判為異常的比例；另記 `threshold`、`calibration_windows`（校準窗數）與 `validation_windows`（保留窗數）。門檻與誤報率取自不同日期的時間窗，誤報率不會因設計而固定接近 `1 - threshold_quantile`，保留日的重建誤差偏高時即可使 `max_false_positive_rate` 判定失敗。已知限制：時間窗以結束小時分組，保留日清晨結束的時間窗與前一個校準日深夜結束的時間窗共用最多 23 小時輸入，最早的驗證窗亦與訓練窗共用輸入，兩組並非完全獨立（取捨見 ADR-0009 Notes）。
  - **預測**：輸出 `datetime`（時間窗結束小時）、`anomaly_score`、`is_anomaly`、`threshold`。

### 預測輸入關卡（`ml_tasks/prediction_inputs.py`）

`admit_prediction_inputs(requirements, *, anchor, load, weather, weather_fields, horizon_hours, subject) -> PredictionData` 是唯一判定「這個負載起點的輸入夠不夠預測」的地方。它是純函式：不讀資料庫，也不知道請求時刻；呼叫端（serving 的 runner 與滾動起點回測，[研究空間 §2](lab.md#2-滾動起點回測labbacktestpy)）先挑選負載起點並取得資料，再把記憶體中的負載與天氣 frame 交給它。`load` 至少涵蓋 `(anchor - lookback_hours, anchor]`，可含 NaN 與更早的列；`FORECAST` 任務的 `weather` 為目標小時的天氣，`OBSERVED` 任務的為 lookback 內的觀測；`subject` 只用於拒絕訊息。`FORECAST` 任務傳入 `horizon_hours=None` 屬於呼叫端違反介面契約，拋一般的 `ValueError`，不是可回報 503 的輸入不足。

負載 lookback 完整性另以 `require_load_coverage(requirements, *, anchor, load, subject)` 單獨公開，讓 serving 能在讀取天氣之前拒絕負載不足的請求；`admit_prediction_inputs` 仍套用所有規則（含這一條）。

關卡內的規則：

- **負載 lookback 完整性**：依 `history_coverage` 判定，`FORECAST` 與 `OBSERVED` 任務都適用；`(anchor - window_hours, anchor]` 內有實際負載（非 NaN）的小時少於 `min_valid_hours` 時拋 `InsufficientLoadHistoryError`（`Only {n} {subject} load hours in the {window_hours}-hour window ending at anchor {anchor}; {min_valid_hours} required.`）。`history_coverage` 為 `None` 時不檢查。lookback 以外的缺值不影響判定。缺值小時移出窗之前，每個負載起點都被拒絕，持續多久見[負載缺口的影響時間](#負載缺口的影響時間)。例外另以 `first_missing` 屬性帶出窗內第一個缺實際負載的小時，不放進訊息。
- **負載歷史裁切**：`load_history` 一律裁切到 `(anchor - lookback_hours, anchor]`。
- **目標時段天氣**：只有 `FORECAST` 任務檢查；目標小時 `anchor + 1h` 至 `anchor + horizon_hours` 每個小時的 `weather_fields` 皆須有值，否則拋 `WeatherUnavailableError`，訊息指出第一個缺值的目標小時與缺少的欄位。降級來源的天氣有值，視同涵蓋。

不在關卡內的規則：

- **負載起點過舊**：屬於 runner 依請求時刻挑選起點的那一步（`ServingAnchor.resolve`，`StaleLoadAnchorError`）；沒有任何負載時的 `MissingLoadHistoryError` 亦同。
- **天氣的取得**：預報或降級來源的解析、`OBSERVED` 任務的測站觀測讀取仍由 runner 負責；滾動起點回測則以 2 小時內向後對齊觀測氣象，兩者刻意不同。runner 的順序為：挑選並檢查負載起點、讀取 lookback 內負載、以 `require_load_coverage` 判定負載（不足時不讀天氣）、取得天氣、交給 `admit_prediction_inputs`。因此負載與天氣同時不足時回報負載不足。天氣無法取得（任一代表點無法涵蓋視界，或 lookback 內沒有任何觀測）時，取得步驟直接以其原因（指出代表點或觀測區間）拋 `WeatherUnavailableError`，不進入關卡。
- **`OBSERVED` 任務的天氣與時間窗完整性**：由任務類型組窗後判定；runner 的 readiness probe 與 `ObservedInputsIncompleteError` 照舊。

拒絕沿用 `TaskUnavailableError` 子類別；`TaskUnavailableError`、`InsufficientLoadHistoryError`、`WeatherUnavailableError` 定義於關卡模組，`ml_tasks/runner.py` 重新匯出，既有匯入路徑與 API 的 503 對應不變。

### 負載缺口的影響時間

宣告 `HistoryCoverage.complete(W)` 的任務，負載起點往前 `W` 小時內缺一個小時就無法產出，因此缺口結束後還要等它整段移出這個窗。設最後一個缺值小時為 `g`：

- 負載起點 `g + 1h` 至 `g + (W - 1)h` 都被拒絕，共 `W - 1` 個；第一個可用的負載起點是 `g + W` 小時。
- 這段等待與缺口長度無關：缺 1 小時與缺 10 小時，缺口結束後都要等同樣久。缺口長度只決定缺口本身那一段。
- 判定不看請求的 `horizon_hours`，只預測 1 小時也一樣被拒絕。

| 任務 | `W` | 缺口結束後的影響 |
| :--- | :--- | :--- |
| 動態視界預報（`dynamic_horizon_forecast`） | 168 | 167 個負載起點，約 7 日 |
| 高負載預警（`high_load_alert`） | 672 | 671 個負載起點，約 28 日 |
| 用電型態異常（`load_pattern_anomaly`） | 不檢查（`history_coverage = None`） | 關卡不拒絕，只跳過含缺值小時的時間窗。`/tasks/{task_id}/ready` 只評分以負載起點結尾的那一窗（24 小時），因此缺口結束後的 23 個負載起點仍回 503；`/tasks/{task_id}/predict` 只在請求的結束小時全部受影響時回 503 |

例如全台逐時實際負載缺 2026-11-22 04:00 至 13:00 共 10 小時，動態視界預報的第一個可用負載起點是 2026-11-29 13:00，自缺口開始共 7 日 9 小時。缺口結束後、負載起點走到 2026-11-29 13:00 之前，`/tasks/{task_id}/ready` 與 `/tasks/{task_id}/predict` 回 503，每個 tick 的已發布預報都以 `Failure` 結束，滾動起點回測也拒絕同一批負載起點。

動態視界預報（`recursive_regression`）需要整段完整，是因為配方的 lag 168 配上 168 小時的視界：遞迴第 `k` 步預測負載起點後 `k` 小時，lag 168 讀的是負載起點後 `k - 168` 小時的實際負載；`k` 由 1 到 168，恰好把窗內 168 個小時各讀一次。只檢查各步用到的 lag 小時，不會多放行任何起點。

缺值小時能否提早補上，取決於區域供需快照是否已入庫：

- **快照已入庫、只是尚未推算**：可以補。最後一個推算小時之後的缺口由 `hourly_actual_load_job` 自動補算，超出回溯上限或位於已推算小時之間的，以 `scripts/rederive_hourly_actual_load.py` 補算（[Dagster 排程](dagster-schedules.md) 第 5 項）。窗內缺值全部補上後，serving 立即恢復。滾動起點回測依知悉時間讀取，而補算的小時的知悉時間由樣本推算，不是補算當下（[資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables)），所以補算後，樣本已知之後的起點都視該小時為已知，不再因它被拒絕。
- **快照沒抓到，或該小時的有效樣本不足**：無法回補，也不內插，只能等 `W` 小時過去。

## 3. Runner（`ml_tasks/runner.py`）

Dagster 與 API 只經 runner 使用任務。runner 擁有 I/O 與共用元件（累積門檻、取資料、負載起點過舊、天氣解析與降級、加權天氣）；所有時間相關判斷皆傳入明確 `as_of`（台灣本地 naive 時間）。

`as_of` 同時是預測輸入的知悉時間（[資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables)）：`check_task_ready` 與 `predict_task` 讀負載起點、負載歷史、觀測天氣時一律傳 `known_by=as_of`，預報天氣經 `resolve_weather(as_of=as_of)` 以同一時刻篩選，所以 `created_at` 晚於 `as_of` 的列在該次預測中不存在；serving 與回測走同一段程式。`load_training_data` 傳 `known_by=None`，目標與觀測天氣取最終值，晚補的小時也計入。在 `as_of` 當下執行時，所有已寫入的列都已知，行為與不篩相同。

| 函式 | 行為 |
| :--- | :--- |
| `check_training_readiness(task, runtime, *, as_of=None)` | 回傳累積摘要，其 `outcome`（`AccumulationOutcome`）為三種結果之一：`BLOCKED_BY_LEGACY_ROWS`（有 `source IS NULL` 的舊列，不論有效逐時觀測是否已達門檻）、`BELOW_MINIMUM_ACCUMULATION`（有效逐時觀測未達最低累積）、`MINIMUM_ACCUMULATION_REACHED`（唯一可訓練的結果）；`ready` 與 `reason` 皆由 `outcome` 導出。傳入 `as_of` 時只計該時間以前的有效逐時負載，全表任何時間的 legacy 列仍阻擋訓練；未傳入時供排程 skip 與 smoke check 檢查目前累積量 |
| `load_training_data(task, runtime, *, as_of)` | 未達門檻拋 `TaskNotReady`（門檻以全部已累積的歷史判定）；讀取 `as_of` 以前的目標序列與同期觀測天氣，任務設定 `training.policies.max_training_hours` 時只讀 `[floor(as_of) + 1h - max_training_hours, as_of]`（`max_training_hours` 個整點，含起點），並以讀到的最後一個目標小時往前 14 天（`VALIDATION_WINDOW`）為驗證窗：`validation_start = 最後一個目標小時 - 14 日 + 1 小時`，驗證窗共 336 個整點。觀測天氣為加權天氣：各代表點在同一觀測整點皆有值才合成，任一點缺少的整點沒有加權值，交由任務類型既有的缺值規則處理 |
| `train_task(task, runtime, *, as_of) -> Trained` | `load_training_data` 後交由 `fit_task` |
| `fit_task(task, data) -> Trained` | 以已讀取且通過門檻的 `TrainingData` 交由任務類型訓練 |
| `training_table(data)`／`training_data_from_table(task, table)` | 以目標序列與觀測天氣的時間軸聯集將 `TrainingData` 攤平序列化以便跨 run 保存（包含無負載但有觀測天氣的小時），並無損還原：`load` 只保留有 `load_mw` 的列、`weather` 只保留有任一氣象欄位值的列（完全沒有觀測天氣的小時仍為缺口而非 NaN 列），`validation_start` 由還原後的目標小時以相同切分規則重算 |
| `check_task_ready(task, model, runtime, *, as_of) -> Ready \| InputsUnavailable` | 呼叫端須提供已載入的模型；只回兩態之一。負載起點、任務類型宣告的 `history_coverage` 與完整 168 小時天氣皆可用時回 `Ready`，帶預報運行狀態 `mode`（`ForecastMode`）；`OBSERVED` 任務只需 lookback 內有測站觀測，`mode` 固定 `normal`。上述任一項不可用（`TaskUnavailableError`）時回 `InputsUnavailable`，帶拒絕訊息 `reason`、不帶 `mode`。資料庫錯誤（`SQLAlchemyError`）與其他例外原樣拋出，由 `ServedTasks` 分類（[REST API §2](rest-api.md#2-就緒狀態檢查)） |
| `ServingAnchor.resolve(task, runtime, *, as_of) -> ServingAnchor` | 取得預報時刻 `as_of` 與當時 serving 會用的負載起點：`as_of` 以前、當時已知的最新負載小時。沒有任何負載時拋 `MissingLoadHistoryError`；落後 `as_of` 超過任務設定的 `stale_anchor_max_lag_hours` 時拋 `StaleLoadAnchorError`，剛好等於時接受。拿到物件就代表 serving 接受這個負載起點，呼叫端不必再檢查（見[預報時刻與負載起點](#預報時刻與負載起點servinganchor)） |
| `predict_prepared(model, prepared) -> PredictionOutcome` | 以準備好的輸入預測。`PreparedInputs.inputs` 是準備時的 `ServingInputs`；宣告相同輸入的模型可共用一份，遇到宣告其他輸入的模型拋 `ValueError`。評估閘門以此讓雙方在每個起點只讀一次輸入（§8） |
| `predict_task(task, model, runtime, *, as_of, horizon_hours) -> PredictionOutcome` | 取得 `ServingAnchor`、準備模型宣告的輸入，再以 `predict_prepared` 預測。拋出 `MissingLoadHistoryError`、`StaleLoadAnchorError`、`InsufficientLoadHistoryError`、`WeatherUnavailableError`、`ObservedInputsIncompleteError`（皆為 `TaskUnavailableError`，API 對應 HTTP 503）；資料庫錯誤（`SQLAlchemyError`）原樣拋出，不得轉為空資料而偽裝成資料缺口（API 同樣對應 503）；結果含負載起點 `load_anchor`、`mode`、預測、逐時天氣與其來源，後三者逐列對應 |

`TaskRuntime` 只持有 runner 讀取的兩個 store，即全台逐時實際負載（`hourly_actual_load`）與 CWA 天氣（`cwa_weather`），不持有 `TimeSeriesRepository`。Dagster 任務管線與已發布預報 asset、API 的 `ServedTasks`、smoke check 與凍結資料的 `open_freeze` 都以 `TaskRuntime.from_composition_root(root)` 建構它：這個唯一的 factory 從 composition root（`src/shiro_mlops/data/repository.py` 的 `TimeSeriesRepository`）取出這兩個 store，不保留 root 的參照；`ServedTasks` 只收 `TaskRuntime`。

runner 經 `TaskRuntime.hourly_actual_load` 取得全台逐時實際負載 store（`src/shiro_mlops/data/hourly_actual_load_store.py` 的 `HourlyActualLoadStore`），目標序列、負載起點與累積摘要都只由它讀取，只含推算來源的列。store 的序列只接受台灣本地半開窗 `[start, end)`；訓練序列（至 `as_of`，含）與 serving 歷史（至負載起點，含）都包含終點所在的小時，由 runner 在單一處把終點換成該小時的下一小時。

serving、就緒檢查與 smoke check 的輸入需求（lookback、`history_coverage`、天氣模式、天氣欄位、代表點與權重）取自傳入模型：`DeclaredModel` 一律由 `serving_inputs(model)` 從宣告推出，任務設定的 `[training]` 不參與；尚未改用成品格式的任務類型的模型仍取自 `[training]`（#476 移除）。`check_task_ready` 與 `predict_task` 的 `model` 因此決定讀取範圍。

serving 的負載起點與預測輸入都經 [`ServingAnchor`](#預報時刻與負載起點servinganchor) 取得。

天氣經 `TaskRuntime.cwa_weather` 取得 CWA 天氣 store（`src/shiro_mlops/data/cwa_weather_store.py` 的 `CWAWeatherStore`）：訓練與 `OBSERVED` 任務的觀測天氣由它讀取各代表點的測站觀測，預報天氣的解析則把它交給 `resolve_weather`。兩者都直接收已解析的氣象代表點（`CWALocation`；訓練取自任務設定，serving 取自模型的宣告），測站與預報區皆取自它，觀測結果的 `location` 標其 alias；store 不讀全域 settings 的 CWA 擷取目錄。

`OBSERVED` 任務的 serving 路徑：負載起點過舊檢查照常適用；天氣改讀同一區間 `[anchor - lookback_hours, anchor]` 的測站觀測（加權規則同 `load_training_data`），不讀預報也不降級，`mode` 固定 `normal`。區間內沒有任何觀測時拋 `WeatherUnavailableError`；任務類型未能評分任何請求的結束小時（負載或天氣缺口）時拋 `ObservedInputsIncompleteError`。`PredictionOutcome.weather` 與 `inputs` 對齊至每個被評分的結束小時，取該小時以前最新一筆觀測，來源為 `station_observation` 並附 `observed_at`；`inputs` 的值為各代表點在該觀測小時自己的觀測值。

天氣數值的來源：預報天氣路徑（`resolve_weather`）、觀測天氣路徑與加權天氣（`ml_tasks/weighted_weather.py`）逐值傳遞 `data/weather_resolution.py` 的 `WeatherValueSource`，不自行組來源字串。來源種類 `WeatherSourceKind` 是封閉集合：`three_day`、`weekly`（預報，帶產生該值的預報版本 `dataset_id`、`issued_at`、`source_updated_at`）、`previous_day_observation`、`climatology`（替代來源，不帶欄位）、`station_observation`（測站觀測，帶 `observed_at`）；只有兩種替代來源的 `is_substitute` 為真。欄位與種類不符的來源在建構時即拋 `ValueError`，`WeatherValueSource.substitute` 也拒絕非替代來源的種類。加權天氣逐列保留每個欄位在每個代表點的值與來源（`PointInput(value, source)`；該點該小時沒有值時 `value` 為 `None`），`predict_task` 以 `PredictionOutcome.inputs` 交出，與預測列依位置一一對應；API 再以 `as_dict()` 組成 item 的 `inputs` 物件（[REST API §3](rest-api.md#3-隨需動態視界負載預報)）。

預報天氣的無覆蓋只以拒絕表達：`resolve_weather` 遇到某代表點某小時的某欄位既沒有七小時內的預報版本、也沒有替代來源時，拋 `WeatherCoverageError`，訊息為 `"{代表點}: No weather coverage for {時刻} {欄位}"`；解析結果 `WeatherResolution` 只在每小時、每欄位皆有值時存在。`horizon_hours < 1` 屬呼叫端違反介面契約，拋一般的 `ValueError`。runner 依輸入需求的代表點順序逐點解析，第一個無覆蓋的代表點即中止；`_resolve_future_weather` 是唯一把 `WeatherCoverageError` 轉成 `WeatherUnavailableError`（同一訊息）的地方，`data/` 不依賴 `ml_tasks/`。加權天氣只接收完整的解析結果，不處理無覆蓋。

預報運行狀態（[GLOSSARY](../../GLOSSARY.md) §3）只有一個出處：`data/weather_resolution.py` 的 `ForecastMode`（StrEnum，`normal`、`degraded` 兩值；無法產出不是運行狀態，只以上述拒絕表達）。`forecast_mode(sources)` 接受以序列或 mapping 巢狀的來源，在任一數值的來源 `is_substitute` 時回傳 `degraded`，否則 `normal`；`WeatherResolution.mode` 與加權天氣 `WeightedWeather.mode` 都是由各自來源推導的 property，不另存欄位或旗標。多代表點時加權天氣保留每個代表點的來源，因此任一點降級即整次降級（ADR-0012）；觀測天氣路徑的來源全為 `station_observation`，不是替代值，所以 `mode` 為 `normal`。`PredictionOutcome.mode` 型別為 `ForecastMode`，由加權天氣的來源推導；`Ready.mode` 同為 `ForecastMode`，`InputsUnavailable` 不帶 `mode`。

### 預報時刻與負載起點（`ServingAnchor`）

`ServingAnchor` 擁有負載起點規則，`check_task_ready`、`predict_task`、評估閘門（§8）與[滾動起點回測](lab.md#2-滾動起點回測labbacktestpy)都經它取得負載起點與輸入；只有「氣象已知」回測的天氣由回測自備。它以 store 的 `latest_observation(as_of, known_by=as_of)` 取得負載起點，之後的讀取都以同一個 `as_of` 為知悉時間：

| 成員 | 行為 |
| :--- | :--- |
| `load_anchor` | 負載起點 |
| `hours_through(target)` | 負載起點到目標小時的時數 |
| `last_lead_hour(max_horizon_hours)` | serving 從負載起點預測 `max_horizon_hours` 小時所能到達的最後一個提前時數。提前時數從 `as_of` 所在的小時起算，負載起點每落後一小時就少一小時（例：負載起點落後一小時，168 小時的視界到提前 167 小時） |
| `load_history(lookback_hours)` | 讀取 `[load_anchor - lookback_hours, load_anchor]` 的負載 |
| `prepare(inputs, *, horizon_hours) -> PreparedInputs` | 依 `ServingInputs` 讀取負載歷史與天氣，交由[預測輸入關卡](#預測輸入關卡ml_tasksprediction_inputspy)判定並裁切；不需要模型。負載不足時不讀天氣。拋出 `InsufficientLoadHistoryError` 或 `WeatherUnavailableError` |

`horizon_hours` 的語意依輸入的天氣模式而定，都從負載起點起算，不從 `as_of` 起算：

- **`FORECAST`**：預測負載起點之後的小時數；必填，`None` 屬呼叫端違反介面契約，拋 `ValueError`。
- **`OBSERVED`**：評分到負載起點為止最近的小時數；`None` 評分 lookback 內所有可評分的小時。

## 4. 模型存放（`ml_tasks/model_store.py`）

平台模型以內容定址存放：`DATA_DIR/models/<task_id>/<sha256>/`，目錄名是目錄內檔案的雜湊，同一個任務可以並存多份。哪一份是現役模型不由檔案決定，而由該任務最新一筆生效紀錄（[資料契約 §3.6](data-contracts.md#36-生效紀錄-activation)）指出；`ModelVersions`（§4.2）依它的 `model_sha256` 與出處種類找目錄。平台（`src/`）存入、刪除、載入模型與寫生效紀錄都只經 `ModelVersions`，本節是它底下的存放格式與檔案操作；`tests/unit/test_model_store_boundary.py` 掃描 `src/`，在其他 module 擋下：使用 `ModelStore`、它的根目錄，或下列路徑、鎖、驗證、載入、存入與刪除的函式；建構 `ActivationStore` 或 `Activation`（寫生效紀錄必須有它們；只在型別標註用到 `ActivationStore` 不算）；建構 `Reconciler`；呼叫 `load_serving_state`。例外只有定義它們的 module 自己的用法。它不是 model registry：沒有 alias、階段或核准狀態，MLflow 的 model version 只是訓練時的附註（[Dagster 排程 §1](dagster-schedules.md)），serving 不依它決定載入哪個模型。模型交付包的存放區 `DATA_DIR/handoffs/<task_id>/<sha256>/`（`settings.handoffs_dir`）採同一條路徑規則，由交付指令寫入（§10）。平台模型的保留見 §4.1；交付包只由 `delete`（§10）刪除。

- **模型版本識別**：`model_directory_sha256(directory) -> str` 為模型目錄檔案內容的 SHA-256（完整 64 字元小寫十六進位），不依賴 MLflow。目錄內所有檔案（含子目錄）依相對 POSIX 路徑排序，每個檔案依序餵入 UTF-8 相對路徑、一個 NUL 位元組、檔案大小（8 位元組 big-endian）與檔案內容；因此雜湊只取決於相對路徑與內容，不受檔案時間戳、列舉順序或目錄所在位置影響，改動任一檔案內容、新增或更名檔案則雜湊改變。
- **路徑**：`model_directory(root, task_id, sha256)` 為 `root/<task_id>/<sha256>`。平台模型的 `root` 為 `DATA_DIR/models`，交付包為 `DATA_DIR/handoffs`。
- **鎖**：每任務檔案鎖 `root/.<task_id>.lock`。寫入端（存入、刪除、接軌）持排他鎖並在需要時建立鎖檔；讀取端持共享鎖，以唯讀模式開啟既有鎖檔、不建立鎖檔，鎖檔不存在時不加鎖（存放從未為該任務寫入），因此 `root` 可唯讀掛載（本機 compose 的 API 即唯讀掛載）。
- `save_model(root, task_id, model) -> SavedModel`：模型先寫入暫存目錄 `root/.<task_id>.staging-<token>`，計算雜湊後在排他鎖內以單次 rename 移到 `model_directory(root, task_id, sha256)`，回傳 `SavedModel(directory, sha256)`。先前的模型都留著；相同檔案已存在時保留既有那份、丟棄暫存。讀取端不會看到寫到一半的目錄。存入不會讓模型生效。
- `store_directory(root, task_id, source) -> SavedModel`：把一個成品目錄複製進暫存目錄、雜湊複本，再如 `save_model` 移到定位；交付包以它存放。
- `load_model_with_sha256(root, task, sha256) -> LoadedModel`：在共享鎖內先計算 `model_directory(root, task.task_id, sha256)` 的雜湊、再解析並載入，回傳 `LoadedModel(model, sha256)`。目錄不存在時拋 `ModelNotStoredError`；雜湊不等於目錄名時拋 `ModelSha256MismatchError`，不解析任何檔案內容（視為不可服務）。它不做可服務檢查，平台（`src/`）載入模型不用它，一律經 §4.2 的載入；研究空間的 `stored_contender` 以它讀主機存放的模型（[研究空間 §2.1](lab.md#21-交付包labhandoffpy)）。
- `load_model_with_sha256` 的載入規則：目錄含 `declaration.json` 即為成品，以 `read_artifact` 載入為 `DeclaredModel`；宣告的 `task_id` 不是受載入的任務時拋 `ArtifactTaskMismatchError`。目錄沒有宣告時拋 `UndeclaredModelError`，要求重新訓練。載入不讀任務設定的 `[training]`。
- `ModelStore(*, models_root, handoffs_root)`：`ModelVersions` 的內部實作，依出處種類在兩個根目錄存入、列出、驗證與刪除模型目錄，不讀寫生效紀錄；其他 module 不建構也不引用它。
- **既有模型接軌**：內容定址之前，每個任務只有一份模型，放在 `root/<task_id>/` 本身。`ModelVersions.adopt_existing(task_id) -> RecordedActivation | None` 在排他鎖內把它改名為 `root/.<task_id>.adopting`，任務還沒有生效紀錄時寫一筆（`platform`、`grandfathered`、`platform_commit` 為 `NULL`），再移到 `root/<task_id>/<sha256>/`；中途中斷時下一次呼叫從 `.adopting` 接著做完，不會再寫第二筆。只接軌已是成品格式（有 `declaration.json`）的模型；格式改變前保存的模型不搬也不登記，該任務視為冷啟動，下一次訓練的結果和輸出契約的 naive 基準比（§8）。已接軌、或沒有舊目錄時什麼都不做，回傳 `None`。Dagster 每次經 `platform_model_versions`（`pipelines/task_pipelines.py`）開啟 `ModelVersions`（§4.2）時，對每個已部署任務呼叫一次，因此升級後第一個讀寫模型的 run 或排程 tick 完成接軌；API 唯讀掛載模型，不接軌；接軌寫入生效紀錄後，API 在下一次輪詢載入接軌的模型（[REST API §2](rest-api.md#2-就緒狀態檢查)）。
- 模型檔只使用原生非執行格式（格式清單）：
  - `recursive_regression`：成品格式版本 1，`declaration.json`（§6）與 `model.txt`（LightGBM Booster 文字格式，以 `lgb.Booster(model_file=...)` 讀取；特徵名稱取自 Booster）。
  - `direct_classification`：成品格式版本 1，`declaration.json` 與 `model.txt`（二元分類 Booster 文字格式；估計器超參數只在這裡）。
  - `unsupervised_reconstruction`：成品格式版本 1，`declaration.json` 與 `model.npz`（`coef_{i}`、`intercept_{i}` 各層權重與偏差，`scaler_mean`、`scaler_scale` 標準化參數，`calibration_errors` 校準窗重建誤差，`feature_names` 輸入列的欄位名稱與順序；以 `allow_pickle=False` 讀取，沒有 object 陣列），推論以 numpy 前向計算，不重建 sklearn 物件；激活函數（`relu`、`identity`）由任務類型固定。
- 模型檔只經允許的載入呼叫讀取，由信任邊界的兩道測試強制（§7.3）。

### 4.1 平台模型的保留（`ml_tasks/retention.py`）

依 [ADR-0020 §2.6](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#26-存放與保留)。保留是 `ModelVersions`（§4.2）的兩個操作，`ml_tasks/retention.py` 是它們的判定規則。呼叫者傳入已讀到的期望狀態（`desired`），每次呼叫取一份快照，從它得出不刪的三份，不論多久沒有服務：目前的平台模型（§8.4）、現役模型（最新一筆生效紀錄）與期望狀態檔 `pinned_model` 指到的 SHA。「服務過」指該 SHA 有任何一筆生效紀錄。

- `remove_replaced_platform_model(task_id, replaced_sha256, desired) -> bool`：平台訓練的結果勝出、寫入判定並存入之後，對被它取代的前一個平台模型呼叫（§8.4）；它從未服務過時立即刪除並回傳 `True`，服務過的留給每日清理。
- `clean_platform_models(task_id, desired, *, now, retention=PLATFORM_MODEL_RETENTION) -> PlatformModelCleanup(task_id, removed, kept)`：由每日的 `platform_model_cleanup_job`（[Dagster 排程](dagster-schedules.md)）對每個已部署的 ML 任務呼叫，處理其餘存放的平台模型：

| 情形 | 處理 |
| :--- | :--- |
| 曾經服務過 | 取代它的那一筆生效紀錄（它最後一次服務之後的下一筆）的 `activated_at` 距今滿 `PLATFORM_MODEL_RETENTION`（30 天）時刪除 |
| 從未服務過 | 刪除：它是勝出後還沒生效（例如釘選期間待命）就被取代的平台模型；它從未生效，所以也不是退回的目標。通常已在被取代時由 `remove_replaced_platform_model` 刪除，每日清理兜底（例如取代它的訓練 run 在刪除前中斷） |

- 只刪目錄；生效紀錄、閘門判定與可服務檢查報告不動，交付包（`DATA_DIR/handoffs`）不碰。已下架的 ML 任務不在已部署的任務裡，它的平台模型不刪。
- 快照先列出目錄、再讀紀錄：平台訓練先寫判定才存入，所以讀紀錄時看得到列出的每一份的判定，剛勝出的平台模型不會被誤刪。刪除在任務的排他鎖內進行。
- 退回的目標已被清掉時，reconciler 以 `reconcile-model-not-stored` 拒絕（§9.3）。

### 4.2 模型版本（`ml_tasks/model_versions.py`）

`ModelVersions` 是一個 ML 任務所有模型版本的入口：哪一份是現役模型、哪一份是平台模型、哪些服務過、哪些還在存放區。`snapshot(task_id) -> TaskModelVersions`（`ml_tasks/task_model_versions.py`）把該任務的存放目錄、生效紀錄與閘門判定各讀一次，下列答案都從同一次讀取推導，不再查資料庫或檔案系統；需要新的答案時重新取一份。只要現役模型的呼叫者改問 `serving_activation(task_id) -> RecordedActivation | None`：它只讀最新一筆生效紀錄，不讀判定、存放目錄或更早的生效紀錄，因此那些讀不到時不受影響。

| `TaskModelVersions` | 內容 |
| :--- | :--- |
| `serving`、`serving_sha256` | 現役模型：最新一筆生效紀錄（`RecordedActivation`，帶 SHA、出處種類與紀錄本身）與它的 SHA；沒有生效紀錄時為 `None` |
| `serving_is_stored` | 現役模型的目錄是否在它的出處種類的存放區；沒有生效紀錄時為 `False`。冷啟動階段（[Dagster 排程](dagster-schedules.md)第 1 項）以此區分「服務中」與「現役模型不在存放區」 |
| `platform`、`platform_sha256` | 平台模型：`platform_model`（§8.4）對讀到的紀錄重播的結果；冷啟動時為 `None` |
| `served(sha256)`、`latest_activation(sha256)` | 是否有任何一筆生效紀錄指到這個 SHA，以及其中最近的一筆。只看紀錄，成品被清掉後仍然成立 |
| `is_stored(sha256, provenance)`、`stored_sha256s(provenance)` | 該出處種類的存放區有沒有這個 SHA 的目錄，以及全部的 SHA（排序）；不驗雜湊 |
| `rollback_sha256s` | 可退回的 SHA：服務過，而且成品仍在存放區（依生效紀錄的出處種類），依第一次生效的順序，含目前的現役模型 |
| `history`、`verdicts`、`stored` | 讀到的生效紀錄、閘門判定（都是由舊到新）與存放的目錄 |

- **開啟**：`open_model_versions(engine, *, models_root, handoffs_root, serving_dir, clock=taiwan_now) -> ModelVersions`。Dagster（`platform_model_versions`）、API、smoke check 與交付指令都經它建構，各自傳入自己的路徑；`serving_dir` 是期望狀態檔的目錄，`clock` 是寫生效紀錄的時鐘。開啟不接軌：既有模型接軌（§4）是另外一步，只有 Dagster 的 `platform_model_versions` 會做。
- **快照的鎖**：快照在該任務平台模型的共享鎖（§4）內先列目錄、再讀紀錄。接軌進行中取快照會等它完成，不會在寫生效紀錄與搬目錄之間看到「有生效紀錄、成品不在存放區」。沒有鎖檔時不加鎖，唯讀掛載模型目錄的讀者也能取。持有同一任務排他鎖的程式不得取快照，否則會自我死結。
- **期望狀態與核對**：`desired_state(task_id)` 讀期望狀態檔（§9.1），`plan`、`reconcile` 把它和一份快照比對（§9.2）。只有這三個操作讀期望狀態檔；檔案讀不到時，快照與它的答案不受影響。
- **載入**：平台載入模型只有這三個操作，以身分指名，出處種類與根目錄由 `ModelVersions` 決定。強度只有一種：成品在存放區、雜湊等於目錄名、通過可服務檢查（§7，以被指名的 SHA 為 `expected_sha256`），才載入。檢查與載入在任務的同一把共享鎖內進行。

  | 操作 | 載入 | 回傳 |
  | :--- | :--- | :--- |
  | `load_serving(task, serving)` | 現役模型，以指到它的生效紀錄（`serving_activation`，或快照的 `serving`）指名，在該筆出處種類的存放區；不讀閘門判定 | `LoadedServingModel(model, sha256, activation)` |
  | `load_platform(task, versions)` | 快照的平台模型 | `LoadedModel(model, sha256)`；冷啟動時為 `None` |
  | `load_handoff(task, sha256)` | 指定 SHA 的交付包 | `LoadedModel(model, sha256)` |

  - `load_serving` 收到別的任務的生效紀錄、`load_platform` 收到別的任務的快照時拋 `ValueError`。
  - 失敗是具名的錯誤，共同的父類別為 `ModelLoadError`：不在存放區為 `ModelNotStoredError`，雜湊不符為 `ModelSha256MismatchError`（不解析任何檔案內容，`actual`、`expected` 為兩個雜湊），可服務檢查未通過為 `ModelNotServableError`（`report` 為 `ServabilityReport`，訊息含報告全文）。
  - 載入時的檢查不寫 `servability_report`，也不判祖先規則（不提供 `source_revision_on_dev`）；那條規則只在交付包有紀錄的正式檢查判定（§10.2）。
  - 載入失敗時各行程的處理：

  | 行程 | 載入 | 失敗時 |
  | :--- | :--- | :--- |
  | API（[REST API §2](rest-api.md#2-就緒狀態檢查)） | 現役模型 | 原因寫入 `model_load`；啟動時停止啟動，熱替換時舊的模型繼續服務 |
  | 已發布預報（[Dagster 排程](dagster-schedules.md)第 6 項） | 現役模型 | 不發布，run 以 `Failure` 結束並說明原因 |
  | 監控（[Dagster 排程](dagster-schedules.md)的「監控報告」） | 現役模型；釘選期間待命的平台模型 | 現役模型：run 失敗，不發布新的報告。平台模型：列在 `unevaluated` 並附原因 |
  | 交付評估（§10.2） | 候選的交付包；對手為現役模型 | run 失敗，不寫判定 |
  | 平台訓練（§8.4） | 對手為平台模型 | run 失敗，不寫判定，結果不存入。之後的每一次訓練都同樣失敗，直到退回先前服務過、而且仍可服務的平台模型；還在用第一份平台模型的任務沒有這樣的退回目標 |

- **寫入**：存放區與生效紀錄的寫入都是下列操作。生效紀錄只有 `reconcile`（§9.2）與 `adopt_existing` 會寫。

  | 操作 | 行為 | 呼叫者 |
  | :--- | :--- | :--- |
  | `store_platform_model(task_id, model)` | 以 `save_model`（§4）存入平台訓練的結果，回傳 `SavedModel(directory, sha256)`；不會讓模型生效 | 平台訓練（§8.4） |
  | `store_handoff(task_id, source)` | 以 `store_directory`（§4）複製交付包並重新雜湊，回傳 `SavedModel` | `submit`（§10.1） |
  | `delete_handoff(task_id, sha256)` | 在排他鎖內刪除交付包的目錄，回傳原本的位置；紀錄不動。服務過的拋 `ServedHandoffError`；是否在等待判定由呼叫者判斷 | `delete`（§10.1） |
  | `remove_replaced_platform_model`、`clean_platform_models` | 平台模型的保留（§4.1） | 平台訓練、`platform_model_cleanup_job` |
  | `adopt_existing(task_id)` | 既有模型接軌（§4） | Dagster 的 `platform_model_versions` |

- **不載入的查詢**：
  - `handoff_is_stored(task_id, sha256) -> bool`：交付包的目錄是否存在，不讀紀錄、不計算雜湊；`delete-freeze`（§10.1）以此判斷哪些交付包還留著。
  - `check_handoff(task, sha256, *, source_revision_on_dev) -> ServabilityReport`：交付包的可服務檢查，含祖先規則（§10.2）；不寫紀錄。
  - `directory(task_id, sha256, provenance) -> Path`：一份模型依出處種類的存放位置，不論目錄是否存在，只供給人看的訊息使用。

## 5. 輸出契約（`contracts/output_contracts.py`）

輸出契約是 ML 任務對下游承諾的產出，也是 ML 任務的身分（[ADR-0019 §2.4](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md#24-輸出契約是-ml-任務的身分)）。同一個 ML 任務的每一份模型，不論任務類型，都以同一個契約的規則產出回應、評分與判定健康。registry 為 `OUTPUT_CONTRACTS` 與 `get_output_contract(name)`（未知名稱拋 `UnknownOutputContractError`）；模組與任務類型同受匯入邊界約束，不讀資料層。

每個契約定義：

- `item`：一個預測小時的欄位、單位與語意（Pydantic model，欄位說明即 OpenAPI 的 description）。回應另補上固定形狀的 `inputs` 物件，不屬於契約（[REST API §3](rest-api.md#3-隨需動態視界負載預報)）。
- `max_horizon_hours`：承諾的時程範圍，三個契約皆為 168 小時。
- `core_metric` 與 `higher_is_better`：評估閘門比較用的核心指標與方向。
- `scorer_version`：評分器的版本，評分器的定義改變時遞增；舊版本的閘門判定視同過時。
- `scored_on`（`ScoredOn`）：評分器比較的是什麼。閘門只經這個介面預測、配對與評分（§8.1），不依契約種類分支。負載曲線與高負載預警為 `ForecastPairs`（每個提前時數的預測對目標小時的實際負載），異常旗標為 `InjectedWindows`（每個起點最新的時間窗，乾淨的與注入各種合成異常的）。新增契約或新的種類都只需在本模組定義，不必修改閘門的評分程式；只有新的種類要讓模型在改動負載歷史以外的條件下另外預測時，才要擴充 `injections` 與閘門。介面只收時數與記憶體內的 DataFrame：
  - `horizon_hours(hours_with_load)`：負載起點之後有幾個小時已有實際負載時，要預測幾個小時。
  - `injections`：模型另要在哪些改動過的負載歷史上預測，名稱對應改動的函式；`ForecastPairs` 沒有，`InjectedWindows` 為每種合成異常的 `inject`。
  - `naive_reach(last_leads)`：naive 基準在每個起點涵蓋的目標小時。
  - `pair_days(predicted, last_leads, actual_load)`：每個要有配對的項目，在幾個不同日期的起點上有配對。`ForecastPairs` 的項目是每個 serving 到得了的提前時數，配對規則與評分器共用同一份實作；`InjectedWindows` 只有一項，即有預測的起點。沒有任何起點時結果可能是空的；要幾天才夠、沒有起點算不算足夠由閘門決定。
  - `score(predictions, origins, actual_load)` 與 `naive_score(...)`：模型與 naive 基準在同一組起點上的分數；`predictions` 為 `OriginPredictions(predicted, injected)`，以起點所在小時為鍵。
- `score(...) -> Score(core_metric, qualified, metrics)`：`core_metric` 為 `None` 表示評估窗內無法計算（閘門判 `inconclusive`）；`qualified` 為 `False` 表示未達契約在比較核心指標之前要求的必要條件；`metrics` 為診斷。
- `naive_baseline(...)`：沒有對手時用的基準，產出與契約欄位相同的預測。
- `health_model` 與 `assess_health(thresholds, metrics) -> HealthAssessment(status, reason)`：門檻來自任務設定 `[health]`，規則屬於契約；`status` 為 `HealthStatus.HEALTHY` 或 `WARNING`，`reason` 指出決定判定的指標與門檻。缺少判定所需指標時一律 `WARNING`，不得視為健康。監控（`ml_tasks/monitoring.py` 的 `monitor_serving`）以這條規則判定重播現役模型得到的分數，核心指標另以契約的 `core_metric` 為鍵放進 `metrics`；評估窗撐不起核心指標時不判定（[Dagster 排程](dagster-schedules.md) 的「監控報告」）。

評分器的輸入：負載曲線與高負載預警的 `predictions` 為 `origin`（模擬的發布時刻）、`datetime`（目標小時）與契約欄位；`actual_load` 為 `datetime`、`load_mw`。目標小時沒有實際負載、或提前時數不在 1–168 小時的配對不計分。

| 輸出契約 | 欄位 | 標籤 | 核心指標 | naive 基準 |
| :--- | :--- | :--- | :--- | :--- |
| `load_curve`（負載曲線） | `predicted_load_mw`（MW，目標小時的全台逐時實際負載預測） | — | `mape`（%，越低越好）：以每小時一次的模擬發布時刻為起點，提前 1–168 小時各算一個 MAPE，再等權平均；指標另列各提前時數的 `mape_lead_{h}` | 目標小時前 168 小時的實際負載 |
| `high_load_alert`（高負載預警） | `is_high_load`（判定）、`probability`、`threshold_mw`（MW，錨點的高負載門檻） | 高負載門檻 `HighLoadThreshold(window_days=28, quantile=0.9)`：起點前 28 日 `(origin - 672h, origin]` 全台逐時實際負載的 P90（線性內插），窗內須有 672 小時；目標小時實際負載 `>` 門檻即高負載 | `f1`（越高越好）：判定（不用機率）的 F1；評估窗內沒有任何高負載小時時無法計算 | 一週前同一小時的實際負載是否高於起點的門檻 |
| `anomaly_flag`（異常旗標） | `anomaly_score`、`is_anomaly`（判定）、`threshold` | — | `recall`（越高越好）：三種合成異常（`sudden_drop`、`pattern_swap`、`level_shift`）的平均召回率；乾淨窗的誤報率不超過 `max_false_positive_rate = 0.05` 為必要條件，超過即 `qualified = False`；`score(clean, injected)` 收乾淨窗與每種注入異常的判定，缺少任一種即拋 `ValueError`，乾淨窗或注入窗為空時無法計算 | 完全不標記（召回率與誤報率皆為 0） |

標籤定義的修改是破壞性變更。`direct_classification` 以高負載預警契約的標籤定義建構訓練列與 `threshold_mw` 特徵；標籤定義只來自契約，任務設定沒有對應的欄位。

健康判定（門檻皆來自 `[health]`）：

| 輸出契約 | `[health]` | 判定 |
| :--- | :--- | :--- |
| `load_curve` | `max_mape`（正數，單位 %） | `mape < max_mape` 為 `HEALTHY`，否則或缺少 `mape` 為 `WARNING` |
| `high_load_alert` | `min_precision`、`min_recall`、`min_f1`（皆為 0–1） | 三項指標皆 `>=` 各自的 `min_*` 為 `HEALTHY`；任一不足或缺少即 `WARNING` |
| `anomaly_flag` | `min_recall`（0 < x ≤ 1）、`max_false_positive_rate`（0 ≤ x < 1） | `recall >= min_recall` 且 `false_positive_rate <= max_false_positive_rate` 為 `HEALTHY`；否則或缺少任一指標為 `WARNING` |

異常旗標在輸入層注入合成異常，讓評估閘門以任何任務類型的模型產出 `score` 所需的判定：`ANOMALY_FLAG.inject(load_history, kind)` 回傳依時間排序的負載歷史，只改最後一個 `injection_hours = 24` 小時：`sudden_drop` 將最後 6 小時降 20%、`pattern_swap` 將最後 24 小時循環位移 12 小時、`level_shift` 將最後 24 小時升 10%；未知的 `kind` 拋 `ValueError`。`unsupervised_reconstruction` 訓練時的評估仍在特徵列上注入（§2），兩者的幅度相同。

## 6. 成品與宣告（`ml_tasks/artifact.py`、`contracts/declaration.py`）

成品是一個模型目錄：一份宣告檔 `declaration.json` 加上任務類型的原生模型檔（[ADR-0019 §2.1](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md#21-成品一個目錄加一份宣告)）。平台訓練的結果與研究空間的模型交付包是同一種格式，只以出處種類區分。成品的身分是模型目錄的 SHA-256（§4 的 `model_directory_sha256`）。宣告只含資料，不含程式或預先算好的特徵。

### 6.1 宣告（格式版本 1）

`Declaration` 是 Pydantic model（`extra="forbid"`），以 `Declaration.from_json(text)` 解析，不符 schema 時拋 `pydantic.ValidationError`。鍵依下表順序寫出；時間皆為台灣本地 naive ISO 8601（`2026-09-20T23:00:00`）。

| 節 | 鍵 | 內容與規則 |
| :--- | :--- | :--- |
| 1. 身分 | `format_version`、`task_id`、`output_contract`、`task_type` | `format_version` 目前只有 `1`。成品綁定具體的 ML 任務 |
| 2. 特徵配方 | `features` | `[{"kind", "params"}]`，至少一項；種類取自特徵詞彙（§6.3），且須是任務類型的 `feature_kinds`。估計器超參數不在配方裡，留在模型檔 |
| 3. 輸入 | `inputs` | `series`（`name`、`subject`）、`weather`（`mode`：`forecast`／`observed`；`fields`；`reference_points`：`[{"alias", "weight"}]`，權重皆 > 0 且總和為 1，不得重複）、`calendars`；名稱取自輸入目錄（§6.3） |
| 4. 任務類型參數 | `task_type_params` | schema 為任務類型的 `task_type_params_model`；只放模型的操作點 |
| 5. 最大時程 | `max_horizon_hours` | 寫入函式填入輸出契約的 `max_horizon_hours` |
| 6. 訓練截止 | `training_cutoff` | 由寫入函式取訓練資料（`TrainingData.load`）中 `validation_start` 之前、有實際負載的最後一個目標小時，即擬合用到的最後一個小時，呼叫端不能傳入；驗證小時不算，評估閘門因此能在驗證窗上評分平台的結果。沒有驗證小時時即最後一個目標小時 |
| 7. 出處 | `provenance` | 依 `origin` 區分，見下 |

- **平台出處**（`origin = "platform"`）：`as_of`（訓練 run 的 `as_of`）與 `commit`。`commit` 是訓練時最新一筆工作樹更新紀錄的 commit（[資料契約 §3.5](data-contracts.md#35-工作樹更新紀錄-worktree_update)），主機還沒有紀錄時為 `null`；它屬於成品的位元組，所以會改變 SHA。
- **研究出處**（`origin = "handoff"`）：`freeze_sha256`、`frozen_at`、`source_revision`（40 字元 commit SHA，取自寫出時的 `HEAD`）、`study_directory`（`lab/<YYYY-MM-DD>-<topic>`）。
- **不宣告的項目**：lookback 與 `history_coverage` 由任務類型的 `serving_requirements(declaration)` 從配方推出；高負載門檻的定義屬於輸出契約。

### 6.2 寫入與讀取

| 函式 | 行為 |
| :--- | :--- |
| `platform_artifact(task, model, training_data, *, as_of, commit=None) -> DeclaredModel` | 組成平台出處的宣告；代表點與權重取自 `[training.weather]`，其餘取自模型的 `recipe()` 與任務設定的身分。`{task_id}__model` asset 以它寫出訓練結果，`commit` 傳最新一筆工作樹更新紀錄的 commit（[Dagster 排程](dagster-schedules.md)） |
| `write_handoff_artifact(directory, model, *, task, training_data, reference_points, source, checkout)` | 寫出研究出處的成品。`source`（`HandoffSource(freeze_sha256, frozen_at, study_directory)`）是凍結資料與研究目錄，`source_revision` 一律取 `checkout` 的 `HEAD`，不由呼叫端傳入。`checkout`（`GitCheckout`）有未提交的變更（`git status --porcelain` 非空，含未追蹤檔案）時拋 `UncommittedChangesError`，不寫入任何檔案 |
| `DeclaredModel(model, declaration)` | `predict` 交給模型；`save(directory)` 先寫原生模型檔，再寫 `declaration.json` |
| `read_artifact(directory) -> DeclaredModel` | 解析宣告，交由宣告指名的任務類型 `load(directory, declaration)`；任務類型未註冊時拋 `UnknownTaskTypeError`，原生檔與宣告不一致時拋 `ValueError` |
| `serving_inputs(declared) -> ServingInputs(requirements, weather)` | 由宣告推出輸入需求與加權天氣（`WeatherSpec`）；天氣欄位不在輸入目錄、或代表點不在擷取目錄時拋 `ValueError` |
| `task_serving_inputs(task) -> ServingInputs(requirements, weather)` | 由任務設定的 `[training]` 推出平台訓練的模型將會宣告的輸入，不必先訓練；供還沒有模型的呼叫端使用（[滾動起點回測](lab.md#2-滾動起點回測labbacktestpy)的起點檢查）。已有模型時一律用 `serving_inputs` |

一致性測試（`tests/unit/test_task_type_conformance.py`）對 registry（`TASK_TYPES`）的每個任務類型檢查：保存後再載入的預測一致、只寫入非執行格式、輸出欄位符合宣告的輸出契約、輸入需求取自宣告、任務設定推出的輸入等於訓練後宣告的、通過可服務檢查（§7）、載入期間不反序列化 pickle；registry 多出沒有測試案例的任務類型即失敗。每個任務類型在每個格式版本都有一份黃金成品 `tests/fixtures/artifacts/<task_type>/format_v<N>/`，旁邊的 `format_v<N>_predictions.json` 記錄寫出時對一致性測試案例的預測；測試載入黃金成品並比對預測，registry 多出沒有黃金成品的任務類型同樣失敗。

### 6.3 三份清單

三份清單都採「名稱即契約，只增不改」：名稱一旦被平台存放的成品引用，語意就不再改；改語意用新名稱（[三層形狀契約說明](../explanation/three-layer-handoff-shape-contract.md)）。

- **特徵詞彙**（`contracts/vocabulary.py` 的 `FEATURE_KINDS`；`feature_params(kind, params)` 以種類的 schema 驗證參數，未知種類拋 `UnknownFeatureKindError`）：

| 種類 | 參數 | 意義（欄位名稱同 `features/transformers.py`） |
| :--- | :--- | :--- |
| `calendar` | — | 目標小時的 `hour`、`dayofweek`、`month`、`is_weekend`、`hour_sin`、`hour_cos` |
| `day_off` | — | `is_day_off`：目標小時的日期在台灣是放假日 |
| `weather` | `fields` | 目標小時的各加權天氣欄位 |
| `load_lag` | `hours` | `load_mw_lag_<h>`：恰好 h 小時前的負載，沒有則為缺值 |
| `load_rolling` | `windows` | `load_mw_rolling_mean_<w>`、`load_mw_rolling_std_<w>`：`[小時 - w, 小時)` 內已觀測負載的平均與樣本標準差（只有一筆時為 0） |
| `anchor_load` | — | `anchor_load_mw`：錨點的負載 |
| `anchor_load_lag` | `hours` | `load_mw_lag_<h>`：錨點前恰好 h 小時的負載，沒有則為缺值 |
| `anchor_load_rolling` | `windows` | `load_mw_rolling_mean_<w>`、`load_mw_rolling_std_<w>`：`(錨點 - w, 錨點]` 內已觀測負載的平均與樣本標準差（只有一筆時為 0） |
| `anchor_high_load_threshold` | — | `threshold_mw`：高負載預警契約在錨點的高負載門檻 |
| `lead_hours` | — | `lead_hours`：錨點到目標小時的時數 |
| `load_window` | `hours` | `load_mw_t-<k>`（k = hours - 1 … 0）：以評分小時結束、長 hours 小時的時間窗內每小時的負載；缺任一小時的時間窗不評分 |
| `weather_window` | `fields` | `<field>_t-<k>`：時間窗內每小時的各加權觀測天氣欄位，最多向前補 2 小時，缺口更長的時間窗不評分 |
| `weekend_window` | — | `is_weekend_t-<k>`：時間窗內每小時是否為週末 |
| `window_end_cycle` | — | 時間窗結束小時的 `hour_sin`、`hour_cos`、`dayofweek_sin`、`dayofweek_cos` |

- **輸入目錄**（`contracts/input_catalog.py`）：序列 `SERIES`（`hourly_actual_load` × `nationwide`）、天氣欄位 `WEATHER_FIELDS`（`temperature`、`relative_humidity`，即整條 serving 路徑都有降級的欄位）、代表點 `reference_points()`（CWA 擷取目錄 `CWA_LOCATION_ALLOWLIST`）、天氣模式 `WeatherInput`（`forecast`、`observed`）、日曆 `CALENDARS`（`taiwan_holidays`）。
- **輸出契約**：§5。

部署注意：沒有宣告（`declaration.json`）的模型不接軌（§4），三個任務類型（動態視界預報、高負載預警、用電型態異常偵測）皆然；該任務沒有生效紀錄，API 回報未訓練、已發布預報不發布，要由平台訓練一次才有成品。生效紀錄指到沒有宣告的模型時，可服務檢查不通過，API 啟動失敗。

## 7. 可服務檢查（`ml_tasks/servability.py`）

`check_servability(directory, task, *, expected_sha256=None, source_revision_on_dev=None, task_types=TASK_TYPES, max_total_bytes=MAX_TOTAL_BYTES) -> ServabilityReport` 回答「現有平台能不能服務這份成品」（[ADR-0019 §2.7](../adr/0019-serve-models-by-declaration-with-platform-owned-inference.md)、[ADR-0020 §2.7](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#27-信任邊界不載入可執行格式)）。它是純函式，不讀資料庫、不寫檔：研究空間的預檢、平台的正式檢查與平台每次載入模型（§4.2）共用它，只有平台的結果算數。正式檢查（平台訓練的結果、交付包）寫入 `servability_report`；載入時的檢查不寫。成品一律當成非信任位元組。

- `expected_sha256`：呼叫端持有的目錄雜湊（§4 的 `model_directory_sha256`）。不符時報告只有 `servability-sha256-mismatch`，不解析任何檔案內容。
- `source_revision_on_dev`：回答研究出處的 `source_revision` 是否在開發分支上的函式。預檢與載入時的檢查傳 `None`，不判這條規則；平台對交付包的正式檢查由交付紀錄的祖先檢查提供。
- `task_types`：任務類型 registry；每個任務類型以 `artifact_files` 宣告 `declaration.json` 以外允許的原生檔案（`recursive_regression` 與 `direct_classification`：`model.txt`；`unsupervised_reconstruction`：`model.npz`）。

### 7.1 三段

前一段有違規就不進下一段；`ServabilityReport.stage` 是最後執行的一段。

1. **靜態**：雜湊、檔案、大小與宣告，不執行任何東西，一次列出這一段的全部違規。只讀取非符號連結、不超過 1 MiB 的 `declaration.json`；檔案白名單以外的檔案、子目錄與符號連結一律拒絕；總大小上限 `MAX_TOTAL_BYTES`（200 MiB），zip 格式（如 `.npz`）只讀 zip 目錄、以解壓後的大小計。
2. **載入**：宣告指名的任務類型 `load(directory, declaration)`；任何例外都是違規。
3. **試推論**：依任務類型由宣告推出的輸入需求（`serving_requirements`），在訓練截止所在小時合成每日週期的負載與天氣，經預測輸入關卡（§2）以輸出契約的 `max_horizon_hours` 預測兩次，不用真實資料。預報天氣的任務列數須等於時程，觀測天氣的任務至少一列；欄位須恰為輸出契約的欄位、無缺值、型別相符；兩次結果須相同。

### 7.2 規則代碼

每條違規 `Violation(rule, path, message)` 帶規則代碼、宣告中的路徑（如 `features[1].kind`、`inputs.weather.reference_points[0].alias`；檔案違規為檔名；與整份成品有關時為空字串）與說明。報告以 `to_json()`（`servable`、`stage`、`violations[{rule, path, message}]`）與 `to_text()` 輸出。

| 段 | 規則代碼 | 違規情形 |
| :--- | :--- | :--- |
| 靜態 | `servability-sha256-mismatch` | 目錄雜湊與預期值不符；不符時不解析任何檔案內容 |
| 靜態 | `servability-file-not-allowed` | 任務類型的檔案白名單以外的檔案、子目錄或符號連結；路徑不是目錄 |
| 靜態 | `servability-size-exceeded` | 總大小超過上限；壓縮格式以解壓後的大小計 |
| 靜態 | `servability-declaration-schema` | 沒有一般檔案的 `declaration.json`、超過 1 MiB、不符合它的 `format_version` 的 schema 或 `format_version` 不受支援；特徵參數不符合種類的 schema。每個 schema 錯誤各一條 |
| 靜態 | `servability-task-mismatch` | 宣告的 `task_id` 不是受檢的 ML 任務 |
| 靜態 | `servability-task-type-unregistered` | 任務類型未註冊 |
| 靜態 | `servability-output-contract-mismatch` | 宣告的輸出契約與任務設定不同，或任務類型不能產出它 |
| 靜態 | `servability-feature-kind-unsupported` | 配方引用了任務類型不能解譯的特徵種類 |
| 靜態 | `servability-input-not-in-catalog` | 輸入宣告引用了輸入目錄（§6.3）以外的序列、主體、天氣欄位、代表點或日曆 |
| 靜態 | `servability-task-type-params-schema` | 任務類型參數不符合任務類型的 `task_type_params_model` |
| 靜態 | `servability-horizon-too-short` | 最大時程短於輸出契約承諾的範圍 |
| 靜態 | `servability-training-cutoff-after-freeze` | 研究出處的訓練截止晚於凍結時刻 |
| 靜態 | `servability-source-revision-not-on-dev` | `source_revision_on_dev` 判定研究出處的 commit 不在開發分支上；預檢與載入時的檢查不判 |
| 載入 | `servability-load-failed` | 任務類型的推論端無法載入 |
| 試推論 | `servability-inference-failed` | 合成輸入過不了預測輸入關卡，或預測時拋出例外 |
| 試推論 | `servability-output-shape` | 列數不對、缺少契約欄位、有缺值或型別不符 |
| 試推論 | `servability-output-field-not-in-contract` | 產出了輸出契約以外的欄位 |
| 試推論 | `servability-nondeterministic` | 同一輸入兩次預測的結果不同 |

`tests/unit/test_servability.py` 對每個規則代碼各有一個會觸發它的案例。

### 7.3 信任邊界

允許的載入呼叫只有三個；新格式隨任務類型的 PR 加進這份清單、§4 的格式清單與黃金 fixture。

| 載入呼叫 | 讀取 |
| :--- | :--- |
| `json.loads(...)`（路徑的 `read_text`／`read_bytes` 只能直接作為它的引數） | `declaration.json` |
| `np.load(..., allow_pickle=False)` | `.npz` |
| `lgb.Booster(model_file=...)` | LightGBM 文字格式 `model.txt` |

- **靜態**（`tests/unit/test_model_persistence_boundary.py`）：以 AST 限定 `src/shiro_mlops/task_types/` 只能經上表讀檔，攔下 `open`、`pickle`、`joblib`、`torch.load`、`pd.read_*` 等其他讀取；並攔下 `src/` 經 MLflow flavor 的 `log_model`／`load_model` 保存或載入模型。`src/` 的每個 `np.load` 都須明寫 `allow_pickle=False`。
- **執行期**（`tests/unit/test_task_type_conformance.py`）：載入成品期間以 `sys.addaudithook` 攔截 `pickle.find_class`。正式行程不裝 audit hook。
- 兩道測試都不掃 `lab/`，各有一個會被攔下的反例。

## 8. 評估閘門（`ml_tasks/gate.py`）

平台訓練的結果與交付包要在最近的真實資料上不劣於（交付包：嚴格優於）對手，才能取代它（[ADR-0020 §2.3](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#23-評估閘門) 與 2026-11-30 的 Notes）。判定一律由平台重算：雙方都經 runner 的標準路徑（`ServingAnchor`／`predict_prepared`，§3）在每個起點 `T` 以 `as_of=T`、輸入以 `known_by=T` 取用，由輸出契約的評分器（§5）以最終的實際負載評分；成品附帶的評估一概不採信。

### 8.1 評估窗與評分

- **起點**：加入已發布預報的任務共用的發布時刻（每小時第 15 分，`ISSUE_MINUTE`）。評估窗取晚於雙方訓練截止（§6.1）中較晚者、落在 `as_of` 往前 `GATE_WINDOW`（14 天，與驗證窗相同）之內，而且第一個目標小時（起點所在小時的下一小時）已有實際負載的起點（`evaluation_window`）。實際負載取 `as_of` 以前的最終值（`known_by=None`）。
- **配對足夠**：配對是模型實際預測出來、而且目標小時已有實際負載的一列；提前時數從起點所在小時起算（與 §5 的評分器、`lab/backtest.py` 的標準回測相同）。負載曲線與高負載預警每個 serving 產得出的提前時數（見下「預測」），都要在 `MIN_PAIR_DAYS = 7` 個不同日期的起點上有配對；異常旗標通過關卡的起點要涵蓋 7 個日期。檢查兩次（§8.2）：先看**評估窗本身**是否足夠，以對手在它通過預測輸入關卡的起點上產出的配對計算（對手是 naive 基準時，以評估窗內所有有負載起點的起點、serving 到得了而且有實際負載的每個目標小時計算）；再看**共同起點**（見下）是否足夠，候選與對手各自產出的配對都要足夠。哪些列算是配對由契約的 `scored_on.pair_days`（§5）回答，天數門檻與檢查的順序屬於閘門。兩次檢查由 `pair_sufficiency(contract, last_leads, candidate, opponent, actual) -> PairSufficiency(enough_window, enough_pairs)` 一起算出，只收記憶體內的資料；兩次檢查因對手是 naive 基準或模型而有的差異，只在那裡分支。任一次不足都判 `inconclusive`；評估窗足夠而候選通過關卡的起點少於對手時，在第二次檢查之前先判 `failed`。
- **預測**：負載曲線與高負載預警在每個起點照 serving 的方式預測：從 `ServingAnchor`（§3）在 `as_of=T` 取得的負載起點（錨點）預測 168 小時（`max_horizon_hours`，API 與發布排程的上限），或到最後一個實際負載小時，取較早者。提前時數從起點所在小時起算，所以錨點落後起點所在小時幾個小時，最後幾個提前時數就沒有預測，不計分也不要求配對（例：`hh` 的負載在 `(hh+1):05` 才寫入，`hh:15` 的起點錨點為 `hh-1`，預測到提前 167 小時，核心指標是提前 1–167 小時的平均）。起點到得了的最後一個提前時數是 `last_lead_hour(max_horizon_hours)`；要求配對的提前時數是 1 到評估的起點中最遠的那一個。起點當下沒有任何已知負載，或負載起點過舊時，`ServingAnchor` 拒絕它：雙方都以同一個原因記為被拒，它不列入配對檢查；沒有任何有錨點的起點時配對不足。雙方的錨點相同，宣告相同輸入時共用一次讀取。異常旗標以 `horizon_hours=1` 評分起點當下最新的時間窗，另依 §5 的 `scored_on.injections` 對負載歷史注入三種合成異常各評分一次。`ServingAnchor` 或預測輸入關卡拒絕的起點記入該方的 `rejected_origins`（起點與原因）。
- **共同起點**：核心指標只在雙方都通過預測輸入關卡的起點上計算；naive 基準由契約的 `scored_on.naive_score`（§5）在同一組起點上計算（負載曲線、高負載預警以候選的配對為準）。naive 基準不經關卡，不會被拒。

### 8.2 勝出規則（`judge`）

`judge(candidate, opponent, rule, *, enough_window, enough_pairs) -> Judgement(verdict, reason)` 依序判定，第一條成立即定案；`rule` 是 `WinRule(provenance, higher_is_better, tolerance)`，核心指標的比較（第 6、7 條）由它的 `compare` 判定；`Standing(core_metric, admitted_origins=None, qualified=True)` 是一方的結果，`admitted_origins` 為 `None` 表示 naive 基準。`enough_window` 與 `enough_pairs` 是 §8.1 的兩次配對檢查，由 `pair_sufficiency` 算出：

1. 評估窗本身不足（`enough_window` 為否）：`inconclusive`，不論雙方通過關卡的起點數。資料不足不讓候選落敗，資料足夠後重評（例：訓練截止之後只有 10 天的起點）。
2. 候選通過關卡的起點數少於對手：`failed`，不論核心指標，也不論共同起點上的配對是否足夠（同一組起點，比例與個數等價）。例：對手 310、候選 300，或對手 310、候選 50。對手是 naive 基準時不判。
3. 共同起點的配對不足（`enough_pairs` 為否）：`inconclusive`。
4. 任一方核心指標無法計算（例如評估窗內沒有任何高負載的小時）：`inconclusive`，不判 `failed`。
5. 候選未達契約的必要條件（`Score.qualified`，例如異常旗標的誤報率上限）：`failed`；只有對手未達時：`passed`。
6. 平台訓練的結果：在相對容忍幅度 `[gate] tolerance`（§1）內即 `passed`，打平亦同（選較新的）。越低越好時上限為對手 × (1 + tolerance)，越高越好時下限為對手 × (1 − tolerance)。例：對手 MAPE 5.00、容忍 5%，候選 5.20 通過、5.30 落敗；對手 F1 0.80，候選 0.77 通過（下限 0.76）。
7. 交付包：必須嚴格優於對手，打平即 `failed`。

### 8.3 判定與沿用

| 函式 | 行為 |
| :--- | :--- |
| `GateMatch(task, candidate, opponent, provenance, as_of)` | 一次比較的雙方與條件：`candidate`／`opponent` 為 `Contender(sha256, model)`，`opponent` 為 `None` 時對手是 naive 基準（冷啟動）；`provenance` 是候選的出處種類，決定勝出規則（§8.2）；評估窗以 `as_of` 為終點 |
| `evaluate_gate(match, runtime) -> GateEvaluation` | 評估一場 `GateMatch` 一次，不寫紀錄；閘門、監控與研究空間的預覽都經這個入口。結果含判定與原因、核心指標名稱、評分器版本、容忍幅度（交付包為 `None`）、評估窗的第一與最後起點與起點數、雙方的 `ContenderScore`（`score`、`admitted_origins`、`rejected`），以及 naive 基準的 `Score`（有對手時仍列出，不參與判定）；`to_verdict(task_id, evaluated_at=...)` 轉為 `gate_verdict` 的一列 |
| `gate_candidate(match, runtime, verdicts, *, clock=taiwan_now, evaluate=evaluate_gate) -> GateOutcome(recorded, evaluated)` | 先以 `standing_verdict` 找現有判定：候選已有 `failed` 時直接回傳，不論對手是誰都不再評估；同一對手與評分器版本已有 `passed` 時沿用。否則評估並寫入一筆新判定（`inconclusive` 每次都重評、另寫一列）。`evaluated` 表示這次是否評估；`evaluate`（`GateScoring`）是評分函式，沿用既有判定時不會呼叫 |
| `standing_verdict(verdicts, *, opponent_sha256, scorer_version)` | 一個候選的判定（由舊到新）中仍然算數的那一筆：最早的 `failed`，否則最新一筆對 `opponent_sha256` 與 `scorer_version` 仍然有效的 `passed`；都沒有時為 `None` |
| `verdict_holds(verdict, *, opponent_sha256, scorer_version)` | `passed` 的判定是否仍可讓候選取代 `opponent_sha256`：對手與評分器版本都要相同，否則視同過時，要對目前的對手重評（釘選的交付包由 §10.2 的 sensor 觸發） |

判定寫入 `gate_verdict`（[資料契約 §3.8](data-contracts.md#38-閘門判定-gate_verdict)）。評分器版本是輸出契約的 `scorer_version`（§5）：改版後，舊版本的 `passed` 都過時。

### 8.4 平台模型與平台訓練

- **平台模型是哪一份**（`ml_tasks/platform_model.py` 的 `platform_model(task_id, *, activations, verdicts) -> PlatformModel | None`；呼叫者讀快照的 `platform`、`platform_sha256`，§4.2）：依時間重播平台紀錄，取下列事件中最近的一筆：平台訓練結果的 `passed` 判定，而且它的對手正是當時的平台模型（冷啟動時為 `None`）；出處種類為 `platform` 的 `rollback` 生效紀錄；`grandfathered` 生效紀錄。交付包的判定與生效不改變平台模型。沒有任何事件時為 `None`（冷啟動）。`PlatformModel(sha256, basis, basis_record_id)` 帶著讓它成為平台模型的那一筆：判定為 `gate` 與判定的 `id`，生效紀錄則沿用該筆的依據與 `basis_record_id`；reconciler 讓它生效時照抄（§9.2）。
- **平台訓練**：`{task_id}__model` 訓練後，把結果交給 `CandidateEvaluator.evaluate_training_result`（§8.5）依序做可服務檢查、閘門與存入，對手為目前的平台模型（以 `ModelVersions.load_platform` 載入，§4.2）；資產自己只負責訓練、編排與呈現，見 [Dagster 排程](dagster-schedules.md)。平台模型不在存放區、雜湊不符或未通過可服務檢查（例如平台升級後）時，run 在評估之前失敗，不寫判定、不存入結果；之後的訓練同樣失敗，直到退回先前服務過、而且仍可服務的平台模型（§9.2）；還在用第一份平台模型的任務沒有退回目標，要讓那一份重新可服務（例如修正平台的變更）。`passed` 的結果存入模型存放，它的判定即讓它成為平台模型；被它取代的前一個平台模型從未服務過時，隨即以 `ModelVersions.remove_replaced_platform_model` 刪除（§4.1）。期望狀態檔只在這時讀取（它的 `pinned_model` 不刪），閘門與存入都不讀它；讀不到或不合 schema 時 run 不失敗，被取代的模型留著，原因與檔案隨結果回傳（`replaced.kept_because`），由資產以 warning 寫進 log，交給每日清理（[Dagster 排程](dagster-schedules.md) 的 `platform_model_cleanup_job`），清理讀不到同一個檔案時明確失敗。訓練不寫生效紀錄。沒有釘選時由 reconciler 讓它生效；釘選期間照常訓練，勝出的結果待命，現役模型不變（[ADR-0020 §2.2](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#22-現役模型平台模型與排程重訓)）。
- **已知限制**：`unsupervised_reconstruction` 的判定門檻取自驗證期的校準日（§2），平台訓練的結果因此在評估窗的一半日期上用過資料；其餘任務類型只以驗證窗之前的資料擬合。

### 8.5 候選模型的評估（`ml_tasks/candidate_evaluation.py`）

`CandidateEvaluator` 擁有候選模型的把關順序：可服務檢查並記錄 → 載入候選與對手 → 進閘門並寫入判定。它不判斷何時該評估，也不認識 Dagster、MLflow 與全域設定。兩種出處的候選都經它評估：平台訓練的結果由 `{task_id}__model` 觸發（§8.4），模型交付包由 `HandoffEvaluator` 觸發（§10.2）。

以 `open_candidate_evaluator(engine, models, *, clock=taiwan_now, evaluate=evaluate_gate) -> CandidateEvaluator` 建構。`models` 是呼叫者開啟的 `ModelVersions`（§4.2），所以開啟它不會接軌既有模型。`clock` 只決定閘門判定的時刻，可服務檢查的時刻由 `ServabilityReportStore` 決定；`evaluate` 是評分函式，原樣交給 `gate_candidate`（§8.3）。

| 操作 | 做什麼 | 對手 |
| :--- | :--- | :--- |
| `evaluate_training_result(task, model, directory, runtime, *, as_of) -> TrainingResultEvaluation(sha256, servability, gate, installed, replaced)` | 把 `model`（`DeclaredModel`）寫入 `directory`、計算雜湊，在這個目錄上以 `check_servability`（§7）檢查，報告寫入 `servability_report`；可服務才進閘門，否則 `gate` 為 `None`。`passed` 才存入模型存放（`installed` 為存放的目錄，否則 `None`），再處理被取代的平台模型 | 平台模型 |
| `evaluate_handoff(task, sha256, runtime, *, source_revision_on_dev, as_of) -> CheckedHandoff(servability, gate)` | 以 `ModelVersions.check_handoff`（§4.2）檢查，報告寫入 `servability_report`；可服務而且這份交付包在這個任務還沒有任何判定時進閘門，否則 `gate` 為 `None`。祖先規則依呼叫者傳入的 `source_revision_on_dev` 判定 | 現役模型 |
| `reevaluate_handoff(task, sha256, runtime, *, as_of) -> GateOutcome` | 只進閘門，不另寫檢查紀錄 | 現役模型 |

- 現役模型取自最新一筆生效紀錄，依它的出處種類載入；平台模型取自快照（§4.2）。沒有對手時和 naive 基準比。
- `directory` 是呼叫者給的空目錄，存續由呼叫者管理；不論判定，成品都留在裡面，平台訓練之後從同一個目錄記錄到 MLflow。
- `replaced` 為 `ReplacedModel(sha256, removed, kept_because)`，沒有勝出或沒有取代任何平台模型時為 `None`。`removed` 表示已立即刪除（§4.1）；期望狀態檔讀不到時 `removed` 為 `False`，`kept_because` 是原因，服務過或被釘選而保留時 `kept_because` 為 `None`。
- 平台訓練結果的順序：寫檢查紀錄 → 載入對手 → 寫判定 → 存入 → 讀期望狀態檔 → 刪除被取代者。
- 不可服務不是例外：報告在回傳值裡。候選或對手載入不了時拋 `ModelLoadError`（§4.2），不寫判定；`evaluate_training_result` 與 `evaluate_handoff` 這時已經寫下檢查紀錄。

## 9. 期望狀態與核對（`ml_tasks/serving_state.py`、`ml_tasks/reconciler.py`）

依 [ADR-0020 §2.4](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#24-期望狀態在-repo平台紀錄在資料庫)：期望狀態在 repo，以 PR 修改；reconciler 讀期望狀態與平台紀錄，驗證通過才寫生效紀錄（[資料契約 §3.6](data-contracts.md#36-生效紀錄-activation)）。Dagster 的 sensor 與 smoke check 見 [Dagster 排程](dagster-schedules.md)。

### 9.1 期望狀態檔（`serving/<task_id>.toml`）

每個 ML 任務一份，放在 repo 根目錄的 `serving/`，與 `tasks/` 一樣由 `REPO_ROOT` 解析（`settings.serving_dir`）。檔名即 `task_id`。熱生效：讀者每次評估都經 `ModelVersions.desired_state(task_id)`（§4.2）重讀，不必重啟。

| 欄位 | 規則 |
| :--- | :--- |
| `pinned_model` | 選填，64 字元小寫十六進位的 SHA-256；省略表示沒有釘選，由平台模型服務 |
| `auto_train` | 必填布林（不接受字串）；`false` 時 `{task_id}__training_schedule` 以 `SkipReason` 略過並說明原因，手動執行 `{task_id}__training_job` 不受影響 |

未知欄位一律拒絕。`desired_state` 回傳 `ServingState(task_id, pinned_model, auto_train)`；檔案不存在、不是 TOML 或不符 schema 時一律拋 `ServingStateError`，訊息含 `serving/<task_id>.toml` 與欄位。要不要容忍由呼叫者決定：

| 呼叫者 | 讀不到期望狀態時 |
| :--- | :--- |
| 平台訓練刪除被取代的平台模型（§8.4） | run 不失敗，保留該模型並以 warning 寫出原因 |
| API 的就緒檢查（[REST API §2](rest-api.md#2-就緒狀態檢查)） | 不影響就緒，`desired_error` 是原因，與沒有期望的模型區分 |
| smoke check 的 `{task_id} desired state` | 該項檢查為 `FAIL`，訊息含原因，其餘檢查照常 |
| reconciler 與交付評估的 sensor、訓練排程、監控、每日的平台模型清理 | tick 或 run 失敗 |

`load_serving_states(directory)` 一次讀整個目錄，供離線測試使用。離線測試（`tests/unit/test_serving_state.py`）檢查每份檔案符合 schema，以及 `tasks/` 與 `serving/` 的 `task_id` 一對一，任一邊多出或缺少即失敗；並以 `pinned_only_problem(task, desired) -> str | None` 檢查只能靠釘選上線的任務（沒有 `[training]`）有 `pinned_model`、而且不是 `auto_train = true`，違反時回傳指出欄位的訊息。既有三個 ML 任務皆有 `[training]`、`auto_train = true`、沒有釘選。

### 9.2 核對規則

核對是 `ModelVersions`（§4.2）的操作：`plan(task, desired=None) -> Reconciliation` 只判定不寫入，`reconcile(task) -> Reconciliation` 判定為可生效時寫一筆生效紀錄。兩者都先讀期望狀態檔，再取一份快照，現役模型、平台模型、是否生效過、是否在存放區與判定都取自這份快照；要同時回報期望狀態的呼叫者（監控、交付評估）把已讀到的 `desired` 傳給 `plan`，不再讀一次。`ml_tasks/reconciler.py` 的 `Reconciler` 是它的內部實作，只判定，生效紀錄由 `ModelVersions` 寫入；其他 module 不建構它。現役模型是該任務最新一筆生效紀錄指到的 SHA（沒有時為 `None`）。

| 期望 | 目標 | 生效條件（依序檢查） | 生效紀錄 |
| :--- | :--- | :--- | :--- |
| 沒有 `pinned_model` | 平台模型（§8.4） | 在 `DATA_DIR/models` 且雜湊相符；可服務檢查通過。不再過閘門 | `platform`，依據沿用讓它成為平台模型的那一筆 |
| `pinned_model` 在同一個 `task_id` 下生效過、不是現役模型（退回） | 該 SHA，出處種類取自它最近一筆生效紀錄 | 在該出處種類的存放區且雜湊相符；可服務檢查通過。不看判定 | 同一出處種類、`rollback`，`basis_record_id` 為該 SHA 最近一筆生效紀錄 |
| `pinned_model` 從未生效過 | 交付包 | 在 `DATA_DIR/handoffs` 且雜湊相符；有對目前現役模型（沒有時為 naive 基準）仍然有效的 `passed` 判定（`standing_verdict`，§8.3）；可服務檢查通過 | `handoff`、`gate`，`basis_record_id` 為該判定 |
| 沒有 `pinned_model`，任務沒有 `[training]` | — | 一律拒絕（`reconcile-pin-required`） | — |

- 目標已是現役模型時不寫（`in_effect`）。沒有釘選、也還沒有平台模型時不寫（`nothing_to_serve`），現役模型照舊。
- **解除釘選**：回到平台模型即上表第一列，不過閘門，也不寫新的判定。
- **釘選期間的平台訓練**：勝出的結果成為待命的平台模型（§8.4），不寫生效紀錄；解除釘選後才生效。
- **判定過時**：交付包的 `passed` 是對另一個對手或另一個評分器版本得出的，以 `reconcile-stale-verdict` 拒絕並等待重評（重評由交付評估的 sensor 觸發，§10.2）。對目前現役模型的新判定寫入後，下一次核對即依它決定：`passed` 則生效，`failed` 則以 `reconcile-no-passing-verdict` 拒絕。
- **平台 commit**：寫入的生效紀錄 `platform_commit` 取自最新一筆工作樹更新紀錄（`WorktreeUpdateStore.latest_commit()`），沒有時為 `NULL`；平台訓練的成品宣告 `provenance.commit` 取自同一處（§6）。
- **退回**：資格只看生效紀錄，不分出處種類，也不限於緊鄰的上一份；當初輸給現役模型的 SHA 也能退回。「既有模型接軌」的那一份也可以退回。從未生效過的平台模型（例如釘選期間待命的那一份）不能釘選：它不在交付包存放區，以 `reconcile-model-not-stored` 拒絕，`detail` 說明它從未服務過；要讓待命的平台模型服務，解除釘選即可。
- **退回平台模型**：出處種類為 `platform` 的 `rollback` 生效紀錄同時讓被釘住的那一份重新成為平台模型（§8.4），之後的平台訓練和它比。退回生效時正在跑的訓練，對手是被退掉的那一份；它的 `passed` 判定在重播時因對手已不是平台模型而不算數，結果存入了也只是從未服務過的平台模型，由清理刪除（§4.1）。解除釘選後回到這時的平台模型，不過閘門。
- **只能靠釘選上線的 ML 任務**：沒有 `[training]` 的任務沒有平台模型可以退回，所以不能解除釘選，只能改釘（通常就是退回）或下架。CI 被繞過、期望狀態沒有 `pinned_model` 時以 `reconcile-pin-required` 拒絕，舊的現役模型繼續服務。它的第一份釘選和 naive 基準比（冷啟動，§8.3）。

`Reconciliation` 的欄位：`task_id`、`outcome`（`ReconcileOutcome`：`in_effect`、`activated`、`pending`（只出現在 `plan`）、`rejected`、`nothing_to_serve`）、`desired_sha256`、`serving_sha256`、`detail`、`rejection`（僅 `rejected`）、`activation`（僅 `activated`）；`summary()` 是一行的摘要，含拒絕理由的代碼。

### 9.3 拒絕理由（`ReconcileRejection`）

拒絕時不寫生效紀錄，舊的現役模型繼續服務。

| 代碼 | 情形 |
| :--- | :--- |
| `reconcile-model-not-stored` | 目標 SHA 不在這個 ML 任務的存放區（平台模型在 `DATA_DIR/models`，交付包在 `DATA_DIR/handoffs`） |
| `reconcile-sha256-mismatch` | 重新雜湊的結果與目錄名不符 |
| `reconcile-not-servable` | 可服務檢查（§7）未通過；`detail` 含報告全文 |
| `reconcile-no-passing-verdict` | 沒有 `passed` 的判定：尚未評估、`failed`（終局）或 `inconclusive` |
| `reconcile-stale-verdict` | `passed` 的判定已過時（對手或評分器版本不同），等待重評 |
| `reconcile-pin-required` | 只能靠釘選上線的 ML 任務（沒有 `[training]`）沒有 `pinned_model` |

`reconcile-model-not-stored` 也涵蓋已被清理（§4.1）的平台模型：退回的目標已不在 `DATA_DIR/models` 時以它拒絕。

### 9.4 下架與重新上架

下架以同一個 PR 刪除 `tasks/<task_id>.toml` 與 `serving/<task_id>.toml`（一對一的離線測試仍成立），主機更新指令重啟 API、重新載入 Dagster 之後不再提供這個 ML 任務；reconciler 與清理只處理已部署的任務，所以不再核對它，也不刪它的成品。生效紀錄、判定與報告都不刪，交付包與平台模型都留在存放區。

以同一個 `task_id` 重新上架仍是同一個 ML 任務：生效紀錄延續，生效過的 SHA 仍可退回（重新做可服務檢查）。生效紀錄沒有「下架」這一筆，所以重新上架後的現役模型仍是下架前最後生效的那一份，直到新的期望狀態生效。步驟見[如何退回、解除釘選與下架 ML 任務](../how-to/roll-back-or-delist-ml-task.md)。

## 10. 交付（`handoff.py`、`ml_tasks/handoff_evaluation.py`）

研究者在主機上以一個指令交付模型交付包；平台在獨立的 run 裡做可服務檢查與評估閘門（[ADR-0020 §2.1、§2.3、§2.6](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#21-交付的是成品不是配方) 與 2026-11-30 的 Notes）。交付包第一次被解析是在這個 run 裡；API 不解析沒有生效紀錄的成品。

### 10.1 指令（`python -m shiro_mlops.handoff`）

從主機的主要 checkout 或它的連結工作樹執行；存放區一律是主要 checkout 的 `DATA_DIR`（`HandoffHost.on_host()`）。拒絕時（`HandoffRefusedError`）不複製、不刪除、不寫紀錄，原因印到 stderr，結束碼 1。

| 子命令 | 行為 |
| :--- | :--- |
| `submit <dir>` | 依序：讀宣告，必須是 `handoff` 出處而且 `task_id` 是已部署的 ML 任務；被引用的凍結檔 `DATA_DIR/lab/freezes/<frozen_at>.sqlite` 必須存在而且 SHA-256 等於宣告的 `freeze_sha256`；凍結檔旁的清單必須讀得出來，而且沒有標明未驗證的來源（[`lab/` 契約 §1](lab.md#1-凍結資料srcshiro_mlopsfreezepy) 的 `unverified_sources`；沒有這個鍵時視為已驗證）；`git fetch origin dev` 後檢查 `source_revision` 是否為 `origin/dev` 的祖先（本機沒有這個 commit 也算不是）；以 `ModelVersions.store_handoff`（§4.2）複製進 `DATA_DIR/handoffs/<task_id>/<sha256>/` 並重新雜湊；寫一筆 `model_handoff`（[資料契約 §3.10](data-contracts.md#310-交付紀錄-model_handoff)），記下祖先檢查的結果。祖先檢查未通過照樣存放與記錄，由正式的可服務檢查判 `servability-source-revision-not-on-dev`。印出存放位置與 SHA-256 |
| `status <sha256> [--json]` | 印出人看的報告，`--json` 改印 JSON：研究出處、各次交付時刻、最新的可服務檢查（`servable`、`stage`、違規）、最新的閘門判定（值、原因、對手 SHA 或 naive 基準、評分器版本、核心指標名稱、雙方與 naive 基準的核心指標、評估窗、雙方被拒的起點）、`pending_days`、`awaiting_verdict`、`ever_activated`、現役模型 SHA，以及 `rollback_sha256s`。研究者把報告貼進釘選的 PR |
| `serving <task_id>` | 印出該 ML 任務現役模型的 SHA-256（最新一筆生效紀錄；沒有時印空行） |
| `delete <sha256>` | 只刪除從未生效、而且不在等待判定的交付包的成品；紀錄都保留。生效過的由 `ModelVersions.delete_handoff`（§4.2）拒絕，等待判定的由本指令依交付紀錄拒絕；兩者都成立時回報生效過 |
| `delete-freeze <file>` | 刪除凍結檔與同名的 `.json` 清單；被任何保留中的交付包（成品仍在 `DATA_DIR/handoffs`）引用時拒絕 |

- **等待判定**（`awaiting_verdict`）：最新一次交付之後還沒有可服務檢查；或最新的檢查可服務、但還沒有任何判定，或最新一筆判定是 `inconclusive`。不可服務的交付包不等待判定，可以刪除，修正後重新交付。
- **已待定的天數**（`pending_days`）：依最新一筆判定決定。它是 `inconclusive` 時，自最後這一段連續 `inconclusive` 的第一筆起算的整天數（`pending_since`），因此通過判定過時、被釘選後對新的對手判 `inconclusive` 的交付包，從那一筆起重新算待定；最新一筆是 `passed` 或 `failed` 時為 `null`。
- **可退回的 SHA**（`rollback_sha256s`，取自 §4.2 的快照）：同一個 ML 任務下有過生效紀錄、成品仍在存放區（依生效紀錄的出處種類）的 SHA，依第一次生效的順序，含目前的現役模型。

### 10.2 評估（`HandoffEvaluator`）

`HandoffEvaluator(models, candidates, records)`：`models` 是 `ModelVersions`（§4.2），`candidates` 是 `CandidateEvaluator`（§8.5），`records` 是 `HandoffRecords(handoffs, reports, verdicts)`。

- `due(tasks, *, today) -> list[DueEvaluation]` 重讀各任務的期望狀態、判定哪些交付包要評估。
- `evaluate(task, sha256, reason, runtime, *, as_of) -> HandoffEvaluation(servability, gate)` 依原因委派給 `CandidateEvaluator`，檢查紀錄與判定都由它寫入：`submitted` 用 `evaluate_handoff`，`inconclusive` 與 `stale_pin` 用 `reevaluate_handoff`。原因是 `inconclusive`、但最新一筆判定已經不是 `inconclusive` 時不做事，兩個欄位都是 `None`。

匯入啟用時，候選或對手讀的來源未通過匯入驗證的評估不評分，三種原因都判 `inconclusive`：op 以 `evaluate` 換上只回報原因的評分函式，把關順序、沿用判定與重評的規則都不變（[Dagster 排程](dagster-schedules.md) 第 12 項）。

對手一律是評估當下的現役模型，沒有時是 naive 基準；判定的 `provenance` 為 `handoff`，必須嚴格優於。

進閘門之前，候選與對手都經 §4.2 載入，所以候選在 `submitted` 的 run 裡檢查兩次：一次是寫入 `servability_report` 的正式檢查，一次是載入時的檢查。任一方載入不了時 run 失敗，不寫判定：重評隔天再到期；`submitted` 的正式檢查已經寫入，不會自動再到期，排除原因後重新執行該 run，或再提交一次相同的交付包。

| `EvaluationReason` | 何時到期 | run 做什麼 |
| :--- | :--- | :--- |
| `submitted` | 一份交付包最新一次交付晚於它最新一次可服務檢查 | 可服務檢查（`expected_sha256` 為存放的 SHA，`source_revision_on_dev` 取最新一次交付的祖先檢查），報告寫入 `servability_report`。可服務而且這份交付包還沒有任何判定時進閘門；相同位元組重新交付只重做檢查，沿用既有判定 |
| `inconclusive` | 最新的檢查可服務、最新一筆判定是 `inconclusive`（之前有過 `passed` 也算），而且最新一筆判定的日期早於今天 | 對現役模型重評一次；第一次有足夠資料的評估即為終局，之後不再到期。`failed` 永不重評 |
| `stale_pin` | 期望狀態的 `pinned_model` 是它，而且 `ModelVersions.plan` 判 `reconcile-stale-verdict`（§9.3）。最新一筆判定是過時的 `passed` 時立即到期，不看日期；是 `inconclusive` 時要等判定的日期早於今天 | 對現役模型重評一次，仍須嚴格優於，落敗即終局；判 `inconclusive` 時成為待定，隔天再到期。沒有被釘選的過時 `passed` 不重評 |

同一份交付包同時符合多項時只取一項，優先序 `submitted`、`stale_pin`、`inconclusive`。`DueEvaluation.run_key` 命名這一次評估：`submitted` 為 `<task_id>/<sha256>/submitted/<交付紀錄 id>`；最新一筆判定是 `inconclusive` 的重評（`inconclusive`，以及待定中的 `stale_pin`）共用 `<task_id>/<sha256>/reevaluation/<日期>`；被釘選而最新一筆判定是過時 `passed` 的 `stale_pin` 為 `<task_id>/<sha256>/stale-pass/<過時判定 id>/<日期>`。sensor 以 run key 避免重複啟動。待定的交付包因此每天最多一個重評的 run：當天先到期的是哪一項、之後現役模型是否又換了一份，都不再啟動第二個，隔天再對當時的現役模型重評；當天才判 `inconclusive` 的也等到隔天。過時的 `passed` 每一筆只重評一次：run 寫入的新判定取代它成為最新一筆；run 沒有留下判定時，隔天以新的 run key 再啟動。Dagster 的 sensor 與 job 見 [Dagster 排程](dagster-schedules.md)。
