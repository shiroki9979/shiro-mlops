# 如何從 S3 備份還原地端自產的資料

> - Created: 2026-12-31
> - Last Updated: 2027-01-01

負責地端主機的平台維護者可依本指南，在資料庫或 `data/` 損毀、主機更換，或要演練還原時，把 S3 上的一份備份還原到新的空資料庫，檢查通過後才切換過去。備份的內容與物件配置見[資料契約 §8](../reference/data-contracts.md#8-地端自產資料的備份)，排程與手動備份見 [Dagster 排程](../reference/dagster-schedules.md)第 14 項，決策與理由見 [ADR-0021 §2.7](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#27-地端自產資料的備份)。

---

## 1. 還原前先確認

- **會遺失的資料**：最近一次成功備份之後寫入資料庫的一切，包括已發布預報、平台紀錄、MLflow 的 run 與這段期間擷取的資料，以及之後新增的模型、交付包與凍結資料。遺失的已發布預報不補發（[ADR-0013](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md)）。舊資料庫還讀得到時，先確認真的需要還原。
- **不在備份內**：MLflow artifacts、Dagster 的執行紀錄與排程的開啟狀態，以及可重建的衍生資料。
- **憑證**：下載要用管理員的短期憑證，取得方式見[部署指南 §2](deploy-aws-infrastructure.md#2-以-iam-identity-center-取得管理員短期憑證)。主機 `.env` 裡的 `DATA_AWS_*` 不能讀取備份。
- **主機**：主要 checkout 在專案根目錄，`.env` 已設定。更換主機時，先依[完整地端 Stack 指南](run-full-local-stack.md)準備環境，但不要啟動整個 Stack，第 2 節只啟動資料庫。
- **磁碟空間**：足夠同時放下原本的資料庫與還原後的資料庫。

以下指令除特別註明外，都在主機的專案根目錄執行，並使用 `.env.example` 的 `TIMESCALE_USER=postgres` 與 `TIMESCALE_DB=shiro_timeseries`。

---

## 2. 停止服務

1. 在 `http://localhost:3000` 的 **Runs** 頁面確認沒有執行中的 run。Dagster 已無法使用時略過。

2. 停止會寫入資料庫的服務，只留下資料庫：

   ```bash
   docker compose -f docker/docker-compose.yml stop dagster-webserver api mlflow
   docker compose -f docker/docker-compose.yml up -d --wait postgres
   ```

   預期 `docker compose -f docker/docker-compose.yml ps` 只剩 `shiro_postgres` 在執行，`shiro_redis` 與 `shiro_frontend` 可以留著。

---

## 3. 下載備份

1. 在 `infra/terraform/data/` 取得備份 bucket 的名稱，並列出每日的 dump。檔名是開始備份的台灣時間；要還原超過 35 天前的資料時，把 `daily` 換成 `monthly`：

   ```bash
   export AWS_PROFILE=shiro-admin
   BUCKET="$(terraform -chdir=infra/terraform/data output -raw backups_bucket_name)"
   aws s3 ls "s3://$BUCKET/dumps/daily/"
   ```

   新的 clone 要先依[部署指南 §9](deploy-aws-infrastructure.md#9-套用資料層) 以 S3 backend 初始化這個目錄。

2. 選一份 dump，連同旁邊同名的 `.json` 一起下載到不進版控的 `data/restore/`：

   ```bash
   STAMP=<例如 2027-01-03T044500>
   mkdir -p data/restore
   aws s3 cp "s3://$BUCKET/dumps/daily/$STAMP.dump" data/restore/database.dump
   aws s3 cp "s3://$BUCKET/dumps/daily/$STAMP.json" data/restore/versions.json
   ```

3. 比對版本。TimescaleDB 的版本必須與 dump 完全相同，PostgreSQL 的主版本必須相同：

   ```bash
   cat data/restore/versions.json
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d postgres -Atc "SHOW server_version" \
     -c "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'"
   ```

   不同時不要繼續：先 checkout 備份當時的 `docker/docker-compose.yml`，用那一版的 `postgres` 映像還原，切換完成後再另行升級。

---

## 4. 還原到新的空資料庫

1. 建立空資料庫，並讓 TimescaleDB 進入還原模式：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres createdb -U postgres shiro_restore
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore -v ON_ERROR_STOP=1 \
     -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
   ```

   出現 `extension "timescaledb" already exists, skipping` 時可以忽略。

2. 還原。不要加 `-j`：TimescaleDB 的目錄表不能平行還原。

   ```bash
   docker compose -f docker/docker-compose.yml cp data/restore/database.dump postgres:/tmp/database.dump
   docker compose -f docker/docker-compose.yml exec postgres \
     pg_restore -U postgres -d shiro_restore --exit-on-error /tmp/database.dump
   ```

   預期沒有任何輸出，結束碼為 `0`。失敗時以 `dropdb -U postgres --force shiro_restore` 刪除這個資料庫，從步驟 1 重做；原本的資料庫沒有被更動。

3. 離開還原模式並更新統計：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore -v ON_ERROR_STOP=1 \
     -c "SELECT timescaledb_post_restore()" -c "ANALYZE"
   docker compose -f docker/docker-compose.yml exec postgres rm /tmp/database.dump
   ```

4. 確認還原到哪個時刻。最新的已發布預報與負載應接近備份的時間：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore \
     -c "SELECT max(issued_at) FROM issued_forecast" \
     -c "SELECT count(*), max(time) FROM raw_taipower_load"
   ```

---

## 5. 放回檔案

`files/` 之下的路徑就是相對於 `data/` 的路徑。只演練資料庫的還原時略過本節。

1. 下載到 `data/restore/files/`：

   ```bash
   aws s3 sync "s3://$BUCKET/files/" data/restore/files/
   ```

2. 複製到 `data/`。模型目錄由 Dagster 容器以 root 建立，一般使用者寫不進去，所以在容器內複製：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps dagster-webserver \
     cp -an /workspace/data/restore/files/. /workspace/data/
   ```

`cp -an` 只補上不存在的檔案，不覆蓋本機已有的。已有的檔案若已損毀，先刪除它所在的模型目錄再複製。dump 之後才上傳的模型也會一起下載，沒有紀錄指到它們，不影響服務。

---

## 6. 切換前的 smoke check

以還原的資料庫執行 smoke check。它只讀取，不啟動 run：

```bash
docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps \
  -e TIMESCALE_DB=shiro_restore dagster-webserver \
  python -m shiro_mlops.pipelines.smoke_check
```

這時只有下列項目可以是 `FAIL`，出現其他 `FAIL` 時不要切換：

| 項目 | 原因 |
| :--- | :--- |
| `<task_id> serving model` | API 已停止 |
| `<task_id> load freshness` | 停機或備份後的這段時間沒有負載 |
| `on-prem backup` | 最近一次備份超過 48 小時，或 Dagster 的執行紀錄已遺失 |
| `schedule ...`，訊息為 `not running` | 只限 Dagster 的執行紀錄已遺失：排程的開啟狀態隨它一起消失 |

`<task_id> model` 為 `SERVING_MODEL_NOT_STORED` 表示模型檔案沒有放回，回到第 5 節。

只是演練時到此為止：依第 8 節刪除 `shiro_restore`，再以 `make compose-up` 恢復服務。

---

## 7. 切換並恢復排程

1. 交換兩個資料庫的名稱，再重啟資料庫，讓 TimescaleDB 的背景工作連到新的名稱。原本的資料庫保留為 `shiro_timeseries_before_restore`：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d postgres -v ON_ERROR_STOP=1 \
     -c "ALTER DATABASE shiro_timeseries RENAME TO shiro_timeseries_before_restore" \
     -c "ALTER DATABASE shiro_restore RENAME TO shiro_timeseries"
   docker compose -f docker/docker-compose.yml restart postgres
   ```

   兩行都應回 `ALTER DATABASE`。回報 `is being accessed by other users` 時，還有服務連著資料庫，回到第 2 節。

2. 啟動整個 Stack。先前開啟的排程隨 Dagster 一起恢復：

   ```bash
   make compose-up
   ```

3. Dagster 的執行紀錄遺失時，依[冷啟動指南 §2](recover-training-after-load-cold-start.md#2-開啟累積與下游排程)重新開啟排程；已有現役模型時一併開啟 `dynamic_horizon_forecast__issued_forecast_schedule`。

4. 停機超過 `HOURLY_LOAD_CATCHUP_MAX_HOURS`（預設 168 小時）時，依[補算缺口的步驟](migrate-load-subject-to-nationwide.md#6-停機超過補算上限時補算缺口)補算逐時負載。設定了 `RAW_RESPONSES_S3_BUCKET` 的 stack 不需要這一步：匯入從還原的帳本接著做，推算會涵蓋補匯入的小時，不受上限限制。

5. 立刻備份一次，再執行 smoke check：

   ```bash
   make backup
   make smoke-check
   ```

   `on-prem backup` 應為 `PASS`。`load freshness` 要等擷取與推算恢復後才轉為 `PASS`。

---

## 8. 清理

確認服務正常後，刪除下載的檔案與不再需要的資料庫。演練時刪除的是 `shiro_restore`；切換後刪除的是舊資料庫，刪除後無法復原：

```bash
rm -r data/restore
docker compose -f docker/docker-compose.yml exec postgres \
  dropdb -U postgres <shiro_restore 或 shiro_timeseries_before_restore>
```
