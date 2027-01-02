# 如何在逐時負載冷啟動後恢復訓練與監控排程

> - Created: 2026-09-26
> - Last Updated: 2027-01-02

負責地端 Docker Compose Stack 的操作人員可依本指南，從空的 `raw_taipower_load` 開始累積全台逐時實際負載並確認累積進度，在門檻達成後讓 `dynamic_horizon_forecast__training_job` 恢復訓練；監控排程不等待累積，從冷啟動當天就每個 tick 執行。有現役模型後開啟 `dynamic_horizon_forecast__issued_forecast_schedule` 每小時發布預報；`dynamic_horizon_forecast__forecast_track_record_schedule` 每小時彙整預報實績，`forecast_view_export_schedule` 每小時匯出預報檢視的公開 JSON，這兩個排程從冷啟動當天就開啟。推算規則與 28 日門檻的設計理由見 [ADR-0008](../adr/0008-derive-hourly-actual-load-from-regional-snapshots.md)，排程與失敗政策契約見 [Dagster 排程](../reference/dagster-schedules.md)，本指南不重複說明。

全台逐時實際負載只能由區域供需快照往後累積，無法回補歷史。有效逐時觀測未達任務設定 `tasks/dynamic_horizon_forecast.toml` 的 `training.policies.min_training_hours`（預設 `672`，連續無缺漏時約 28 日）前，訓練排程每次 tick 都會略過並揭露原因，這是預期行為。現役模型的成品遺失時，直接看第 7 節。

---

## 1. 前置需求

- 已依 [如何在全地端運行完整 MLOps 容器化環境](run-full-local-stack.md) 啟動 Compose Stack。
- 既有資料庫已依 [如何移除 d015046 時期的舊負載資料列](remove-legacy-d015046-load-rows.md) 清除 `source IS NULL` 的舊列。舊列存在時訓練會被拒絕；全新資料庫不需處理。

---

## 2. 開啟累積與下游排程

在 `http://localhost:3000` 的 **Automation** 頁面開啟下列排程。Dagster 排程預設為停用，未開啟的排程不會累積任何資料：

| 排程 | 作用 |
| :--- | :--- |
| `taipower_supply_demand_snapshot_schedule` | 每 10 分鐘保存區域快照，逐時負載的唯一來源 |
| `hourly_actual_load_schedule` | 每小時第 5 分鐘推算最近已結束小時並寫入 `raw_taipower_load` |
| `cwa_observation_ingestion_job_schedule` | 每小時第 10 分鐘保存 CWA 測站觀測 |
| `cwa_forecast_ingestion_job_schedule` | 每小時第 40 分鐘保存 CWA 鄉鎮預報版本 |
| `dynamic_horizon_forecast__forecast_track_record_schedule` | 每小時第 25 分鐘彙整預報實績；尚無已發布預報時照常成功，累積天數為 0 |
| `forecast_view_export_schedule` | 每小時第 35 分鐘把最新已發布預報與預報實績匯出到 `data/published/`，有設定 S3 時再上傳；尚無已發布預報時輸出空狀態 |
| `platform_model_cleanup_schedule` | 每日 03:50 刪除保留規則不再保留的平台模型；沒有平台模型時什麼都不刪 |
| `on_prem_backup_schedule` | 每日 04:45 把資料庫與模型檔案備份到 S3；沒有設定 `BACKUP_S3_BUCKET` 時每次略過 |
| `dynamic_horizon_forecast__training_schedule` | 台灣時間 00:00 訓練；門檻未達時略過 |
| `dynamic_horizon_forecast__monitoring_schedule` | 每小時整點產生監控報告；尚無現役模型時報告不評估任何模型 |
| `high_load_alert__training_schedule` | 台灣時間 00:30 訓練高負載預警模型；門檻（1344 小時）未達時略過 |
| `high_load_alert__monitoring_schedule` | 每小時第 5 分鐘產生監控報告；尚無現役模型時報告不評估任何模型 |
| `load_pattern_anomaly__training_schedule` | 台灣時間 01:00 訓練用電型態異常偵測模型；門檻未達時略過 |
| `load_pattern_anomaly__monitoring_schedule` | 每小時整點產生監控報告；尚無現役模型時報告不評估任何模型 |

