# 如何在逐時負載冷啟動後恢復訓練與監控排程

> - Created: 2026-09-26
> - Last Updated: 2026-12-02

負責地端 Docker Compose Stack 的操作人員可依本指南，從空的 `raw_taipower_load` 開始累積全台逐時實際負載並確認累積進度，在門檻達成後讓 `dynamic_horizon_forecast__training_job` 與 `dynamic_horizon_forecast__monitoring_job` 恢復運作。首次訓練成功後開啟 `issued_forecast_schedule` 每小時發布預報；`forecast_track_record_schedule` 每小時彙整預報實績，`forecast_view_export_schedule` 每小時匯出預報檢視的公開 JSON，這兩個排程從冷啟動當天就開啟。推算規則與 28 日門檻的設計理由見 [ADR-0008](../adr/0008-derive-hourly-actual-load-from-regional-snapshots.md)，排程與失敗政策契約見 [Dagster 排程](../reference/dagster-schedules.md)，本指南不重複說明。

全台逐時實際負載只能由區域供需快照往後累積，無法回補歷史。有效逐時觀測未達任務設定 `tasks/dynamic_horizon_forecast.toml` 的 `training.policies.min_training_hours`（預設 `672`，連續無缺漏時約 28 日）前，訓練與 drift 排程每次 tick 都會略過並揭露原因，這是預期行為。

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
| `forecast_track_record_schedule` | 每小時第 25 分鐘彙整預報實績；尚無已發布預報時照常成功，累積天數為 0 |
| `forecast_view_export_schedule` | 每小時第 35 分鐘把最新已發布預報與預報實績匯出到 `data/published/`，有設定 S3 時再上傳；尚無已發布預報時輸出空狀態 |
| `dynamic_horizon_forecast__training_schedule` | 台灣時間 00:00 訓練；門檻未達時略過 |
| `dynamic_horizon_forecast__monitoring_schedule` | 每小時整點產生監控報告；門檻未達或尚無模型時略過 |
| `high_load_alert__training_schedule` | 台灣時間 00:30 訓練高負載預警模型；門檻（1344 小時）未達時略過 |
| `high_load_alert__monitoring_schedule` | 每小時第 5 分鐘產生監控報告；門檻未達或尚無模型時略過 |
| `load_pattern_anomaly__training_schedule` | 台灣時間 01:00 訓練用電型態異常偵測模型；門檻未達時略過 |
| `load_pattern_anomaly__monitoring_schedule` | 每小時整點產生監控報告；門檻未達或尚無模型時略過 |

任務的訓練與監控排程可以在冷啟動當天就開啟，不需等待累積完成。預報實績排程 `forecast_track_record_schedule` 與擷取排程一起開啟：發布開始前，每次彙整的 materialization metadata 皆為 `accumulated_days = 0`，這是預期結果；發布開始後逐日增加。匯出排程 `forecast_view_export_schedule` 同時開啟；它讀取最近一次彙整的結果，因此第一次匯出要等第一次彙整完成，排程本身已排在彙整之後。發布排程 `issued_forecast_schedule` 此時保持停用，待第 5 節首次訓練成功後才開啟。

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

累積期間的預期輸出（節錄，三個已部署任務）：

```text
[PASS] schedule taipower_supply_demand_snapshot_schedule: ... running
...（其餘三個擷取排程皆為 PASS）
[WAIT] schedule issued_forecast_schedule: issued_forecast_job at '15 * * * *' (Asia/Taipei) is registered but not running; turn it on in the Dagster UI after the first successful training run
[PASS] schedule forecast_track_record_schedule: forecast_track_record_job at '25 * * * *' (Asia/Taipei), running
[PASS] schedule forecast_view_export_schedule: forecast_view_export_job at '35 * * * *' (Asia/Taipei), running
...（六個任務排程與六個任務 job 皆為 PASS）
[WAIT] dynamic_horizon_forecast load accumulation: Insufficient hourly actual load for training: 130 valid hourly observations; 672 required (training.policies.min_training_hours). 542 more hours needed (at least 22.6 days of accumulation).
[PASS] dynamic_horizon_forecast load freshness: latest derived hour 2026-10-01T13:00:00 lags 2026-10-01T14:20:00 by 1:20:00
[WAIT] dynamic_horizon_forecast model: ACCUMULATING: Insufficient hourly actual load ...
[WAIT] tick dynamic_horizon_forecast__training_schedule: would skip: Insufficient hourly actual load ...
[WAIT] tick dynamic_horizon_forecast__monitoring_schedule: would skip: Insufficient hourly actual load ...
...（high_load_alert 與 load_pattern_anomaly 同樣為累積 WAIT、新鮮度 PASS、模型 WAIT、兩個 tick WAIT）
[WAIT] tick issued_forecast_schedule: would skip: No dynamic_horizon_forecast__model materialization yet; issued_forecast_schedule waits for the first successful training run.
Summary: 21 pass, 14 wait, 0 fail
```

