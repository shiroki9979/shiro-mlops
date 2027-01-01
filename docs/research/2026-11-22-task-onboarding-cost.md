# 新增 ML 任務與新增任務類型的平台端成本盤點

> - Created: 2026-11-22
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #271](https://github.com/shiroki9979/shiro-mlops/issues/271)、[GitHub #270](https://github.com/shiroki9979/shiro-mlops/issues/270)

本調查對應 [#271](https://github.com/shiroki9979/shiro-mlops/issues/271)「盤點新增 ML 任務與新增任務類型各要改哪些地方」（地圖 [#270](https://github.com/shiroki9979/shiro-mlops/issues/270)，M11）。

- 基準：`origin/dev` `d1f30bf`；行號皆指此 commit

結論先講：**沿用既有任務類型、預測對象為 `nationwide` 時，新增 ML 任務只需一份 TOML，Python 程式 0 行；但這份 TOML 放在 `src/shiro_mlops/tasks/` 之內，另有 1 處測試斷言必改，API 映像要重建，首次訓練後與之後每次重訓後 API 都要重啟。** 新增任務類型（新模型家族）至少要在 `src/` 新增一個任務類型模組並登記到 registry，新相依要進 `uv.lock`，API 與 Dagster 兩個映像都要重建。過去兩次新增任務類型都另外改了 runner 或 API。三個任務類型都由同一個 Python 類別負責訓練、保存、載入與預測，特徵轉換程式來自平台的 `shiro_mlops.features.transformers`；serving 的輸入需求取自任務設定，模型實際使用的配方則取自 `metadata.json`，兩者沒有比對。

## 1. 問題與範圍

分別列出 (a) 新增沿用既有任務類型的 ML 任務（例如另一個預測對象的動態視界預報）、(b) 新增任務類型（新模型家族，例如 XGBoost 或 PyTorch）時，要動的檔案、Dagster 資產與排程、REST 端點、前端、文件與測試。每一項都標明是由任務設定自動推導還是要手寫，以及要不要重建映像或重新部署；另外指出任務類型中訓練程式與推論程式（特徵轉換、保存與載入、預測）耦合的地方。

本文件只陳述事實與取捨，不做決定；決定留給 #275「推論程式碼歸誰、新模型家族怎麼跨進平台」。

## 2. 方法與一手來源

- 逐檔閱讀 `src/shiro_mlops/tasks/`、`pipelines/`、`service/`、`features/transformers.py`、`docker/`、`Makefile`、`frontend/apps/*/src/`、`tests/`、`lab/` 與 `docs/reference/`、ADR-0009／0010／0011。文件與程式不一致時以程式為準，並列在第 9 節。
- **實測 (a)**：在工作目錄加入一份與 `dynamic_horizon_forecast.toml` 相同、只改 `task_id = "onboarding_probe"` 與 `training = "0 2 * * *"` 的 TOML，執行 `uv run pytest tests/`，並檢查 Dagster `defs`、OpenAPI 與 smoke check 的期望排程，之後刪除該檔。基線為 1083 passed／36 skipped；加入後為 1085 passed、1 failed（第 4.1 節）。
- **歷史實證 (b)**：以 `git log` 追溯 ADR-0009 的切片 #69（高負載預警、`direct_classification`）與 #70（用電型態異常偵測、`unsupervised_reconstruction`）的 commit，以及之後修改任務類型介面的 commit（第 5.1 節）。
- 沒有建置 Docker 映像，部署相關的結論來自 Dockerfile、compose 與 Makefile 的內容（第 10 節）。

## 3. 現況：一個任務怎麼被組裝起來

1. `deployed_tasks()` 以 `@cache` 讀取 `TASK_DEFINITIONS_DIR = Path(__file__).parent`，也就是 `src/shiro_mlops/tasks/` 下的每個 `*.toml`（`src/shiro_mlops/tasks/deployed.py:15`、`:24-27`、`src/shiro_mlops/tasks/definition.py:189`）。路徑寫死在套件內，沒有環境變數可以改；docstring 明言「Definitions live beside the code so the image carries them」（`deployed.py:3-4`）。
2. `load_task_definition` 以 `task_type` 查 registry（`definition.py:201`），再以該任務類型的 `params_model`、`health_model` 驗證 `[params]`、`[health]`（`definition.py:214`、`:216`）。registry 是寫死的 tuple（`src/shiro_mlops/tasks/types/__init__.py:11-20`）。
3. Dagster code location 載入時呼叫 `build_task_pipelines(deployed_tasks())`（`src/shiro_mlops/pipelines/definitions.py:44`），API lifespan 呼叫 `ServedTasks.load(deployed_tasks(), ...)`（`src/shiro_mlops/service/api.py:319-326`）。
4. 訓練在 Dagster 程序內進行：`{task_id}__model` 資產呼叫 `fit_task` → `save_model` → MLflow（`src/shiro_mlops/pipelines/task_pipelines.py:203-206`）。serving 在 API 程序內以 `get_task_type(task.task_type).load(directory)` 載入（`src/shiro_mlops/tasks/model_store.py:235`）。兩端執行的是同一個任務類型模組。

## 4. 情境 (a)：新增沿用既有任務類型的 ML 任務

### 4.1 實測：只加一份 TOML

- Dagster 自動出現 `onboarding_probe__features`／`__model`／`__monitoring` 三個資產與 `__training_schedule`／`__monitoring_schedule` 兩個排程；OpenAPI 自動出現 `OnboardingProbeTaskPredictionResponse` 與 `OnboardingProbePredictionItem`；smoke check 的期望排程自動包含新任務，cron 取自 TOML。
- 測試結果：多出 2 個通過的參數化測試（`tests/unit/test_task_pipelines.py:74-75` 依 `deployed_tasks()` 產生），**只有 1 個測試失敗**：`tests/integration/test_api.py:390-395` 以字面值列出 `/health.tasks` 的完整任務集合。
- 新 TOML 的訓練 cron 若與既有任務相同，`tests/unit/test_task_definition.py:105-112`（`test_shipped_tasks_train_at_distinct_times`）會失敗；探針刻意避開了這一點。

### 4.2 由任務設定自動推導（不需手寫程式）

| 面向 | 自動產生的內容 | 來源 |
| :--- | :--- | :--- |
| Dagster 資產 | `{task_id}__features`、`__model`、`__monitoring`；group 為 `task_id`；lineage 依 `target` 對到推算資產 | `task_pipelines.py:115-148`、`:61`、`:160`、`:267` |
| Dagster job | `{task_id}__training_job`（features 與其下游）、`{task_id}__monitoring_job` | `task_pipelines.py:126-135` |
| Dagster 排程 | 兩個排程，cron 取自 `[schedule]`，時區 `Asia/Taipei`；最低累積未達時 `SkipReason`。預設停用 | `task_pipelines.py:314-358`；`docs/reference/dagster-schedules.md` 第 1 項 |
| 共用元件 | 最低累積、負載起點過舊、依時間切分、加權天氣、`requirements()` 推出的 lookback 與歷史涵蓋 | `src/shiro_mlops/tasks/runner.py:133-160`、`:335-336`、`:351-395` |
| MLflow | experiment 與 registered model 名稱等於 `task_id`；run 名稱 `{task_id}_training`；攤平的 `[params]` | `src/shiro_mlops/pipelines/tracking.py:37-43`、`:47-58` |
| 模型目錄 | `DATA_DIR/models/<task_id>/` 與每任務鎖檔 | `model_store.py:32`、`:199-219` |
| REST | `GET /tasks/{task_id}/ready`、`POST /tasks/{task_id}/predict`、`/health.tasks.<task_id>`；item 的天氣欄位跟隨 `weather.fields` | `api.py:164-185`、`:188-254`；`src/shiro_mlops/service/served_tasks.py:103-125` |
| 冒煙檢查 | 期望排程、job selection 邊界、累積與新鮮度檢查、`--task` 選項 | `src/shiro_mlops/pipelines/smoke_check.py:170-187`、`:261`、`:321-356` |
| 研究空間 | `lab.snapshot <task_id>` 可凍結新任務的訓練表 | `lab/snapshot.py:195` |
| 測試 | 參數化的排程測試、`min_hours` fixture、smoke check 測試皆依 `deployed_tasks()` 迭代 | `tests/unit/test_task_pipelines.py:74`、`tests/conftest.py:103`、`tests/unit/test_smoke_check.py:99`、`:146`、`:230` |

### 4.3 要手寫（不是 Python 程式，但仍要人工改）

| 位置 | 內容 | 必要性 |
| :--- | :--- | :--- |
| `src/shiro_mlops/tasks/<task_id>.toml` | 任務設定本身。它在 `src/` 樹內，以 M11「`src/` 要改的程式碼」計算時算 1 個檔案、0 行 Python | 必要 |
| `tests/integration/test_api.py:390-395` | `/health.tasks` 的完整任務集合 | 必要（實測唯一失敗） |
| `tests/unit/test_task_definition.py` | 慣例上每個上線任務有一則 `test_shipped_definition_describes_*`（`:65`、`:85`）；#69 另新增 `tests/integration/test_high_load_alert_runner.py`（+106 行） | 慣例 |
| `docs/reference/ml-tasks.md` §1 | 每個任務的設定值各一段 | 慣例（文件與程式同 PR） |
| `docs/reference/dagster-schedules.md` 第 1 項 | 每個任務的排程、健康門檻與最低累積各一條 | 慣例 |
| `docs/reference/rest-api.md` §1、§4 | `/health` 範例列出所有任務；§4 有各任務的回應範例 | 慣例 |
| `docs/how-to/recover-training-after-load-cold-start.md` | 排程表與各任務門檻（`:39-42`、`:105-106`） | 慣例 |
| 營運操作 | 在 Dagster UI 開啟兩個新排程（預設停用）、手動執行首次 `{task_id}__training_job`、重啟 API 以載入模型 | 必要 |

### 4.4 只靠設定做不到的變體

票上的例子「另一個預測對象的動態視界預報」**不是**純設定變更。以下各點都要動到 `src/` 的 Python 程式：

| 變體 | 現況限制 | 要動的地方 |
| :--- | :--- | :--- |
| 預測對象不是 `nationwide`（例如北部區域） | `subject` 可填任意字串（`definition.py:139`），但目標序列只有 `hourly_actual_load_job` 推算的全台列（`src/shiro_mlops/data/hourly_actual_load.py:110-126` 只加總四區）。runner 一律讀 `raw_taipower_load` 的 `source = 'regional_snapshot_sum'`（`runner.py:531`、`:555`）。TOML 能載入，但最低累積永遠是 0 小時，排程會一直略過 | 新的推算程式與 Dagster 擷取資產（`data/`、`pipelines/`）。區域快照已逐區保存，理論上可以用類似 `scripts/rederive_hourly_actual_load.py` 的方式推算過去的小時（推論，未驗證） |
| 新的目標序列種類 | `target: Literal["hourly_actual_load"]`（`definition.py:140`）；`TARGET_SOURCE_ASSETS` 只有一筆（`task_pipelines.py:61`）；`_fetch_target` 只讀負載表（`runner.py:542-560`）；`TrainingData.load` 固定為 `datetime, subject, load_mw`（`runner.py:52`） | `definition.py`、`task_pipelines.py`、`runner.py`，以及各任務類型對 `load_mw` 欄名的假設 |
| 新的氣象欄位（例如降雨） | `WeatherField = Literal["temperature", "relative_humidity"]`（`definition.py:34`）；特徵管線只認這兩欄（`src/shiro_mlops/features/transformers.py:139-142`、`:158`、`:251-253`）；預報解析與 repository 的欄名對照也寫死（`src/shiro_mlops/data/weather_resolution.py:19-27`、`src/shiro_mlops/data/repository.py:789-805`） | `definition.py`、`transformers.py`、`weather_resolution.py`、`repository.py` |
| 新的氣象代表點 | 預設目錄只有 Taipei、Taichung、Kaohsiung（`src/shiro_mlops/data/cwa_client.py:49-53`），可用環境變數 `CWA_LOCATION_ALLOWLIST`（JSON）擴充（`src/shiro_mlops/core/config.py:72`、`:101-126`） | 不改程式，但要改 `.env` 並重建容器；新點的觀測從那時起才開始累積（ADR-0009 候選方案 E 的理由）。工程主控台的測站配色有 SYNC 註記（`cwa_client.py:48`） |
| 特徵配方加新特徵 | `[params]` 由任務類型的 `params_model` 驗證，未知欄位一律拒絕（`extra="forbid"`）。#96 加入 `day_off` 時改了 `transformers.py`（+28/-3）、兩個任務類型與 Feast 匯出（`0db748c`） | 任務類型模組與 `features/` |
| 要有已發布預報、預報實績、預報檢視 | 寫死為動態視界預報：`ISSUED_FORECAST_TASK = DYNAMIC_HORIZON_FORECAST`（`src/shiro_mlops/pipelines/issued_forecast.py:63`），直接 import `recursive_regression.PREDICTION_COL`（`:56`）；`issued_forecast` 表以 `issued_at` 為主鍵、沒有 `task_id`，步驟欄位是 `predicted_load_mw`（`src/shiro_mlops/core/sql/01_init_hypertables.sql:206-222`）；預報實績配對寫死 `nationwide`（`repository.py:881`） | 資料表 DDL、repository、三個固定資產、預報檢視前端 |
| 要有 Feast 匯出 | 只掛在動態視界預報（`src/shiro_mlops/pipelines/assets.py:55-59`、`:289`；ADR-0009 凍結） | `pipelines/assets.py` |
| 要在前端出現 | 工程主控台只呼叫 `/predict` 與 `/health.model_loaded`，item schema 固定為動態視界預報（`frontend/apps/engineering-console/src/schemas/api.ts:3-18`、`src/lib/api-client.ts:42-51`、`src/components/layout/header.tsx:44`）；預報檢視只讀已發布預報的 JSON（`frontend/apps/forecast-view/src/schemas/published.ts:12`、`:44`）。ADR-0009「前端不做任務泛化」 | 前端程式（手寫）；不改也不會壞 |

### 4.5 部署與重建

| 元件 | 新增 TOML 時 | 依據 |
| :--- | :--- | :--- |
| API 映像 | **要重建**：`Dockerfile.api` 把 `src/` 複製進 `/app` 並以 editable 安裝（`docker/Dockerfile.api:3`、`:21-22`）。compose 雖然把 repo 唯讀掛到 `/workspace`，但只用來讀 `DATA_DIR`（`docker/docker-compose.yml:66`、`:77`）。`Makefile:64-66` 註明「API 與前端映像內含原始碼」，`make compose-up` 一律帶 `--build` | Dockerfile、compose、Makefile |
| Dagster | 本機 compose 把 host checkout 掛到 `/workspace`，覆蓋映像內的 `src/`，並以 `-f /workspace/src/.../definitions.py` 啟動（`docker-compose.yml:101`、`:127`；`docker/Dockerfile.dagster:3`、`:21-22`），所以讀得到 host 上的新 TOML；但 `deployed_tasks()` 有 `@cache`，要重新載入 code location 或重啟容器。慣用的 `make compose-up` 也會一併重建 | compose 設定推論，未實際執行 |
| API 程序 | **首次訓練後要重啟**：模型只在 lifespan 啟動時載入一次（`api.py:319-326`、`served_tasks.py:103-114`），沒有重新載入的機制。之後每次排程重訓都會原子替換磁碟上的模型目錄（`model_store.py:199-219`），但 API 仍服務記憶體中的舊模型，直到下次重啟；可由 `/health.tasks.<id>.model_sha256` 看出 | 程式；操作指南 `docs/how-to/run-full-local-stack.md:94`、`recover-training-after-load-cold-start.md:109` |
| 已發布預報 | 每次 run 都重新載入模型（`issued_forecast.py:147-153`），重訓後立即生效，但只限動態視界預報 | 程式 |
| 雲端 | 不受影響。ADR-0015 規定雲端只放靜態預報檢視；CI 的部署 job 只處理 Terraform 與預報檢視（`.github/workflows/ci.yml`） | ADR-0015、CI |
| 資料門檻 | 預測對象為 `nationwide` 時沿用既有累積，達 `min_training_hours` 即可立刻訓練；不必等待 | `runner.py:133-151` |

## 5. 情境 (b)：新增任務類型

### 5.1 歷史實證：#69 與 #70 實際改了哪些檔案

| commit | 內容 | `src/` 變更（+/-） | 測試與文件 |
| :--- | :--- | :--- | :--- |
| `14bdc25`（#69） | 新增 `direct_classification` | `tasks/types/__init__.py` +2/-1；`tasks/types/direct_classification.py` +337 | `tests/unit/test_direct_classification.py` +263 |
| `e9d7834`（#69） | 部署 `high_load_alert` | `tasks/high_load_alert.toml` +41 | `conftest.py`、`helpers.py`、`test_api.py` +75/-1、新檔 `test_high_load_alert_runner.py` +106、`test_smoke_check.py` +16/-10、`test_task_definition.py` +18。原本只涵蓋動態視界預報的 fixture 與 smoke 測試在這次改為依 `deployed_tasks()` 迭代 |
| `938135d`（#69） | 規格 | — | `docs/SPEC.md` +35/-2 |
| `740d7fc`（#70） | 新增 `unsupervised_reconstruction` | `tasks/types/__init__.py` +5/-1；`tasks/types/unsupervised_reconstruction.py` +514 | `tests/unit/test_unsupervised_reconstruction.py` +288 |
| `efa6ef2`（#70） | 觀測天氣預測路徑並部署 `load_pattern_anomaly` | `tasks/load_pattern_anomaly.toml` +38；**`tasks/runner.py` +105/-23** | `test_api.py`、新增 `test_task_runner.py` +124、`test_smoke_check.py` +38/-12 |
| `b4590ca`（#70） | 通用端點說明 `horizon_hours` 的兩種語意 | **`service/api.py` +12/-2** | `test_api.py` +87 |
| `3565ffc`（#70） | 規格 | — | `docs/SPEC.md` +44/-7、冷啟動指南 +4/-2 |
| `37e718b`（#69 合併後） | 預測 item 的天氣欄位改為跟隨 `weather.fields` | **`service/api.py` +59/-39、`tasks/definition.py` +1/-15、`tasks/types/base.py` +10/-1、兩個 LightGBM 任務類型各 +3/-5** | `test_api.py` +40/-4 |

兩次新增的模式：任務類型模組與 registry 是必改。#70 的新輸入語意（`OBSERVED` 天氣）另外改了 runner；#69 的第二個任務類型在合併後暴露出 API 與任務設定的 seam 問題，再改了 5 個 `src/` 檔案。兩次都沒有改 `pyproject.toml`／`uv.lock`（LightGBM 與 scikit-learn 原本就在相依中），也沒有改前端。之後的 #96（`day_off`）、#97（加權天氣，`4aa52dd`：`runner.py` +60/-43、`definition.py` +47/-16、新檔 `weighted_weather.py` +94）也都改到任務類型介面周邊。

### 5.2 必改（手寫）

| 位置 | 內容 |
| :--- | :--- |
| `src/shiro_mlops/tasks/types/<name>.py` | 實作 `TaskType` protocol 的全部成員：`name`、`params_model`、`prediction_item`、`health_model`、`requirements`、`train`、`load`、`assess_health`（`src/shiro_mlops/tasks/types/base.py:142-161`），以及 `TaskModel.predict`／`save`（`base.py:109-116`）。歷史規模 337–514 行 |
| `src/shiro_mlops/tasks/types/__init__.py:11-20` | 在 registry tuple 加一行 |
| `pyproject.toml`、`uv.lock` | 新模型家族的套件。目前 lock 內只有 `lightgbm` 與 `scikit-learn`，沒有 `xgboost`、`torch`、`safetensors`、`onnx`。API 與 Dagster 安裝的是同一組正式相依（兩個 Dockerfile 都 `uv export --package shiro-mlops`，`Dockerfile.api:17-19`、`Dockerfile.dagster:17-19`），新增的訓練相依也會進入 API 映像 |
| ADR | ADR-0010 對每個模型家族列出允許的格式；ADR-0011 §2「不做」寫明更換模型家族須新增任務類型、另立 ADR，並重新檢視 ADR-0003 與 ADR-0010 |
| 測試 | 任務類型公開介面的單元測試（ADR-0009 §4）、保存後再載入預測一致（ADR-0010 §4）；import 邊界測試（`tests/unit/test_task_type_import_boundary.py:14-21`）與 pickle 掃描（`tests/unit/test_model_persistence_boundary.py:13`、`:28-34`）會自動涵蓋新模組 |
| 第一個使用它的任務 | 情境 (a) 的全部項目 |
| 文件 | `docs/reference/ml-tasks.md` §1 的 `[params]` 規格、§2 的任務類型條目、§4 的模型檔案格式 |

**pickle 掃描的範圍**：測試只攔 `import pickle` 與 `import joblib`（`test_model_persistence_boundary.py:13`），攔不到由套件內部呼叫的 pickle。若新模型家族的保存 API 底層使用 pickle，測試不會失敗，只能靠 ADR-0010 的 review 清單把關。各家族的原生非執行格式（例如 XGBoost 的 JSON／UBJSON、PyTorch 是否需要 `safetensors`）在本次研究無法連上官方文件驗證，見第 10 節。

### 5.3 條件式變更（取決於新類型的輸入與輸出）

| 條件 | 要動的地方 | 依據 |
| :--- | :--- | :--- |
| 新的天氣輸入種類，或對歷史、錨點的語意不同 | `WeatherInput` 是封閉 enum（`base.py:26-30`），每種都對應 runner 的一條路徑（`runner.py:499-512`）；#70 改 runner +105/-23 | `efa6ef2` |
| 輸出不是「每列一筆、與天氣列依位置對齊」 | API 以 `zip(..., strict=True)` 依位置合併預測列、天氣列與來源（`api.py:291-296`）；`FORECAST` 路徑假設任務類型每個天氣小時回一列（`runner.py:478-482`）；`OBSERVED` 路徑以 merge_asof 對齊（`runner.py:451-475`） | 程式 |
| 回應需要 item 以外的共通欄位或不同語意 | `TaskPredictionEnvelope`（`api.py:155-161`）與請求說明（`api.py:84-94`）是共用的；#70 改了說明文字 | `b4590ca` |
| 需要新的特徵或資料來源 | 第 4.4 節 | — |
| 要做滾動起點回測 | `lab/backtest.py` 只支援遞迴回歸：import `training_features` 與 `RECURSIVE_REGRESSION`（`lab/backtest.py:20-21`）、`training_row_count` 拒絕其他類型（`:192-194`）、以 `predicted_load_mw` 與 MAPE 評分（`:25`、`:303`）。這是 `lab/` 的變更，不算 `src/` | 程式 |

### 5.4 部署與重建

- **API 與 Dagster 映像都要重建**：新相依只能經 `uv.lock` 裝進映像的相依層（`Dockerfile.api:16-19`、`Dockerfile.dagster:16-19`），Dagster 的 bind mount 只覆蓋原始碼。
- 之後同情境 (a)：開啟排程、首次訓練、重啟 API。
- 依歷史，新類型若暴露出 runner 或 API 的 seam 問題，會多一個後續 PR，也就多一次重建與重啟（`37e718b`）。

## 6. 訓練與推論的耦合點

### 6.1 介面層級：同一個類別負責兩端

- `TaskType` 同時提供 `train` 與 `load`（`base.py:155-157`）；`TaskModel` 同時提供 `predict` 與 `save`（`base.py:112-116`）。`Trained.model` 就是之後要 serving 的物件（`base.py:119-124`）。
- 平台在 Dagster 程序內訓練並保存（`task_pipelines.py:203-205` → `model_store.py:212` `model.save(staging)`），API 再用同一模組的 `load` 讀回（`model_store.py:235`）。模型目錄由哪個 `load` 讀取，由 TOML 的 `task_type` 決定；目錄內的 `metadata.json` 只做事後檢查（`src/shiro_mlops/tasks/types/metadata.py:33-44`）。
- registry 一次 import 三個任務類型（`types/__init__.py:7-9`），API 程序因此也會載入訓練用的套件：`unsupervised_reconstruction` 在模組頂層 import `sklearn.neural_network.MLPRegressor`（`unsupervised_reconstruction.py:28`），`direct_classification` import `sklearn.metrics`（`direct_classification.py:18`）。LightGBM 則延後到用到時才 import（`lightgbm_common.py:45-47`、`recursive_regression.py:161-163`）。

### 6.2 特徵轉換

| 任務類型 | 訓練端 | 推論端 | 共用與分歧 |
| :--- | :--- | :--- | :--- |
| `recursive_regression` | `training_features` → `build_feature_pipeline`（`recursive_regression.py:235-245`；`transformers.py:200-256`）；觀測天氣以 2 小時 merge_asof 合併（`transformers.py:120-172`）並 `dropna` | `_predict_step` 自行組合 `create_calendar_features`、`create_lag_features`、`create_rolling_features`（`recursive_regression.py:198-209`），天氣直接取自預報列（`:207-208`） | 共用原子函式，但兩條組合路徑各寫一次；特徵順序由保存的 `feature_names` 綁定（`:165`、`:209`） |
| `direct_classification` | `training_rows`（`direct_classification.py:264-285`） | `predict`（`:216-239`） | 兩端共用 `_anchor_features`（`:294-312`）與 `_target_rows`（`:315-320`）；訓練以觀測天氣 `merge` 後 `dropna`（`:281`），推論直接放入預報天氣（`:229-230`） |
| `unsupervised_reconstruction` | `train` 呼叫 `_build_windows`（`unsupervised_reconstruction.py:149`） | `predict` 呼叫同一個 `_build_windows`（`:317-319`） | 完全共用（`:409-448`）；天氣向前補值上限 2 小時，註解寫明要與遞迴回歸一致（`:56-57`、`:446`），屬跨模組的重複規則 |

三個任務類型的特徵程式都放在平台內（`recursive_regression.py:18-23`、`direct_classification.py:26` import `shiro_mlops.features.transformers`）。模型檔只存配方參數與特徵名稱，不含特徵邏輯，因此一份保存的模型只能由「同版本的平台特徵程式」正確 serving。#96 修改 `transformers.py` 時，以 `day_off` 預設 `false` 維持舊模型可用（`recursive_regression.py:230-231`）。

### 6.3 保存與載入

- 格式與版本：每個類型寫入 `format_version` 與 `task_type`，讀取時不符即拒絕（`metadata.py:19-44`）。兩個 LightGBM 類型共用 `NativeBoosterFiles`（`lightgbm_common.py:32-50`）。
- `recursive_regression`：`metadata.json` 存 `lags`、`rolling_windows`、`feature_names`、`weather_columns`、`day_off`（`recursive_regression.py:211-219`），讀回後重建模型物件（`:221-232`）。
- `direct_classification`：`metadata.json` 存完整 `params` 與 `max_lead_hours`（`direct_classification.py:244-251`）；讀回時以**目前版本**的 `DirectClassificationParams.model_validate` 重新驗證（`:258`），保存格式因此綁定現行的 params schema。`max_lead_hours` 只寫不讀，預測時改用模組常數 `MAX_LEAD_HOURS`（`:58`、`:323-329`）。
- `unsupervised_reconstruction`：訓練時以 sklearn 擬合，再轉為 `NumpyMLP`（`unsupervised_reconstruction.py:199-212`、`:281`）；保存 `.npz` 與 JSON（`:333-354`），讀取時檢查激活函數與陣列形狀（`:356-376`、`:389-392`），推論以 numpy 前向計算（`:214-221`）。推論不需要 sklearn，但同一模組仍在頂層 import 它（第 6.1 節）。

### 6.4 預測

- **serving 的輸入需求取自任務設定，模型配方取自 metadata，兩者沒有比對**：runner 以 `get_task_type(task.task_type).requirements(task.params)` 決定 lookback 與歷史涵蓋（`runner.py:335-336`、`:351-357`），`task.params` 來自 TOML（例如 `recursive_regression.py:95-103`、`direct_classification.py:124-129`、`unsupervised_reconstruction.py:134-137`）；模型實際使用的是自己 metadata 內的 `lags`、`window_hours`、`params`（`recursive_regression.py:201-205`、`direct_classification.py:219`、`unsupervised_reconstruction.py:318`）。`PredictionData.weather` 的欄位取自 TOML 的 `weather.fields`（`runner.py:361`），模型則逐一讀取 metadata 的 `weather_columns`（`recursive_regression.py:207`、`direct_classification.py:229`）。TOML 改了而模型未重訓，或模型不是依這份 TOML 訓練時，兩邊可能不一致；不一致時沒有載入期的檢查。可能的後果是缺欄位錯誤，或 LightGBM 收到 NaN 的 lag 時當成缺值照常預測（依 LightGBM 對缺值的處理推論，未實測）。
- 決策常數在訓練、評估與預測之間共用：`ALERT_PROBABILITY`（`direct_classification.py:60`，用於 `:209` 與 `:235`）；異常門檻在 fit 時由校準窗算出並保存（`unsupervised_reconstruction.py:282-286`、`:343`），預測時沿用（`:329`）。
- 輸出 schema 屬於任務類型：`prediction_item`（例如 `recursive_regression.py:72-76`）由 API 組成回應模型（`api.py:126-140`）。預測欄名 `PREDICTION_COL`（`recursive_regression.py:48`）被 `issued_forecast.py:56` 直接 import，`lab/backtest.py:25` 另行重新定義同一字串。

### 6.5 其他與模型綁定的平台行為

- 監控：`{task_id}__monitoring` 以 `{task_id}__model` 資產的輸出為 input（`task_pipelines.py:266`、`:272`），判定的是訓練時的驗證指標；監控排程要等 `{task_id}__model` 有 materialization（`:354`）。不是由 `__model` 資產產生的模型（例如外部交付的成品）就沒有這個 input。
- 已發布預報：排程以 `latest_recorded_model` 判斷是否已有模型（`issued_forecast.py:235`），並在 sha256 與最新 materialization 相符時才記錄 MLflow 版本（`:156-166`）。
- MLflow 記錄的參數取自 TOML（`tracking.py:47-58`），不是取自模型 metadata。

## 7. 基線彙整（M11「新增任務成本」）

| 項目 | (a) 沿用任務類型，預測對象 `nationwide` | (a′) 新預測對象或新天氣欄位 | (b) 新任務類型 |
| :--- | :--- | :--- | :--- |
| `src/` Python 變更 | 0 行 | `data/`、`pipelines/`、`tasks/definition.py`、`features/` 等（第 4.4 節） | 新模組（歷史 337–514 行）+ registry；常另改 runner 或 API（歷史 +105/-23、+59/-39） |
| `src/` 非 Python 變更 | 1 個 TOML | 1 個 TOML | 1 個 TOML；`pyproject.toml`／`uv.lock`（新家族時） |
| 必改測試 | 1 處斷言（`test_api.py:390-395`） | 依變更而定 | 新的任務類型單元測試 + (a) 的項目 |
| 映像重建 | API 1 次；Dagster 本機只需重新載入（慣用的 `make compose-up` 兩者都重建） | 同左 | API 與 Dagster 各 1 次（相依層） |
| 程序重啟 | 首次訓練後 API 1 次；之後每次重訓後 API 要再重啟，隨需推論才會換成新模型 | 同左 | 同左 |
| 手動營運步驟 | 開啟 2 個排程、首次訓練 | 同左，並等待新資料累積（若無法推算過去） | 同左 |
| 前端 | 不需改，也不會出現 | 同左 | 同左 |
| 已發布預報、預報實績、預報檢視、Feast | 不會自動擁有 | 同左 | 同左 |

## 8. 取捨（不做決定，留給 #275）

1. **任務設定的位置**：TOML 放在 `src/` 內，好處是「映像攜帶設定」、啟動時驗證、與程式同一個 PR 審閱（`deployed.py:3-4`；ADR-0009「設定檔隨映像檔發布，變更需重新部署」）。代價是即使只加一份 TOML，以 M11 的指標也算 `src/` 變更，並且要重建 API 映像。把設定移到 `src/` 外或改由執行時讀取，可以免除映像重建，但會失去上述性質，也要面對 `deployed_tasks()` 的 `@cache` 與 API 型別在 import 時就建好（`api.py:144`、`:183-185`）的問題。
2. **推論程式歸平台還是隨交付包走**：現況是平台擁有每個模型家族的推論程式，交付包只要符合該類型的 metadata 格式即可 serving，但新模型家族一定要改 `src/` 並重建映像。若交付包自帶推論程式，就牴觸 ADR-0010「不載入可執行格式」的信任邊界。中間做法（例如平台擁有一個通用的格式執行器）在 ADR-0010 已有被拒的候選方案（候選方案 C ONNX：相依大），需要重新評估。
3. **特徵轉換的位置**：放在平台共用函式庫（現況），研究與 serving 可共用同一份程式（ADR-0011 的理由），但任何新特徵都是 `src/` 變更（#96 的實證）。若改由交付包宣告特徵規格、平台解譯，新特徵只能落在平台支援的詞彙內。另有觀測天氣訓練、預報天氣 serving 的分歧（第 6.2 節），屬地圖 Not yet specified「訓練與 serving 的特徵一致性」。
4. **serving 輸入需求的權威來源**：現況取自 TOML（第 6.4 節）。改取自交付包 metadata，TOML 與模型就不會分歧，但 runner、smoke check 與排程目前都在載入模型前就用到 `requirements()`（例如 `runner.py:347`）。
5. **API 模型何時生效**：現況只在啟動時載入，重訓或換模型都要重啟 API。釘選若要「審過即生效」，需要決定重啟與熱載入之間的取捨；熱載入要處理與 `save_model` 交換鎖之間的協調（`model_store.py:222-236` 已有共享鎖）。
6. **相依的切分**：API 與 Dagster 共用同一組正式相依。新模型家族的訓練套件（例如 PyTorch）也會進入 API 映像；拆分訓練與 serving 的相依可以縮小 API 映像，但會讓兩端的套件版本可能不一致（ADR-0011 的版本一致承諾）。
7. **對外發布的泛化**：已發布預報、預報實績與預報檢視綁定動態視界預報與 `predicted_load_mw`（第 4.4 節）。這是新任務「上線」範圍的一部分，還是另一張票，會影響 M11 新增任務成本的定義。

## 9. 文件與程式不一致或文件未寫明之處

1. **ADR-0009 §3「新增同類型任務只需新增一份設定檔」**：程式上成立（第 4.1 節），但另有 1 處測試必改，文件也有 4 處依慣例列出所有任務；而且這份設定檔在 `src/` 內。`docs/reference/dagster-schedules.md` 第 1 項「新增一份任務設定即新增一組，不需改動程式」只指 Dagster 定義，實測成立。
2. **`docs/reference/ml-tasks.md` 開頭「任務設定檔與程式一同隨映像檔發布」**：API 成立；本機 compose 的 Dagster 讀的是 bind mount 的 host checkout（第 4.5 節）。
3. **`docs/reference/ml-tasks.md` §4**：列出 `recursive_regression` 的 `metadata.json` 內容時沒有提到 `day_off`，程式有寫入（`recursive_regression.py:217`）。
4. **`docs/reference/rest-api.md` §2**：寫明「API 啟動時依任務設定逐一載入」，但沒有說明排程重訓後 API 仍服務舊模型、要重啟才會換；只有操作指南寫了「訓練完成後重新啟動 API」。
5. **`direct_classification` 的 `max_lead_hours`**：`docs/reference/ml-tasks.md` §4 把它列為 metadata 欄位；程式只寫入、載入時不讀（第 6.3 節）。

## 10. 限制

- XGBoost 與 PyTorch 的保存格式與 pickle 行為，本次無法連上 `xgboost.readthedocs.io` 與 `pytorch.org`（session 網路未允許）驗證，第 5.2 節不對它們下結論。
- 沒有建置或啟動 Docker 映像。「API 要重建、Dagster 本機只需重新載入」來自 Dockerfile、compose 與 Makefile 的內容；Dagster editable 安裝被 bind mount 覆蓋後指向 host 原始碼，屬推論。
- 情境 (a) 以探針實測；情境 (b) 依 git 歷史，沒有另寫探針任務類型。歷史行數包含當時一併完成的重構，只能當作量級參考。
- 只涵蓋本機部署。依 ADR-0015，API 與 Dagster 沒有雲端部署或 CD；「重新部署」指本機 compose 重建與重啟。
- 預測對象不是 `nationwide` 時，能否以既有區域快照推算過去的小時，本次沒有驗證。
