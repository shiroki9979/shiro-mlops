# Dagster 資產排程與觸發規格

> - Created: 2026-11-20
> - Last Updated: 2027-01-02

---

## 執行來源與 as_of

帶 as_of 的排程資產由 `src/shiro_mlops/pipelines/execution_origin.py` 把一次 run 解析成執行來源與 as_of，各資產只宣告沒有 tick 時怎麼做，必要時另宣告啟動延遲上限。目前採用的資產：`{task_id}__features` 與 `{task_id}__monitoring`（第 1 項，皆退回現在）、三個台電即時快照資產（第 2 項，退回現在）、`raw_taipower_load`（第 5 項，退回現在）、`{task_id}__issued_forecast`（第 6 項，拒絕，並宣告啟動延遲上限）、`{task_id}__forecast_track_record`（第 7 項，退回現在）、`forecast_view_export`（第 8 項，退回現在；匯出排程不帶 tick，as_of 一律是 run 建立時刻）；其餘各項的 tick 來源見各項說明。

- **三種來源**：排程 tick 發起的 run、手動執行（含在 launchpad 手動啟動）、重新執行（Dagster UI 的 re-execute 等，以原 run 為 parent 建立的新 run）。`RetryPolicy` 的重試在同一 run 內進行、不產生新 run，沿用該 run 的來源與 as_of。
- **tick 標籤**：排程以 `tick_run_request` 產生 `RunRequest`：有 tick 時，`run_key` 與 run 標籤 `shiro_mlops/scheduled_tick` 皆為 tick 的台灣本地時間 ISO 字串（例如 `2026-11-20T10:25:00`）；以 `build_schedule_context()` 不帶時間評估時兩者都不帶，不拋錯。一個 run 只有一個 tick，job 內所有資產共用；資產不以設定欄位接收 tick。只用公開的 `RunRequest(tags=...)`，不讀 Dagster scheduler 的隱藏標籤 `.dagster/scheduled_execution_time`。
- **真偽判定**：tick 只在排程 daemon 為該 tick 發起的那個 run 才算數：run 必須同時帶 tick 標籤、`dagster/schedule_name`（Dagster 對排程評估產生的每個 run request 加上）與值等於 tick 標籤的 `dagster/run_key`（只有排程 daemon 發起 run 時才由 `run_key` 加上），且不帶重新執行標籤 `dagster/parent_run_id`、`dagster/root_run_id`。手動執行、在 launchpad 自填 tick 標籤（不帶 `dagster/schedule_name`）、重新執行（沿用原 run 的標籤，tick 標籤與排程名稱也一併沿用）一律視為沒有 tick。在 Dagster UI 的排程 tick 預覽（Preview tick result）按 Launch 發起的 run 也視為沒有 tick：預覽可選過去與未來各十個 tick，按下後只把排程評估產生的標籤（tick 標籤與排程名稱）複製到手動 run 上、不帶 `dagster/run_key`；若把它當成排程 run，會補發過去的預報、預先發布未來的預報，或把當下的台電即時值寫進過去的觀測 slot。
- **拒絕或退回現在**：資產宣告沒有 tick 時是「拒絕」或「退回現在」。拒絕時 run 以 `Failure` 結束，description 區分「沒有排程 tick」與「重新執行」。
- **「現在」**：run 的建立時刻（Dagster run 紀錄的建立時間），轉為台灣本地時間；不是每次嘗試的當下，因此同一 run 內的重試得到同一 as_of。
- **啟動延遲上限**：資產可另宣告 `max_start_delay`，此時 tick 只在 run 準時啟動時才作為 as_of：run 紀錄的實際啟動時間（Dagster run 紀錄的 `start_time`，不是建立時間，因此在 queue 裡排隊的時間也算在內）晚於 tick 不超過上限。晚於上限，或 run 紀錄沒有啟動時間、無法證明準時，`run_as_of` 拋出 `LateStartError`、不回傳 as_of，它帶著 tick，讓資產轉成附上自己 metadata 的 `Failure`；description 寫出 tick、啟動時間與上限，沒有啟動時間時說明無法證明準時。比較只用 run 紀錄的兩個時間，不讀時鐘。上限只約束 tick：沒有 tick 的 run 照「拒絕或退回現在」處理；沒有宣告上限的資產不論 run 多晚啟動都以 tick 為 as_of。目前只有 `{task_id}__issued_forecast` 宣告（第 6 項）。
- **對齊**：module 只交出未取整的 as_of；十分鐘 slot 與整點的取整由各領域函式負責。
- **新增帶 as_of 的排程資產**：排程回傳 `tick_run_request(context)`（需要略過時另回傳 `SkipReason`）；資產以 `run_as_of(context, without_tick=...)` 取得 as_of，宣告 `WithoutTick.REFUSE` 或 `WithoutTick.FALL_BACK_TO_NOW`；結果必須是 tick 當下的 point-in-time、不得讀到 tick 之後才入庫的資料時（如第 6 項的發布；第 7 項的彙整不受此限），另以 `max_start_delay=` 宣告啟動延遲上限。不新增 tick 設定欄位，也不在資產或排程內自取現在時刻、自讀 tick 或 Dagster 的排程名稱與重新執行標籤。
- **邊界測試**：`tests/unit/test_pipelines_as_of_boundary.py` 掃描 `src/shiro_mlops/pipelines/`，在 `execution_origin.py` 以外抓到直接取現在時刻（`taiwan_now()`、`datetime.now()` 等）、讀取排程 tick（`scheduled_execution_time`）或讀取 tick、排程名稱、重新執行標籤時失敗。唯一例外是 `smoke_check.py`：它是操作人員在容器內執行的 CLI，不在 Dagster run 裡，以現在時刻當作 tick 評估各排程。

## 擷取模式