`WAIT` 表示仍在累積、尚未完成首次訓練，或發布排程依本指南刻意停用，指令結束碼為 `0`；任何 `FAIL` 都會讓結束碼為 `1`，處理方式見第 6 節。`<task_id> model` 一行回報任務的冷啟動階段（[Dagster 排程](../reference/dagster-schedules.md) 第 1 項），冒號前為階段名稱：首次訓練前為 `WAIT`，已訓練為 `PASS`，訓練紀錄與模型目錄不一致為 `FAIL`。發布排程的兩個項目、預報實績排程與匯出排程不受 `--task` 篩選，與擷取排程相同。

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

   各任務門檻不同（`high_load_alert` 需 1344 小時），不帶 `--task` 時，尚在累積的其他任務會以 `WAIT` 讓結束碼維持 `1`。`dynamic_horizon_forecast load accumulation` 與 `tick dynamic_horizon_forecast__training_schedule` 應轉為 `PASS`，`dynamic_horizon_forecast model` 轉為 `AWAITING_FIRST_TRAINING` 但仍為 `WAIT`，此時 `tick dynamic_horizon_forecast__monitoring_schedule` 與 `tick issued_forecast_schedule` 仍為 `WAIT`（原因為尚無 `dynamic_horizon_forecast__model` materialization），`schedule issued_forecast_schedule` 也仍為 `WAIT`（尚未開啟），因此結束碼仍為 `1`。