任務的訓練與監控排程可以在冷啟動當天就開啟，不需等待累積完成。預報實績排程 `dynamic_horizon_forecast__forecast_track_record_schedule` 與擷取排程一起開啟：發布開始前，每次彙整的 materialization metadata 皆為 `accumulated_days = 0`，這是預期結果；發布開始後逐日增加。匯出排程 `forecast_view_export_schedule` 同時開啟；它讀取最近一次彙整的結果。新名稱的預報實績尚未產生時，匯出改從資料庫彙整，公開文件不會退回累積不足、0 天。發布排程 `dynamic_horizon_forecast__issued_forecast_schedule` 此時保持停用，待第 5 節有現役模型後才開啟。

---

## 3. 執行 smoke check 確認排程與累積進度

在專案根目錄執行：

```bash
make smoke-check
```

等同於：

```bash
docker compose -f docker/docker-compose.yml exec dagster-webserver \
  python -m shiro_mlops.pipelines.smoke_check
```

此指令只讀取 Dagster instance 與 TimescaleDB，不寫入資料、不呼叫外部 API，也不啟動 run，可隨時重複執行。

容器內的檢查在累積期間的預期輸出（節錄，三個已部署任務）：

```text
[PASS] image dependencies: worktree matches the image's dependencies
[PASS] schedule taipower_supply_demand_snapshot_schedule: ... running
...（其餘三個擷取排程皆為 PASS）
[WAIT] schedule dynamic_horizon_forecast__issued_forecast_schedule: dynamic_horizon_forecast__issued_forecast_job at '15 * * * *' (Asia/Taipei) is registered but not running; turn it on in the Dagster UI after a model serves
[PASS] schedule dynamic_horizon_forecast__forecast_track_record_schedule: dynamic_horizon_forecast__forecast_track_record_job at '25 * * * *' (Asia/Taipei), running
[PASS] schedule forecast_view_export_schedule: forecast_view_export_job at '35 * * * *' (Asia/Taipei), running
...（平台模型清理與備份排程、六個任務排程與六個任務 job 皆為 PASS）
[WAIT] dynamic_horizon_forecast load accumulation: Insufficient hourly actual load for training: 130 valid hourly observations; 672 required (training.policies.min_training_hours). 542 more hours needed (at least 22.6 days of accumulation).
[PASS] dynamic_horizon_forecast load freshness: latest derived hour 2026-10-01T13:00:00 lags 2026-10-01T14:20:00 by 1:20:00
[WAIT] dynamic_horizon_forecast model: ACCUMULATING: Insufficient hourly actual load ...
[WAIT] tick dynamic_horizon_forecast__training_schedule: would skip: Insufficient hourly actual load ...
[PASS] tick dynamic_horizon_forecast__monitoring_schedule: would request a run
...（high_load_alert 與 load_pattern_anomaly 同樣為累積 WAIT、新鮮度 PASS、模型 WAIT、訓練 tick WAIT、監控 tick PASS）
[WAIT] dynamic_horizon_forecast desired state: nothing to serve: nothing is pinned and no training result has become the platform model
...（另外兩個任務相同）
[WAIT] tick dynamic_horizon_forecast__issued_forecast_schedule: would skip: No platform training result of dynamic_horizon_forecast has a gate verdict yet, and no model serves.
[PASS] raw_taipower_load source constraint: source is NOT NULL, as the data contract requires
[PASS] on-prem backup: not configured: BACKUP_S3_BUCKET is empty, so nothing is backed up
[WAIT] dynamic_horizon_forecast serving model: no activation yet, and the API serves no model
...（另外兩個任務相同）
Summary: 29 pass, 17 wait, 0 fail
```