擷取模式決定擷取資料怎麼進到這個 stack 的資料庫，兩條路互斥（[ADR-0021 §2.8](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#28-程式部署與身分)）。唯一的判定是 `src/shiro_mlops/core/config.py` 的 `Settings.ingestion_mode`（型別 `IngestionMode`），只看 `RAW_RESPONSES_S3_BUCKET` 有沒有值，不需要金鑰，也不連 S3；「匯入是否啟用」（`Settings.raw_import_enabled`）由它導出。**切換前，主機沒有設定 bucket，仍是現行擷取模式。**

| | 現行擷取（`direct_ingestion`） | S3 匯入（`s3_import`） |
| :--- | :--- | :--- |
| 條件 | `RAW_RESPONSES_S3_BUCKET` 為空 | `RAW_RESPONSES_S3_BUCKET` 有值 |
| 現行擷取的 job 與排程（第 2 至 4 項） | 註冊 | 不註冊 |
| 其餘 job 與排程（含 `hourly_actual_load_job`，第 5 項） | 註冊 | 註冊 |
| 五個現行擷取資產 | 註冊，可執行 | 註冊，拒絕執行 |
| smoke check 期望的擷取排程 | 三個，未註冊、cron 不符或未開啟皆為 `FAIL` | 沒有，也不印出它們的檢查行 |

- **註冊**：`pipelines/definitions.py` 的 `build_definitions(mode)` 依模式建立 Definitions。模式在 code location 載入時讀取，改了設定要重建 Dagster 容器才生效。
- **資產的拒絕**：S3 匯入模式下，`raw_taipower_supply_demand_snapshot`、`raw_taipower_regional_supply_demand_snapshot`、`raw_taipower_unit_generation_snapshot`、`raw_cwa_station_observation` 與 `raw_cwa_township_forecast` 不論由排程、手動 materialize 或重新執行發起，都在呼叫來源之前以 `Failure` 結束，不發出請求、不寫入，也不套用重試政策。description 說明 `RAW_RESPONSES_S3_BUCKET` 已設定，擷取資料只由匯入寫入；要退回現行擷取，須先取消這項設定。資產留在 Definitions 裡，因為推算、任務與發布的資產以它們為 `deps`。`raw_taipower_load` 是推算，不受影響。
- **smoke check**：共用檢查 `ingestion mode` 回報目前的模式，兩種模式都是 `PASS`，帶 `--task` 時也保留。`hourly_actual_load_schedule` 在兩種模式都期望。
- **退回現行擷取時的排程狀態**：排程從 Definitions 消失後，Dagster daemon 保留它儲存的狀態約 12 小時（`DAGSTER_SCHEDULE_ORPHANED_STATE_RETENTION_SECONDS`，預設 `43200`；從 daemon 最後一次更新該狀態起算，這個時刻約每小時更新一次，所以實際可能短約一小時），之後刪除。2026-12-31 以 Dagster 1.13.19 在暫時的 instance 上實測，排程消失後再出現：
  - 11 小時後：沿用先前的狀態。原本開啟的排程自動恢復，只補評估最近一個錯過的 tick；先前手動停用的仍是停用。
  - 13 小時後：狀態已刪除，依程式的預設為停用，須在 Dagster UI 重新開啟。
  - 因此退回後要到 Dagster UI 確認三個擷取排程都已開啟；沒有開啟時 smoke check 為 `FAIL`。

## run 開頭的匯入

匯入啟用時（S3 匯入模式，`Settings.raw_import_enabled`），直接讀擷取資料的五種操作在讀任何擷取資料之前先匯入一次（[ADR-0021 §2.4–§2.5](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#24-匯入與驗證)），不分排程、手動或重新執行，也不分執行整個 job 或其中一部分。沒有獨立的匯入排程。**未啟用時不匯入、不建立 S3 client，行為、run metadata 與輸出都不變。**

| 操作 | 讀的來源（識別碼見[資料契約 §7.1](data-contracts.md#71-來源清單-srcshiro_mlopsraw_responsessourcesjson)） | 每日全量比對 | 期限 | 讀的來源未驗證時 |
| :--- | :--- | :--- | :--- | :--- |
| 全台逐時實際負載推算（第 5 項） | `taipower_regional_supply_demand` | 有 | 無 | 照常以資料庫現有的快照推算 |
| 發布（第 6 項） | 任務讀的來源 | 不要求 | 5 分鐘 | 照常以已提交的資料預報，依現行規則判定正常、降級或無法產出；不補發 |
| 訓練（`{task_id}__features`；run 沒有執行它時為 `{task_id}__model`，第 1 項） | 任務讀的來源 | 有 | 無 | `Failure`，不產出訓練表，也不訓練、不進閘門；等下一次排程 |
| 監控（`{task_id}__monitoring`，第 1 項） | 任務讀的來源 | 有 | 無 | 照常產出報告，另列匯入狀態 |
| 交付包評估（第 12 項） | 任務讀的來源與交付包宣告的輸入 | 有 | 無 | 不進閘門，判定記為 `inconclusive`，隔天重評 |

- **任務讀的來源**：由宣告推導（`ml_tasks/ingested_sources.py`），不逐任務列出。目標序列對應 `taipower_regional_supply_demand`；天氣模式為觀測時加 `cwa_observation`，為預報時再加 `cwa_forecast_f_d0047_089` 與 `cwa_forecast_f_d0047_091`（預報降級時讀觀測）。天氣模式取自 `[training]` 的任務類型；沒有 `[training]` 的任務以讀預報計。目前 `load_pattern_anomaly` 不讀兩個預報來源。`taipower_supply_demand` 與 `taipower_unit_generation` 不影響任何操作。
- **一個訓練 run 只匯入一次**：由 run 實際執行的第一個任務資產匯入，依序為 `{task_id}__features`、`{task_id}__model`、`{task_id}__monitoring`；之後的資產沿用它。只重新執行 `{task_id}__model` 時也先匯入，因為評估閘門會重新讀資料庫。
- **匯入涵蓋全部六個來源**，操作讀的來源先處理；操作只看自己讀的來源決定反應。
- **共用入口**：`shiro_mlops.raw_import.run_start` 的 `import_at_run_start`；Dagster 這一側的包裝是 `pipelines/run_start_import.py` 的 `import_before_reading`。各操作不直接呼叫匯入函式。凍結資料的指令不在 Dagster 裡執行，直接呼叫 `import_at_run_start`（[`lab/` 契約 §1](lab.md#1-凍結資料srcshiro_mlopsfreezepy)）。
- **重試**：讀的來源有任何一個連不到時，依序等待 10、20、40 秒再匯入，第一次之後最多三次；重試中恢復即視為已驗證。交付包評估在重試與 metadata 裡，除了任務讀的來源也計入交付包宣告的輸入；能不能進閘門只看候選與對手宣告的輸入。讀不出宣告的交付包以任務讀的來源計，由可服務檢查記錄原因。不一致、拿不到鎖與匯入無法執行都不重試。剩下的期限不夠下一次等待時不再等。
- **每日全量比對**：任一來源沒有全量比對的紀錄，或最近一次早於 run 的 as_of 所在的台灣日期時，這次匯入列出全部物件。因此每天第一個非發布的匯入會做，不綁定某一種操作。當天已做過而沒有通過時，只有操作讀的來源會讓下一次匯入再做，因為它在通過之前都擋著這個操作；操作不讀的來源等到隔天。判斷在取得匯入鎖之後才做，同時啟動的 run 只有第一個會做。發布有期限，從不要求。
- **未驗證的四種原因**：各操作對它們的反應相同，在 metadata、log 與訊息裡分開標示。前兩種就是該來源的匯入狀態（[資料契約 §3.12](data-contracts.md#312-匯入狀態-raw_import_status)），只影響讀它的操作；後兩種表示這次匯入沒有判定完每個來源，還沒判定的來源持久化的狀態不變，操作讀的來源一律視為未驗證。只看狀態分不出這種情形，所以已發布預報的 `import_state` 與監控報告另以結局（`outcome`、`import_outcome`）標明這次匯入有沒有做完（[資料契約 §3.12](data-contracts.md#312-匯入狀態-raw_import_status)）；最近一次的結局也存進資料庫，由檢視器與 smoke check 顯示（[§3.15](data-contracts.md#315-最近一次匯入的結局-raw_import_last_outcome)）。

  | 標示 | 情形 |
  | :--- | :--- |
  | `unreachable`（連不到） | 列不出清單或讀不到物件 |
  | `inconsistent`（不一致） | 期限到了還沒處理完（包括還沒輪到的來源）、有物件寫不進資料庫或鏡像（`write_failed`）、物件與帳本不同，或全量比對沒有通過 |
  | `lock_not_acquired` | 期限內拿不到匯入鎖；只有設期限的發布會遇到 |
  | `import_failed` | 匯入無法執行：缺資料層的 key、資料庫連不上或中途斷線，或讀寫帳本與狀態時資料庫出錯。資料庫隨後仍可用時，操作照上表反應；仍不可用時 run 以錯誤結束 |

- **run metadata**：`raw_import_result`（`verified`，或讀的來源中未驗證者與原因）、`raw_import_attempt_count`、`raw_import_attempts`（逐次的結局、是否列出全部物件、未驗證的來源與狀態）、`raw_import_sources`（六個來源各自的狀態、最後驗證時刻、最後錯誤的種類與無法解析的數量）。run 以 `Failure` 結束時也帶。
- **成功訊號**：六個來源都已驗證的每一次匯入向 CloudWatch 送一個訊號，條件見[成功訊號](#成功訊號)。
- **不匯入的 run**：預報實績彙整（第 7 項）、預報檢視匯出（第 8 項）、reconciler、平台模型清理與所有 REST 請求（`/tasks/{task_id}/predict`、`/tasks/{task_id}/ready` 等）。
- **不繞過資料庫**：操作與服務請求都不直接讀 S3，由 `tests/unit/test_raw_response_access_boundary.py` 檢查。

## 成功訊號

主機在匯入與備份成功時各送一個 CloudWatch 資料點，訊號中斷太久時由雲端的 alarm 通知（[Terraform state 與部署權責](terraform-state-and-deployment.md#地端停擺的通知)）。唯一的入口是 `shiro_mlops.core.success_signals` 的 `send_success_signal`。

| | 匯入 | 備份 |
| :--- | :--- | :--- |
| metric（namespace `ShiroMlops/OnPrem`，值 1，沒有 dimension） | `ImportSucceeded` | `BackupSucceeded` |
| 送出的時機 | 符合下列全部條件的每一次匯入，在放開匯入鎖之後 | `on_prem_backup_job` 的每一次成功 run，在備份完成之後 |
| 條件 | 物件來源是 S3；目標是這個 stack 設定的資料庫；匯入結束時六個來源都已驗證 | 設定了 `BACKUP_S3_BUCKET`，每一步都成功 |

- **開關**：`SUCCESS_SIGNALS_ENABLED`，預設 `false`，只有主機開啟；另一個 stack 的訊號會蓋掉主機停擺的事實。關閉時不建立 CloudWatch client，不送，也不記警告。Compose 只把它傳給 Dagster 容器。
- **不分由誰發起**：排程、手動執行、匯入的指令與凍結資料觸發的匯入，以及 `make backup`，條件相同。
- **不送的匯入**：任何一個來源連不到或不一致、因期限中止、未取得鎖、以本機目錄為正本、`--offline`，以及以 `--database` 指定其他資料庫。資料庫以主機、port、名稱與連線參數比對，不看帳號與 driver；同一個資料庫寫成另一個位址時視為不同，不送。以環境變數（例如 `-e TIMESCALE_DB=…`）改用其他資料庫時，它就成了這個 stack 設定的資料庫，匯入會照送；演練要同時帶 `-e SUCCESS_SIGNALS_ENABLED=false`。判斷只在 `shiro_mlops.raw_import.success_report`，各操作不各自判斷。
- **送不出去只記一則警告**：連不到、被拒絕、逾時、缺 `DATA_AWS_*` 的 key、無法建立執行緒都一樣，匯入與備份的結果與 run 的狀態不變。警告只含缺少的變數名稱、AWS 的錯誤代碼或例外的型別。
- **時間上限**：一次送出最多等 10 秒，只嘗試一次；匯入設有期限時，也不超過剩下的期限，所以不會拖過發布的 5 分鐘。時限到了仍未完成的請求留在背景，之後仍可能送達。
- **憑證與區域**：資料層使用者的 `DATA_AWS_ACCESS_KEY_ID`、`DATA_AWS_SECRET_ACCESS_KEY` 與 `AWS_DEFAULT_REGION`，不使用上傳預報檢視的 key，也不退回 boto3 的預設憑證鏈。

---

## 資產、job 與排程

1. **任務資產工廠（`pipelines/task_pipelines.py`）**：
   - **生成規則**：Dagster code location 載入時，依 `deployed_tasks()` 為每份任務設定（[ML 任務設定 §1](ml-tasks.md#1-任務設定-schemataskstask_idtoml)）產生下列定義；新增一份任務設定即新增一組，不需改動程式，重新載入 code location 即生效。沒有 `[training]` 的任務設定（只能靠釘選上線）只產生 `{task_id}__monitoring`、`{task_id}__monitoring_job` 與 `{task_id}__monitoring_schedule`：監控重播現役模型並讀平台紀錄，不讀訓練結果；它仍由第 11 項的 reconciler 核對。`[downstream] issued_forecast = true` 的任務另產生第 6 項的發布資產、job 與排程。名稱以 `__` 分隔任務 id 與後綴，資產 group 為 `task_id`。

     | 種類 | 名稱 | 內容 |
     | :--- | :--- | :--- |
     | 資產 | `{task_id}__features` | 經 runner `load_training_data` 讀取並套用最低累積，輸出 `training_table`（以目標序列與觀測天氣的時間軸聯集為主鍵序列化：`datetime`、`subject`、`load_mw` 與 `training.weather.fields`，保留負載缺漏小時的觀測天氣；`rows` metadata 為訓練表總列數）；資產依賴（`deps`）`raw_taipower_load` 與 `raw_cwa_station_observation`，但不執行它們。匯入啟用時先匯入，讀的來源未驗證即以 `Failure` 結束，description 指出來源與原因（[run 開頭的匯入](#run-開頭的匯入)） |
     | 資產 | `{task_id}__model` | 匯入啟用而同一個 run 沒有執行 `{task_id}__features` 時先匯入，讀的來源未驗證即以 `Failure` 結束，不訓練，也不寫可服務檢查報告與閘門判定（[run 開頭的匯入](#run-開頭的匯入)）；自己匯入時，metadata 另記匯入結果。以 `training_data_from_table` 還原上游訓練表後經 `fit_task` 訓練，訓練資料只來自這份訓練表，不讀資料庫；訓練結果以 `platform_artifact` 寫出平台出處的成品（`as_of` 為 run 的 `as_of`，`commit` 為最新一筆工作樹更新紀錄的 commit，見 [ML 任務設定 §6](ml-tasks.md#6-成品與宣告ml_tasksartifactpycontractsdeclarationpy)），再經 `platform_model_versions` 開啟模型版本（既有模型接軌在此完成，早於可服務檢查），把結果與暫存目錄交給 `CandidateEvaluator.evaluate_training_result`（[ML 任務設定 §8.5](ml-tasks.md#85-候選模型的評估ml_taskscandidate_evaluationpy)）依序走三步（[ADR-0020 §2.3](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#23-評估閘門)）：1. **可服務檢查**：在暫存目錄對成品做 `check_servability`，報告寫入 `servability_report`（[資料契約 §3.7](data-contracts.md#37-可服務檢查報告-servability_report)）；未通過時資產以 `Failure` 結束 run，description 為報告全文，metadata 記 `model_sha256` 與 `servability_rules`，不進閘門。2. **評估閘門**：以 `gate_candidate` 和目前的平台模型比（沒有平台模型時比輸出契約的 naive 基準；平台模型載入不了時 run 失敗，不寫判定，見 [ML 任務設定 §4.2](ml-tasks.md#42-模型版本ml_tasksmodel_versionspy) 的載入），評估窗、勝出規則與判定的沿用見 [ML 任務設定 §8](ml-tasks.md#8-評估閘門ml_tasksgatepy)；判定寫入 `gate_verdict`（[資料契約 §3.8](data-contracts.md#38-閘門判定-gate_verdict)）。3. **存入**：只有 `passed` 的結果以內容定址存入 `DATA_DIR/models/{task_id}/<sha256>/`，它的判定讓它成為平台模型（[ML 任務設定 §8.4](ml-tasks.md#84-平台模型與平台訓練)）；被取代的前一個平台模型從未服務過時立即刪除，其餘先前的模型留給第 13 項的清理（[ML 任務設定 §4.1](ml-tasks.md#41-平台模型的保留ml_tasksretentionpy)）。訓練不寫生效紀錄：沒有釘選時由 reconciler（第 11 項）讓它生效，釘選期間它待命。`failed` 與 `inconclusive` 不算 run 失敗，結果不存入、平台模型不變。不論判定，都寫入 MLflow（見下）。輸出 `task_id`、`metrics`、`run_id`、`model_version`、`model_path`（安裝的目錄，未安裝時為 `None`）、`training_rows`、`gate_verdict`；materialization metadata 除各 metric 外，另記 `model_sha256`（這次訓練結果的成品目錄雜湊，定義見 [ML 任務設定 §4](ml-tasks.md#4-模型存放ml_tasksmodel_storepy)；未安裝時不在模型存放裡）、`mlflow_model_version`（MLflow model version；MLflow 不可用、`run_id` 為 `local_run` 時為空值，`model_sha256` 照常記錄），以及閘門的 `gate_verdict`、`gate_verdict_id`、`gate_reason`、`gate_opponent_sha256`（比 naive 基準時為空值）、`gate_core_metric`、`gate_candidate_core_metric`、`gate_opponent_core_metric`、`gate_naive_core_metric`、`gate_window_start`、`gate_window_end`（無法計算或沒有起點時為空值） |
     | 資產 | `{task_id}__monitoring` | 經 `ml_tasks/monitoring.py` 的 `monitor_serving` 報告現役模型與平台紀錄（見下方「監控報告」），不寫任何紀錄；報告以 `to_payload` 輸出，同時以一次 rename 寫到 `DATA_DIR/monitoring/{task_id}.json`（`settings.monitoring_dir`，API 的 `GET /monitoring` 讀它，[REST API §6](rest-api.md#6-監控報告)）；每個 `WARNING` 來源記一筆 warning log。資產依賴（`deps`）`raw_taipower_load`，有 `[training]` 時另依賴 `{task_id}__model`（只為 lineage 與讓訓練 job 選到它，不讀它的輸出）。匯入啟用時先匯入；同一個 run 也執行 `{task_id}__features` 或 `{task_id}__model` 時不再匯入，報告列出當下已持久化的匯入狀態 |
     | job | `{task_id}__training_job` | selection 為 `{task_id}__features` 及其所有下游（model、monitoring，以及只掛在該任務的資產，例如 Feast 匯出） |
     | job | `{task_id}__monitoring_job` | selection 僅含 `{task_id}__monitoring`；不重跑讀取訓練歷史的 features |
     | 排程 | `{task_id}__training_schedule` | cron 取自 `training.schedule`，時區 `Asia/Taipei`；每次 tick 先讀期望狀態 `serving/{task_id}.toml`（[ML 任務設定 §9.1](ml-tasks.md#91-期望狀態檔servingtask_idtoml)），`auto_train = false` 時以 `SkipReason` 略過：`auto_train = false in serving/{task_id}.toml; scheduled training is off, and a manual {task_id}__training_job run still trains.`，手動執行 `{task_id}__training_job` 照常訓練；其餘只看最低累積，未達時以 `SkipReason` 揭露差距，不受模型狀態影響（見下方冷啟動階段） |
     | 排程 | `{task_id}__monitoring_schedule` | cron 取自 `schedule.monitoring`，時區 `Asia/Taipei`；每個 tick 都執行，不看最低累積、訓練紀錄或模型目錄：還沒有生效紀錄時，報告不評估任何模型，只報期望狀態與平台訓練的紀錄 |
     | 資產 | `{task_id}__issued_forecast` | 僅 `[downstream] issued_forecast = true` 的任務產生；內容見第 6 項。不依賴 `{task_id}__model`，因此訓練 job 不會選到它 |
     | job | `{task_id}__issued_forecast_job` | selection 僅含 `{task_id}__issued_forecast` |
     | 排程 | `{task_id}__issued_forecast_schedule` | cron `15 * * * *`（`ISSUE_MINUTE`），時區 `Asia/Taipei`；每個加入的任務同一時刻各一個 run |
     | 資產 | `{task_id}__forecast_track_record` | 僅 `[downstream] issued_forecast = true` 的任務產生；內容見第 7 項。不依賴 `{task_id}__model`，因此訓練 job 不會選到它 |
     | job | `{task_id}__forecast_track_record_job` | selection 僅含 `{task_id}__forecast_track_record` |
     | 排程 | `{task_id}__forecast_track_record_schedule` | cron `25 * * * *`，時區 `Asia/Taipei`；每個加入的任務同一時刻各一個 run |

   - **邊界**：擷取資產（台電快照、逐時負載推算、CWA 觀測與預報）以資料來源為中心、跨任務共用，不隨任務生成；任務的訓練與監控 job 皆不得選取任何擷取資產，也不得選取 `{task_id}__issued_forecast`（見第 6 項）、`{task_id}__forecast_track_record`（見第 7 項）或 `forecast_view_export`（見第 8 項）。資產只經 runner（[ML 任務設定 §3](ml-tasks.md#3-runnerml_tasksrunnerpy)）與建在它上面的閘門及監控取門檻、資料、訓練與監控結果。
   - **冷啟動階段（`pipelines/cold_start.py`）**：階段回答「這個 ML 任務有沒有現役模型」。`read_cold_start` 由一次 `ModelVersions` 快照（生效紀錄、閘門判定與存放的目錄，[ML 任務設定 §4.2](ml-tasks.md#42-模型版本ml_tasksmodel_versionspy)）與最低累積的結果（見下方「最低累積」）推導階段與原因，不讀 Dagster 的 event log：每個閘門判定都會留下 `{task_id}__model` 的 materialization，不論結果有沒有勝出。只看現役模型的目錄是否存在：不載入模型、不比對雜湊、不做可服務檢查。七個階段為封閉集合，由上往下判斷，第一個符合的成立，每個都帶原因：

     | 階段 | 條件 | 原因 | smoke check |
     | :--- | :--- | :--- | :--- |
     | 服務中（`SERVING`） | 有生效紀錄，成品在存放區；不分出處，也不論平台是否訓練過 | 現役模型的出處、SHA-256、生效紀錄 id 與目錄 | `PASS` |
     | 現役模型不在存放區（`SERVING_MODEL_NOT_STORED`） | 有生效紀錄，成品不在存放區 | SHA-256 與依出處的目錄（`DATA_DIR/models/` 或 `DATA_DIR/handoffs/`），兩種處理方式（還原同一個 SHA-256 的目錄、釘選一份服務過的模型）與可退回的份數，並指向[恢復指南第 7 節](../how-to/recover-training-after-load-cold-start.md#7-還原不在存放區的現役模型) | `FAIL` |
     | 待生效（`AWAITING_ACTIVATION`） | 沒有生效紀錄，有平台模型 | 平台模型的 SHA-256；由下一次核對決定是否生效，並指向 `{task_id} desired state` 那一行（勝出者可能被 reconciler 拒絕） | `WAIT` |
     | 舊列阻擋（`BLOCKED_BY_LEGACY_ROWS`） | 以上皆非，最低累積被 `source IS NULL` 的舊列擋下 | 最低累積的原因 | `WAIT` |
     | 累積中（`ACCUMULATING`） | 以上皆非，有效逐時觀測未達最低累積 | 最低累積的原因 | `WAIT` |
     | 待勝出（`AWAITING_GATE_WINNER`） | 以上皆非，平台訓練的結果已有閘門判定 | 最新一筆平台訓練判定的結果、時刻與理由；下一次 `{task_id}__training_job` 會再產生候選模型 | `WAIT` |
     | 待首次訓練（`AWAITING_FIRST_TRAINING`） | 其餘 | 最低累積的原因，並說明下一次 `{task_id}__training_job` 會產生第一個候選模型 | `WAIT` |

     「平台訓練的結果已有判定」只算出處為平台的判定，交付包的判定不算。訓練結果未通過可服務檢查時沒有判定，階段維持原狀，失敗的 run 本身已說明原因。長期沒有勝出者由監控報告的 `no_platform_win` 負責，階段不設次數門檻。已有現役模型的任務不因最低累積再度未達標（例如調高 `min_training_hours`，或舊列被寫回）而倒退。沒有 `[training]` 的任務沒有冷啟動階段。

     訓練與發布排程「要不要執行、不執行的原因」都由此 module 給出，各自只讀自己需要的輸入：訓練排程以 `read_training_decision` 只查最低累積，閘門判定或存放區讀不到時仍能訓練；發布排程與發布資產以 `read_issuing_decision` 只讀同一種快照，不查負載資料表，負載讀不到或最低累積未達標時照常發布；監控排程不讀冷啟動階段，每個 tick 都執行。

     | 階段 | 訓練排程 | 發布排程 |
     | :--- | :--- | :--- |
     | 服務中 | 依最低累積 | 執行 |
     | 現役模型不在存放區、待生效 | 依最低累積 | 以階段的原因略過 |
     | 舊列阻擋、累積中 | 以最低累積的原因略過 | 平台訓練的結果已有判定時，以「待勝出」的原因略過；否則以下列固定句略過 |
     | 待勝出 | 執行 | 以階段的原因略過 |
     | 待首次訓練 | 執行 | 略過：`No platform training result of dynamic_horizon_forecast has a gate verdict yet, and no model serves.` |

     「依最低累積」指達標時執行，未達標時以最低累積的原因略過。現役的平台模型不在存放區時訓練排程照常觸發，但 run 會失敗：對手正是不見的那一份（[ML 任務設定 §4.2](ml-tasks.md#42-模型版本ml_tasksmodel_versionspy) 的載入）。

   - **監控報告（`ml_tasks/monitoring.py`）**：`monitor_serving(task, runtime, desired, records, *, as_of, import_records=None, import_outcome=None)` 以 run 的 as_of 報告下列各項，評估的對象一律標明（`target` 為 `serving` 或 `platform`），平台模型的健康不當成現役模型的（[ADR-0020 §2.9](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md)）：
     - **現役模型本身的健康**：最新一筆生效紀錄指到的模型，以 `evaluate_gate` 對 naive 基準在閘門的評估窗上重播（與閘門相同的 `known_by` 規則與評估窗，[ML 任務設定 §8](ml-tasks.md#8-評估閘門ml_tasksgatepy)），再以輸出契約的 `assess_health` 套用任務設定的 `[health]`（[ML 任務設定 §5](ml-tasks.md#5-輸出契約contractsoutput_contractspy)）。評估窗撐不起核心指標時（例如訓練截止之後還沒有起點）`health_status` 為空值，不判 `WARNING`。現役模型載入不了時（不在存放區、雜湊不符或未通過可服務檢查，[ML 任務設定 §4.2](ml-tasks.md#42-模型版本ml_tasksmodel_versionspy)）run 失敗，不發布新的報告。
     - **釘選期間的平台模型**：期望狀態有 `pinned_model`、而平台模型（[ML 任務設定 §8.4](ml-tasks.md#84-平台模型與平台訓練)）不是現役模型時，另以平台訓練的勝出規則（`[gate] tolerance`）把平台模型和現役模型比一次；`beats_serving` 為 `true` 表示平台模型以這條規則（容忍幅度內不劣於，不是嚴格優於）和釘選的模型比會通過閘門，也就是 ADR-0020 §2.3 平台訓練意義上的勝出，解除釘選後由它服務；`null` 表示待定。它的健康只列出，不影響報告的 `status`。平台模型已被清理（`platform_model_cleanup_job`）、雜湊不符或未通過可服務檢查而載入不了時，不評估它，改列在 `unevaluated` 並附原因。
     - **新舊**：一律列出現役模型宣告的訓練截止與距 as_of 的時數，不分出處種類；`pinned` 表示期望狀態釘選的就是現役模型。釘選的是平台出處的模型時，`pinned_platform` 為 `true`，`standby_platform_sha256` 為目前的平台模型，`standby_platform_changed` 表示它是否已換了一份。
     - **預報實績**：`[downstream] issued_forecast = true` 的任務另讀自己的已發布預報（`issued_forecast.model_sha256` 等於現役模型的那些），以該任務的預測對象讀取逐時實際負載，目標小時落在 as_of 之前 14 天（整點，半開區間）的配對，用輸出契約的評分器算現役模型的核心指標（`track_record`）。沒有加入的任務為空值。判斷依據是任務設定，不是任務識別。
     - **期望狀態**：`ModelVersions.plan` 的結果（不寫入）。
     - **載入**：最新一筆生效紀錄有沒有 `outcome = loaded` 的載入紀錄（[資料契約 §3.9](data-contracts.md#39-載入紀錄-model_load)），逾時期限 `deadline` 為生效時刻加 `API_LOAD_TIMEOUT`（10 分鐘：API 每 `MODEL_POLL_INTERVAL_SECONDS` 輪詢一次（[REST API §2](rest-api.md#2-就緒狀態檢查)），餘裕涵蓋 API 重啟與大型模型的載入）。
     - **匯入狀態**：報告的 `import_status` 列出六個來源的匯入狀態（[REST API §6](rest-api.md#6-監控報告)），`import_outcome` 是這次監控自己的匯入怎麼結束（[資料契約 §3.12](data-contracts.md#312-匯入狀態-raw_import_status)的匯入結局）；不是 `completed` 時，`import_status` 可能是先前的匯入留下的。兩者在未啟用匯入時為 `null`；同一個 run 也執行 `{task_id}__features` 或 `{task_id}__model` 時，監控不另外匯入，只有 `import_outcome` 為 `null`。它們都不影響 `status` 與 `warnings`。
     - **`WARNING` 只有四種來源**（`warnings[].source`），其餘一律 `HEALTHY`，釘選本身不判 `WARNING`：`health`（現役模型的健康判定未通過）、`no_platform_win`（`platform_days_without_win` 達 3：以 as_of 為終點，平台訓練最近一次勝出的隔天起，每個台灣日期都算沒有勝出，不論當天有沒有訓練結果，因此訓練失敗而沒有留下結果的那天也算；只看 as_of 以前的紀錄。從沒勝出過時自第一筆平台訓練結果的日期起算，沒有任何結果時為 0。結果指平台訓練的判定，以及沒通過可服務性檢查而沒有判定的平台紀錄（`servability_report`）。as_of 當天只在當天已有結果時才算：訓練排程只給開始時刻，run 可能排隊或跑很久，無法從排程可靠判斷當天的訓練該完成了沒，因此當天還沒有結果時不算，訓練 job 裡的監控（as_of 為訓練的 tick，早於訓練的判定）也不算當天。例：最近一次勝出在 3 天前、之後每天都沒勝出，as_of 當天已有結果時為 3、判 `WARNING`；勝出在 as_of 前一天時至多為 1）、`desired_not_in_effect`（reconciler 拒絕期望狀態，附拒絕理由的代碼與說明）、`not_loaded`（逾時期限已過而載入紀錄沒有成功的一筆，附最近一筆失敗的原因）。
     - **成本**：每次監控多一次閘門等級的評估（重播現役模型）；釘選而平台模型是另一份時再多一次。重播讀取完整的實際負載序列與評估窗內每個起點的輸入。
   - **排程 run_key 與 as_of**：兩個排程以 `tick_run_request` 把 tick 的台灣本地時間 ISO 字串同時作為 `run_key` 與 tick 標籤（[執行來源與 as_of](#執行來源與-as_of)），同一 tick 重複評估不重跑；無 tick 的手動評估兩者都不帶。`{task_id}__features` 與 `{task_id}__monitoring` 以 run 的 as_of 讀資料，沒有 tick 時退回現在：排程 tick 發起的 run 為該 tick（例如動態視界預報每日 00:00 的訓練固定以 00:00 為 as_of，不因排隊或執行延遲而後移），手動執行與重新執行的 run 為 run 建立時刻；資產沒有 tick 設定欄位。訓練 job 內所有資產共用同一 run 的 as_of，因此訓練 job 裡的 monitoring 與 features 用同一時刻。兩個 job 目前沒有重試政策。
   - **MLflow**：每個任務擁有獨立 experiment 與 registered model，名稱皆等於 `task_id`。每次訓練以 `{task_id}_training` 為 run 名稱記錄 metrics、攤平的 `[training.params]`（巢狀鍵以 `.` 連接，另含 `task_id`、`task_type`）與模型目錄（artifact path `model`）；閘門的雙方與 naive 基準的核心指標另記為 metrics `gate_candidate_{核心指標}`、`gate_opponent_{核心指標}`、`gate_naive_{核心指標}`（無法計算時不記），判定與評估窗記為 tags `gate_verdict`、`gate_verdict_id`、`gate_window_start`、`gate_window_end`；並以該 artifact URI 建立新的 model version（落敗的結果也建立，以 tag 區分）（模型為原生檔案而非 MLflow logged model，ADR-0010）。MLflow 不可用時記錄警告、`run_id` 標為 `local_run`，已保存的模型仍有效。
   - **動態視界預報任務**：`dynamic_horizon_forecast__training_schedule` 為 `0 0 * * *`（`Asia/Taipei`，與舊版 `0 16 * * *` UTC 同一時刻），`dynamic_horizon_forecast__monitoring_schedule` 為 `0 * * * *`；健康門檻 `max_mape = 10.0`。
   - **高負載預警任務**：`high_load_alert__training_schedule` 為 `30 0 * * *`（錯開動態視界預報 00:00 與用電型態異常偵測 01:00 的訓練），`high_load_alert__monitoring_schedule` 為 `5 * * * *`；健康門檻 `min_precision`／`min_recall`／`min_f1` 皆為 `0.5`。
   - **用電型態異常偵測任務**：`load_pattern_anomaly__training_schedule` 為 `0 1 * * *`（錯開前兩項任務的訓練）、`load_pattern_anomaly__monitoring_schedule` 為 `0 * * * *`（皆 `Asia/Taipei`）；MLflow metrics 含合成異常召回率與乾淨資料誤報率（[ML 任務設定 §2](ml-tasks.md#2-任務類型介面task_types)）；健康門檻 `min_recall = 0.8`、`max_false_positive_rate = 0.05`。
   - **Feast 發布**：`dynamic_horizon_forecast_feast_export`（輸出 `taipower_features` 與 `weather_features`）只以 `dynamic_horizon_forecast__features` 為輸入，因此只在該任務的訓練 job 中執行；天氣匯出只含訓練表中有觀測值的小時。兩者透過 `feast_io_manager`（`FeastParquetIOManager`）寫入本機 `DATA_DIR`。
   - **更名遷移**：舊版的 `daily_training_job`／`hourly_drift_job`、其排程，以及資產 `taipower_load_feature_source`、`cwa_observation_feature_source`、`engineered_features`、`trained_forecaster_model`、`drift_monitoring_report` 已移除。Dagster 不會把舊資產鍵的 materialization 歷史轉移到新鍵：冷啟動階段與排程的決定不讀 materialization（見上方「冷啟動階段」），因此不受更名影響。新排程預設為停用，須在 Dagster UI 開啟。舊的單一 MLflow experiment（`MLFLOW_EXPERIMENT_NAME`）不再使用，既有 run 保留但不再增加。
   - **最低累積（只限訓練）**：
     - `raw_taipower_load` 有效逐時觀測少於任務設定 `training.policies.min_training_hours`（動態視界預報任務為 `672`，即 28 日；高負載預警任務為 `1344`，即 56 日）時，訓練必須明確失敗或略過並揭露原因，不得以不足資料產出模型。監控不看最低累積，每個 tick 都執行。有效逐時觀測指 `source = 'regional_snapshot_sum'` 的列；存在 `source IS NULL` 的舊列時視為未就緒。
     - 訓練排程的 tick 以 `SkipReason` 揭露差距；runner 拋出領域錯誤 `TaskNotReady`，手動執行時由 `{task_id}__features` 轉為 Dagster `Failure` 並附 `valid_hours`／`required_hours`／`legacy_rows` metadata。
2. **`taipower_supply_demand_snapshot_job`**（只在[現行擷取模式](#擷取模式)註冊）：
   - **排程**：`*/10 * * * *`；抓取失敗時在同一 run 內有限次重試，不另以更高頻率輪詢。全台與機組快照最多重試兩次、每次間隔十秒；區域快照為全台逐時實際負載的唯一來源且無法回補，最多重試三次，以十秒起算指數退避（依序等待 10、30、70 秒，約 110 秒內結束）。
   - **管線鏈路**：`raw_taipower_supply_demand_snapshot`、`raw_taipower_regional_supply_demand_snapshot` 與 `raw_taipower_unit_generation_snapshot` 資產擷取台電當前全台供需、各區域供需與各機組即時淨發電量並 upsert 至 TimescaleDB；三者皆不得進入任何任務的 `{task_id}__training_job` 或 `{task_id}__monitoring_job`；區域快照僅能經由 `hourly_actual_load_job` 推算後間接供訓練使用。
   - **來源 port**：三個資產的 fetch 皆由 Dagster resource 注入（`taipower_supply_demand_source`、`taipower_regional_supply_demand_source`、`taipower_unit_generation_source`），只回傳來源原始 payload；asset 以各來源 module 的 parse 函式轉為 typed 快照後 upsert。機組資產的輸出只含機組快照，完整回應只寫入資料庫的 batch header（[資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 第 8 項）。正式環境綁定 `Taipower*Client` HTTP adapter（端點取自 settings），測試綁定 fixture adapter。
   - **冪等性**：三個資產以 [執行來源與 as_of](#執行來源與-as_of) 取得同一個 run 的 as_of，宣告沒有 tick 時退回現在，再以 `floor_to_ten_minutes` 向下取整成 10 分鐘觀測 slot；adapter 不決定 slot，資產也沒有 tick 設定欄位。排程 run 寫入 tick 的 slot；手動 materialize、無 tick 的排程評估與重新執行的 run 都寫入 run 建立時刻的 slot，三個資產一定落在同一個 slot。重新執行不沿用原 tick：台電即時 API 只回傳當下的值，寫進原 tick 的 slot 會覆寫或補上一筆標錯時間的快照。全台快照以 `observed_at` 為鍵；區域快照以 `(observed_at, region)` 為鍵；機組快照以 `(observed_at, unit_type, unit_name)` 為鍵，同一次回應的 batch header 以 `observed_at` 為鍵。相同 slot 重跑時皆更新同一快照。
   - **資料完整度與失敗政策**：
     - 全台：`curr_load` 與 `curr_util_rate` 為必填欄位；缺少、無法解析，或 HTTP／重試最終失敗時，asset 必須失敗且不得寫入快照。預估尖峰、昨日尖峰與實際最高供電能力資料組可缺少，對應 typed 欄位保存為 `NULL`，完整來源回應仍保存於 `raw_payload`。
     - 區域：來源列缺少核心 `時間`、`區域` 或 `用電(萬瓩)`、或無法解析時，略過該列且不寫入該區域快照；`發電(萬瓩)` 可缺少並保存為 `NULL`。HTTP／重試最終失敗，或成功回應中無任何有效區域列時，asset 必須失敗且不得寫入。
     - 機組：來源列缺少 `機組類型` 或 `機組名稱` 時略過該列；`淨發電量(MW)` 為 `0.0` 時仍寫入；`N/A`／`-` 的發電量、裝置容量或容量比保存為 `NULL`；備註空白保存為 `NULL`。HTTP／重試最終失敗，或成功回應中無任何有效機組列時，asset 必須失敗且不得寫入。
3. **CWA 逐時測站觀測擷取工作**（只在[現行擷取模式](#擷取模式)註冊）：
   - **排程**：`10 * * * *`（`Asia/Taipei`）；失敗時在同一 run 內最多重試三次，以三十秒起算指數退避（Dagster 依序等待 30／90／210 秒，約 5.5 分鐘內結束）；重試用盡時 run 必須失敗且不得改動既有資料。
   - **故障邊界**：使用獨立 job 與 schedule，不與台電即時快照、任務訓練或監控工作共用成敗狀態。
   - **來源 port**：觀測與預報資產皆由 `cwa_source` resource 注入來源；正式環境綁定 `CWAClient`（API key 取自 settings），其回傳已 parse 的 typed batch／release。
   - **覆寫計數**：`raw_cwa_station_observation` 每次 materialization 的 metadata 記下 `row_count`（這一批的測站觀測列數）、`overwritten_null_filled_rows` 與 `overwritten_value_changed_rows`：鍵 `(observed_at, station_id)` 已存在，而且預測輸入讀取的氣溫或相對濕度由空值變成有值、或由有值變成不同的值的列數。計數以寫入前已存的列為準，與寫入在同一個交易內；兩欄變化不同的列兩項都計。空值不覆寫已存的值（[資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables)），所以不計。計的是這次寫入實際造成的變化，因抓取時刻較舊而沒有生效的值不計。覆寫時 `created_at` 仍是最早的抓取時刻，這兩項計數就是知悉時間近似的誤差來源（[ADR-0018 §5](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md#5-notes) 2026-11-30 註記）。只記數量，不保存被覆寫的舊值；缺站而失敗的 run 不產生 materialization，計數只留在 run log。
4. **CWA 鄉鎮預報版本擷取工作**（只在[現行擷取模式](#擷取模式)註冊）：
   - **排程**：`40 * * * *`（`Asia/Taipei`）；每小時檢查 `F-D0047-089` 與 `F-D0047-091`，以 `(dataset_id, IssueTime, Update)` 去重；失敗時在同一 run 內最多重試三次，以三十秒起算指數退避；重試用盡時 run 必須失敗且不得改動既有預報版本。
   - **故障邊界**：使用獨立 job 與 schedule，不因觀測擷取或其他管線失敗而跳過當次預報版本。
   - **覆寫計數**：`raw_cwa_township_forecast` 每次 materialization 的 metadata 記下 `row_count`（兩個產品合計的預報列數）與 `overwritten_rows`：同一個預報版本 `(dataset_id, issued_at, source_updated_at)` 中，同一個有效時間與鄉鎮的列已存在，而且氣溫或相對濕度有變（含有值變成空值）的列數。計數方式、`created_at` 與失敗 run 的處理同測站觀測。
5. **`hourly_actual_load_job`**：
   - **排程**：`5 * * * *`（`Asia/Taipei`）；以 `tick_run_request` 把 tick 同時作為 `run_key` 與 tick 標籤（[執行來源與 as_of](#執行來源與-as_of)），資產沒有設定欄位。無 tick 的手動排程評估兩者都不帶，run 以建立時刻為準。
   - **管線鏈路**：讀取 `raw_taipower_regional_supply_demand_snapshot`，依 [資料契約 §1](data-contracts.md#1-台電用電負載實體-taipower-load-schema) 推算已結束小時，以 `(time, subject)` upsert 至 `raw_taipower_load`，`subject` 為 `nationwide`；不呼叫任何台電外部 API。
   - **推算窗口**：最近 `HOURLY_LOAD_RECOMPUTE_HOURS`（預設 `3`）個已結束小時，並向前延伸至評估時刻前已存在的最後一個推算小時（`source = regional_snapshot_sum`）之後，使擷取中斷前已入庫、尚未推算的小時在排程恢復後補上；最多回溯 `HOURLY_LOAD_CATCHUP_MAX_HOURS`（預設 `168`）個小時，尚無推算小時時即回溯此上限。超出上限而未涵蓋的區間以 warning 記錄於 run log，改由 `scripts/rederive_hourly_actual_load.py` 補算。
   - **匯入涵蓋的小時**：匯入啟用時，窗口之前的小時若有「上次成功推算之後才匯入的區域快照物件」落在其中，也一併重算，不受 168 小時上限限制。這些物件由匯入帳本查出（`shiro_mlops.raw_import.derivation_backlog` 的 `DerivationBacklog`），不論是哪一種操作匯入的，以重新解析補入庫的也算；「上次成功推算」記在推算記號（[資料契約 §3.14](data-contracts.md#314-推算記號-hourly_load_import_marker)），記號不存在時為帳本涵蓋的全部小時。涵蓋的小時是物件的來源時間所在的小時，另加它的 slot 所在的小時與前一小時：同一 slot 較晚的回應會取代較早的來源時間，那個小時因此少一個樣本。只推算已結束的小時，寫入方式與窗口內相同，包括覆寫其他 `source` 的列。寫入之後才更新記號，推算失敗時範圍留到下一次；重算過的範圍不再重複。重建後帳本的匯入時刻都較新，下一次推算會重算全部歷史一次。匯入仍未涵蓋的區間照舊記 warning。範圍寫進 log 與 metadata `imported_windows`。
   - **組合**：決定推算窗口、讀取窗內區域快照、推算與寫入由全台逐時實際負載 store（`src/shiro_mlops/data/hourly_actual_load_store.py` 的 `HourlyActualLoadStore.derive_scheduled`）負責，寫入列的 `source` 由 store 固定為 `regional_snapshot_sum`。資產只以 `run_as_of` 取得評估時刻，以 `HOURLY_LOAD_RECOMPUTE_HOURS`、`HOURLY_LOAD_CATCHUP_MAX_HOURS` 與 `HOURLY_LOAD_MIN_SAMPLES` 呼叫 store，匯入啟用時另傳入匯入涵蓋的小時（`imported_hours`），再依回傳的推算窗口、匯入涵蓋的範圍、未涵蓋區間、快照數與寫入小時數記錄 log 與 warning。
   - **冪等性**：評估時刻為 run 的 as_of，資產宣告沒有 tick 時退回現在（[執行來源與 as_of](#執行來源與-as_of)）：排程 tick 發起的 run 為該 tick，手動執行與重新執行的 run 為 run 建立時刻，同一 run 內的重試得到同一推算窗口。重新執行排程 run 時不沿用原 tick；追補窗口從最後一個推算小時之後接續，原 tick 應涵蓋的小時仍在窗口內，最多回溯 `HOURLY_LOAD_CATCHUP_MAX_HOURS`。重算同一小時得到相同結果；後到的有效樣本可使先前缺值的小時補上或更新平均值。
   - **知悉時間**：寫入列的 `created_at` 由樣本推算（[資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables)），重算時一併改寫，不記 run 的執行時刻：樣本不變時重算得到相同的值，晚到的樣本使它後移，停機後追補的小時與準時推算的結果相同。
6. **`{task_id}__issued_forecast_job`（已發布預報，[ADR-0013](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md)、[ADR-0022](../adr/0022-keep-issued-forecasts-per-ml-task-and-remove-single-task-api-aliases.md)）**：
   - **定義**：任務資產工廠為每個 `[downstream] issued_forecast = true` 的 ML 任務產生資產 `{task_id}__issued_forecast`、job `{task_id}__issued_forecast_job`、排程 `{task_id}__issued_forecast_schedule`，位於 `pipelines/issued_forecast.py`。沒有加入的任務沒有這三項。全平台在同一個發布時刻觸發，每個任務各一個 run，互不影響。排程預設停用，於該任務有現役模型後開啟。目前只有動態視界預報加入。資產、job 與排程改名後，Dagster 的 materialization 歷史不會接到新名稱；已發布預報本身在資料庫，不受影響。排程的開關也依名稱保存：改名後的排程不沿用舊名稱的開啟狀態，更新後是停用的，開啟步驟見[如何更新地端主機的部署 §3.1](../how-to/update-host-deployment.md#31-發布新增排程或替排程改名時)。MLflow 版本附註仍讀 `{task_id}__model` 的 materialization。
   - **發布結局**：資產取得發布時刻後呼叫 `pipelines/issuing.py` 的 `issue_forecast`，它回傳四種結局之一：`Issued`（已寫入）、`AlreadyIssued`（該發布時刻已有紀錄，不寫入）、`ModelUnavailable`（沒有現役模型、它不在存放區，或它不能服務）、`ForecastUnavailable`（runner 無法產出預報）。資產只把結局轉成 materialization metadata 或 `Failure`，對應見下方「無法產出」與「冪等性」。排程與 `issue_forecast` 以同一個 `issuing_decision` 判斷有沒有模型可發布；Dagster instance 只用來讀 MLflow 附註。
   - **排程**：`15 * * * *`（`Asia/Taipei`），排在逐時負載推算（:05）與觀測擷取（:10）之後。以 `tick_run_request` 把 tick 同時作為 `run_key` 與 tick 標籤（[執行來源與 as_of](#執行來源與-as_of)），資產沒有設定欄位。
   - **發布前的匯入**：匯入啟用時，`issue_forecast` 確認該發布時刻還沒有紀錄之後、讀任何資料之前先匯入（[run 開頭的匯入](#run-開頭的匯入)）；已有紀錄時不匯入。期限 5 分鐘（`IMPORT_TIME_LIMIT`），自開始匯入起算，涵蓋等鎖、重試與匯入，因此不影響 :25 的彙整與 :35 的匯出；期限在物件之間檢查，單一 S3 請求可能讓它超過數十秒。匯入的結局不改變發布時刻、`as_of`、`known_by` 與四種發布結局的規則；新寫入的列以 `import_state` 記下這次匯入的結局與當時六個來源的狀態、匯入水位（[資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables)）。
   - **發布時刻**：發布時刻即排程 tick 時刻，也是預報的 `as_of`，不取整點（決策見 [#136](https://github.com/shiroki9979/shiro-mlops/issues/136)）。
   - **管線鏈路**：經 runner `predict_task`（[ML 任務設定 §3](ml-tasks.md#3-runnerml_tasksrunnerpy)）以 H = 168 預報，降級與負載起點過舊規則照舊；以 `ModelVersions.load_serving`（[ML 任務設定 §4.2](ml-tasks.md#42-模型版本ml_tasksmodel_versionspy)）檢查並載入最新一筆生效紀錄指到的模型，寫入的 `model_sha256` 即該生效紀錄的 SHA；經 `time_series_repo` resource 交出的已發布預報 store（`issued_forecast_store`）寫入 [資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 的 `issued_forecast` 與 `issued_forecast_step`。不讀模型健康檢查：`{task_id}__monitoring` 為 `WARNING` 時照常發布。生效的模型目錄雜湊不等於目錄名（`ModelSha256MismatchError`），或未通過可服務檢查（`ModelNotServableError`，例如平台升級後）時，以 `Failure` 結束、不寫入，description 為原因（後者含報告全文）；排程照常觸發，直到換了現役模型。發布資產與排程經 `platform_model_versions` 開啟模型存放，因此也會完成既有模型接軌（[ML 任務設定 §4](ml-tasks.md#4-模型存放ml_tasksmodel_storepy)）；排程因此需要 `time_series_repo` resource。模型的輸入取自它的宣告，任務設定的 `[training.params]` 改變不影響已安裝的模型。
   - **資產依賴（`deps`）**：只依賴 `raw_taipower_load`、`raw_cwa_station_observation` 與 `raw_cwa_township_forecast`，但不執行它們；不依賴 `{task_id}__model`，因此任務的訓練與監控 job 不會帶出發布（見第 1 項邊界）。`{task_id}__issued_forecast_job` 不選取任何擷取資產。
   - **只有定時發布才算**：資產宣告沒有 tick 時拒絕（[執行來源與 as_of](#執行來源與-as_of)），退回現在等於在 tick 以外的時刻補發。只有排程 tick 發起的 run 以該 tick 發布；手動 materialize、在 launchpad 自填 tick 標籤的 run、從排程 tick 預覽發起的 run，以及重新執行的 run 皆以 `Failure` 結束、不寫入，因此不補發。排程 tick 發起的 run 也必須準時啟動：資產宣告啟動延遲上限 `MAX_ISSUE_START_DELAY`（30 分鐘，[執行來源與 as_of](#執行來源與-as_of)），run 紀錄的實際啟動時間晚於 tick 超過 30 分鐘（停機後 daemon 補跑錯過的 tick、run 在 queue 裡排隊），或 run 紀錄沒有啟動時間時，以 `Failure` 結束、不寫入，description 說明 run 啟動時間晚於 tick 超過上限並列出 tick、啟動時間與上限（沒有啟動時間時說明無法證明準時），並附 `issued_at` metadata（即 tick）。理由與不設重試政策相同：負載起點以 `time <= as_of` 讀出、不看入庫時間，晚啟動的 run 會讀到 tick 之後才入庫的列，例如 10:15 的 tick 在 11:05 之後才啟動，就會錨定在 11:05 才寫入的 10:00 推算列上。tick 之後最早補進時間戳不晚於 tick 的資料，是下一小時 :05 的逐時負載推算（距 tick 50 分鐘），其次是 :10 擷取的測站觀測（距 tick 55 分鐘）；30 分鐘留有餘裕，正常啟動只比 tick 晚幾秒。無 tick 的手動排程評估以 `SkipReason` 略過、不產生 run。隨需 `/tasks/{task_id}/predict` 不寫入。
   - **無法產出**：排程與資產都以第 1 項冷啟動階段的 `read_issuing_decision` 判斷有沒有模型可發布，只讀平台紀錄與存放區，不查最低累積、負載資料表或 materialization。發布因此依賴生效紀錄與閘門判定都讀得到：`activation` 或 `gate_verdict` 任一讀不到時，即使有現役模型，排程的 tick 也以錯誤結束、不啟動 run，不以 `SkipReason` 略過（smoke check 的 `tick {task_id}__issued_forecast_schedule` 為 `FAIL`），該小時不發布也不補發。一個任務無法發布時，其他加入的任務照常。待勝出、待生效與現役模型不在存放區時，排程以 `SkipReason` 略過，原因與階段是同一段文字；從未有平台訓練的結果經過閘門時為第 1 項的固定句。Dagster instance 重建後（例如刪除 `dagster_home` volume）有現役模型就照常發布，MLflow 附註（`mlflow_model_version`）依 [資料契約 §3](data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 的雜湊比對規則留空。現役模型的目錄在 tick 之後、run 載入之前消失時，資產以 `Failure` 結束、description 與上述排程的略過原因相同並附 `issued_at` metadata，不寫入。負載起點過舊、天氣不可用、歷史不足（`TaskUnavailableError`）時，資產以 `Failure` 結束、description 為 runner 的原因並附 `issued_at` metadata，不寫入。
   - **不設重試政策**：`{task_id}__issued_forecast` 資產與 `{task_id}__issued_forecast_job` 皆無重試政策；重新執行的 run 與延遲啟動的 run 不寫入（見上）。理由見 [ADR-0013 §2.1](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md#21-已發布預報) 的不補發與 [#136](https://github.com/shiroki9979/shiro-mlops/issues/136)。
   - **冪等性**：同一發布時刻已有紀錄（例如 commit 後崩潰被重跑）時不預報、不寫入、不覆寫，資產成功並以 metadata `already_issued = true` 標示；預報完成後寫入時才發現已有紀錄者，同樣不覆寫並以 `already_issued = true` 標示。新寫入時 metadata 另記 `load_anchor`、`status`、`model_sha256` 與步數。
7. **`{task_id}__forecast_track_record`（預報實績，[ADR-0013](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md)、[ADR-0022](../adr/0022-keep-issued-forecasts-per-ml-task-and-remove-single-task-api-aliases.md)）**：
   - **定義**：任務資產工廠為每個 `[downstream] issued_forecast = true` 的 ML 任務產生資產 `{task_id}__forecast_track_record`、job `{task_id}__forecast_track_record_job`、排程 `{task_id}__forecast_track_record_schedule`，位於 `pipelines/forecast_track_record.py`。沒有加入的任務沒有這三項。資產依賴（`deps`）`{task_id}__issued_forecast` 與 `raw_taipower_load`，但不執行它們；任務的訓練、監控與發布 job 皆不選取它。配對只取同一個 ML 任務的已發布預報，並以該任務的預測對象讀取逐時實際負載。資產、job 與排程改名後，Dagster 的 materialization 歷史不會接到新名稱；已發布預報本身在資料庫，不受影響。排程的開關也依名稱保存：改名後的排程不沿用舊名稱的開啟狀態，更新後是停用的，開啟步驟見[如何更新地端主機的部署 §3.1](../how-to/update-host-deployment.md#31-發布新增排程或替排程改名時)。
   - **排程**：排程為 `25 * * * *`（`Asia/Taipei`），排在發布（:15）之後；以 `tick_run_request` 把 tick 同時作為 `run_key` 與 tick 標籤（[執行來源與 as_of](#執行來源與-as_of)），資產沒有設定欄位。無 tick 的手動排程評估兩者都不帶，run 以建立時刻為準。job 只選取 `{task_id}__forecast_track_record`，不選取任何擷取資產，也不選取 `{task_id}__issued_forecast`，因此發布失敗或略過時照常彙整。排程預設停用，冷啟動時與擷取排程一起開啟，不需等待首次訓練。
   - **重試政策**：`{task_id}__forecast_track_record_job` 失敗時在同一 run 內最多重試兩次，每次間隔六十秒，用盡後仍遠早於下一個 tick。彙整只讀資料庫、從頭重算且不保存歷次結果，可吸收短暫的資料庫中斷。重試在同一 run 內、沿用同一 as_of，排程觸發與手動執行的 run 都得到同一統計窗。`{task_id}__issued_forecast` 刻意不重試、也拒絕延遲啟動的 run（第 6 項），是因為重試或晚啟動都會沿用原 tick 為預報的 `as_of` 卻讀到其後入庫的負載；彙整的統計截至時刻只界定統計窗，讀到其後入庫的資料不違反 point-in-time，不受此限。
   - **統計截至時刻 E**：run 的 as_of 取整點。資產宣告沒有 tick 時退回現在（[執行來源與 as_of](#執行來源與-as_of)）：排程 tick 發起的 run 為該 tick，手動執行與重新執行的 run 為 run 建立時刻。重新執行排程 run 時不沿用原 tick，否則會以較早的截至時刻覆蓋最新一次 materialization，讓下一次預報檢視匯出退回舊的統計截至時刻。
   - **統計窗**：目標小時 ∈ [E − 720h, E)，以目標小時判斷，與發布時刻無關；窗開始前發布、目標小時落在窗內的步數也計入。
   - **配對與計入**：提前時數由 `data/issued_forecast.py` 的 `lead_time_hours` 計算：⌈(目標小時 − 發布時刻) / 1h⌉，目標小時不晚於發布時刻則不算預報。例如 10:15 發布時 10:00 不計入、11:00 為提前 1、隔天 10:00 為提前 24。只配對有有效逐時觀測的目標小時，即 `raw_taipower_load` 中 `subject` 等於該任務預測對象、`source = 'regional_snapshot_sum'` 的列。降級預報照常計入。
   - **有界查詢**：資產經 `time_series_repo` 的 `forecast_track_record_store` 取得配對讀取。`data/forecast_track_record.py` 的 `ForecastTrackRecordStore.fetch_pairs` 以一條 SQL join，依目標小時把已發布預報步數對上窗內的有效逐時觀測，只回傳配對成功的列（發布時刻、目標小時、預測值、實際值）。SQL 的 `target_hour > issued_at` 只是把已發布預報的篩選下推；Python 仍以同一條 `lead_time_hours` 規則過濾。只讀目標小時在窗內、發布時刻晚於窗起點前 168 小時的步數（步數最遠落在負載起點後 168 小時，而負載起點早於發布時刻），不讀整段歷史；提前時數與 MAPE／MAE 等彙總在 Python 計算。
   - **累積天數**：窗內有配對的目標小時，取台灣日期去重後的天數，最多 31。
   - **重算**：每次都從頭重算、不保存歷次結果，因此允許手動執行、重試與重新執行，事後推算補上的小時在下次彙整自然計入。尚無已發布預報時照常成功，累積天數為 0。
   - **輸出與 metadata**：輸出格式見 [資料契約 §5.1](data-contracts.md#51-預報實績-forecast_track_record)。materialization metadata 記 `cutoff`（統計截至時刻）、`accumulated_days`、`window_pairs`（窗內總配對數）與 `lead_24_pairs`（窗內提前 24 的配對數，未滿 7 天也記），只在 Dagster UI 可見，不匯出。
8. **`forecast_view_export`（預報檢視匯出，[ADR-0015](../adr/0015-publish-forecast-view-as-static-precomputed-output.md)）**：
   - **定義**：固定資產 `forecast_view_export`、job `forecast_view_export_job` 與排程 `forecast_view_export_schedule`，位於 `pipelines/forecast_view_export.py`，不進任務資產工廠。讀取 `[downstream] forecast_view = true` 的那一個 ML 任務：以 input 讀取最近一次 `{task_id}__forecast_track_record` 的 artifact，另以資產依賴（`deps`）連到 `{task_id}__issued_forecast`，兩者都不執行；最新已發布預報由 `time_series_repo` resource 交出的已發布預報 store（`issued_forecast_store`，`src/shiro_mlops/data/issued_forecast_repository.py` 的 `IssuedForecastRepository`）以 `fetch_latest` 讀取該任務那一份。沒有任何任務指名時，這三項都不註冊，匯出不執行。任務的訓練、監控與發布 job，以及 `{task_id}__forecast_track_record_job`，皆不選取它。
   - **排程**：`35 * * * *`（`Asia/Taipei`），排在發布（:15）與預報實績彙整（:25，含重試約於 :28 前結束）之後。tick 轉為台灣本地時間 ISO 字串作為 `run_key`，刻意不帶 tick 標籤與資產設定：匯出的是執行當下最新的已發布預報與預報實績，與 tick 時刻無關。job 只選取 `forecast_view_export`，因此彙整失敗或略過時照常匯出最新已發布預報，預報實績則沿用上一次成功彙整的統計截至時刻。排程預設停用，冷啟動時與 `{task_id}__forecast_track_record_schedule` 一起開啟，不需等待首次訓練。
   - **先寫地端，再上傳**：兩份 JSON（格式見 [資料契約 §6](data-contracts.md#6-預報檢視公開-jsonpublished)）先寫入 `DATA_DIR/published/`，每個檔案先寫暫存檔再以 rename 替換，Nginx 不會讀到寫一半的檔案；全部寫完後，有設定 `FORECAST_VIEW_S3_BUCKET` 時再以 `PutObject` 上傳同樣的位元組到 bucket 的 `published/` prefix（`Content-Type: application/json`，不設 `Cache-Control`）。未設定 bucket 時不建立 S3 client。上傳設定見 [預報檢視託管 §1](forecast-view-hosting.md#1-s3-配置與寫入權限)。
   - **失敗與重試**：上傳失敗時 run 失敗、在地端 Dagster 執行紀錄可見，地端目錄已是本次內容。`forecast_view_export_job` 失敗時在同一 run 內最多重試兩次、每次間隔六十秒；匯出覆寫固定檔名，重試、手動執行與重新執行皆安全。從未 materialize 過被指名任務的 `{task_id}__forecast_track_record` 時（全新環境，或資產改名後第一次匯出），input 為空，匯出照常寫出並上傳最新已發布預報，並從資料庫彙整該任務的預報實績：統計截至時刻為匯出 run 建立時刻整點（資產經 [執行來源與 as_of](#執行來源與-as_of) 宣告退回現在；匯出排程不帶 tick，排程、手動與重新執行的 run 皆以 run 建立時刻為準，同一 run 內的重試得到同一截至時刻）。資料庫已有該任務的已發布預報與有效逐時觀測時，公開文件因此不會退回累積不足、0 天。尚無配對時仍為累積 0 天（[資料契約 §6.2](data-contracts.md#62-預報實績-forecast_track_recordjson)）。曾 materialize 過但 artifact 遺失時，input 讀取失敗，run 以錯誤結束，不當成全新環境。
   - **尚無已發布預報**：照常成功，最新已發布預報輸出空狀態（[資料契約 §6.1](data-contracts.md#61-最新已發布預報-latest_issued_forecastjson)）。
   - **metadata**：`issued_at`（無已發布預報時為空字串）、`published_steps`、`cutoff`、`accumulated_days`、`local_dir` 與 `uploaded_to_s3`。
9. **CWA 消費邊界**：
   - 外部 CWA API 僅由兩個 ingestion jobs 呼叫；模型訓練與線上預測一律讀取 canonical TimescaleDB tables，不得在缺資料時繞過 ingestion 邊界直接呼叫 CWA。
   - 三個任務目前只使用氣象代表點 `Taipei`（測站與預報區見 [資料契約 §2](data-contracts.md#2-中央氣象署資料實體-cwa-weather-schemas) 目錄）。任務設定可依 [ML 任務設定 §1](ml-tasks.md#1-任務設定-schemataskstask_idtoml) 列出多個加權代表點（ADR-0012），是否採用由 TICKET-303 的滾動起點回測判定。
10. **本機冷啟動**：
    - 空資料庫啟動後，台電即時快照排程須先累積區域快照，且 `hourly_actual_load_job` 產出的有效逐時觀測達訓練最低累積；之後由操作人員依序 materialize CWA 觀測資產、CWA 預報資產與訓練工作；完成前 `/tasks/{task_id}/ready` 回傳 HTTP 503。
    - 不新增一次性 bootstrap sensor，也不等待每日訓練排程自然觸發。
    - 操作人員以 `python -m shiro_mlops.pipelines.smoke_check`（`make smoke-check`）在 Dagster 容器內檢查擷取模式（`ingestion mode`）、排程註冊與啟用狀態（期望哪些擷取排程由[擷取模式](#擷取模式)決定，任務排程的期望 cron 由任務設定推導）、各任務訓練與監控 job 的 selection 邊界，以及每個任務的累積進度（`{task_id} load accumulation`）、新鮮度（`{task_id} load freshness`）、冷啟動階段（`{task_id} model`）與兩個任務排程下一次 tick 的結果、期望狀態是否生效（`{task_id} desired state`，見第 11 項）、API 是否服務最新一筆生效紀錄的模型（`{task_id} serving model`，見第 11 項），並檢查每個加入已發布預報的任務的 `{task_id}__issued_forecast_schedule`（第 6 項）的註冊、啟用狀態、期望 cron 與下一次 tick 的結果（例如尚無現役模型時的略過原因）；期望清單由任務設定推導，不比對任務識別。此檢查唯讀，只評估排程函式，不啟動 run。發布排程未註冊或 cron 不符為 `FAIL`；已註冊但未開啟為 `WAIT`，因冷啟動期間有現役模型後才開啟。另檢查每個加入已發布預報的任務的 `{task_id}__forecast_track_record_schedule`（第 7 項）的註冊、啟用狀態與期望 cron；期望清單由任務設定推導，不比對任務識別。未註冊、cron 不符或未開啟皆為 `FAIL`，比照擷取排程而非發布排程，因彙整不依賴模型，冷啟動時就與擷取排程一起開啟。`forecast_view_export_schedule`（第 8 項）、`platform_model_cleanup_schedule`（第 13 項）與 `on_prem_backup_schedule`（第 14 項）比照預報實績排程：未註冊、cron 不符或未開啟皆為 `FAIL`。`{task_id} model` 回報第 1 項的冷啟動階段，訊息為階段名稱加上階段原因：「服務中」為 `PASS`；「現役模型不在存放區」為 `FAIL`（不需 `--require-ready` 即讓結束碼為 `1`）；其餘五個階段都是正常的等待，為 `WAIT`，所以 `make host-update` 不因任務還沒有勝出者而記為失敗。沒有 `[training]` 的任務（只服務釘選模型）沒有累積門檻、冷啟動階段與訓練 job，只檢查新鮮度、監控 job 的 selection 邊界與監控排程的 tick。讀不到 TimescaleDB 時，該任務的累積、新鮮度、冷啟動階段與各 tick 皆為 `FAIL`；只讀不到平台紀錄或存放區時，這幾行之中只有冷啟動階段那一行為 `FAIL`，訊息附讀取失敗的原因（`desired state` 等同樣讀平台紀錄的檢查另依各自的規則回報）；兩者都不中斷其餘檢查。另有一行共用檢查 `raw_taipower_load source constraint`，回報負載表 `source` 是否已與全新資料庫一樣為 `NOT NULL`：已是 `NOT NULL` 為 `PASS`；仍可為 `NULL` 且還有 `source IS NULL` 舊列為 `WAIT`，表示升級途中尚未依[移除 d015046 時期舊負載資料列](../how-to/remove-legacy-d015046-load-rows.md)清除；仍可為 `NULL` 但已無舊列為 `FAIL`，表示舊列已刪卻漏了補上約束，訊息附上要執行的 `ALTER TABLE`；讀不到 TimescaleDB 時也為 `FAIL`，不中斷其餘檢查。各來源的匯入狀態也是共用檢查，見下一項。最後一行共用檢查 `on-prem backup` 回報最近一次成功的備份（第 14 項）。`--require-ready` 讓任一 `WAIT` 也回傳結束碼 `1`；`--task <task_id>` 保留擷取模式、匯入狀態、擷取、發布、預報實績與匯出排程檢查、`source` 約束檢查與備份檢查，任務相關檢查只涵蓋該任務，未知任務為用法錯誤（結束碼 `2`）並列出已部署任務。操作步驟見 [冷啟動恢復指南](../how-to/recover-training-after-load-cold-start.md)。`make smoke-check` 在容器內的檢查之前，先在主機上執行主要 checkout 的主機端檢查（[資料契約 §3.5](data-contracts.md#35-工作樹更新紀錄-worktree_update)），任一邊有 `FAIL` 即回傳非零。
    - **smoke check 的匯入狀態**：讀資料庫裡各來源的匯入狀態（[資料契約 §3.12](data-contracts.md#312-匯入狀態-raw_import_status)），不觸發匯入，也不連 S3。已啟用時先有一行 `last import`，回報最近一次匯入的結局（[資料契約 §3.15](data-contracts.md#315-最近一次匯入的結局-raw_import_last_outcome)）；接著每個來源一行 `import {source_id}`，訊息含狀態、最後驗證時刻、最後錯誤的種類與時刻、無法解析的物件數。不判定「太久沒有匯入」或「太久沒有驗證」，也不檢查 key 是否設定：剛改完設定就執行時，`last import` 仍是上一次匯入的結局與時刻。

      | 情形 | 檢查行 | 結果 |
      | :--- | :--- | :--- |
      | 未啟用匯入 | 只有一行 `import states`，訊息以 `not enabled` 開頭 | `PASS` |
      | 最近一次匯入有做完 | `last import`：`completed`，附結束時刻 | `PASS` |
      | 最近一次匯入無法執行 | `last import`：`failed`，附結束時刻與原因，並說明各來源的狀態可能是先前的匯入留下的 | `WAIT` |
      | 已啟用，還沒有匯入紀錄 | `last import`：`no import recorded` | `WAIT` |
      | 已驗證 | `import {source_id}`：`verified` | `PASS` |
      | 連不到 | `import {source_id}`：`unreachable` | `WAIT` |
      | 不一致 | `import {source_id}`：`inconsistent` | `WAIT` |
      | 尚未匯入 | `import {source_id}`：`never imported` | `WAIT` |
      | 讀不到狀態或最近一次匯入 | 只有一行 `import states`，附讀取失敗的原因 | `FAIL`，不中斷其餘檢查 |

11. **reconciler（`serving_reconciler` sensor，`pipelines/serving_reconciler.py`）**：
    - **觸發**：sensor，`minimum_interval_seconds = 30`，預設開啟（`DefaultSensorStatus.RUNNING`），需要 `time_series_repo`。不啟動 run：每次 tick 對每個已部署的 ML 任務（依 `task_id` 排序）重讀 `serving/<task_id>.toml`，以 `ModelVersions.reconcile` 核對，驗證通過而且目標還不是現役模型時直接寫一筆生效紀錄（規則與拒絕理由的代碼見 [ML 任務設定 §9](ml-tasks.md#9-期望狀態與核對ml_tasksserving_statepyml_tasksreconcilerpy)）。
    - **回報**：tick 以 `SkipReason` 結束，訊息每個任務一行 `<task_id>: <outcome>[ <reconcile- 代碼>]: <detail>`；被拒的任務另以 warning 寫入 sensor 的 log。期望狀態檔無效時 tick 失敗（離線測試先擋下）。
    - **smoke check**：`{task_id} desired state` 以 `ModelVersions.plan` 做同樣的判定但不寫入：已生效為 `PASS`；被拒為 `FAIL`，訊息含 `reconcile-` 代碼與理由；驗證通過、等待下一次 tick 寫入，或沒有釘選也還沒有平台模型時為 `WAIT`；讀不到紀錄時為 `FAIL`。
    - 第一次有結果勝出的訓練 run 結束到下一次 tick 之間還沒有生效紀錄，冷啟動階段（第 1 項）短暫為「待生效」，不需處理；勝出者被拒時階段停在「待生效」，理由在 `{task_id} desired state`。
    - API 每 30 秒輪詢最新一筆生效紀錄，做可服務檢查後熱替換，不必重啟（[REST API §2](rest-api.md#2-就緒狀態檢查)）；已發布預報每次 run 都讀最新一筆，不等 API 載入成功。
    - **smoke check 的 `{task_id} serving model`**：向 `API_BASE_URL`（預設 `http://api:8000`，compose 的 API 服務）讀 `/tasks/{task_id}/ready` 的 `serving_sha`（HTTP 503 的 body 照讀），與最新一筆生效紀錄比對：相同為 `PASS`；沒有生效紀錄而 API 也沒有模型為 `WAIT`；不同而 API 還沒有對該筆生效紀錄嘗試載入（載入紀錄沒有它的列，[資料契約 §3.9](data-contracts.md#39-載入紀錄-model_load)）為 `WAIT`；嘗試過而失敗為 `FAIL`，訊息附最後一次的原因；API 連不上或紀錄讀不到為 `FAIL`。
    - 退回（釘選生效過的 SHA）與只能靠釘選上線的任務沒有 `pinned_model` 時的 `reconcile-pin-required` 也在這裡判定；已下架的任務不在已部署的任務裡，不再核對。
12. **交付包的評估（`handoff_evaluation` sensor 與 `handoff_evaluation_job`，`pipelines/handoff_evaluation.py`）**：
    - **觸發**：sensor，`minimum_interval_seconds = 60`，預設開啟，需要 `time_series_repo`。每次 tick 對每個已部署的 ML 任務重讀 `serving/<task_id>.toml`，以 `HandoffEvaluator.due` 找出到期的評估：尚未檢查的交付、每日一次重評的 `inconclusive`、被釘選但 `passed` 已過時的交付包（規則見 [ML 任務設定 §10.2](ml-tasks.md#102-評估handoffevaluator)）。每項一個 `RunRequest`，`run_key` 為 `DueEvaluation.run_key`，同一次評估只啟動一次：待定（`inconclusive`）的交付包每天最多重評一次，被釘選的過時 `passed` 每一筆重評一次、不等到隔天；tags `shiro/handoff_task_id`、`shiro/handoff_sha256`、`shiro/handoff_reason`。沒有到期的評估時以 `SkipReason` 結束。sensor 本身不解析交付包。
    - **job**：`handoff_evaluation_job` 只有一個 op `evaluate_handoff`，run config 為 `task_id`、`model_sha256`、`reason`（`EvaluationReason` 的值）。op 以 `HandoffEvaluator.evaluate`（`as_of` 為 `run_as_of` 的 `FALL_BACK_TO_NOW`，即 run 的建立時刻；sensor 判斷「今天」用 `sensor_evaluation_time`）做可服務檢查並寫入 `servability_report`、再以 `gate_candidate` 對現役模型評估並寫入 `gate_verdict`（[資料契約 §3.7–§3.8](data-contracts.md#37-可服務檢查報告-servability_report)）；報告與判定寫進 run 的 log。正式檢查判不可服務、或閘門落敗，都不算 run 失敗；進閘門之前候選或現役模型載入不了時 run 失敗，不寫判定（[ML 任務設定 §10.2](ml-tasks.md#102-評估handoffevaluator)）。
    - **匯入未驗證時**：可服務檢查照常執行並記錄；不可服務時照舊不寫判定。要進閘門時，候選或對手讀的來源有任何一個未驗證，就不評分，寫入一筆 `inconclusive` 判定，`report.reason` 寫明匯入未驗證、來源與原因，run 成功。`failed` 是終局，不能以可能缺漏的資料判定。三種評估原因都適用；仍然算數的既有判定照舊沿用。隔天由 `HandoffEvaluator.due` 的現行規則重評。
    - **逾時**：靠 Dagster 的 run monitoring（[GitHub #426](https://github.com/shiroki9979/shiro-mlops/issues/426)），解析器卡住時由它結束 run；本 job 不另設逾時。
    - 判定寫入後，下一次 reconciler tick（第 11 項）依它決定釘選是否生效。
13. **`platform_model_cleanup_job`（平台模型的清理，`pipelines/platform_model_cleanup.py`）**：
    - **觸發**：`platform_model_cleanup_schedule`，cron `50 3 * * *`（`Asia/Taipei`），每日一次，避開各任務的訓練排程；新排程預設停用，須在 Dagster UI 開啟。job 只有一個 op，需要 `time_series_repo`，不讀也不寫資產。
    - **行為**：對每個已部署的 ML 任務（依 `task_id` 排序）重讀 `serving/<task_id>.toml`，以 `ModelVersions.clean_platform_models` 刪除保留規則不再保留的平台模型目錄：不再服務滿 30 天、或從未服務過而已被取代的；目前的平台模型、現役模型與期望狀態指到的 SHA 不刪（[ML 任務設定 §4.1](ml-tasks.md#41-平台模型的保留ml_tasksretentionpy)）。生效紀錄、判定與報告不動，交付包不碰。每個任務在 log 寫一行 `<task_id>: removed <SHA…|nothing>; kept <n> platform model(s)`。
    - 任一份期望狀態檔無效時 run 在刪除任何目錄之前失敗。刪除是冪等的，手動執行與重試都安全。
14. **`on_prem_backup_job`（地端自產資料的備份，`pipelines/on_prem_backup.py`）**：
    - **觸發**：`on_prem_backup_schedule`，cron `45 4 * * *`（`Asia/Taipei`），每日一次，避開各任務的訓練排程，並排在第 13 項的清理之後；新排程預設停用，須在 Dagster UI 開啟，不論有沒有設定備份 bucket。`BACKUP_S3_BUCKET` 為空時每次 tick 以 `SkipReason` 略過，不啟動 run。tick 只作為 `run_key`，不帶 tick 標籤：dump 的內容與檔名都取實際開始備份的時刻。
    - **手動執行**：`make backup` 在 Dagster 容器內以 `dagster job execute` 執行同一個 job，結果同樣留在 Dagster 的執行紀錄，run 失敗時結束碼不為 `0`。它不初始化也不遷移資料庫，可在 schema 或 MLflow 遷移之前先備份。
    - **行為**：job 只有一個 op，依序執行，物件配置見[資料契約 §8](data-contracts.md#8-地端自產資料的備份)：
      1. 以 `pg_dump` 匯出整個資料庫。
      2. 上傳每日的 dump；當月（台灣時間）還沒有每月的 dump 時，把同一份再上傳一次。
      3. 上傳 bucket 還沒有的模型、交付包與凍結資料。
    - **成功與失敗**：這個 job 的一次成功 run 就是一次成功的備份。任何一步失敗，run 就失敗；dump 沒有存好時不上傳檔案。沒有自動重試，下一次執行會重新匯出，並補上缺少的檔案。
    - **成功訊號**：每一次成功的備份送一個訊號（[成功訊號](#成功訊號)），送不出去不影響 run。
    - **沒有設定或缺 key**：`BACKUP_S3_BUCKET` 為空時手動執行的 run 成功但不備份，也不帶標籤 `shiro_mlops/backup_bucket`；有備份的 run 以這個標籤記下 bucket 名稱。設定了 bucket 卻缺 `DATA_AWS_ACCESS_KEY_ID` 或 `DATA_AWS_SECRET_ACCESS_KEY` 時 run 失敗並指出缺哪一個，不改用上傳預報檢視的 key 或 boto3 的預設憑證鏈。
    - **smoke check 的 `on-prem backup`**：依 Dagster 的執行紀錄判定，不連 AWS。沒有設定 bucket 為 `PASS`，訊息為 `not configured`；最近一次成功備份（標籤為目前的 bucket）的 run 在 48 小時內開始為 `PASS`；超過 48 小時或從未成功為 `FAIL`。
