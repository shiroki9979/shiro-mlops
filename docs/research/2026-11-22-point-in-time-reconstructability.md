# 各入庫資料表能否重建「T 時點所知」盤點

> - Created: 2026-11-22
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #273](https://github.com/shiroki9979/shiro-mlops/issues/273)、[GitHub #270](https://github.com/shiroki9979/shiro-mlops/issues/270)、[GitHub #276](https://github.com/shiroki9979/shiro-mlops/issues/276)

本調查對應 [#273](https://github.com/shiroki9979/shiro-mlops/issues/273)（地圖 [#270](https://github.com/shiroki9979/shiro-mlops/issues/270)）；決定留給 [#276](https://github.com/shiroki9979/shiro-mlops/issues/276)。

- 調查基準：`origin/dev` `d1f30bf`（2026-11-22）

結論先講：**現有所有 point-in-time 參數都只篩選資料時間（小時標籤、來源觀測時間、來源發布時間），沒有一個篩選「寫進本系統的時間」**；這個設計只在 T 當下執行時正確。以過去的 T 回溯查詢時，只有 `raw_cwa_observation_batch` 與兩張已發布預報表能完整重建 T 時點所知；台電三種快照與 CWA 預報版本在「同鍵不被重寫」的條件下可以近似重建；`raw_taipower_load` 與 `raw_cwa_station_observation` 的舊值會被覆寫，表內只剩目前值，要靠上游原始保存物重算。各表的 `created_at` 是首次寫入時間，是現成唯一可當知悉時間的欄位，但沒有任何讀取介面使用它。

---

## 0. 方法與名詞

- **一手來源**：本 repo 程式碼，包括 `src/shiro_mlops/core/sql/01_init_hypertables.sql`、`core/database.py`、`core/storage_time.py`、`data/*_repository.py`、`data/repository.py`、`data/hourly_actual_load.py`、`data/weather_resolution.py`、`data/cwa_client.py`、`data/issued_forecast*.py`、`pipelines/assets.py`、`pipelines/schedules.py`、`pipelines/issued_forecast.py`、`tasks/runner.py`、`lab/snapshot.py`。文件與程式碼不一致時以程式碼為準，差異集中列於 §5。
- **實測**：以 SQLite in-memory engine 對 `TimeSeriesRepository` 執行一次性探測腳本（未進版控）：同一小時負載寫兩次、同一 CWA 預報版本寫兩次、同一測站觀測以不同批次寫兩次，再讀回欄位。文中標「實測」者即此結果。未連線正式 TimescaleDB，因此沒有量測任何延遲分布或覆寫頻率（§8）。
- **兩種時間**：
  - **資料時間**：資料所描述的時刻，例如 `time`（負載小時起點）、`observed_at`（測站觀測時間）、`source_time`（台電來源時間）、`issued_at`／`source_updated_at`（氣象署發布與更新時間）、`valid_from`（預報有效時間）。
  - **知悉時間**：資料寫進本系統資料庫的時刻。現有欄位只有每張表的 `created_at`，以及氣象署兩張 header 表的 `fetched_at`。台電快照的 `observed_at` 是排程 tick 取整的擷取 slot，性質接近知悉時間（§3.2）。
- **「重建 T 時點所知」**：只取知悉時間不晚於 T 的列，並取回它在 T 時的值。對推算序列再分兩種：「T 時點資料表實際存有的值」，以及「以 T 前已保存的快照可推算的值」。[GLOSSARY](../../GLOSSARY.md)「有效逐時觀測」把事後以已保存快照推算出的小時同樣視為有效，所以後者在領域語意上成立。

## 1. 共通事實

1. **`created_at` 是首次寫入時間**。每張表的 DDL 都有 `created_at TIMESTAMPTZ DEFAULT NOW()`，而所有 `ON CONFLICT ... DO UPDATE SET` 都沒有列出 `created_at`，因此重寫不會改它（實測）。各表建立時的 DDL 就已含 `created_at`（建表 commit：`fc1a849`、`dd8831b`、`1e2c43a`、`c7cd102`）。
   - TimescaleDB 的 `NOW()` 是 transaction 開始時間（微秒）。SQLite 轉成 `CURRENT_TIMESTAMP`（`core/database.py:216`），存成 `YYYY-MM-DD HH:MM:SS`（UTC、秒精度、不帶 `+00:00`，實測），與應用程式經 `storage_time` 寫入的 `YYYY-MM-DD HH:MM:SS[.ffffff]+00:00` 不同。[資料契約 §3](../reference/data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 已註明 DDL 預設值不在 `storage_time` 規則內。
   - 沒有任何讀取介面以 `created_at` 篩選。三個台電快照 repository 的 SELECT 連 `created_at` 都不取（例如 `data/taipower_regional_supply_demand_repository.py:143-152`）。
2. **沒有刪除路徑**。程式碼沒有 `DELETE`、`TRUNCATE` 或 retention policy。唯一的列刪除是操作人員依[移除 d015046 時期舊負載資料列](../how-to/remove-legacy-d015046-load-rows.md)手動執行；唯一的批次 `UPDATE` 是預測對象遷移（`core/database.py:166-191`）。
3. **TimescaleDB 與 SQLite**：SQLite schema 由同一份 DDL 只取 `CREATE TABLE` 轉換，`create_hypertable` 與 `ALTER TABLE` 不執行（`core/database.py:194-219`）。寫入 SQL 兩邊共用，主鍵與 upsert 語意一致；唯一分歧的寫入是舊 CWA 氣象遷移（SQLite 用 `INSERT OR IGNORE`，PostgreSQL 用 `ON CONFLICT DO NOTHING`，效果相同，`core/database.py:119-134`）。兩邊的差異只在時刻的儲存形式與 `created_at` 預設值（上一點）。以下各表若未另註，即為一致。
4. **排程決定資料時間與知悉時間的落差**：

   | 寫入者 | cron（`Asia/Taipei`） | 時間來源 | 位置 |
   | :--- | :--- | :--- | :--- |
   | 台電全台／區域／機組快照 | `*/10 * * * *` | `observed_at` = tick 取整至 10 分；`run_key` 即此值 | `pipelines/schedules.py:123-140`、`data/taipower_supply_demand.py:89-107` |
   | 手動 materialize 上列快照 | 無 | `observed_at` = 執行當下取整至 10 分 | `data/taipower_supply_demand.py:94-98` |
   | CWA 測站觀測 | `10 * * * *` | `fetched_at` = 收到回應後的現在時間 | `pipelines/schedules.py:71-76`、`data/cwa_client.py:274` |
   | CWA 鄉鎮預報 | `40 * * * *` | `fetched_at` 同上；版本身分取自來源 | `pipelines/schedules.py:86-91`、`data/cwa_client.py:449` |
   | 全台逐時實際負載推算 | `5 * * * *` | 重算窗由 tick 決定 | `pipelines/schedules.py:151-169` |
   | 已發布預報 | `15 * * * *` | `issued_at` = tick | `pipelines/issued_forecast.py:225-229` |

## 2. 總表

| 資料表 | 主鍵 | 寫入方式 | 可當知悉時間的欄位 | 能否重建 T 時點所知 |
| :--- | :--- | :--- | :--- | :--- |
| `raw_taipower_load` | `(time, subject)` | upsert，覆寫 `load_mw`、`source` | `created_at` | 部分：表內舊值不保留；可由區域快照重算（§3.1） |
| `raw_taipower_regional_supply_demand_snapshot` | `(observed_at, region)` | upsert，同 slot 重跑時覆寫 | `observed_at`（slot）、`created_at` | 部分：同 slot 未被重寫時可以（§3.2） |
| `raw_taipower_supply_demand_snapshot` | `(observed_at)` | upsert | 同上 | 部分：同上（§3.3） |
| `raw_taipower_unit_generation_snapshot` | `(observed_at, unit_type, unit_name)` | upsert | 同上 | 部分：同上（§3.4） |
| `raw_cwa_observation_batch` | `(fetched_at)` | 語法為 upsert，實際每次擷取新增一列 | `fetched_at`、`created_at` | 可以（§3.5） |
| `raw_cwa_station_observation` | `(observed_at, station_id)` | upsert；氣溫、濕度 `COALESCE`，其餘覆寫 | `created_at` | 部分：單靠此表不行，須回到批次原始回應（§3.6） |
| `raw_cwa_forecast_release` | `(dataset_id, issued_at, source_updated_at)` | upsert，同版本重抓覆寫 `fetched_at`、`status`、`missing_geocodes`、`raw_payload` | `created_at`（`fetched_at` 是最後一次擷取） | 部分：版本並存，首次入庫只剩 `created_at`（§3.7） |
| `raw_cwa_township_forecast` | `(dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode)` | upsert，覆寫 typed 值 | `created_at` | 部分：同上（§3.8） |
| `issued_forecast` | `(issued_at)` | 只新增（`ON CONFLICT DO NOTHING`） | `issued_at`、`created_at` | 可以；但當時的輸入不保存（§3.9） |
| `issued_forecast_step` | `(issued_at, target_hour)` | 只新增，與 header 同 transaction | 同 header | 可以（§3.9） |
| `legacy_cwa_weather` | `(time, location)` | 不再寫入；遷移時 `DO NOTHING` | `created_at`（遷移時沿用舊表） | 不行，也不在正式消費範圍（§3.10） |

## 3. 各表細節

### 3.1 `raw_taipower_load`（全台逐時實際負載）

- **用途**：ML 任務的目標序列與遞迴預報起點；唯一來源為區域供需快照推算（[ADR-0008](../adr/0008-derive-hourly-actual-load-from-regional-snapshots.md)）。DDL `core/sql/01_init_hypertables.sql:7-22`。
- **時間欄位**：`time` 是小時起點，值為 `[time, time + 1h)` 內有效樣本的平均。沒有來源發布時間，沒有擷取時間；只有 `created_at`。
- **主鍵**：`(time, subject)`；`source` 標記推算來源（`regional_snapshot_sum`；NULL 為 d015046 時期舊列）。
- **寫入方式**：`INSERT ... ON CONFLICT (time, subject) DO UPDATE SET load_mw, source`（`data/repository.py:396-404`）。實測：同一小時第二次寫入後 `load_mw` 被改寫，`created_at` 不變。寫入者有兩個：
  - 每小時 :05 的 `raw_taipower_load` asset（`pipelines/assets.py:197-239`）重算最近 `HOURLY_LOAD_RECOMPUTE_HOURS`（預設 3）小時，加上最後已推算小時之後的補算，上限 `HOURLY_LOAD_CATCHUP_MAX_HOURS`（預設 168）（`data/hourly_actual_load.py:69-91`、`core/config.py:84-86`）。排程正常且該小時樣本足夠時，同一小時會被連續三次排程各寫一次，表內留下最後一次的值。
  - 一次性腳本 `scripts/rederive_hourly_actual_load.py`：只寫表內沒有的小時，不覆寫既有列（`scripts/rederive_hourly_actual_load.py:53-75`）。2026-11-16 以此補出 379 小時（ADR-0008 §5）。
- **沒有保存的資訊**：每小時的有效樣本數。`derive_hourly_actual_load` 會算 `sample_count`（`data/hourly_actual_load.py:129-137`），但 `upsert_taipower_load` 只寫 `time, subject, load_mw, source`（`data/repository.py:386-394`）。推算門檻 `HOURLY_LOAD_MIN_SAMPLES` 也沒有逐列記錄。
- **判定**：
  - 「T 時點資料表存有的值」：**部分可以**。某小時 T 時是否已在表內可以用 `created_at <= T` 近似；但之後重算覆寫的值無法還原，一次性補算的列其 `created_at` 是補算當天。
  - 「以 T 前已保存快照可推算的值」：**部分可以**。推算是純函式（`data/hourly_actual_load.py:111-138`），條件是：(1) 以快照的 `observed_at` 或 `created_at` 篩選 T 前已入庫者，現有 `fetch_by_source_time` 只依 `source_time` 篩選（§4.1）；(2) 只產出 `time + 1h <= T` 的小時；(3) 快照沒有被同 slot 重跑重寫（§3.2）；(4) 採用當時的門檻與推算規則，這兩者都沒有存在表內。
  - 兩種值的已知差異來源：推算在 :05 才寫入（T 落在整點到 :05 之間時，上一小時可推算但還不在表內）；擷取或推算中斷後的補算；超過 168 小時上限、由一次性腳本補出的小時（ADR-0008 §5 所列 2026-09-06 起的快照，以及 `2026-10-30 23:00`、`2026-11-09 02:00`）；重算窗之後才入庫的晚到樣本。
  - 旁證：ADR-0008 §5 記錄 2026-11-16 以同一規則重算既有 854 小時，與已存值的最大差為 7e-12 MW，即當時表內值與全量重算一致。

### 3.2 `raw_taipower_regional_supply_demand_snapshot`（台電區域供需快照）

- **用途**：全台逐時實際負載唯一的推算輸入；也供 lab 推算代表點權重（`lab/regional_weights.py:121`）。DDL `core/sql/01_init_hypertables.sql:163-180`。
- **時間欄位**：`source_time` 是來源 CSV 的 `時間`（來源時間）；`observed_at` 是排程 tick 取整到 10 分的擷取 slot。實際抓取在 slot 之後，含重試最多約 110 秒（10、30、70 秒退避，`pipelines/assets.py:79-86`）。沒有獨立的擷取完成時間，只有 `created_at`。
- **主鍵**：`(observed_at, region)`。
- **寫入方式**：upsert，覆寫 `source_time`、`generation_wan_kw`、`load_wan_kw`、`raw_payload`（`data/taipower_regional_supply_demand_repository.py:50-73`）。排程以 `run_key = observed_at` 去重（`pipelines/schedules.py:137-140`），同一 tick 不會由排程跑兩次；會重寫的情境是手動 materialize 落在已有排程 run 的同一 10 分 slot（`data/taipower_supply_demand.py:94-98`），或以相同 config 重新執行。`raw_payload` 只存該區那一列 CSV 欄位（`data/taipower_regional_supply_demand.py:134`）。
- **判定**：**部分可以**。`observed_at <= T` 就是 T 前排程擷取的 slot，誤差為 slot 到實際寫入的秒級延遲。同 slot 被重寫時，前一次擷取的樣本（可能是不同 `source_time`）遺失，且表內看不出曾被重寫（`created_at` 不變）。

### 3.3 `raw_taipower_supply_demand_snapshot`（台電電力供需快照）

- **用途**：保存與營運資料檢視；不得成為訓練特徵輸入。DDL `core/sql/01_init_hypertables.sql:130-160`。
- **時間欄位**：`observed_at` 為擷取 slot；`source_publish_time` 是來源 `publish_time`（預估尖峰的發布時間，可為 NULL）；`yday_date`、`real_hr_peak_time` 是內容欄位。目前用電 `curr_load` 沒有來源時間（[台電逐時負載來源調查](2026-09-16-taipower-hourly-actual-load-source.md)）。
- **主鍵**：`(observed_at)`；upsert 覆寫全部欄位（`data/taipower_supply_demand_repository.py:88-150`）；`raw_payload` 存完整回應。
- **判定**：**部分可以**，條件同 §3.2。

### 3.4 `raw_taipower_unit_generation_snapshot`（台電機組即時淨發電量快照）

- **用途**：保存與營運資料檢視；不得成為訓練特徵輸入。DDL `core/sql/01_init_hypertables.sql:183-203`。
- **時間欄位**：`source_time` 是來源 `DateTime`；`observed_at` 為擷取 slot；`created_at`。
- **主鍵**：`(observed_at, unit_type, unit_name)`；upsert 覆寫（`data/taipower_unit_generation_repository.py:48-79`）；每列的 `raw_payload` 都存整份回應（`data/taipower_unit_generation.py:197`）。
- **判定**：**部分可以**，條件同 §3.2。

### 3.5 `raw_cwa_observation_batch`（氣象署觀測批次）

- **用途**：每次觀測 API 成功回應保存一筆 header 與完整回應。DDL `core/sql/01_init_hypertables.sql:44-51`（一般表，非 hypertable）。
- **時間欄位**：`fetched_at` 是 `parse_observation_batch` 取的 `datetime.now(Asia/Taipei)`（`data/cwa_client.py:274`），於 HTTP 回應之後呼叫（`data/cwa_client.py:656-661`），即收到回應的時間；另有 `created_at`。
- **主鍵**：`(fetched_at)`。寫入語法是 `ON CONFLICT (fetched_at) DO UPDATE`（`data/repository.py:446-456`），但 `fetched_at` 每次擷取都是新的微秒時刻，實際上每次新增一列（實測兩次擷取得到兩列）。批次不完整時照樣寫入，asset 失敗後重試會再寫一列（`pipelines/assets.py:95-105`）。
- **`raw_payload`**：完整回應。請求只帶 `Authorization`，沒有以測站篩選（`data/cwa_client.py:680-686`）；回應實際涵蓋哪些測站取決於 API 預設，本次未驗證。
- **判定**：**可以**。`fetched_at <= T`（或 `created_at <= T`）的批次，就是 T 前系統收到的全部觀測回應，可用 `parse_observation_batch` 重新解析，allowlist 也可替換。限制是目前沒有任何 repository 方法讀這張表，只有營運資料檢視器讀（`service/data_explorer/datasets/audits.py`、`service/data_explorer/catalog.py:206-224`）。

### 3.6 `raw_cwa_station_observation`（氣象署逐時測站觀測）

- **用途**：訓練與觀測型任務的天氣、降級預報的替代資料。DDL `core/sql/01_init_hypertables.sql:53-74`。
- **時間欄位**：`observed_at` 是來源 `ObsTime`（來源時間）；沒有指回批次的欄位或 `fetched_at`；只有 `created_at`。
- **主鍵**：`(observed_at, station_id)`。
- **寫入方式**：upsert。`temperature_c`、`relative_humidity_pct` 用 `COALESCE(EXCLUDED, 舊值)`，新值為 NULL 時保留舊值；`air_pressure_hpa`、`precipitation_mm`、`wind_speed_m_s`、`wind_direction_deg`、`station_name`、`town_code` 直接覆寫，新值為 NULL 也會蓋掉舊值（`data/repository.py:457-478`）。實測：第二批的氣溫與氣壓皆為 NULL 時，氣溫保留 25.0，氣壓由 1010.0 變為 NULL。
- **判定**：**部分可以**（單靠此表）。`observed_at <= T` 是來源時間；觀測在每小時 :10 才擷取，T 落在整點到 :10 之間時，該整點的觀測在 T 時還沒有入庫；值也可能在 T 之後被補上或覆寫。精確重建須回到 §3.5 的批次原始回應。

### 3.7 `raw_cwa_forecast_release`（氣象署鄉鎮預報版本 header）

- **用途**：每個預報版本一筆 header 與完整原始 XML。DDL `core/sql/01_init_hypertables.sql:77-87`（一般表）。
- **時間欄位**：`issued_at` 是來源 `IssueTime`（發布時間）；`source_updated_at` 是來源 `Update`；`fetched_at`；`created_at`。
- **主鍵**：`(dataset_id, issued_at, source_updated_at)`，因此不同發布或更新的版本並存，不互相覆寫。
- **寫入方式**：每小時 :40 兩個預報產品都重新抓取並 upsert，**不先檢查版本是否已存在**（`pipelines/assets.py:114-131`）。同版本重抓時覆寫 `fetched_at`、`status`、`missing_geocodes`、`raw_payload`（`data/repository.py:570-585`）。實測：同一版本第二次寫入後，`fetched_at` 變成第二次的時間、`raw_payload` 變成第二次的內容，`created_at` 不變。這與資料契約的描述不符（§5）。
- **判定**：**部分可以**。
  - 「T 前氣象署已發布、且系統曾保存的最新版本」：可以，即現有 `issued_before`／`source_updated_before` 的語意（§4.1）。
  - 「T 時點系統已入庫的最新版本」：資料面可用 `created_at <= T`（首次寫入時間）取得，介面不支援；`fetched_at` 是最後一次擷取時間，不能用。
  - 同一版本的內容若在 `Update` 不變的情況下改變，只留下最後一次的內容（是否發生過未驗證）；`status` 由 `incomplete` 轉為 `complete` 的過程只留最後狀態。

### 3.8 `raw_cwa_township_forecast`（氣象署鄉鎮預報版本的逐點資料）

- **用途**：預報天氣與降級判定的主要來源。DDL `core/sql/01_init_hypertables.sql:89-117`；hypertable 以 `valid_from` 分區。
- **時間欄位**：`valid_from`／`valid_to`（有效時間）；`issued_at`／`source_updated_at`（所屬版本）；`created_at`。
- **主鍵**：`(dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode)`。
- **寫入方式**：upsert，覆寫 typed 值（`data/repository.py:586-611`；實測氣溫 20.0 變為 21.0）。同版本重抓時若補進先前缺漏的行政區，新列的 `created_at` 較晚。
- **判定**：**部分可以**，條件同 §3.7。預報版本回退在每個產品內取「最新一個含該行政區列的版本」（`data/repository.py:234-254`、`data/repository.py:272-297`）；回溯查詢時，T 之後才補進的行政區列也會被當成 T 時可用。

### 3.9 `issued_forecast`、`issued_forecast_step`（已發布預報）

- **用途**：預報實績與預報檢視的來源（[ADR-0013](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md)）。DDL `core/sql/01_init_hypertables.sql:206-230`；header 為一般表，步數為 hypertable，以 `issued_at` 分區。
- **時間欄位**：`issued_at` 是排程 tick，也是預報的 `as_of`；`load_anchor`；`target_hour`；`created_at`。
- **主鍵**：header `(issued_at)`；步數 `(issued_at, target_hour)`。
- **寫入方式**：header `ON CONFLICT (issued_at) DO NOTHING`，header 寫入成功才在同一 transaction 寫步數（`data/issued_forecast_repository.py:15-30`、`data/issued_forecast_repository.py:67-98`）。只有排程 tick 啟動的 run 會寫入，重新執行的 run 直接失敗（`pipelines/issued_forecast.py:121-144`）。
- **判定**：**可以**。`issued_at <= T` 就是 T 前已發布的預報；若要以寫入完成為準，用 `created_at`。但「當時用了什麼輸入」沒有保存：
  - 天氣值與天氣來源明文不存（[資料契約 §3](../reference/data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 第 10 項）；負載歷史也不存。
  - 模型只記 `model_sha256`。本機模型目錄只保留每個任務目前一版，安裝新版時替換（`tasks/model_store.py:32-34`、`tasks/model_store.py:166-219`）；舊版只能靠訓練時上傳的 MLflow artifact（`pipelines/tracking.py:38-42`），MLflow 不可用時可能沒有。
- **讀取介面**：`fetch_issued_forecast(issued_at)` 與 `fetch_latest_issued_forecast()`，沒有「T 前最新一份」的參數（§4.1）。

### 3.10 `legacy_cwa_weather`

- DDL `core/sql/01_init_hypertables.sql:26-41`（`:120-127` 重複宣告）。只由遷移寫入（`core/database.py:105-137`），之後沒有寫入者；沒有 `StationId` provenance，也沒有擷取時間，`created_at` 沿用舊表。
- **判定**：**不行**；依[資料契約 §3.1](../reference/data-contracts.md#31-cwa-既有資料遷移)本來就不得成為正式消費端的資料來源。

## 4. 讀取介面中的 point-in-time 參數

### 4.1 `TimeSeriesRepository`

| 方法 | 位置 | point-in-time 參數 | 篩選欄位與語意 |
| :--- | :--- | :--- | :--- |
| `fetch_latest_load(subject, source, at_or_before)` | `data/repository.py:689` | `at_or_before` | `time <= at_or_before`（`data/repository.py:97-99`），依小時標籤而非寫入時間 |
| `summarize_hourly_load_accumulation(subject, at_or_before)` | `data/repository.py:723` | `at_or_before` | 推算列 `time <= at_or_before`；舊列計數不受時間篩選（`data/repository.py:734`） |
| `fetch_load_range(start_time, end_time, subject, source)` | `data/repository.py:648` | 無（runner 以 `end_time = as_of` 當作 PIT） | `time` 閉區間 `[start, end]` |
| `fetch_cwa_forecast_rows(geocode, dataset_id, issued_before, source_updated_before, valid_start, valid_end, include_adjacent_points)` | `data/repository.py:617` | `issued_before`、`source_updated_before` | `issued_at <= issued_before`、`source_updated_at <= source_updated_before`（`data/repository.py:190-203`）；同時給 `geocode` 與 `issued_before` 時，每個產品只取最新一個含該行政區列的版本，即預報版本回退 |
| `fetch_cwa_station_observations(start_time, end_time, station_id)` | `data/repository.py:485` | 無（`end_time` 當作 PIT） | `observed_at` 閉區間（來源觀測時間） |
| `fetch_weather_range(start_time, end_time, reference_point)` | `data/repository.py:753` | 無 | 包裝上一列，只回傳 `temperature`、`relative_humidity` |
| `fetch_regional_supply_demand_snapshots_by_source_time(start, end)` | `data/repository.py:832` → `data/taipower_regional_supply_demand_repository.py:125` | 無 | `source_time` 半開 `[start, end)`；沒有 `observed_at` 上限 |
| `fetch_supply_demand_snapshot(observed_at)`、`fetch_regional_supply_demand_snapshots(observed_at)`、`fetch_unit_generation_snapshots(observed_at)` | `data/repository.py:814`、`:826`、`:844` | 無 | 單一 slot 等值查詢，沒有範圍查詢 |
| `fetch_issued_forecast(issued_at)`、`fetch_latest_issued_forecast()` | `data/repository.py:854`、`:858` | 無 | 前者等值，後者取全表最新 |
| `fetch_track_record_pairs(window)` | `data/repository.py:862` | 無 | `target_hour` 窗與 `issued_at` 上下界；配對的實際負載取目前表內值 |

- `raw_cwa_observation_batch`、`legacy_cwa_weather` 沒有任何讀取方法；`raw_cwa_forecast_release` 只在版本選取內部被查詢（`data/repository.py:272-297`）。
- 沒有任何方法以 `created_at` 或 `fetched_at` 篩選。
- `fetch_latest_load` 的 docstring 寫「`at_or_before` ignores rows persisted after a point-in-time decision」（`data/repository.py:695-700`），但程式依 `time` 篩選。實測：`at_or_before = 10:15` 回傳 `10:00` 小時；該小時 11:00 才結束、11:05 才推算寫入。
- 營運資料檢視器的 `status(as_of)`（`service/data_explorer/catalog.py:89`）只用於新鮮度判定，不是資料的 point-in-time 讀取。

### 4.2 `TaskRuntime` 與 runner

`TaskRuntime` 只包一個 `repository`（`tasks/runner.py:55-59`），所以 runner 的 point-in-time 能力就是 §4.1 的組合：

| 函式 | 位置 | 參數 | 讀取內容 |
| :--- | :--- | :--- | :--- |
| `check_training_readiness(task, runtime, *, as_of=None)` | `tasks/runner.py:133` | `as_of`（可省略） | `summarize_hourly_load_accumulation(at_or_before=as_of)`（`tasks/accumulation.py:61-70`） |
| `load_training_data(task, runtime, *, as_of)` | `tasks/runner.py:142` | `as_of` | 負載 `time <= as_of`；觀測天氣取第一到最後一個負載小時（含端點） |
| `train_task(task, runtime, *, as_of)` | `tasks/runner.py:163` | `as_of` | 同上 |
| `load_observed_weather(task, runtime, *, start, end)` | `tasks/runner.py:204` | 無 | 時間窗內各代表點觀測，合成加權天氣 |
| `monitor_task(task, runtime, metrics, *, as_of)` | `tasks/runner.py:228` | `as_of` | 累積摘要與 `fetch_latest_load(at_or_before=as_of)` |
| `check_task_ready(task, model, runtime, *, as_of)`、`predict_task(task, model, runtime, *, as_of, horizon_hours)` | `tasks/runner.py:254`、`:267` | `as_of` | 起點 `fetch_latest_load(at_or_before=as_of)`（`tasks/runner.py:525-539`）；歷史 `fetch_load_range(起點 - lookback, 起點)`（`tasks/runner.py:542-560`）；預報天氣 `resolve_weather(as_of=as_of)`（`tasks/runner.py:398-423`） |
| `resolve_weather(repository, *, reference_point, start_time, horizon_hours, as_of, fields)` | `data/weather_resolution.py:152` | `as_of` | 預報 `issued_at`、`source_updated_at <= as_of`，再以提供數值的版本判定七小時新鮮度；替代觀測取 `observed_at` 於 `[start - 366 日, as_of]`（`data/weather_resolution.py:173-188`） |

### 4.3 共同語意與回溯時的偏差

所有 point-in-time 參數篩選的都是**資料時間**，沒有一個篩選**知悉時間**。`pipelines/issued_forecast.py:1-11` 的模組說明明示這個設計：「load is filtered by its hourly timestamp rather than by when it was stored」，所以只在 T 當下執行時正確，並以禁止重新執行發布 run 來保護（`pipelines/issued_forecast.py:121-144`）。若以過去的 T 對現在的資料庫查詢，已知偏差如下：

1. **負載小時標籤**：`time <= T` 會包含標籤為 `floor(T)` 的小時，該小時在 T 時尚未結束（實測 10:15 取得 10:00）。對 `predict_task` 而言，回溯得到的負載起點比當時晚一小時；[資料契約 §5.1](../reference/data-contracts.md#51-預報實績-forecast_track_record) 記載正常營運下負載起點至少落後發布時刻一小時。對 `load_training_data` 而言，查詢時若標籤為 `floor(as_of)` 的小時已推算入庫，會多含這一小時的負載與該小時的觀測天氣。
2. **負載值**：取到的是目前值，不是 T 時的值（§3.1）；T 之後才由一次性腳本補出的小時也會出現。
3. **觀測**：`observed_at <= T` 包含 T 時尚未擷取（每小時 :10）的觀測，值為目前值（§3.6）。
4. **預報版本**：包含 `issued_at`、`source_updated_at <= T` 但系統在 T 之後才第一次抓到的版本（排程 :40，擷取中斷時更久），以及 T 之後才補進的行政區列（§3.7、§3.8）。落差分布未量測。

## 5. 文件與程式碼不一致（以程式碼為準）

| 文件位置 | 文件寫法 | 程式碼行為 |
| :--- | :--- | :--- |
| [資料契約 §3](../reference/data-contracts.md#3-地端時序資料庫模型-timescaledb-hypertables) 第 4 項 `raw_cwa_forecast_release` | `fetched_at` 為「首次取得此版本的時間」；主鍵「每小時檢查時以此去重」 | asset 不檢查版本是否已存在（`pipelines/assets.py:114-131`）；同版本重抓覆寫 `fetched_at`、`status`、`missing_geocodes`、`raw_payload`（`data/repository.py:579-583`）。首次取得時間只剩 `created_at` |
| 同上第 2 項 `raw_cwa_observation_batch` | `fetched_at` 為「實際開始擷取時間」 | 收到 HTTP 回應後才取現在時間（`data/cwa_client.py:274`、`data/cwa_client.py:656-661`） |
| 同上第 3 項 `raw_cwa_station_observation` | 「重抓同一來源觀測時更新同一筆資料」 | 氣溫、濕度 `COALESCE` 保留舊值；其他欄位以新值（含 NULL）覆寫（`data/repository.py:468-477`） |
| `fetch_latest_load` docstring（`data/repository.py:695-700`） | `at_or_before` 忽略決策時點之後才寫入的列 | 依小時標籤 `time` 篩選，不看寫入時間（實測） |
| [資料契約 §4](../reference/data-contracts.md#4-feast-特徵庫視圖-feature-view-schema)「時間正確性」 | runner 以明確 `as_of` 讀取「`as_of` 以前」的目標序列 | 實作為含端點的 `time <= as_of`（`data/repository.py:97-99`），包含 `as_of` 當小時 |

## 6. 現有訓練表快照涵蓋的資料

`write_snapshot`（`lab/snapshot.py:43-66`）就是 `load_training_data(as_of)` 加上 `training_table`，寫成不可覆寫的 parquet。

- **涵蓋**：
  - 目標：`datetime`、`subject`、`load_mw`，僅 `source = regional_snapshot_sum` 且 `time <= as_of`；凍結時若標籤為 `floor(as_of)` 的小時已入庫，也會被納入（§4.3）。
  - 天氣：任務 `weather.fields` 的加權觀測天氣，時間窗為第一到最後一個負載小時；只有每個代表點在同一整點皆有值時才有加權值（ADR-0012）。欄位目前只能是 `temperature`、`relative_humidity`（`tasks/definition.py:34`）。
  - parquet attrs 記錄代表點、權重與欄位（`lab/snapshot.py:63`、`lab/snapshot.py:119-126`）。
- **未涵蓋**：
  - 氣象署鄉鎮預報版本（`raw_cwa_township_forecast`、`raw_cwa_forecast_release`）；因此回測只能用觀測天氣，即[研究空間 §2](../reference/lab.md#2-滾動起點回測labbacktestpy) 的「氣象已知」條件式聲明。
  - 逐代表點觀測（只存加權值，ADR-0012 候選方案 G）、測站的其他欄位（氣壓、降水、風）、allowlist 以外的測站。
  - 台電電力供需快照、區域供需快照、機組快照。`lab/regional_weights.py:121` 直接讀線上資料庫的區域快照，不經凍結。
  - 已發布預報與預報實績。
  - 知悉時間（`created_at`）、每小時有效樣本數、批次完整度、原始回應。
  - 放假日等日曆特徵：由特徵轉換以 `holidays` 套件推得（`features/transformers.py:25`），不在快照內，套件版本由 `uv.lock` 固定。
- **快照 `as_of` 的實際語意**：寫入當下對資料庫做「資料時間不晚於 `as_of`」的查詢，不是「`as_of` 時系統所知」。可重現性來自檔案不可覆寫與報告記錄的 SHA-256，不來自重新查詢；晚些時候以同一 `as_of` 重新凍結，可能因 §4.3 的偏差與事後補算而得到不同內容。

## 7. 取捨（供 #276 參考，不做決定）

| 做法 | 能得到什麼 | 代價與限制 |
| :--- | :--- | :--- |
| A. 以 `created_at` 作為知悉時間篩選，不改 schema | 所有表都有、自建表起即存在；對只新增的表（觀測批次、已發布預報）即精確 | 只是首次寫入時間，之後的覆寫看不到；負載的 `created_at` 反映推算排程與一次性補算的時點，會把「當時可推算但尚未寫入」的小時排除；SQLite 的儲存形式與應用程式時刻不同，測試需另行處理；PostgreSQL 的值是 transaction 開始而非 commit 時間 |
| B. 由原始保存物重算（觀測批次 `raw_payload` 重新解析、區域快照重新推算負載） | 與 GLOSSARY「推算而非回補」一致；推算為純函式，結果可決定 | 需要另以 `observed_at`／`fetched_at` 篩選知悉時間；推算門檻與規則沒有逐列記錄；同 slot 重寫的快照已遺失；重算成本隨歷史增長 |
| C. 把會覆寫的表改為只新增或雙時間（例如加上寫入與失效時間，或另存歷史表） | 可精確回答「T 時表內的值」 | 需要 schema 遷移與寫入路徑改動；改動前已被覆寫的舊值無法找回；儲存量增加 |
| D. 維持凍結檔（現行 lab 作法），擴充凍結範圍 | 不受資料庫後續變動影響，重現性最穩 | 只能凍結「凍結當下」的資料庫狀態，無法事後還原更早的 T；`as_of` 仍是資料時間語意 |
| E. 以資料時間加上排程延遲規則近似知悉時間（例如負載小時 H 視為 H+1h05m 才知道、觀測整點 :10、預報下一個 :40） | 不改 schema、不需新欄位 | 是排程模型而非事實，忽略中斷、重試、手動執行與補算；規則要隨排程同步維護 |

## 8. 未驗證與限制

- 未連線正式 TimescaleDB，以下皆未量測：預報版本 `issued_at` 到 `created_at` 的落差分布、台電快照同 slot 重寫是否發生過、重算窗之後才入庫的晚到樣本頻率、氣象署同一版本內容是否在 `Update` 不變下改變。
- 觀測批次原始回應涵蓋的測站範圍未以實際 API 回應驗證。
- 本盤點只涵蓋資料庫表。Dagster run 與 materialization 紀錄、MLflow、`DATA_DIR` 下的 asset artifact、公開 JSON（[資料契約 §6](../reference/data-contracts.md#6-預報檢視公開-jsonpublished) 載明每次覆寫、不保留歷史）都不在範圍內。
