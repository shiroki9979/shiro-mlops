# 如何回收機組快照表已移除欄位佔用的磁碟空間

> - Created: 2026-12-12
> - Last Updated: 2026-12-12

負責地端 TimescaleDB volume 的操作人員可依本指南，逐 chunk 改寫 `raw_taipower_unit_generation_snapshot`，回收已移除欄位 `raw_payload` 仍佔用的 TOAST 空間。欄位契約與遷移 `0006_move_unit_generation_payload_to_batch` 的行為見 [資料契約 §3](../reference/data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 第 8 項，本指南不重複說明。

遷移 `0006` 以 `DROP COLUMN` 移除機組列的 `raw_payload`。PostgreSQL 只把欄位標為已移除，已寫入的值在資料列被改寫前仍留在 TOAST。`VACUUM FULL` 改寫 chunk 時會把已移除欄位設為 `NULL`，舊的 TOAST 值不會複製到新檔案。本指南不改 schema、不刪除任何資料列，只改寫各 chunk。

本指南適用於套用 `0006` 前就已累積機組快照的資料庫。全新資料庫套用 `0006` 時機組表沒有資料，第 2 節的檢查會判定不需執行。

---

## 1. 前置需求

- 可存取 `shiro_postgres` 容器。以下指令預設使用 `.env.example` 的 `TIMESCALE_USER=postgres` 與 `TIMESCALE_DB=shiro_timeseries`，若本機設定不同請替換。
- 資料庫已套用遷移 `0006`：

  ```bash
  docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
    "SELECT id, applied_at FROM schema_migration
     WHERE id = '0006_move_unit_generation_payload_to_batch';"
  ```

  預期回傳一列。沒有回傳任何列時，先啟動 API 或 Dagster 服務完成遷移，再重新執行本指南。

不需要停用 `taipower_supply_demand_snapshot_schedule`。`VACUUM FULL` 一次只對一個 chunk 取 `ACCESS EXCLUSIVE` lock，排程只寫入當下 slot 所在的 chunk，改寫其他 chunk 不會擋住寫入。第 5 節以 `lock_timeout` 限制等待時間：遇到正在寫入或查詢的 chunk 時，`VACUUM FULL` 放棄並回報錯誤，不會讓後續的寫入排在它後面一直等下去。

---

## 2. 確認是否需要執行

```bash
docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
  "SELECT pg_size_pretty(table_bytes) AS table_size,
          pg_size_pretty(toast_bytes) AS toast_size,
          pg_size_pretty(total_bytes) AS total_size
   FROM hypertable_detailed_size('raw_taipower_unit_generation_snapshot');" -c \
  "SELECT COUNT(*) AS chunks,
          COUNT(*) FILTER (WHERE is_compressed) AS compressed_chunks
   FROM timescaledb_information.chunks
   WHERE hypertable_name = 'raw_taipower_unit_generation_snapshot';"
```

依結果判斷：

- `compressed_chunks` 大於 `0`：停止執行本指南。壓縮已把這些 chunk 的資料改寫到 TimescaleDB 的內部壓縮 chunk，本指南的步驟不適用。啟用壓縮屬於另一個方案，見 [GitHub #503](https://github.com/shiroki9979/shiro-mlops/issues/503)。
- `toast_size` 遠大於 `table_size`：需要執行，繼續第 3 節。現存欄位都是短字串與數值，單列只有約 100 bytes，不會存進 TOAST，因此 TOAST 幾乎都是已移除欄位的殘值。
- `toast_size` 只有每個 chunk 約 8 kB（例如 15 個 chunk 共約 120 kB）：已回收或從未累積殘值，不需執行。

---

## 3. 執行前量測

```bash
docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
  "SELECT pg_size_pretty(table_bytes) AS table_size,
          pg_size_pretty(index_bytes) AS index_size,
          pg_size_pretty(toast_bytes) AS toast_size,
          pg_size_pretty(total_bytes) AS total_size
   FROM hypertable_detailed_size('raw_taipower_unit_generation_snapshot');" -c \
  "SELECT COUNT(*) AS rows FROM raw_taipower_unit_generation_snapshot
   WHERE observed_at < date_trunc('day', now());" -c \
  "SELECT pg_size_pretty(pg_database_size(current_database())) AS database_size;" \
  | tee reclaim-unit-payload-before.txt
```

列數只計算今天以前的資料，因為排程在執行期間仍會寫入今天的 slot，計入的話前後列數會對不上。請將輸出檔保存在版本控制之外，第 6 節比對時使用。

---

## 4. 確認磁碟空間

`VACUUM FULL` 把每個 chunk 改寫成新檔案，commit 時才刪除舊檔案，因此執行期間需要額外的暫存空間。逐 chunk 執行時，同一時間只有一個 chunk 在改寫。改寫只複製現存欄位，實際需要的空間約等於該 chunk 的 table 加 index；以下採較保守的門檻：可用空間大於最大單一 chunk 的總大小（含 TOAST）。

```bash
docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
  "SELECT pg_size_pretty(MAX(total_bytes)) AS largest_chunk
   FROM chunks_detailed_size('raw_taipower_unit_generation_snapshot');"
docker exec shiro_postgres sh -c 'df -h "$PGDATA"'
```

`df` 的 `Available` 應大於 `largest_chunk`。容器內的 `df` 的 `Mounted on` 欄可能顯示其他路徑，只看 `Available` 即可。空間不足時，先釋放 volume 空間再繼續。

---

## 5. 逐 chunk 執行 `VACUUM FULL`

```bash
docker exec -i shiro_postgres psql -U postgres -d shiro_timeseries -v ON_ERROR_STOP=1 <<'SQL'
\timing on
SET lock_timeout = '5s';
SELECT format('VACUUM FULL %s', chunk)
FROM show_chunks('raw_taipower_unit_generation_snapshot') AS chunk
ORDER BY chunk \gexec
SQL
```

- `\gexec` 依序把每個 chunk 的 `VACUUM FULL` 當成獨立語句執行，每個 chunk 各自是一個交易。`VACUUM FULL` 不能在交易區塊內執行，因此不要加 `-1` 或 `--single-transaction`。
- 每個 chunk 的耗時會印在 `Time:` 那一行。改寫只讀取資料列本身，不讀取舊的 TOAST，耗時取決於 table 大小，不取決於 TOAST 大小。
- 出現 `canceling statement due to lock timeout` 時，表示該 chunk 正在被寫入或查詢。`ON_ERROR_STOP` 會讓指令在這裡停下，已完成的 chunk 不受影響。等一兩分鐘後重新執行本節即可；已改寫的 chunk 只剩現存欄位，再改寫一次很快。
- 中途中斷（例如按 Ctrl+C 或連線中斷）時，只有當下那個 chunk 會回滾，同樣重新執行本節即可。

---

## 6. 執行後驗證

1. 重跑第 3 節的查詢，輸出存成 `reclaim-unit-payload-after.txt`，與執行前比對：

   - `toast_size` 降到每個 chunk 約 8 kB。
   - `table_size` 與 `index_size` 可能略降，因為改寫會一併整理頁面。
   - `rows` 與執行前相同。
   - `database_size` 約減少執行前後 `toast_size` 的差距。

2. `toast_size` 沒有降到預期時，找出仍有殘值的 chunk：

   ```bash
   docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
     "SELECT chunk_schema || '.' || chunk_name AS chunk,
             pg_size_pretty(toast_bytes) AS toast_size
      FROM chunks_detailed_size('raw_taipower_unit_generation_snapshot')
      WHERE toast_bytes > table_bytes
      ORDER BY chunk_name;"
   ```

   有回傳列時，重新執行第 5 節。

---

## 7. 確認排程寫入正常

等下一個 10 分鐘 tick 執行完後，確認機組快照與 batch header 都有寫入同一個最新 slot：

```bash
docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
  "SELECT (SELECT MAX(observed_at) FROM raw_taipower_unit_generation_snapshot) AS latest_snapshot,
          (SELECT MAX(observed_at) FROM raw_taipower_unit_generation_batch) AS latest_batch;"
```

預期兩欄相同，且為最近一個 10 分鐘 slot；該 tick 的 run 若仍在執行，則為前一個 slot。若不同或過舊，到 Dagster UI（`http://localhost:3000`）查看最近一次 `taipower_supply_demand_snapshot_job` 的 run 是否失敗，以及失敗原因。