2. 依 [全地端環境指南第 4 節](run-full-local-stack.md#4-準備資料並訓練模型) 手動啟動已達門檻任務的 `<task_id>__training_job`（`dynamic_horizon_forecast` 與 `load_pattern_anomaly` 需 672 小時，`high_load_alert` 需 1344 小時），不需等待排程自然觸發。smoke check 逐一列出每個已部署任務的項目，各任務的 `tick ...__monitoring_schedule` 都要有該任務的模型才會轉為 `PASS`。
3. `dynamic_horizon_forecast__training_job` 成功後重跑同一指令，預期 `dynamic_horizon_forecast model` 轉為 `PASS`（`TRAINED`），`tick dynamic_horizon_forecast__monitoring_schedule` 與 `tick issued_forecast_schedule` 轉為 `PASS`（`would request a run`），只剩 `schedule issued_forecast_schedule` 為 `WAIT`，結束碼仍為 `1`。下一個整點起 `dynamic_horizon_forecast__monitoring_job` 會自動觸發。`dynamic_horizon_forecast model` 可能短暫為 `FAIL`（`RECORD_DIRECTORY_MISMATCH`）：訓練只存入通過評估閘門的模型，生效紀錄由 reconciler（`serving_reconciler` sensor，每 30 秒）寫入，所以 job 結束到下一次核對之間，訓練紀錄有 materialization 而還沒有生效紀錄；此時 `dynamic_horizon_forecast desired state` 為 `WAIT`。這不需處理，約 30 秒後重跑同一指令即可。第一次訓練的結果沒有勝過 naive 基準（判定 `failed` 或 `inconclusive`）時不會存入模型，`desired state` 維持 `WAIT`（`nothing to serve`），要等之後的訓練勝出。
4. 在 **Automation** 頁面開啟 `issued_forecast_schedule`，再重跑同一指令，預期所有項目皆為 `PASS` 且結束碼為 `0`。之後每小時第 15 分鐘由 `issued_forecast_job` 寫入一份已發布預報；未開啟的每一小時都不會留下已發布預報，事後也無法回補，因此首次訓練成功後應立即開啟。發布排程只發布 `dynamic_horizon_forecast`，其他任務達門檻並完成首次訓練後，以各自的 `--task <task_id>` 驗收，全部就緒時不帶 `--task` 的 `--require-ready` 才會回傳 `0`。
5. API 不必重啟：它每 30 秒輪詢生效紀錄，做可服務檢查後換上最新一筆指到的 `data/models/<task_id>/<sha256>/`。smoke check 的 `<task_id> serving model` 為 `PASS` 即已換上；API 還沒輪詢到時為 `WAIT`，載入失敗時為 `FAIL` 並附原因（舊的模型繼續服務）。再以 `curl -i http://localhost:8000/ready` 與 `curl -i http://localhost:8000/tasks/load_pattern_anomaly/ready` 確認回傳 HTTP 200，`serving_sha` 即現役模型。既有的 `data/model.joblib` 已失效且不再載入（ADR-0010），因此第一次訓練完成前 `/ready` 一律為 `not_ready`。

---

## 6. 預期失敗邊界與處理

| 情境 | 可見位置 | 系統行為 | 處理方式 |
| :--- | :--- | :--- | :--- |
| 有效逐時觀測少於 `training.policies.min_training_hours` | 排程 tick 的 skip 訊息；smoke check `WAIT` | 訓練與監控略過；手動執行 `dynamic_horizon_forecast__training_job` 時 `dynamic_horizon_forecast__features` 以 `Insufficient hourly actual load` 失敗，metadata 附 `valid_hours`／`required_hours`，不產出模型 | 繼續累積，不要以 fixture 或其他口徑資料補足 |
| `raw_taipower_load` 仍有 `source IS NULL` 舊列 | 同上，訊息含 `legacy rows` | 即使筆數足夠也拒絕訓練 | 依 [舊列清除指南](remove-legacy-d015046-load-rows.md) 處理 |
| 門檻已達但尚無模型 | `dynamic_horizon_forecast__monitoring_schedule` 與 `issued_forecast_schedule` skip 訊息；smoke check `dynamic_horizon_forecast model` `WAIT`（`AWAITING_FIRST_TRAINING`）與 `tick issued_forecast_schedule` `WAIT` | 監控與發布略過 | 完成第 5 節的第一次訓練 |
| 有訓練紀錄但模型目錄沒有模型（例如刪除了 `data/models/<task_id>/`，或目錄是手動複製、沒有生效紀錄指到它） | smoke check `<task_id> model` `FAIL`（`RECORD_DIRECTORY_MISMATCH`，訊息點名模型目錄缺少模型）；`dynamic_horizon_forecast` 另有 `tick issued_forecast_schedule` `WAIT`，略過原因相同 | 訓練與監控照常；發布排程略過，缺漏的小時無法回補 | 手動執行一次 `<task_id>__training_job`，成功後重跑 smoke check 確認該行為 `PASS`，`<task_id> serving model` 也為 `PASS`（API 自行換上，不必重啟） |
| 模型目錄有模型但沒有訓練紀錄（例如 `docker compose down -v` 刪除了 `dagster_home` volume，`data/models/` 仍在） | smoke check `<task_id> model` `FAIL`（`RECORD_DIRECTORY_MISMATCH`，訊息點名訓練紀錄缺少 `<task_id>__model` materialization）與 `tick <task_id>__monitoring_schedule` `WAIT`，略過原因相同；排程的開啟狀態也隨 instance 一起消失，各 `schedule ...` 項目回報未開啟 | 訓練照常；監控略過；發布照常，已發布預報的 MLflow 附註留空 | 依第 2 節重新開啟排程（發布排程一併開啟），再手動執行一次 `<task_id>__training_job`，成功後重跑 smoke check 確認該行為 `PASS` |
| 最新推算小時落後超過 `stale_anchor_max_lag_hours` | smoke check `dynamic_horizon_forecast load freshness` `FAIL` | 累積停滯；`/ready` 與 `/predict` 同時回 HTTP 503 | 檢查 `taipower_supply_demand_snapshot_job` 與 `hourly_actual_load_job` 最近 run 是否失敗；停擺期間錯過的快照永久缺失 |
| 擷取、預報實績、匯出或任務排程未開啟 | smoke check `schedule ...` `FAIL` | 該排程不會 tick；預報實績排程未開啟時，彙整停在最後一次執行的統計截至時刻；匯出排程未開啟時，`/published/` 停在最後一次匯出的內容 | 依第 2 節開啟；預報實績排程開啟後，下一個 tick 即計入期間的已發布預報 |
| 匯出排程未註冊或 cron 不符 | smoke check `schedule forecast_view_export_schedule` `FAIL` | 部署的程式碼與 [Dagster 排程](../reference/dagster-schedules.md) 契約不符 | 確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| 匯出失敗 | Dagster `forecast_view_export_job` run 失敗 | 從未彙整過預報實績時 input 讀取失敗；有設定 S3 時上傳失敗，但地端目錄已更新 | 先確認 `forecast_track_record_schedule` 已有成功 run；上傳失敗時檢查 `.env` 的 `FORECAST_VIEW_S3_BUCKET` 與 access key（[預報檢視託管 §1](../reference/forecast-view-hosting.md#1-s3-配置與寫入權限)） |
| 預報實績排程未註冊或 cron 不符 | smoke check `schedule forecast_track_record_schedule` `FAIL` | 部署的程式碼與 [Dagster 排程](../reference/dagster-schedules.md) 契約不符 | 確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| 發布排程未開啟 | smoke check `schedule issued_forecast_schedule` `WAIT`；`--require-ready` 結束碼為 `1` | 不寫入已發布預報，缺漏的小時無法回補 | 首次訓練成功後依第 5 節步驟 4 開啟 |
| 發布排程未註冊或 cron 不符 | smoke check `schedule issued_forecast_schedule` `FAIL` | 部署的程式碼與 [Dagster 排程](../reference/dagster-schedules.md) 契約不符 | 確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| smoke check 回報 job 邊界 `FAIL` | `job dynamic_horizon_forecast__training_job`／`job dynamic_horizon_forecast__monitoring_job` | 部署的程式碼會讓訓練或監控執行擷取資產 | 停用這兩個排程，確認 `/workspace` 掛載的程式碼版本後執行 `docker compose -f docker/docker-compose.yml restart dagster-webserver` |
| 無法連線 TimescaleDB | smoke check 各 readiness 項目 `FAIL`；Dagster tick 錯誤 | 訓練與監控排程 tick 失敗、不啟動 run | 以 `docker compose -f docker/docker-compose.yml ps` 確認 `shiro_postgres` 健康狀態 |

累積停滯造成的缺口無法回補，只會延後門檻達成時間；恢復擷取後不需要額外操作，累積會自動接續。