`WAIT` 表示仍在累積、還沒有現役模型，或發布排程依本指南刻意停用，指令結束碼為 `0`；任何 `FAIL` 都會讓結束碼為 `1`，處理方式見第 6 節。發布排程的兩個項目、預報實績、匯出、平台模型清理與備份排程，以及 `on-prem backup` 不受 `--task` 篩選，與擷取排程相同。

`<task_id> model` 一行回報任務的冷啟動階段，冒號前為階段名稱（判斷順序見 [Dagster 排程](../reference/dagster-schedules.md) 第 1 項）：

| 階段 | 結果 | 意義 | 要做什麼 |
| :--- | :--- | :--- | :--- |
| `SERVING` | `PASS` | 現役模型在存放區，不論它是平台訓練的還是模型交付包 | 不必處理 |
| `SERVING_MODEL_NOT_STORED` | `FAIL` | 現役模型的成品不見了 | 依第 7 節還原或退回 |
| `AWAITING_ACTIVATION` | `WAIT` | 有訓練結果勝出，等 reconciler 讓它生效 | 約 30 秒後重跑；仍停在這裡時看 `<task_id> desired state` 的理由 |
| `BLOCKED_BY_LEGACY_ROWS` | `WAIT` | 舊負載資料列擋住訓練 | 依 [舊列清除指南](remove-legacy-d015046-load-rows.md) 處理 |
| `ACCUMULATING` | `WAIT` | 有效逐時觀測未達門檻 | 繼續累積（第 4 節） |
| `AWAITING_GATE_WINNER` | `WAIT` | 訓練過，但結果沒有通過評估閘門；訊息附最新一次的判定與理由 | 等下一次訓練；不是故障，立刻重訓通常得到相同的判定 |
| `AWAITING_FIRST_TRAINING` | `WAIT` | 門檻已達，還沒有訓練結果經過閘門 | 完成第 5 節的第一次訓練 |

累積期間建議每日執行一次，確認 `valid hourly observations` 持續增加且 `dynamic_horizon_forecast load freshness` 維持 `PASS`。

---

## 4. 預估累積完成時間

- 每個有效小時需要至少 `HOURLY_LOAD_MIN_SAMPLES`（預設 `4`）個四區齊全的 10 分鐘樣本；未達者該小時留空、不內插，也不計入門檻。
- 連續無缺漏時約需 28 日；每個缺值小時都會讓完成時間往後延一小時。
- smoke check 回報的 `at least N days` 以剩餘小時全部有效估算，是最短等待時間。

---

## 5. 確認恢復並完成第一次訓練

1. 門檻達成後，以 `--task` 只檢查該任務與共用擷取排程：

   ```bash
   make smoke-check ARGS="--require-ready --task dynamic_horizon_forecast"
   ```

   各任務門檻不同（`high_load_alert` 需 1344 小時），不帶 `--task` 時，尚在累積的其他任務會以 `WAIT` 讓結束碼維持 `1`。`dynamic_horizon_forecast load accumulation` 與 `tick dynamic_horizon_forecast__training_schedule` 應轉為 `PASS`，`dynamic_horizon_forecast model` 轉為 `AWAITING_FIRST_TRAINING` 但仍為 `WAIT`。`tick dynamic_horizon_forecast__monitoring_schedule` 一直是 `PASS`：監控排程每個 tick 都執行，還沒有現役模型時報告不評估任何模型。`tick dynamic_horizon_forecast__issued_forecast_schedule` 仍為 `WAIT`（還沒有現役模型），`schedule dynamic_horizon_forecast__issued_forecast_schedule` 也仍為 `WAIT`（尚未開啟），因此結束碼仍為 `1`。
