# 如何從 S3 備份還原地端自產的資料

> - Created: 2026-12-31
> - Last Updated: 2027-01-02

負責地端主機的平台維護者可依本指南，在資料庫或 `data/` 損毀、主機更換時，把 S3 上的一份備份還原到新的空資料庫，從 S3 接續匯入外部資料，檢查通過後才切換過去。第 11 節以後是還原的演練與例行事項。備份的內容與物件配置見[資料契約 §8](../reference/data-contracts.md#8-地端自產資料的備份)，排程與手動備份見 [Dagster 排程](../reference/dagster-schedules.md)第 14 項，決策與理由見 [ADR-0021 §2.7](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#27-地端自產資料的備份)。

---

## 1. 還原前先確認

### 屬於哪一種情境

| 情境 | 例子 | 和另一種的差別 |
| :--- | :--- | :--- |
| 工作站還在 | 資料庫損壞、誤刪資料 | Dagster 的執行紀錄與排程狀態、MLflow artifacts、原始回應的本機鏡像都還在 |
| 換了機器 | 磁碟損毀、更換主機 | 上述三項都沒有：排程要重新開啟（第 8 節），鏡像由匯入重新下載（第 6 節） |

### 會遺失什麼

- **遺失**：最近一次成功備份之後的自產資料，包括已發布預報、平台紀錄、MLflow 的 run，以及這段期間新增的模型、交付包與凍結資料。舊資料庫還讀得到時，先確認真的需要還原。
- **不在備份內**：MLflow artifacts、Dagster 的執行紀錄與排程的開啟狀態，以及可重建的衍生資料。原始回應的本機鏡像也不在備份內，第 6 節會從 S3 重新下載。
- **不遺失**：外部擷取資料，由第 6 節從 S3 補回。主機還沒有切換到 S3 匯入時例外：備份之後擷取的資料只存在原本的資料庫，會一併遺失。
- **不補發**：遺失的已發布預報不補發（[ADR-0013](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md)）。
- **公開的預報檢視**：遺失的已發布預報在下一次[彙整與匯出](../reference/dagster-schedules.md#資產job-與排程)後從公開的預報實績消失，累積天數與準確度只計入還原後資料庫裡的已發布預報。最新已發布預報退回備份裡的最後一份，直到下一次發布。
- **現役模型不在存放區**：`files/` 裡也找不到現役模型時，依[冷啟動指南 §7](recover-training-after-load-cold-start.md#7-還原不在存放區的現役模型)還原或退回。

### 事前準備

- **憑證**：下載要用管理員的短期憑證，取得方式見[部署指南 §2](deploy-aws-infrastructure.md#2-以-iam-identity-center-取得管理員短期憑證)。主機 `.env` 裡的 `DATA_AWS_*` 不能讀取備份。
- **主機**：主要 checkout 在專案根目錄，`.env` 已設定。更換主機時，先依[完整地端 Stack 指南](run-full-local-stack.md)準備環境，但不要啟動整個 Stack，第 2 節只啟動資料庫；`.env` 的 `BACKUP_S3_BUCKET`、`RAW_RESPONSES_S3_BUCKET` 與 `DATA_AWS_*` 要和原本的主機相同，bucket 名稱取自資料層的 Terraform 輸出。
- **磁碟空間**：足夠同時放下原本的資料庫與還原後的資料庫。更換主機時，另留原始回應鏡像的空間。

以下指令除特別註明外，都在主機的專案根目錄執行，並使用 `.env.example` 的 `TIMESCALE_USER=postgres` 與 `TIMESCALE_DB=shiro_timeseries`。第 3 節起使用 shell 變數與函式，全程使用同一個終端機。

**中途放棄**：第 9 節切換之前，原本的資料庫都沒有被更動。任何一步無法繼續時，依第 10 節刪除 `shiro_restore`，再以 `make compose-up` 恢復原本的服務。

---

## 2. 停止服務

1. 在 `http://localhost:3000` 的 **Runs** 頁面確認沒有執行中的 run；有的話等它結束。Dagster 已無法使用時略過。

2. 停止會寫入資料庫的服務，只留下資料庫：

   ```bash
   docker compose -f docker/docker-compose.yml stop dagster-webserver api mlflow
   docker compose -f docker/docker-compose.yml up -d --wait postgres
   docker compose -f docker/docker-compose.yml ps
   ```

   預期只剩 `shiro_postgres` 在執行且為 `healthy`，`shiro_redis` 與 `shiro_frontend` 可以留著。`shiro_postgres` 因資料損毀而起不來時，原本的資料已讀不到：先複製一份 `postgres_data` volume 留存，再依更換主機的情境，以空的 volume 啟動資料庫。

---

## 3. 下載備份

1. 取得備份 bucket 的名稱，並列出每日的 dump。檔名是開始備份的台灣時間；要還原超過 35 天前的資料時，把 `daily` 換成 `monthly`：

   ```bash
   export AWS_PROFILE=shiro-admin
   BUCKET="$(terraform -chdir=infra/terraform/data output -raw backups_bucket_name)"
   aws s3 ls "s3://$BUCKET/dumps/daily/"
   ```

   預期每份備份各有一個 `.dump` 與一個 `.json`。回報憑證過期時重新登入；`terraform output` 失敗時，先依[部署指南 §9](deploy-aws-infrastructure.md#9-套用資料層) 以 S3 backend 初始化這個目錄。

2. 選一份 dump，連同旁邊同名的 `.json` 一起下載到不進版控的 `data/restore/`：

   ```bash
   STAMP=<例如 2027-01-03T044500>
   mkdir -p data/restore
   aws s3 cp "s3://$BUCKET/dumps/daily/$STAMP.dump" data/restore/database.dump
   aws s3 cp "s3://$BUCKET/dumps/daily/$STAMP.json" data/restore/versions.json
   ```

   預期兩行都是 `download: ...`。回報 404 時，核對 `STAMP` 與 `daily`／`monthly`。

3. 比對版本：

   ```bash
   cat data/restore/versions.json
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d postgres -Atc "SHOW server_version" \
     -c "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'"
   ```

   預期 TimescaleDB 的版本與 dump 完全相同，PostgreSQL 的主版本相同。不同時不要繼續：先 checkout 備份當時的 `docker/docker-compose.yml`，用那一版的 `postgres` 映像還原，切換完成後再另行升級。

---

## 4. 還原到新的空資料庫

1. 建立空資料庫，並讓 TimescaleDB 進入還原模式：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres createdb -U postgres shiro_restore
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore -v ON_ERROR_STOP=1 \
     -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
   ```

   預期 `timescaledb_pre_restore` 回 `t`。出現 `extension "timescaledb" already exists, skipping` 時可以忽略。回報 `database "shiro_restore" already exists` 時，那是先前留下的，以下一步的 `dropdb` 刪除後重做。

2. 還原。不要加 `-j`：TimescaleDB 的目錄表不能平行還原。

   ```bash
   docker compose -f docker/docker-compose.yml cp data/restore/database.dump postgres:/tmp/database.dump
   docker compose -f docker/docker-compose.yml exec postgres \
     pg_restore -U postgres -d shiro_restore --exit-on-error /tmp/database.dump
   ```

   預期 `pg_restore` 沒有任何輸出，結束碼為 `0`。失敗時刪除這個資料庫，從步驟 1 重做；同一份 dump 再次失敗時，回到第 3 節換一份：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres dropdb -U postgres --force shiro_restore
   ```

3. 離開還原模式並更新統計：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore -v ON_ERROR_STOP=1 \
     -c "SELECT timescaledb_post_restore()" -c "ANALYZE"
   docker compose -f docker/docker-compose.yml exec postgres rm /tmp/database.dump
   ```

   預期依序回 `t` 與 `ANALYZE`。失敗時同步驟 2。

4. 確認還原到哪個時刻：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore \
     -c "SELECT max(issued_at) FROM issued_forecast" \
     -c "SELECT count(*), max(time) FROM raw_taipower_load"
   ```

   預期最新的已發布預報與負載接近備份的時間（輸出為 UTC）。早很多時，備份當時發布或推算已經停擺：確認選的是要的那一份，或回到第 3 節換一份。

---

## 5. 放回檔案

`files/` 之下的路徑就是相對於 `data/` 的路徑。

1. 下載到 `data/restore/files/`：

   ```bash
   aws s3 sync "s3://$BUCKET/files/" data/restore/files/
   ```

   預期結束碼為 `0`。中斷時重跑同一個指令，它只下載還缺的檔案。

2. 複製到 `data/`。模型目錄由 Dagster 容器以 root 建立，一般使用者寫不進去，所以在容器內複製：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps dagster-webserver \
     cp -an /workspace/data/restore/files/. /workspace/data/
   ```

   預期沒有輸出，`data/models/` 下有各任務的模型目錄。回報空間不足時，清出空間後重跑。

`cp -an` 只補上不存在的檔案，不覆蓋本機已有的。已有的檔案若已損毀，先刪除它所在的模型目錄再複製。dump 之後才上傳的模型也會一起下載，沒有紀錄指到它們，不影響服務。

---

## 6. 由 S3 接續匯入

1. 定義下面的函式，第 6 節到第 8 節都用它。它在一次性的容器裡執行指令，連到還原的資料庫，且不送出匯入與備份的[成功訊號](../reference/dagster-schedules.md#成功訊號)：

   ```bash
   on_restored() {
     docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps \
       -e TIMESCALE_DB=shiro_restore -e SUCCESS_SIGNALS_ENABLED=false dagster-webserver "$@"
   }
   ```

2. 確認主機的擷取模式，以及備份當時匯入帳本有沒有內容：

   ```bash
   on_restored python -c "from shiro_mlops.core.config import settings; print(settings.ingestion_mode)"
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d shiro_restore -Atc "SELECT count(*) FROM raw_import_object"
   ```

   | 擷取模式 | 帳本筆數 | 怎麼做 |
   | :--- | :--- | :--- |
   | `s3_import` | 大於 0 | 做步驟 3，再做第 7 節 |
   | `direct_ingestion` | 0，或回報資料表不存在 | 主機沒有設定原始回應 bucket（切換到 S3 匯入之前）：略過步驟 3 與第 7 節，直接做第 8 節 |
   | `direct_ingestion` | 大於 0 | `.env` 漏了 `RAW_RESPONSES_S3_BUCKET`：補上後重做本步驟。主機已刻意退回現行擷取時除外，照上一列做 |
   | `s3_import` | 0，或回報資料表不存在 | 這份 dump 早於切換，擷取資料由地端擷取寫成，不能直接在上面匯入。步驟 3 的 `--full-comparison` 換成 `--rebuild --confirm-rebuild`，清空還原資料庫的擷取資料表後由 S3 重建 |

3. 匯入。它從還原的帳本接著做，並核對 S3 清單上的每個物件；鏡像裡沒有的物件會重新下載，更換主機時耗時較久：

   ```bash
   on_restored python -m shiro_mlops.raw_import --full-comparison
   ```

   預期六個來源都是 `verified`，結束碼為 `0`，`fetched ... to ...` 的終點接近現在：

   ```text
   taipower_regional_supply_demand: verified
     imported 1398, unparseable 0 (ledger total 0), with warnings 0; full listing
     fetched 2026-12-23 04:40:05+08:00 to 2027-01-01 21:30:05+08:00
   ```

   中斷時重跑同一個指令，已匯入的物件不會重做。任何來源是 `unreachable` 或 `inconsistent` 時，依 `last error` 一行對照[如何處理通知](handle-notifications.md#匯入停擺時先查什麼)的狀態表排除原因後重跑，六個來源都是 `verified` 之前不要繼續。缺 key 時會指出 `.env` 缺少的變數名稱。

---

## 7. 補算全台逐時實際負載

補上備份時刻到現在的小時，不受排程的 168 小時上限限制。已有資料的小時一律不覆寫，所以快照不足而無法重新推算的小時保留 dump 裡的值。

```bash
START="$(docker compose -f docker/docker-compose.yml exec -T postgres \
  psql -U postgres -d shiro_restore -Atc "SELECT to_char(max(time) AT TIME ZONE 'Asia/Taipei', \
  'YYYY-MM-DD\"T\"HH24:MI:SS') FROM raw_taipower_load")"
END="$(TZ=Asia/Taipei date +%Y-%m-%dT%H:00:00)"
echo "$START $END"
on_restored python /workspace/scripts/rederive_hourly_actual_load.py --start "$START" --end "$END"
```

預期逐行列出補上的小時，最後一行是補了幾個小時：

```text
Wrote 233 hours in [2026-12-23T03:00:00, 2027-01-01T21:00:00).
```

- **小時數的預期值**：`START` 到 `END` 的小時數減一，因為 `START` 那一小時在 dump 裡已有資料。
- **少於預期值**：沒有列出的小時樣本不足，通常是雲端那段時間也沒有抓到，無法補上。最後幾個小時也缺時，第 8 節的 `load freshness` 會是 `FAIL`；確認第 6 節的 `taipower_regional_supply_demand` 匯入到現在，再重跑本節。
- **`must be earlier than --end`**：備份之後還沒有已結束的小時，不需要補算。
- **重跑**：可以重複執行，只補還缺的小時。

已有資料、但樣本在備份之後才匯入的小時，由切換後第一次的排程推算更新。

---

## 8. 切換前的 smoke check

1. **更換主機時**，先開啟排程。排程的開啟狀態隨 Dagster 的執行紀錄一起遺失；這時 Dagster 沒有在執行，開啟後不會啟動任何 run：

   ```bash
   on_restored dagster schedule start --start-all -f /workspace/src/shiro_mlops/pipelines/definitions.py
   ```

   預期出現 `Started all schedules for repository __repository__`，結束碼為 `0`。可以重複執行。以 traceback 結束時排程沒有開啟，最後一行是原因，例如 `.env` 有不合法的設定或 checkout 不完整；修正後重做，成功之前不要繼續。

   `dynamic_horizon_forecast` 還沒有現役模型時，再關閉發布排程，有現役模型後才開啟：

   ```bash
   on_restored dagster schedule stop dynamic_horizon_forecast__issued_forecast_schedule -f /workspace/src/shiro_mlops/pipelines/definitions.py
   ```

   預期出現 `Stopped schedule dynamic_horizon_forecast__issued_forecast_schedule`。失敗時的處理同上。

2. 啟動一個連到還原資料庫的 API，讓 smoke check 驗證現役模型載入得了：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml run -d --no-deps \
     --name shiro_api_restore -e TIMESCALE_DB=shiro_restore api
   docker logs --follow shiro_api_restore
   ```

   看到 `Application startup complete.` 後以 Ctrl-C 離開。容器已結束時，log 最後的例外就是原因；現役模型不在存放區時，回到第 5 節，仍找不到時依[冷啟動指南 §7](recover-training-after-load-cold-start.md#7-還原不在存放區的現役模型)處理。以 `docker rm -f shiro_api_restore` 刪除容器後重做本步驟。

3. 執行 smoke check。它只讀取，不啟動 run：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps \
     -e TIMESCALE_DB=shiro_restore -e API_BASE_URL=http://shiro_api_restore:8000 \
     dagster-webserver python -m shiro_mlops.pipelines.smoke_check
   ```

**除了下表容許的項目，沒有任何 `FAIL` 才切換**。做過第 6 節時，`last import` 與六個 `import <來源>` 也要是 `PASS`。其餘的 `WAIT` 表示仍在累積或還沒有現役模型，不影響切換。

| 容許的 `FAIL` | 只在這個情形 | 切換後何時轉為 `PASS` |
| :--- | :--- | :--- |
| `on-prem backup` | Dagster 的執行紀錄已遺失，它必然回報從未成功 | 第 9 節步驟 5 的備份完成後 |
| `<task_id> load freshness` | 第 6 節的擷取模式為 `direct_ingestion`：停機期間沒有擷取，也沒有別處可以補。主機切換到 S3 匯入後，這一列即過時 | 擷取與推算恢復後，見第 9 節步驟 5 |

下列兩點都成立，才算執行紀錄已遺失：

- `on-prem backup` 的訊息是 `no successful backup recorded; ...`。
- 下列指令沒有印出任何 `Run:`：

  ```bash
  on_restored dagster run list --limit 1
  ```

不在上表的 `FAIL` 都不得切換，先依下表處理再重跑：

| `FAIL` 的項目 | 處理 |
| :--- | :--- |
| `on-prem backup`，訊息為 `last successful backup started ... (> 2 days, ...)` | 執行紀錄還在，只是停機或備份失敗超過 48 小時。先備份還原好的資料庫（見下方指令） |
| `on-prem backup`，訊息為 `no successful backup recorded`，但查得到 `Run:` | 執行紀錄還在，不屬於例外。確認 `.env` 的 `BACKUP_S3_BUCKET` 與原本相同，再以下方指令備份 |
| `schedule ...`，訊息含 `not running` | 做步驟 1。工作站還在時，先確認原本是不是刻意停用 |
| `<task_id> load freshness`，擷取模式為 `s3_import` | 第 6 節或第 7 節沒有做完，或 S3 上最近幾小時沒有區域供需的物件。後者先依[如何處理通知](handle-notifications.md#抓取中斷)排除 |
| `<task_id> model`，階段為 `SERVING_MODEL_NOT_STORED` | 模型檔案沒有放回，回到第 5 節 |
| `<task_id> serving model` | 步驟 2 的 API 還沒啟動完成，或載入模型失敗；看 `docker logs shiro_api_restore` |
| 其他 | 依[冷啟動指南 §6](recover-training-after-load-cold-start.md#6-預期失敗邊界與處理)處理 |

執行紀錄還在時，以下列指令備份還原好的資料庫，預期輸出有一行 `stored dumps/daily/...`：

```bash
on_restored dagster job execute -f /workspace/src/shiro_mlops/pipelines/definitions.py -j on_prem_backup_job
```

---

## 9. 切換並恢復服務

1. 刪除第 8 節的 API 容器，它還連著還原的資料庫：

   ```bash
   docker rm -f shiro_api_restore
   ```

   預期印出 `shiro_api_restore`。回報 `No such container` 時它已經刪除，可以繼續。其他錯誤時不要繼續：容器還連著資料庫，步驟 2 的改名會被拒絕。以 `docker ps -a --filter name=shiro_api_restore` 確認沒有列出任何容器後再做步驟 2。

2. 交換兩個資料庫的名稱，再重啟資料庫，讓 TimescaleDB 的背景工作連到新的名稱。原本的資料庫保留為 `shiro_timeseries_before_restore`：

   ```bash
   docker compose -f docker/docker-compose.yml exec postgres \
     psql -U postgres -d postgres -v ON_ERROR_STOP=1 \
     -c "ALTER DATABASE shiro_timeseries RENAME TO shiro_timeseries_before_restore" \
     -c "ALTER DATABASE shiro_restore RENAME TO shiro_timeseries"
   docker compose -f docker/docker-compose.yml restart postgres
   ```

   預期兩行都回 `ALTER DATABASE`；`you need to manually restart any running background workers` 的警告由重啟處理。回報 `is being accessed by other users` 時，還有服務連著該資料庫：回到第 2 節停止服務後重做。第一行已成功而第二行失敗時，只重跑第二行。

3. 啟動整個 Stack：

   ```bash
   make compose-up
   ```

   預期所有服務都啟動，先前開啟的排程隨 Dagster 一起恢復。服務起不來或資料不對時，可以換回原本的資料庫：重做第 2 節，把兩個名稱換回來，再執行一次 `make compose-up`。

4. 第 6 節的擷取模式為 `direct_ingestion`，而且停機超過 `HOURLY_LOAD_CATCHUP_MAX_HOURS`（預設 168 小時）時，依[補算缺口的步驟](migrate-load-subject-to-nationwide.md#6-停機超過補算上限時補算缺口)補算逐時負載，預期結果見該節。其他情形略過。

5. 立刻備份一次，再執行 smoke check：

   ```bash
   make backup
   make smoke-check
   ```

   預期備份的輸出有 `stored dumps/daily/...`，`on-prem backup` 為 `PASS`，smoke check 沒有 `FAIL`。只有一個例外：擷取模式為 `direct_ingestion` 時，剛啟動後 `<task_id> load freshness` 仍是 `FAIL`，要等擷取與推算恢復才轉為 `PASS`。擷取滿一個小時、下一次第 5 分的推算寫入後再執行一次 `make smoke-check`，通常在啟動後兩小時內；屆時仍是 `FAIL` 時，依[冷啟動指南 §6](recover-training-after-load-cold-start.md#6-預期失敗邊界與處理)檢查擷取與推算的 run。

   第 8 節以執行紀錄遺失為由切換時，這一步必須做完，還原才算完成。備份失敗時，依[如何處理通知](handle-notifications.md#備份停擺時先查什麼)排除後重做。

---

## 10. 清理

確認服務正常後，刪除下載的檔案與不再需要的資料庫。切換後刪除的是舊資料庫，刪除後無法復原；中途放棄時刪除的是 `shiro_restore`，並先刪除 `shiro_api_restore` 容器：

```bash
rm -r data/restore
docker compose -f docker/docker-compose.yml exec postgres \
  dropdb -U postgres <shiro_timeseries_before_restore 或 shiro_restore>
```

預期沒有輸出。回報 `is being accessed by other users` 時，先確認名稱不是服務正在使用的 `shiro_timeseries`，再停止連著它的程式。

---

## 11. 合併演練

演練同時驗證兩件事：第 4 節到第 7 節的還原程序走得通，以及擷取資料可由 S3 重建。它比較兩個臨時資料庫：

| 資料庫 | 角色 | 如何建立 |
| :--- | :--- | :--- |
| `drill_restored` | 基準 | 還原 dump、由 S3 接續匯入、補算負載，即還原程序走到 smoke check 之前的狀態 |
| `drill_rebuilt` | 受檢 | 還原同一份 dump，再清空擷取資料表、由 S3 全部重建。由同一份 dump 開始，兩邊的 schema 遷移紀錄才會相同 |

正式服務不必停止。演練的指令只寫入這兩個資料庫與演練目錄：容器裡的 `/workspace/data` 換成演練目錄，正式的 `data/` 沒有掛進去。主機需要放得下兩份資料庫、一份 dump 與全部原始回應的空間。主機還沒有切換到 S3 匯入時，改做第 12 節。

演練期間不要執行歷史回填，也不要更新主機。全程使用同一個終端機；任何一步失敗時，演練就是失敗：保留輸出，排除原因後依步驟 8 清理，從步驟 1 重做。

1. 先執行 `make smoke-check` 記下目前的結果，再準備目錄、bucket 名稱與函式。`drill` 的第一個參數是臨時資料庫的名稱：

   ```bash
   export AWS_PROFILE=shiro-admin
   BUCKET="$(terraform -chdir=infra/terraform/data output -raw backups_bucket_name)"
   RAW_BUCKET="$(terraform -chdir=infra/terraform/data output -raw raw_responses_bucket_name)"
   DRILL_DIR="$HOME/shiro-restore-drill"
   mkdir -p "$DRILL_DIR/data"

   drill() {
     local database="$1"
     shift
     docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps -T \
       -v "$DRILL_DIR/data:/workspace/data" \
       -e TIMESCALE_DB="$database" -e RAW_RESPONSES_S3_BUCKET="$RAW_BUCKET" \
       -e SUCCESS_SIGNALS_ENABLED=false dagster-webserver "$@"
   }

   drill_postgres() {
     docker compose -f docker/docker-compose.yml exec -T postgres "$@"
   }

   drill_restore() {
     drill_postgres createdb -U postgres "$1" &&
       drill_postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 \
         -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()" &&
       drill_postgres pg_restore -U postgres -d "$1" --exit-on-error < "$DRILL_DIR/database.dump" &&
       drill_postgres psql -U postgres -d "$1" -v ON_ERROR_STOP=1 \
         -c "SELECT timescaledb_post_restore()" -c "ANALYZE"
   }

   DRILL_URI="$(drill postgres python -c \
     "from shiro_mlops.core.config import settings; print(settings.timescale_uri.rsplit('/', 1)[0])")"
   echo "$BUCKET" "$RAW_BUCKET" "${DRILL_URI##*@}"
   ```

   `DRILL_URI` 是容器實際使用的連線設定，不含資料庫名稱；它帶有密碼，不要貼進紀錄。預期最後一行印出兩個 bucket 名稱與 `postgres:5432`。缺少任何一個時不要繼續，先排除 `terraform output` 或容器的錯誤。

2. 下載最近一份每日 dump，比對版本並記下大小。`STAMP` 與版本的比對方式同第 3 節：

   ```bash
   aws s3 ls "s3://$BUCKET/dumps/daily/"
   STAMP=<例如 2027-01-03T044500>
   aws s3 cp "s3://$BUCKET/dumps/daily/$STAMP.dump" "$DRILL_DIR/database.dump"
   aws s3 cp "s3://$BUCKET/dumps/daily/$STAMP.json" "$DRILL_DIR/versions.json"
   cat "$DRILL_DIR/versions.json"
   ls -l "$DRILL_DIR/database.dump"
   ```

   預期兩個檔案都下載完成，版本相符。

3. 把 dump 還原到兩個臨時資料庫，記下第一次的耗時：

   ```bash
   time drill_restore drill_restored
   drill_restore drill_rebuilt
   ```

   預期兩次都依序印出 `t`、`t` 與 `ANALYZE`，沒有錯誤。回報資料庫已存在時，先依步驟 8 清理上一次的演練。

4. **建立基準**。先記下範圍時刻 `BEFORE`，再接續匯入並補算負載，記下匯入的耗時：

   ```bash
   BEFORE="$(TZ=Asia/Taipei date -d '24 hours ago' +%Y-%m-%dT%H:%M:%S)"
   time drill drill_restored python -m shiro_mlops.raw_import --full-comparison
   START="$(drill_postgres \
     psql -U postgres -d drill_restored -Atc "SELECT to_char(max(time) AT TIME ZONE 'Asia/Taipei', \
     'YYYY-MM-DD\"T\"HH24:MI:SS') FROM raw_taipower_load")"
   END="$(TZ=Asia/Taipei date +%Y-%m-%dT%H:00:00)"
   drill drill_restored python /workspace/scripts/rederive_hourly_actual_load.py \
     --start "$START" --end "$END"
   ```

   預期結果與第 6 節、第 7 節相同：六個來源都是 `verified`，最後一行是補了幾個小時。

5. **建立受檢**。先不加 `--confirm-rebuild` 執行，確認 `Target database` 是 `drill_rebuilt`，再正式重建並記下耗時：

   ```bash
   drill drill_rebuilt python -m shiro_mlops.raw_import --rebuild
   time drill drill_rebuilt python -m shiro_mlops.raw_import --rebuild --confirm-rebuild
   ```

   預期第一個指令印出 `Nothing was emptied.`，結束碼為 `1`；第二個指令的六個來源都是 `verified`，結束碼為 `0`。

6. **確認範圍時刻**。只比對 `BEFORE` 之前首次抓到的列，而且這些列不能再被較晚的物件改寫，理由見[資料契約 §10.1](../reference/data-contracts.md#101-逐表比對)的「範圍」。列出每個預報資料集與測站最新的項目首次抓到的時刻，以及它在 `BEFORE` 之後是否還抓得到：

   ```bash
   drill_postgres psql -U postgres -d drill_restored -c "
     SELECT item,
            to_char(first_fetched AT TIME ZONE 'Asia/Taipei', 'YYYY-MM-DD\"T\"HH24:MI:SS') AS first_fetched,
            last_fetched >= '$BEFORE+08:00' AS still_fetched
     FROM (
       SELECT 'forecast ' || dataset_id AS item, max(created_at) AS first_fetched,
              max(fetched_at) AS last_fetched
       FROM raw_cwa_forecast_release GROUP BY dataset_id
       UNION ALL
       SELECT 'station ' || station_id, max(created_at), max(fetched_at)
       FROM raw_cwa_station_observation GROUP BY station_id
     ) AS latest
     ORDER BY still_fetched DESC, first_fetched"
   echo "$BEFORE"
   ```

   只看 `still_fetched` 為 `t` 的列。`f` 的測站已不在來源的回應裡，它的列不會再被改寫，不影響 `BEFORE`。

   - **第一列晚於 `BEFORE`**：預期的情形，`BEFORE` 不變。
   - **第一列較早**：來源仍在重複提供舊的版本或觀測。把 `BEFORE` 改成第一列的時刻。
   - **改過的 `BEFORE` 早於 7 天前**：停止演練。再往前比對的列會太少，通過也證明不了什麼。查出該測站或資料集為何停在舊資料，記在演練的 issue，排除後重做。
   - **任一預報資料集，或全部測站都是 `f`**：停止演練，擷取已中斷超過一天，先依[如何處理通知](handle-notifications.md#抓取中斷)排除。

   這一步要在比對之前決定，不得看了比對結果才調整。

7. **比對**，記下耗時：

   ```bash
   time drill drill_restored python -m shiro_mlops.ingestion_comparison tables --mode strict \
     --baseline "$DRILL_URI/drill_restored" --candidate "$DRILL_URI/drill_rebuilt" --before "$BEFORE"
   ```

   **通過的定義是結束碼為 `0`**，最後一行為 `PASSED`，八張擷取資料表與匯入帳本 `raw_import_object` 都是 `same`。任何差異都是失敗，結束碼為 `1`。

   結束碼為 `0` 時還要核對列數，確認真的比對了資料。列出基準每張表的總列數，和比對輸出的 `baseline ... rows` 對照：

   ```bash
   for table in raw_cwa_{observation_batch,station_observation,forecast_release,township_forecast} \
     raw_taipower_{supply_demand,regional_supply_demand,unit_generation}_snapshot \
     raw_taipower_unit_generation_batch; do
     drill_postgres psql -U postgres -d drill_restored -Atc "SELECT '$table', count(*) FROM $table"
   done
   ```

   預期每張表比對的列數都大於 0，只比總列數少了 `BEFORE` 之後首次抓到的列。有任何一張表是 `NO ROWS COMPARED`，或少了遠超過這段時間的列時，這次演練不算通過：核對 `BEFORE` 與步驟 4、5 的匯入輸出，找出原因後重新演練。

   比對失敗時保留兩個資料庫與完整輸出，開一張 issue 追查，修好後重新演練。回報 `record different schema migrations` 時，演練期間更新過程式：清理後從步驟 1 重做。

8. **收尾**。刪除兩個臨時資料庫、dump 與演練用的鏡像，再確認正式服務不受影響：

   ```bash
   for database in drill_restored drill_rebuilt; do
     drill_postgres dropdb -U postgres "$database"
   done
   rm -r "$DRILL_DIR"
   drill_postgres psql -U postgres -d postgres -Atc \
     "SELECT datname FROM pg_database WHERE datname LIKE 'drill%'"
   make smoke-check
   ```

   預期查詢沒有輸出，smoke check 與步驟 1 的結果相同。容器雖以 root 執行，寫入的鏡像屬於演練目錄的擁有者（[資料契約 §9.1](../reference/data-contracts.md#91-物件來源與本機鏡像)），所以不必在容器內刪除。`rm` 回報 `Permission denied` 時，是改擁有者失敗而留下 root 的檔案：先執行 `drill drill_restored rm -r /workspace/data/raw-responses`，再重跑 `rm -r "$DRILL_DIR"`。`dropdb` 回報 `is being accessed by other users` 時，演練的指令還沒結束；等它結束後重跑。

最後依第 13 節留下紀錄。

---

## 12. 切換前的第一次演練

**主機切換到 S3 匯入之後，本節即過時**，改做第 11 節。本節用於[切換的營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/602)，在雲端與地端並行、第一次回填已完成時執行。

這時正式資料庫的擷取資料由地端擷取寫成，匯入帳本是空的。步驟與第 11 節相同，只有下列差異：

| 步驟 | 差異 |
| :--- | :--- |
| 2 | 先執行 `make backup`，下載剛完成的這一份。基準不經過匯入，schema 遷移停在 dump 當時；用主機更新之前的 dump 時，比對會因遷移紀錄不同而拒絕執行 |
| 4 | 略過。`drill_restored` 只還原 dump，不接續匯入，也不補算負載：把物件匯入到地端擷取寫成的資料上，會留下新舊兩種列 |
| 6 | 改用下面的指令決定 `BEFORE` |
| 7 | `--mode strict` 改成 `--mode cutover` |

**範圍時刻**：只有雲端開始抓取之前、且已經回填的列，兩邊才會相同。`BEFORE` 取雲端第一個物件與各來源最後一個回填物件中最早的抓取時刻，再往前 24 小時作為重抓的餘裕（[資料契約 §10.1](../reference/data-contracts.md#101-逐表比對)）。做完步驟 5 之後，由演練用的鏡像算出：

```bash
BEFORE="$(uv run python - "$DRILL_DIR/data/raw-responses" <<'PY'
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

fetched = {}
for path in Path(sys.argv[1]).rglob("*.metadata.json"):
    metadata = json.loads(path.read_text())
    fetched.setdefault((metadata["origin"], metadata["source"]), []).append(metadata["fetched-at"])
for (origin, source), times in sorted(fetched.items()):
    print(origin, source, min(times), max(times), file=sys.stderr)
edges = [
    min(times) if origin == "cloud_fetch" else max(times) for (origin, _), times in fetched.items()
]
print((datetime.fromisoformat(min(edges)) - timedelta(hours=24)).isoformat())
PY
)"
echo "$BEFORE"
```

預期 `backfill` 與 `cloud_fetch` 各列出六個來源的最早與最晚抓取時刻，最後印出帶時差的 `BEFORE`。任一組少了來源時不要比對：第一次回填還沒完成，或該來源還沒有由雲端抓取。

比對通過時，結束碼同樣為 `0`，也同樣要依步驟 7 核對列數；切換模式不比匯入帳本。切換模式另以 `expected:` 列出五種預期差異影響的列數，它們不算失敗，意義見[資料契約 §10.1](../reference/data-contracts.md#101-逐表比對)；此外的任何差異都是失敗。

---

## 13. 例行事項與紀錄

| 時機 | 要做的事 |
| :--- | :--- |
| 每年一次 | 合併演練（第 11 節） |
| 每年一次 | [輪替兩把地端 access key](deploy-aws-infrastructure.md#7-輪替地端-access-key) |
| 每年一次 | 確認 email 與 Discord 都收得到通知：依[如何處理通知](handle-notifications.md#收到-email-而-discord-沒有訊息)第 3 步送出測試訊息，兩邊都應收到 |
| 升級 PostgreSQL 或 TimescaleDB 之後 | 合併演練 |
| 改動備份、匯入或重建的流程之後 | 合併演練 |

變更後的演練要用變更之後才做的備份；還沒有時先執行 `make backup`。

每次演練開一張 issue，標題為 `[還原演練] <YYYY-MM-DD>：<原因>`，原因例如「年度」或「升級 TimescaleDB」。把下列範本存成檔案並填好，再建立 issue：

```bash
gh issue create --title "[還原演練] <YYYY-MM-DD>：<原因>" --label ops-acceptance --body-file <檔案>
```

```markdown
## 目的

<年度演練，或觸發這次演練的 PR>。步驟依 `docs/how-to/restore-on-prem-backup.md` 第 11 節。

## 證據（以留言貼上，遮蔽帳號 ID 與 bucket 名稱）

- [ ] 主機執行的 commit，以及 dump 的檔名、`versions.json` 與大小
- [ ] 還原的耗時
- [ ] 基準：接續匯入的輸出（六個來源都是 `verified`）與耗時，補算的小時數
- [ ] 受檢：重建的輸出（六個來源都是 `verified`）與耗時
- [ ] 範圍時刻 `BEFORE`，以及決定它的輸出
- [ ] 逐表比對的完整輸出與結束碼 `0`，以及耗時
- [ ] 基準每張表的總列數，確認沒有任何一張表是 `NO ROWS COMPARED`
- [ ] 臨時資料庫、dump 與演練目錄都已刪除，smoke check 與演練前相同

年度演練另附：

- [ ] 兩把 access key 都已輪替，舊 key 已刪除
- [ ] email 與 Discord 都收到測試訊息

## 下一次的期限

<結案時填寫：YYYY-MM-DD，距這次演練不超過一年>
```

預期印出新 issue 的網址。證據貼齊且比對通過後，寫下下一次的期限再關閉；比對失敗時保持開啟，連到追查的 issue。