2. 依 [全地端環境指南第 4 節](run-full-local-stack.md#4-準備資料並訓練模型) 手動啟動已達門檻任務的 `<task_id>__training_job`（`dynamic_horizon_forecast` 與 `load_pattern_anomaly` 需 672 小時，`high_load_alert` 需 1344 小時），不需等待排程自然觸發。
3. `dynamic_horizon_forecast__training_job` 成功後重跑同一指令，看 `dynamic_horizon_forecast model` 的階段：
   - `SERVING`（`PASS`）：結果勝出並已生效，`tick dynamic_horizon_forecast__issued_forecast_schedule` 也轉為 `PASS`（`would request a run`）。只剩 `schedule dynamic_horizon_forecast__issued_forecast_schedule` 為 `WAIT`，繼續第 4 步。
   - `AWAITING_ACTIVATION`（`WAIT`）：結果勝出，生效紀錄由 reconciler（`serving_reconciler` sensor，每 30 秒）寫入。約 30 秒後重跑同一指令；`dynamic_horizon_forecast desired state` 轉為 `FAIL` 時，依訊息裡的理由處理。
   - `AWAITING_GATE_WINNER`（`WAIT`）：結果沒有勝過 naive 基準（`failed`）或資料不足以判定（`inconclusive`），不存入模型。這是正常結果，等之後的訓練勝出；不帶 `--require-ready` 的 smoke check 與 `make host-update` 不受影響。
4. `dynamic_horizon_forecast model` 為 `SERVING` 後，在 **Automation** 頁面開啟 `dynamic_horizon_forecast__issued_forecast_schedule`，再重跑同一指令，預期所有項目皆為 `PASS` 且結束碼為 `0`。之後每小時第 15 分鐘由 `dynamic_horizon_forecast__issued_forecast_job` 寫入一份已發布預報；未開啟的每一小時都不會留下已發布預報，事後也無法回補，因此有現役模型後應立即開啟。發布排程只發布 `dynamic_horizon_forecast`，其他任務有現役模型後，以各自的 `--task <task_id>` 驗收，全部就緒時不帶 `--task` 的 `--require-ready` 才會回傳 `0`。
5. API 不必重啟：它每 30 秒輪詢生效紀錄，做可服務檢查後換上最新一筆指到的 `data/models/<task_id>/<sha256>/`。smoke check 的 `<task_id> serving model` 為 `PASS` 即已換上；API 還沒輪詢到時為 `WAIT`，載入失敗時為 `FAIL` 並附原因（舊的模型繼續服務）。再以 `curl -i http://localhost:8000/tasks/dynamic_horizon_forecast/ready` 與 `curl -i http://localhost:8000/tasks/load_pattern_anomaly/ready` 確認回傳 HTTP 200，`serving_sha` 即現役模型。既有的 `data/model.joblib` 已失效且不再載入（ADR-0010），因此有現役模型之前該任務的 `/tasks/{task_id}/ready` 一律為 `not_ready`。

---

## 6. 預期失敗邊界與處理

| 情境 | 可見位置 | 系統行為 | 處理方式 |
| :--- | :--- | :--- | :--- |
| 有效逐時觀測少於 `training.policies.min_training_hours` | 排程 tick 的 skip 訊息；smoke check `WAIT` | 訓練略過；監控照常產生不評估模型的報告；手動執行 `dynamic_horizon_forecast__training_job` 時 `dynamic_horizon_forecast__features` 以 `Insufficient hourly actual load` 失敗，metadata 附 `valid_hours`／`required_hours`，不產出模型 | 繼續累積，不要以 fixture 或其他口徑資料補足 |
| `raw_taipower_load` 仍有 `source IS NULL` 舊列 | 同上，訊息含 `legacy rows` | 即使筆數足夠也拒絕訓練 | 依 [舊列清除指南](remove-legacy-d015046-load-rows.md) 處理 |
| 門檻已達但還沒有訓練結果經過閘門 | smoke check `<task_id> model` `WAIT`（`AWAITING_FIRST_TRAINING`）；`dynamic_horizon_forecast` 另有 `tick dynamic_horizon_forecast__issued_forecast_schedule` `WAIT` | 發布略過 | 完成第 5 節的第一次訓練 |
| 訓練過但沒有結果勝出 | smoke check `<task_id> model` `WAIT`（`AWAITING_GATE_WINNER`，訊息附最新一次的判定與理由） | 發布略過，原因相同；訓練與監控照常 | 不必處理，等之後的訓練勝出；連續 3 天沒有勝出時監控報告為 `WARNING`（`no_platform_win`） |
| 現役模型的成品不在存放區（例如刪除了 `data/models/<task_id>/`） | smoke check `<task_id> model` `FAIL`（`SERVING_MODEL_NOT_STORED`，訊息點名 SHA-256 與目錄）；`dynamic_horizon_forecast` 另有 `tick dynamic_horizon_forecast__issued_forecast_schedule` `WAIT`，略過原因相同 | 發布略過，缺漏的小時無法回補；監控 run 失敗；執行中的 API 繼續以已載入的模型服務，但重啟後啟動失敗。不見的是平台模型時，重新訓練也會失敗，因為對手就是這一份 | 依第 7 節還原或退回，完成之前不要重啟 API |
| `dagster_home` volume 被刪除，資料庫與 `data/models/` 仍在 | 各 `schedule ...` 項目回報未開啟；`<task_id> model` 維持 `PASS`（`SERVING`） | 排程的開啟狀態隨 instance 一起消失，所有排程停止；不影響現役模型 | 依第 2 節重新開啟排程，發布排程一併開啟；不需重新訓練。下一次訓練之前，已發布預報的 MLflow 附註留空 |
| 最新推算小時落後超過 `stale_anchor_max_lag_hours` | smoke check `dynamic_horizon_forecast load freshness` `FAIL` | 累積停滯；該任務的 `/tasks/{task_id}/ready` 與 `/tasks/{task_id}/predict` 同時回 HTTP 503 | 檢查 `taipower_supply_demand_snapshot_job` 與 `hourly_actual_load_job` 最近 run 是否失敗；停擺期間錯過的快照永久缺失 |
| 逐時負載缺過小時，之後的小時已恢復推算 | `/tasks/{task_id}/ready`、`/tasks/{task_id}/predict` 回 HTTP 503，訊息為 `Only {n} nationwide load hours in the {W}-hour window ending at anchor ...; {W} required.`；Dagster `dynamic_horizon_forecast__issued_forecast_job` run 失敗，原因相同。smoke check 不檢查這一項，`load freshness` 與 `tick dynamic_horizon_forecast__issued_forecast_schedule` 仍為 `PASS` | 缺值小時移出窗之前無法產出預報，缺漏的已發布預報無法回補：`dynamic_horizon_forecast`（`W` 為 168）自最後一個缺值小時起 7 日，`high_load_alert`（`W` 為 672）28 日（[負載缺口的影響時間](../reference/ml-tasks.md#負載缺口的影響時間)） | 以[重算腳本](migrate-load-subject-to-nationwide.md#6-停機超過補算上限時補算缺口)的 `--dry-run` 檢查缺口區間：列出缺值小時表示快照已入庫，去掉 `--dry-run` 補算，窗內缺值全部補上後立即恢復；沒有列出表示快照沒抓到或樣本不足，無法回補，只能等待。區間內仍有 `source IS NULL` 舊列時，該小時同樣不會列出，先依[舊列清除指南](remove-legacy-d015046-load-rows.md)清除再檢查 |
| 擷取、預報實績、匯出、清理、備份或任務排程未開啟 | smoke check `schedule ...` `FAIL` | 該排程不會 tick；預報實績排程未開啟時，彙整停在最後一次執行的統計截至時刻；匯出排程未開啟時，`/published/` 停在最後一次匯出的內容 | 依第 2 節開啟；預報實績排程開啟後，下一個 tick 即計入期間的已發布預報 |
| 匯出排程未註冊或 cron 不符 | smoke check `schedule forecast_view_export_schedule` `FAIL` | 部署的程式碼與 [Dagster 排程](../reference/dagster-schedules.md) 契約不符 | 確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| 匯出失敗 | Dagster `forecast_view_export_job` run 失敗 | 預報實績彙整過、但存放的檔案（`data/dynamic_horizon_forecast__forecast_track_record`）遺失時，input 讀取失敗，兩份公開 JSON 都不更新；有設定 S3 時上傳失敗，但地端目錄已更新 | 檔案遺失時手動執行 `dynamic_horizon_forecast__forecast_track_record_job` 重新產生檔案，再執行 `forecast_view_export_job`；上傳失敗時檢查 `.env` 的 `FORECAST_VIEW_S3_BUCKET` 與 access key（[預報檢視託管 §1](../reference/forecast-view-hosting.md#1-s3-配置與寫入權限)） |
| 預報實績排程未註冊或 cron 不符 | smoke check `schedule dynamic_horizon_forecast__forecast_track_record_schedule` `FAIL` | 部署的程式碼與 [Dagster 排程](../reference/dagster-schedules.md) 契約不符 | 確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| 發布排程未開啟 | smoke check `schedule dynamic_horizon_forecast__issued_forecast_schedule` `WAIT`；`--require-ready` 結束碼為 `1` | 不寫入已發布預報，缺漏的小時無法回補 | 有現役模型後依第 5 節步驟 4 開啟 |
| 發布排程未註冊或 cron 不符 | smoke check `schedule dynamic_horizon_forecast__issued_forecast_schedule` `FAIL` | 部署的程式碼與 [Dagster 排程](../reference/dagster-schedules.md) 契約不符 | 確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| smoke check 回報 job 邊界 `FAIL` | `job dynamic_horizon_forecast__training_job`／`job dynamic_horizon_forecast__monitoring_job` | 部署的程式碼會讓訓練或監控執行擷取資產 | 停用這兩個排程，確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| 沒有近期的備份 | smoke check `on-prem backup` `FAIL` | 主機損毀時，最近一次成功備份之後的自產資料會遺失 | 在 Dagster 查看 `on_prem_backup_job` 最近失敗的 run，排除原因後執行 `make backup` |
| 無法連線 TimescaleDB | smoke check 各 readiness 項目 `FAIL`；Dagster tick 錯誤 | 訓練與發布排程 tick 失敗、不啟動 run；監控排程照常啟動，但 run 失敗 | 以 `docker compose -f docker/docker-compose.yml ps` 確認 `shiro_postgres` 健康狀態 |

快照沒抓到造成的缺口無法回補，會延後門檻達成時間；已有現役模型時，另使預報在缺口結束後繼續停擺（見上表）。恢復擷取後累積會自動接續，不需要額外操作。

---

## 7. 還原不在存放區的現役模型

`<task_id> model` 為 `SERVING_MODEL_NOT_STORED` 時，訊息點名現役模型的 SHA-256 與它應在的目錄（容器內的路徑，`/workspace/data/` 即主機的 `data/`）。完成之前不要重啟 API，也不要做會重啟 API 的主機更新：執行中的 API 仍以已載入的模型服務，重啟後會因載入不了現役模型而啟動失敗，直到還原或退回完成。

不要以重新訓練處理。不見的是平台模型時，訓練的對手就是這一份，run 會失敗。

1. 看訊息裡的目錄決定還原來源：`data/models/<task_id>/` 是平台訓練的模型，做第 2 步；`data/handoffs/<task_id>/` 是模型交付包，做第 3 步。有[備份](../reference/data-contracts.md#8-地端自產資料的備份)時，兩種都可以改以管理員短期憑證從備份 bucket 取回同一個目錄（`files/models/<task_id>/<sha256>/` 或 `files/handoffs/<task_id>/<sha256>/`），依[還原指南 §5](restore-on-prem-backup.md#5-放回檔案) 放回，再做第 5 步。
2. **平台訓練的模型**：每次訓練都把成品記錄在 MLflow。在專案根目錄執行下列指令，把第一行的 `<task_id>` 與 `<sha256>` 換成訊息裡的值。它由新到舊下載該任務各次訓練的成品，只在目錄雜湊等於 `<sha256>` 時存回：

   ```bash
   docker compose -f docker/docker-compose.yml exec -T dagster-webserver python - <task_id> <sha256> <<'PY'
   import sys
   from pathlib import Path
   from tempfile import TemporaryDirectory

   import mlflow

   from shiro_mlops.core.config import settings
   from shiro_mlops.pipelines.tracking import MODEL_ARTIFACT_PATH
   from shiro_mlops.ml_tasks.model_store import model_directory_sha256, store_directory

   task_id, sha256 = sys.argv[1:]
   mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
   runs = mlflow.search_runs(
       experiment_names=[task_id], order_by=["attributes.start_time DESC"], output_format="list"
   )
   for run in runs:
       with TemporaryDirectory() as temporary:
           try:
               files = mlflow.artifacts.download_artifacts(
                   run_id=run.info.run_id, artifact_path=MODEL_ARTIFACT_PATH, dst_path=temporary
               )
           except Exception as error:
               print(f"skipped run {run.info.run_id}: {error}")
               continue
           if model_directory_sha256(Path(files)) == sha256:
               print(f"restored {store_directory(settings.models_dir, task_id, Path(files)).directory}")
               break
   else:
       sys.exit(f"none of the {len(runs)} MLflow runs of {task_id} logged model {sha256}")
   PY
   ```

   最後一行為 `restored /workspace/data/models/<task_id>/<sha256>` 即已存回。`skipped run ...` 表示那次訓練的成品下載不到，不影響其他次。以 `none of the ... MLflow runs ...` 結束時，MLflow 沒有這一份（例如當時 MLflow 不可用，或 `mlflow_artifacts` volume 已刪除），改做第 4 步。
3. **模型交付包**：在主機的主要 checkout 重新提交同一份交付包。目錄以內容的雜湊命名，內容相同就存回同一個位置：

   ```bash
   uv run python -m shiro_mlops.handoff submit <交付包目錄>
   ```

   指令印出的 SHA-256 必須等於訊息裡的那一個，不同時表示不是同一份。提交會核對交付包引用的凍結檔，並多留一筆提交紀錄；凍結檔或它的清單已不在，或清單標明未驗證時會被拒絕，改做第 4 步。
4. **還原不了時退回**：釘選一份服務過、而且仍在存放區的模型。訊息裡的 `(N still stored)` 是可退回的份數；做法見 [如何退回、解除釘選與下架 ML 任務](roll-back-or-delist-ml-task.md#3-退回到生效過的模型版本)，選 `data/models/<task_id>/` 或 `data/handoffs/<task_id>/` 下還有目錄的 SHA-256。不見的是平台模型時，優先選 `data/models/<task_id>/` 下的 SHA-256：它同時重新成為平台模型，之後的訓練和它比。改選模型交付包時，平台模型仍是不見的那一份，之後的訓練會持續以 `ModelNotStoredError` 失敗，直到依第 2 步還原它（[#542](https://github.com/shiroki9979/shiro-mlops/issues/542)）。

   份數為 0 時沒有可退回的模型，只能還原。例外是不見的現役模型由 `serving/<task_id>.toml` 的 `pinned_model` 釘選，而平台模型仍在 `data/models/<task_id>/` 待命：從未服務過的平台模型不計入份數，也不能釘選，但[解除釘選](roll-back-or-delist-ml-task.md#4-解除釘選)就由它服務。
5. 執行 `make smoke-check ARGS="--task <task_id>"`，確認 `<task_id> model` 為 `PASS`（`SERVING`），`<task_id> serving model` 也為 `PASS`。API 若已停在啟動失敗，容器會自動重啟並載入還原的模型。
