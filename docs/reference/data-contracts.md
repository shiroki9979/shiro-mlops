# 資料模型與契約 (Data Contracts)

> - Created: 2026-11-20
> - Last Updated: 2027-01-02

---

## 1. 台電用電負載實體 (Taipower Load Schema)

- **資料來源**：由 `raw_taipower_regional_supply_demand_snapshot` 推算之全台逐時實際負載（[ADR-0008](../adr/0008-derive-hourly-actual-load-from-regional-snapshots.md)）；不使用每日尖峰負載、全台供需快照或機組淨發電量。
- **推算契約**：
  - **有效樣本**：以區域快照 `source_time` 識別；同一 `source_time` 重複擷取只計一次；北、中、南、東四區皆存在時才有效，四區 `load_wan_kw` 加總乘以 10 轉為 MW。
  - **逐時聚合**：`datetime` 為小時起點（台灣本地時間），`load_mw` 為 `[datetime, datetime + 1h)` 內有效樣本平均；有效樣本數低於 `HOURLY_LOAD_MIN_SAMPLES`（預設 `4`，每小時最多 6）時該小時缺值，不內插；未結束的小時不產出。
  - **可取得範圍**：只自開始累積區域快照時往後取得，不回補歷史。
- **預測對象**：全台逐時實際負載的預測對象識別碼固定為 `nationwide`（[ADR-0009](../adr/0009-decouple-ml-tasks-via-task-config-and-task-types.md)）。預測對象只識別負載序列本身，與天氣取自哪個氣象代表點無關。
- **欄位契約**：

| 欄位名稱 | 型態 | 單位/範例 | 說明 |
| :--- | :--- | :--- | :--- |
| `datetime` | `datetime64[ns]` | `2026-08-20 14:00:00` | 時間戳記（逐時） |
| `subject` | `str` | `nationwide` | 預測對象識別碼 |
| `load_mw` | `float64` | `39800.0` | 當前系統總用電負載（百萬瓦） |

## 2. 中央氣象署資料實體 (CWA Weather Schemas)

氣象署逐時測站觀測與鄉鎮預報版本為不同資料實體，不得以單一模糊的
`location` 與時間欄位混合識別。兩者的擷取範圍皆由 allowlist 設定；預設涵蓋
臺北、臺中、高雄三個代表點。預設觀測站為臺北 `466920`、臺中 `467490`、
高雄 `467441`。

allowlist 使用單一結構化 mapping 設定，每個項目同時包含對外 alias、`station_id`
與 `geocode`，不得以兩份依賴排序的獨立清單配對。預設 mapping 對齊
`F-D0047-089`／`F-D0047-091` 縣市 `Geocode`：`Taipei: 466920 / 63000000`、
`Taichung: 467490 / 66000000`、`Kaohsiung: 467441 / 64000000`。

allowlist 同時是氣象代表點目錄：任務設定以 alias 引用氣象代表點，載入時由目錄取得其
`station_id` 與 `geocode`；觀測天氣讀取與天氣解析只收解析出的代表點，不再查目錄。
測站編號與鄉鎮代碼不得寫死於目錄以外的程式碼。
動態視界預報目前使用氣象代表點 `Taipei`；引用不存在的 alias 時直接失敗。

### 2.1 氣象署逐時測站觀測

- **資料來源**：中央氣象署 OpenData API `O-A0001-001`。
- **身分契約**：以來源 `StationId` 作為穩定測站識別；測站名稱僅作顯示與跨來源映射，不參與身分判定。
- **時間契約**：以來源 `ObsTime/DateTime` 作為觀測發生時間。
- **Typed 氣象因子**：氣溫、相對濕度、測站氣壓、降水量、風速與風向；無法正規化的其他來源欄位仍保留於完整原始回應。

### 2.2 氣象署鄉鎮預報版本

- **資料來源**：中央氣象署 OpenData 原始檔 API `F-D0047-089`（未來三日）與 `F-D0047-091`（未來一週）。預報 ingestion 必須使用保留 `IssueTime`／`Update` 的原始 XML 檔，不得使用省略版本時間的 flattened REST 回應。
- **身分契約**：以來源 `Geocode` 作為穩定行政區識別；鄉鎮名稱僅作顯示與跨來源映射。
- **版本契約**：同一行政區與預報有效時間的不同發布版本必須並存，不得以新版覆寫舊版；資料身分至少包含預報產品編號、發布時間、有效時間與 `Geocode`。
- **時間契約**：發布時間與預報有效時間分開保存，以支援 point-in-time correct 的預測重現與回測。
- **版本時間驗證**：來源未提供或無法解析 `IssueTime`／`Update` 時，ingestion 必須失敗；不得以擷取時間冒充來源版本時間。
- **Typed 氣象因子**：溫度、露點溫度、體感溫度、相對濕度、降雨機率、風速與風向；天氣現象、舒適度描述及其他來源欄位仍保留於完整原始回應。

## 3. 地端時序資料庫模型 (TimescaleDB Hypertables)

- **資料庫**：`shiro_timeseries` (TimescaleDB / PostgreSQL 15+)
- **時間契約**：
  - 擷取與特徵工程邊界的無時區時間均表示台灣本地時間（`Asia/Taipei`）；帶時區的來源時間保留其原始瞬間。
  - 儲存時刻轉換只經 `shiro_mlops.core.storage_time`，所有 store 與 Data Explorer 皆然：寫入值與查詢參數以 `to_storage_time`（nullable 欄位用 `to_storage_time_or_none`）轉換；半開窗 `[start, end)` 以 `half_open_window` 產生 SQL 條件與參數，無起點的窗以 `window_before` 產生；讀回以 `from_storage_time`、`from_storage_time_series` 轉為無時區的台灣本地時間。
  - 綁定參數一律為帶時區的 UTC，寫入 `TIMESTAMPTZ` 因此不依賴 session `TimeZone`。此規則只適用於應用程式寫入的時刻欄位；DDL 預設值（下一條沒有列出的表的 `created_at`）與 `legacy_cwa_weather` 不在此列，讀回時無時區的儲存值視為 UTC。
  - **知悉時間**（GLOSSARY 知悉時間，[ADR-0018 §2.1](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md#21-point-in-time-語意)）：記在 `created_at`，由程式明確寫入，不依賴 DDL 預設值。
    - **八張擷取資料表**（下述「擷取資料表的寫入規則」）：產出這一列的各回應中最早的抓取時刻。
    - **`raw_taipower_load`**：由推算規則算出，不取寫入時刻，見下一條。
  - **全台逐時實際負載的知悉時間**：由 `derive_hourly_actual_load` 與 `load_mw` 一起算出，只取決於區域快照表的內容，與何時推算、推算幾次無關：
    - 某區在某 `source_time` 的知悉時間，是抓到它的各觀測 slot 的列中最早的 `created_at`；樣本（§1 的有效樣本）的知悉時間是四區中最晚者，也就是四區到齊的時刻。同一 `source_time` 的值仍取最晚的 slot，兩者分開判定。
    - 小時的 `created_at` 是所用樣本中最晚的知悉時間，且不早於該小時結束。樣本都在該小時結束前抓到時，它等於該小時結束。
    - 快照列的 `created_at` 為 `NULL` 時視為儲存損毀並失敗。
    - 推算結果以 `known_at` 欄（台灣本地時間）帶著知悉時間；`HourlyActualLoadStore` 的每一種寫入都取這一欄，缺欄或空值時失敗，不以當下時刻代替。
  - **以知悉時間讀取**：預測輸入的讀取有必填的關鍵字參數 `known_by`，只取 `created_at <= known_by` 的列：`HourlyActualLoadStore.latest_observation`、`HourlyActualLoadStore.series`、`CWAWeatherStore.fetch_cwa_forecast_rows`、`CWAWeatherStore.fetch_cwa_station_observations` 與包裝後者的 `fetch_weather_range`。`known_by=None` 明示讀取全部的列（取最終值），供訓練、排程推算與擷取檢查使用；漏傳 `known_by` 在型別檢查與執行時都會失敗。條件由 `shiro_mlops.core.storage_time.known_by_condition` 產生，同一段 SQL 在 TimescaleDB 與 SQLite 都成立。runner 與 `resolve_weather` 的傳法見 [ML 任務 §3](ml-tasks.md#3-runnerml_tasksrunnerpy)。`CWAWeatherStore.first_forecast_known_at()` 回傳 `raw_cwa_forecast_release` 最早的 `created_at`（沒有預報版本時為 `None`），標準回測以它界定可用起點（[研究空間 §2](lab.md#2-滾動起點回測labbacktestpy)）。
  - NOT NULL 時刻欄位讀到 `NULL` 視為儲存損毀並失敗，不以查詢條件代填；nullable 時刻欄位讀回 `None`。
  - SQLite 只用於測試，時刻以文字保存為單一形式 `YYYY-MM-DD HH:MM:SS[.ffffff]+00:00`（小數秒僅在非零時出現），字串比較、排序與跨表等值 join 因此與 TimescaleDB 的時刻比較一致。測試環境註冊的 SQLite adapter 拒絕無時區或非 UTC 的 datetime 綁定，繞過 `shiro_mlops.core.storage_time` 的寫入或查詢會直接失敗。
- **擷取資料表的寫入規則**：八張擷取資料表是 `raw_cwa_observation_batch`、`raw_cwa_station_observation`、`raw_cwa_forecast_release`、`raw_cwa_township_forecast`、`raw_taipower_supply_demand_snapshot`、`raw_taipower_regional_supply_demand_snapshot`、`raw_taipower_unit_generation_batch`、`raw_taipower_unit_generation_snapshot`。每一列的內容只由「產出過它的回應各在何時抓到」決定，與寫入順序、分幾次寫入無關（[ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md)）。規則由 `src/shiro_mlops/data/fetched_table.py` 的 `FetchedTable.upsert` 實作，八張表共用：
  - **抓取時刻**：收到該次回應的時刻，一律由呼叫端提供；store 與 parser 不取當下時刻，缺少時失敗。氣象署由 `CWAObservationBatch.fetched_at` 與 `CWAForecastRelease.fetched_at` 帶入，台電三個 repository 的 `upsert` 有必填的關鍵字參數 `fetched_at`。地端擷取以 `CWAClient` 與 `src/shiro_mlops/data/fetch_time.py` 的 `fetch_with_receipt_time` 在收到回應後取得。
  - **值**：取抓取時刻最晚的回應；較早的回應晚到時不覆寫。抓取時刻相同時可以覆寫，所以同一回應重寫是冪等的，解析器修正後重新解析同一回應也會生效。
  - **`fetched_at`**：目前的值來自哪個抓取時刻，與值一起更新。
  - **`created_at`**：最早的抓取時刻，與值分開判定；較早的回應晚到時，值不變而 `created_at` 前移。
  - **空值不覆寫的欄位**：`raw_cwa_station_observation` 的 `temperature_c` 與 `relative_humidity_pct` 各自取抓取時刻最晚的非空值，並各以 `temperature_c_fetched_at`、`relative_humidity_pct_fetched_at` 記住它來自哪個抓取時刻；沒有值時為 `NULL`。
  - **缺席的列**：回應裡沒有的測站、行政區、區域或機組，保留舊列與它自己的抓取時刻。
  - **沒有抓取時刻的列**：遷移 `0013_add_row_fetch_times`（§3.4）之前寫入的列，新欄位為 `NULL`，不回填。它們視為最舊，任何寫入都可覆寫（空值仍不覆寫上述兩欄）；`created_at` 只在新寫入的抓取時刻更早時才改變。
  - 情境由 `tests/scenarios/fetch_time.py` 定義，SQLite 與 TimescaleDB（opt-in）共用。
- **Payload 契約**：`raw_payload` 與 `missing_*` 等 `JSONB` 欄位一律以同一份序列化寫入合法 JSON 文字：物件與陣列保存為 JSON 物件與陣列（保留非 ASCII 字元），字串 payload（如氣象署預報原始 XML）保存為 JSON 字串字面值，不得原樣寫入。讀回時 TimescaleDB 的 `JSONB` 與 SQLite 的 `TEXT` 一律以 JSON 文字交給 repository，由對應的反序列化解碼一次還原為原值；engine 不得讓驅動預先解析 `JSONB`，否則字串 payload 會被解碼兩次。
  - **完整回應的四張表**：`raw_cwa_observation_batch`、`raw_cwa_forecast_release`、`raw_taipower_supply_demand_snapshot`、`raw_taipower_unit_generation_batch` 的 `raw_payload` 可為空。現行地端擷取照舊寫入完整回應；匯入寫 SQL `NULL`（不是 JSON 的 `null`），讀回為 `None`。`raw_payload` 與同一列的其他值一起取抓取時刻最晚者，所以較晚的物件匯入後，會把該列由地端擷取存下的完整回應換成 `NULL`：需要這些歷史回應的回填，要在對正式資料庫匯入之前完成。
- **由匯入寫入**：匯入（§9）把台電三種快照的 `observed_at` 記為中繼資料的 slot，氣象署的 `fetched_at` 記為抓取時刻，其餘規則與地端擷取相同。切換前，八張表仍由現行的地端擷取寫入。
- **Schema 版本**：基線 DDL（`src/shiro_mlops/core/sql/01_init_hypertables.sql`）加上依序套用的遷移即為現行 schema（[ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md)），規則見 §3.4。下列主表結構描述現行 schema。
- **主表結構**：
  1. `raw_taipower_load`:
     - `time` (TIMESTAMPTZ, NOT NULL)
     - `subject` (VARCHAR(64), NOT NULL)：預測對象識別碼；全台逐時實際負載為 `nationwide`。
     - `load_mw` (DOUBLE PRECISION, NOT NULL)
     - `source` (VARCHAR(32), NOT NULL)：推算來源；目前唯一值為 `regional_snapshot_sum`。
     - `created_at` (TIMESTAMPTZ DEFAULT NOW())：知悉時間，由該小時所用樣本的知悉時間推算（規則見上方「全台逐時實際負載的知悉時間」），每次寫入都重新計算並覆寫。較早的版本記首次寫入時刻，這些列在排程重算或歷史重算之前保留舊值。
     - **預測對象遷移**：ADR-0009 之前的資料庫以 `location = 'Taipei'` 保存全台負載。遷移 `0003_migrate_taipower_load_subject` 在單一交易內將 `location` 改名為 `subject`，並把 `Taipei` 列改為 `nationwide`；已遷移的資料庫不改動任何列。新建資料庫直接採 `subject`。升級順序見[遷移全台負載預測對象](../how-to/migrate-load-subject-to-nationwide.md)。
     - 啟用推算前須確認並清除 d015046 時期留下的資料列，不得與推算序列混用。既有資料庫升級時只補上可為 `NULL` 的 `source`，不改寫或刪除任何列；`source IS NULL` 即 d015046 時期資料列。清除與補上 `NOT NULL` 由操作人員依[移除 d015046 時期舊負載資料列](../how-to/remove-legacy-d015046-load-rows.md)執行後，才開啟 `hourly_actual_load_schedule`。約束是否已補上由 container smoke check 的 `raw_taipower_load source constraint` 回報（[Dagster 排程規格](dagster-schedules.md)）。
     - **存取**：由全台逐時實際負載 store（`src/shiro_mlops/data/hourly_actual_load_store.py` 的 `HourlyActualLoadStore`）擁有。寫入的每一列由 store 固定帶推算來源；推算序列以台灣本地半開窗 `[start, end)` 讀取，最新推算小時、推算序列與累積盤點都只含推算來源的列，舊列只計入累積盤點的 `legacy_rows`。排程推算以 upsert 更新重算的小時；區間補推只寫入尚無任何列（不論來源）的小時，由 `ON CONFLICT DO NOTHING` 保證不覆寫既有列。歷史重算（`recompute_stored`，入口為 `scripts/rederive_hourly_actual_load.py --recompute-existing`）相反，只重算指定範圍內已存在的推算來源列，改寫 `load_mw` 與 `created_at`：沒有快照或有效樣本不足的小時保留原樣並列出，其他來源與 `source IS NULL` 的列不動，也不新增小時；重複執行不再改變任何列。推算來源常數 `REGIONAL_SNAPSHOT_SUM_SOURCE` 只在 store 定義。store 以外只有 schema 初始化與遷移、營運資料檢視器的逐時負載資料集定義與預報實績 join（`src/shiro_mlops/data/forecast_track_record.py` 的 `ForecastTrackRecordStore.fetch_pairs`）讀寫此表，後兩者以 store 的常數綁定口徑條件；`tests/unit/test_hourly_actual_load_ownership.py` 掃描 `src/`、`scripts/` 與 `lab/` 檢查此邊界。
     - **Constraint**: `PRIMARY KEY (time, subject)`
     - **Hypertable**: `create_hypertable('raw_taipower_load', 'time')`
  2. `raw_cwa_observation_batch`:
     - 每次逐時觀測 API 成功回應保存一筆批次 header；完整來源回應僅在此保存一次，不複製到各測站觀測列。
     - `fetched_at` (TIMESTAMPTZ, NOT NULL)：抓取時刻，即收到回應的時刻，為批次識別；程式寫入的 `created_at` 與它相同。
     - `missing_station_ids` (JSONB, NOT NULL)：未出現在成功回應中的 allowlist 測站編號，為批次完整度的唯一事實：空陣列即完整，非空即不完整。header 不保存完整度欄位；批次的 `complete`／`incomplete` 由此清單推導，判定與兩個字面值只由 CWA 擷取模組 `shiro_mlops.data.cwa_client` 擁有，以兩種形式提供：由清單推導的 Python 函式，與以清單欄位為參數的 SQL 運算式；Data Explorer 讀取 header 時使用 SQL 形式，不另行定義判定。批次建立時不接受完整度。
     - `raw_payload` (JSONB, NULL)：完整成功回應；`NULL` 表示這一列由匯入寫入（§9），完整回應是帳本裡同一來源、同一抓取時刻的物件。
     - **完整度欄位遷移**：舊資料庫的 header 帶有 `status` 欄。遷移 `0004_drop_cwa_header_status_columns` 移除此欄，其他欄位與資料列不變；已移除時不做任何事。PostgreSQL 以 `DROP COLUMN IF EXISTS` 移除：遷移紀錄出現前的程式版本不取遷移鎖，與它同時執行時不因欄位已被移除而失敗。此表不是 hypertable。
     - **Constraint**: `PRIMARY KEY (fetched_at)`。
  3. `raw_cwa_station_observation`:
     - `observed_at` (TIMESTAMPTZ, NOT NULL)：來源 `ObsTime/DateTime`，寫入前轉為 UTC。
     - `station_id` (VARCHAR(16), NOT NULL)：來源 `StationId`。
     - `station_name`、`town_code`：顯示名稱與預報行政區映射資訊，不參與觀測身分判定。
     - typed 氣象欄位為 `temperature_c`、`relative_humidity_pct`、`air_pressure_hpa`、`precipitation_mm`、`wind_speed_m_s`、`wind_direction_deg`，可因來源缺值為 `NULL`。
     - **Constraint**: `PRIMARY KEY (observed_at, station_id)`；重抓同一來源觀測時依抓取時刻更新同一筆資料；`temperature_c` 與 `relative_humidity_pct` 的空值不覆寫已存的值。
     - `fetched_at`、`temperature_c_fetched_at`、`relative_humidity_pct_fetched_at` (TIMESTAMPTZ, NULL)：整列與這兩欄目前的值各來自哪個抓取時刻。
     - **Hypertable**: `create_hypertable('raw_cwa_station_observation', 'observed_at')`。
  4. `raw_cwa_forecast_release`:
     - 每個新 `IssueTime` 保存一筆預報版本 header；完整來源回應僅在此保存一次。
     - `dataset_id` (VARCHAR(16), NOT NULL)：`F-D0047-089` 或 `F-D0047-091`。
     - `issued_at` (TIMESTAMPTZ, NOT NULL)：來源 `IssueTime`，為預報版本識別。
     - `source_updated_at` (TIMESTAMPTZ, NOT NULL)：來源 `Update`；同一發布時間的修正版以此區分。
     - `fetched_at` (TIMESTAMPTZ, NOT NULL)：取得此版本的最晚抓取時刻。每小時的擷取只要仍取得同一版本，就以該次回應更新 `fetched_at`、`missing_geocodes` 與 `raw_payload`。最早的抓取時刻記在 `created_at`。Data Explorer 以此欄計算鄉鎮預報與預報版本審計的最新入庫時間與 `ingestion_age_seconds`，所以擷取停止時擷取年齡會持續增加，與看 `issued_at` 的來源年齡分開。
     - `missing_geocodes` (JSONB, NOT NULL)：未出現在此版本中的 allowlist 行政區代碼；完整度語意與 `status` 欄遷移同觀測批次的 `missing_station_ids`。
     - `raw_payload` (JSONB, NULL)：完整來源回應；`NULL` 表示這一列由匯入寫入（§9），完整回應是帳本裡同一來源、同一抓取時刻的物件。
     - **Constraint**: `PRIMARY KEY (dataset_id, issued_at, source_updated_at)`；每小時檢查時以此去重。
  5. `raw_cwa_township_forecast`:
     - `dataset_id` (VARCHAR(16), NOT NULL)：識別三日或一週預報產品。
     - `issued_at` (TIMESTAMPTZ, NOT NULL)：所屬預報版本發布時間。
     - `source_updated_at` (TIMESTAMPTZ, NOT NULL)：所屬來源更新時間。
     - `valid_from`、`valid_to` (TIMESTAMPTZ, NOT NULL)：預報有效區間；來源為時間點 `DataTime` 時兩者相同，來源為 `StartTime`／`EndTime` 時保留原始區間。
     - `geocode` (VARCHAR(16), NOT NULL)：來源行政區代碼；行政區名稱不參與身分判定。
     - typed 氣象欄位為 `temperature_c`、`dew_point_c`、`apparent_temperature_c`、`relative_humidity_pct`、`probability_of_precipitation_pct`、`wind_speed_m_s`、`wind_direction`，可因來源解析度或缺值為 `NULL`。
     - **Constraint**: `PRIMARY KEY (dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode)`；不同預報產品與來源更新不得互相覆寫。
     - `fetched_at` (TIMESTAMPTZ, NULL)：這一列的值來自哪個抓取時刻；版本重抓時缺少的行政區，其列早於 header 的 `fetched_at`。
     - **Hypertable**: `create_hypertable('raw_cwa_township_forecast', 'valid_from')`。
  6. `raw_taipower_supply_demand_snapshot`:
     - **資料來源**：台電官方開放資料端點 `https://service.taipower.com.tw/data/opendata/apply/file/d006020/001.json`。
     - 保存台電電力供需快照，與 `raw_taipower_load` 的逐時實際負載資料分離，且不得成為既有訓練特徵的輸入。
     - `observed_at` (TIMESTAMPTZ, NOT NULL)：Dagster 排程觸發的快照觀測時間，為唯一鍵；同一排程 tick 重跑時依抓取時刻更新同一筆快照。
     - `fetched_at` (TIMESTAMPTZ, NULL)：這一列的值來自哪個抓取時刻。
     - `source_publish_time` (TIMESTAMPTZ, NULL)：來源 payload 的預估尖峰發布時間，僅作資料欄位，不參與唯一鍵。
     - 功率欄位以來源單位 `萬瓩` 保存，欄位名使用 `*_wan_kw`；使用率與備轉率使用 `*_pct`。typed 欄位包括目前用電／使用率、預估最大供電能力／尖峰用電／備轉容量／備轉率／指標／尖峰時段、昨日日期與對應尖峰供需資訊，以及實際最高供電能力與尖峰時間。
     - `raw_payload` (JSONB, NULL) 保存完整成功回應；`NULL` 表示這一列由匯入寫入（§9），完整回應是帳本裡同一來源、同一抓取時刻的物件。原始字串中的民國曆發布時間同時解析至 `source_publish_time`，並以 `Asia/Taipei` 解讀後寫入 UTC。
     - 永久保留歷史快照，不設定資料保留政策。
  7. `raw_taipower_regional_supply_demand_snapshot`:
     - **資料來源**：台電官方開放資料端點 `https://service.taipower.com.tw/data/opendata/apply/file/d006019/001.csv`（政府資料開放平臺資料集「今日區域別用電情況」）。
     - 保存北、中、南、東四區的區域發電量與區域用電負載成對快照，與全台 `raw_taipower_supply_demand_snapshot` 及 `raw_taipower_load` 分離，且不得直接成為訓練特徵的輸入；唯一例外為 §1 全台逐時實際負載推算。
     - `observed_at` (TIMESTAMPTZ, NOT NULL)：Dagster 排程觸發的快照觀測時間。
     - `region` (VARCHAR(16), NOT NULL)：來源區域名稱，正規化後為 `北部`／`中部`／`南部`／`東部`。
     - **Constraint**: `PRIMARY KEY (observed_at, region)`；同一排程 tick 重跑時依抓取時刻更新同一區域快照。
     - `fetched_at` (TIMESTAMPTZ, NULL)：這一列的值來自哪個抓取時刻。
     - `source_time` (TIMESTAMPTZ, NOT NULL)：來源 CSV `時間` 欄位（`YYYYMMDDTHHMMSS`，以 `Asia/Taipei` 解讀後寫入 UTC）。
     - 功率欄位以來源單位 `萬瓩` 保存：`generation_wan_kw`（可為 NULL）、`load_wan_kw`（必填）。
     - `raw_payload` (JSONB, NOT NULL) 保存該列來源欄位物件。
     - 永久保留歷史快照，不設定資料保留政策。
  8. `raw_taipower_unit_generation_batch` 與 `raw_taipower_unit_generation_snapshot`:
     - **資料來源**：台電官方開放資料端點 `https://service.taipower.com.tw/data/opendata/apply/file/d006001/001.json`（政府資料開放平臺資料集「各機組發電量即時資訊(含外購電力)」）。
     - 保存台電自有及外購電力各機組即時淨發電量快照，與全台／區域供需快照及 `raw_taipower_load` 分離，且不得成為既有訓練特徵的輸入。
     - 每次成功回應寫入一筆 batch header 與其機組快照，兩者在同一交易內寫入；完整來源回應僅在 header 保存一次，不複製到各機組列。header 存在而沒有任何機組列代表儲存毀損，讀取時拒絕（`ValueError`）。
     - **`raw_taipower_unit_generation_batch`**（一般資料表，非 hypertable）：
       - `observed_at` (TIMESTAMPTZ, NOT NULL)：與機組快照相同的排程觀測時間，為 batch 識別。
       - `raw_payload` (JSONB, NULL)：該次成功回應的完整 JSON，包含頂層 `DateTime` 與全部 `aaData` 機組列，含解析時略過的列；`NULL` 表示這一列由匯入寫入（§9），完整回應是帳本裡同一來源、同一抓取時刻的物件。
       - **Constraint**: `PRIMARY KEY (observed_at)`；同一排程 tick 重跑時 header 保存抓取時刻最晚的回應。該回應少了某機組時，該機組的快照列不刪除，維持最後一次含有它的回應的值，但 header 只保存最晚的回應，因此該列的來源物件不再可追溯。
       - `fetched_at` (TIMESTAMPTZ, NULL)：header 的回應的抓取時刻。
     - **`raw_taipower_unit_generation_snapshot`**：
       - `observed_at` (TIMESTAMPTZ, NOT NULL)：Dagster 排程觸發的快照觀測時間。
       - `unit_type` (VARCHAR(128), NOT NULL)：來源 `機組類型`（去除明顯 HTML 標記後保存）。
       - `unit_name` (VARCHAR(128), NOT NULL)：來源 `機組名稱`，為機組識別之一部分。
       - **Constraint**: `PRIMARY KEY (observed_at, unit_type, unit_name)`；同一排程 tick 重跑時依抓取時刻更新同一機組快照。
       - `fetched_at` (TIMESTAMPTZ, NULL)：這一列的值來自哪個抓取時刻；早於 header 的 `fetched_at` 時，表示最晚的回應缺少這部機組。
       - `source_time` (TIMESTAMPTZ, NOT NULL)：來源 payload 的 `DateTime`（以 `Asia/Taipei` 解讀後寫入 UTC）。
       - 功率與比率以來源單位保存：`capacity_mw`、`net_generation_mw`（可為 NULL，含 `N/A` 或 `-`）、`capacity_ratio_pct`（可為 NULL；來源百分比字串去除 `%` 後保存）、`remark`（可為 NULL；空白備註視為空值）。零發電（`0.0`）為合法數值並保留停機／歲修等備註。
     - **回應移入 header 的遷移**：舊資料庫的每個機組列都帶 `raw_payload`，內容為該觀測時刻的完整回應。遷移 `0006_move_unit_generation_payload_to_batch` 為每個 `observed_at` 建立一筆 header，取 `source_time` 最新的一列的 `raw_payload`（同為最新時依 `(unit_type, unit_name)` 取第一列），再移除機組列的 `raw_payload` 欄。同一 tick 重跑時回應少了某機組，該機組列仍帶較早的回應與較早的 `source_time`，因此不會被選為 header。遷移後仍在執行舊版程式的 process 寫入機組快照時會因欄位不存在而失敗；新啟動的舊版程式遇到紀錄表裡的 `0006` 會拒絕啟動（§3.4 不支援降版）。移除欄位不會立即釋放磁碟空間：PostgreSQL 在列被改寫前仍保留已移除欄位的值。回收方式是逐 chunk 執行 `VACUUM FULL`，步驟見[回收機組快照表已移除欄位佔用的磁碟空間](../how-to/reclaim-dropped-unit-payload-space.md)。
     - 兩表皆永久保留歷史，不設定資料保留政策。
  9. `issued_forecast`（已發布預報 header，[ADR-0013](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md)、[ADR-0022](../adr/0022-keep-issued-forecasts-per-ml-task-and-remove-single-task-api-aliases.md) §2.2）：
     - 每個 ML 任務在每個發布時刻一列，由該任務的 `{task_id}__issued_forecast_job`（[Dagster 排程](dagster-schedules.md)）寫入；隨需 `/tasks/{task_id}/predict` 不寫入。一般資料表，非 hypertable。目前仍只有動態視界預報加入發布。
     - `task_id` (VARCHAR(128), NOT NULL)：所屬 ML 任務的識別。遷移 `0016_add_issued_forecast_task_id` 把既有列回填為 `dynamic_horizon_forecast`。這筆遷移之前做好的凍結資料沒有這一欄，其中的已發布預報不能經 `IssuedForecastRepository` 讀取；兩種形狀的分辨方式見 [lab 契約 §1](lab.md#1-凍結資料srcshiro_mlopsfreezepy)。
     - `issued_at` (TIMESTAMPTZ, NOT NULL)：發布時刻，即排程 tick 時刻與預報的 `as_of`，不取整點（例如 `10:15`）。
     - `load_anchor` (TIMESTAMPTZ, NOT NULL)：負載起點，即遞迴預報起算的最新實際負載小時。
     - `status` (VARCHAR(16), NOT NULL)：預報運行狀態（[GLOSSARY](../../GLOSSARY.md) §3）`normal`／`degraded`，由預報當時各天氣數值的來源推導（§3.3）。資料庫不設 CHECK 約束；`IssuedForecast` 建構時以 `ForecastMode` 驗證，寫入與讀出遇到其他值皆拒絕（`ValueError`）。
     - `model_sha256` (VARCHAR(64), NOT NULL)：模型版本識別，發布時實際載入的模型目錄雜湊，也就是當時最新一筆生效紀錄（§3.6）的 `model_sha256`（完整 64 字元小寫十六進位，定義見 [ML 任務設定 §4](ml-tasks.md#4-模型存放ml_tasksmodel_storepy)），不依賴 MLflow。
     - `mlflow_model_version` (VARCHAR(64))：MLflow 版本附註，可為 `NULL`；只作參考，模型版本以 `model_sha256` 為準。發布時從 Dagster instance 讀該任務 `{task_id}__model` 最新一次 materialization 的 metadata（[Dagster 排程](dagster-schedules.md)）：只有其 `model_sha256` 等於本次實際載入模型的雜湊時，才填入其 `mlflow_model_version`；雜湊不符（例如訓練恰在載入模型後完成）、缺少 metadata 或 MLflow 版本為空時為 `NULL`（寧缺勿錯）。不另呼叫 MLflow，附註的有無不影響是否發布。
     - `import_state` (TEXT)：發布當時的匯入狀態，JSON 物件，有兩個欄位。`outcome` 是這次發布自己的匯入怎麼結束（§3.12 的匯入結局）；`sources` 以六個來源識別碼（§7.1）為鍵，各對應當下持久化的 `state`（§3.12；還沒有匯入紀錄時為 `never_imported`）與 `watermark`（匯入水位，帶 `+08:00` 的 ISO 字串，沒有物件時為 `null`）。`outcome` 不是 `completed` 時，這次匯入沒有判定完每個來源，`sources` 可能是先前的匯入留下的，其中的 `verified` 不代表發布當時的資料經過驗證。它事後重建不出來，所以與預報在同一個交易寫入，之後不更新。未啟用匯入時寫入的列，以及遷移 `0015_add_issued_forecast_import_state` 之前的列為 `NULL`。`IssuedForecast.import_state` 讀回為 `ImportAtIssue`，`NULL` 讀回為 `None`。預報檢視的公開 JSON 與營運資料檢視器不含它。
     - **Constraint**: `PRIMARY KEY (task_id, issued_at)`；只新增、沒有更新路徑。同一 ML 任務在同一發布時刻已存在時以 `ON CONFLICT (task_id, issued_at) DO NOTHING` 略過，header 與步數皆不改動。兩個 ML 任務可以在同一個發布時刻各有一份。
     - 永久保留，不設定資料保留政策。
  10. `issued_forecast_step`（已發布預報步數）：
      - 與同一 ML 任務、同一發布時刻的 header 於同一 transaction 寫入；header 已存在時不寫入任何步數。
      - `task_id` (VARCHAR(128), NOT NULL)：所屬 header 的 ML 任務識別。遷移 `0016_add_issued_forecast_task_id` 把既有列回填為 `dynamic_horizon_forecast`。
      - `issued_at` (TIMESTAMPTZ, NOT NULL)：所屬 header 的發布時刻。
      - `target_hour` (TIMESTAMPTZ, NOT NULL)：目標小時，負載起點後第 1 至 168 小時。
      - `predicted_load_mw` (DOUBLE PRECISION, NOT NULL)：預測負載（MW）。
      - **Constraint**: `PRIMARY KEY (task_id, issued_at, target_hour)`。
      - **Hypertable**: `create_hypertable('issued_forecast_step', 'issued_at')`，以發布時刻分區。
      - 模型產出的步數原樣全存：不過濾目標小時不晚於發布時刻的步，也不保存天氣值與天氣來源。
      - 永久保留，不設定資料保留政策。

### 3.1 CWA 既有資料遷移

- 既有 `raw_cwa_weather` 不具可信的 `StationId` provenance；建立 canonical CWA tables 後，全部既有列保留於唯讀 `legacy_cwa_weather`，不得遷入 canonical table，也不得再成為正式消費端的新資料來源。
- migration 必須保留既有資料，且可安全重跑。
- canonical typed data、batch／release 原始回應及 `legacy_cwa_weather` 均永久保留，不設定資料保留政策。

### 3.2 CWA 特殊值與批次完整度

- `X`、`-` 與 `-99` 正規化為 `NULL`；降水量 `T` 與 `-98` 正規化為 `0.0 mm`；風向 `990` 正規化為 `NULL`。來源原值仍可由 batch／release 的 `raw_payload` 追溯。
- allowlist 中任一測站或行政區缺少時，以單一 transaction 寫入所有有效 child rows 與缺漏清單非空的 header，再使 asset 失敗以觸發有限重試；重試不得產生重複觀測或預報版本。

### 3.3 CWA 預報版本選取與逐時投影

- 只能選取 `issued_at <= prediction_time` 的預報版本，禁止使用預測當時尚未發布的資料。
- 預報列與替代用的測站觀測都以知悉時間讀取（`known_by=prediction_time`）：`created_at` 晚於預測時刻的列，包括晚入庫的版本與同一版本晚補入的行政區列，在該時刻視為不存在，由下列回退規則處理。插值端點也只在已知的點中找最近的一點。
- 每個氣象代表點、每個有效小時與 typed 欄位依序取值：發布未超過七小時的 `F-D0047-089` → 發布未超過七小時的 `F-D0047-091` → 測站前日同小時觀測 → 歷史同期平均。七小時以實際提供該數值的預報版本 `issued_at` 判定，而非兩個 dataset 中較新的版本；門檻只定義於 `shiro_mlops.data.weather_resolution.FORECAST_STALE_AFTER`。
- 歷史同期平均取同一測站、與有效小時同一個小時、該欄位有值的已知觀測，日期與目標日或目標日往前一年的同一天相差不超過 21 天者計入；至少須涵蓋 7 個不同日期（同一日期的多筆觀測只算一天），否則視為無可用替代資料。視窗半寬與最少天數只定義於 `shiro_mlops.data.weather_resolution`。
- 同一 dataset 內，每個小時與欄位由新到舊逐一嘗試所有發布未超過七小時、且 `source_updated_at <= prediction_time` 的版本（`issued_at` 較新者先，同一 `issued_at` 取 `source_updated_at` 較新者先），取第一個能提供該值的版本；最新版本的有效時間尚未涵蓋、或該欄位為空的小時，由仍新鮮的較舊版本提供，不降級。較舊的 `F-D0047-089` 版本優先於任何 `F-D0047-091` 版本。
- `F-D0047-089` 的連續數值點資料在同一版本的相鄰時間點間線性插值，兩端點不得取自不同版本；`F-D0047-091` 的區間平均值展開為有效區間內每小時固定值；風向與文字／代碼不得線性插值。
- 可消費缺漏清單非空的版本中已存在的指定行政區資料；指定行政區缺少時，該版本對此代表點不提供任何值，由上一條的逐版本回退處理，不要求較舊版本的缺漏清單為空。
- 只讀 `issued_at` 在預測時刻前七小時以內的版本（`CWAWeatherStore.fetch_cwa_forecast_rows` 的 `issued_after`），更早的版本不會被讀取：它們無論持有什麼都已過期、會被丟棄，所以結果不變，而讀取不必掃過該行政區的全部歷史。Store 不選版本，以一次有界查詢讀出這些版本在有效時間窗內的列，每個版本各自帶上窗外最近的插值端點；選版、投影與降級都由 `shiro_mlops.data.weather_resolution.resolve_weather` 負責。
- 預報與觀測皆取自同一氣象代表點：預報讀其 `geocode`，替代資料讀其 `station_id`。
- 改用 `F-D0047-091` 仍屬正常預報；只有以觀測填補的數值才使整次預報成為 `mode: degraded`，其餘仍有效的預報數值照常採用。任一數值無替代資料即無法產出。
- Data Explorer 狀態的 `latest_release_stale` 只表示該資料集最新發布是否超過同一七小時門檻，屬資料集層級的粗略訊號，不等同單次請求的降級判定。
- 多氣象代表點（[ADR-0012](../adr/0012-combine-weather-reference-points-into-weighted-weather.md)）：每個代表點各自依上列規則選版、投影與降級，再依任務設定權重逐小時合成加權天氣。任一點降級，整次即為 `mode: degraded`；任一點連替代資料都無法涵蓋某小時，整次即無法產出（HTTP 503），不剔除該點、不重新正規化。

### 3.4 Schema 遷移紀錄 `schema_migration`

決策與未採用的方案見 [ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md)。

- **紀錄表**：一般資料表，非 hypertable，由基線 DDL 建立。
  - `id` (VARCHAR(128), NOT NULL)：遷移識別，四位序號加名稱，例如 `0001_isolate_legacy_cwa_weather`。
  - `applied_at` (TIMESTAMPTZ, NOT NULL DEFAULT NOW())：套用時刻。
  - **Constraint**: `PRIMARY KEY (id)`。
- **查詢**：`SELECT * FROM schema_migration ORDER BY id` 即資料庫已套用的遷移。程式不提供讀取函式。
- **基線凍結**：基線 DDL 裡既有表的 `CREATE TABLE` 不再修改；對既有表的變更一律在 `src/shiro_mlops/core/schema_migrations.py` 的 `MIGRATIONS` 末尾新增一筆。新增整張表仍直接加進基線 DDL，唯一的例外是 append-only 的平台紀錄表（§3.5–§3.10）：資料庫以 trigger 拒絕修改與刪除，trigger 的語法因方言而異，基線轉成 SQLite 時又只保留 `CREATE TABLE`，所以連同 trigger 寫成一筆遷移。基線每次啟動都執行，所以只含建立缺少物件的語句（`CREATE ... IF NOT EXISTS`、`create_hypertable(..., if_not_exists => TRUE)`）；`ALTER TABLE` 即使什麼都不改也會取 ACCESS EXCLUSIVE，不得放進基線。
- **套用**：`ensure_timescale_hypertables` 是唯一入口，由 API 啟動與每個建立 repository 的 Dagster run 執行。它先執行基線，再依序套用紀錄表裡沒有的遷移；全新與既有資料庫走同一條路。全部已記錄時，遷移只做一次查詢；基線不取任何表的鎖，不必等正在讀取的交易。
- **已發布的遷移**：

| `id` | 變更 |
| :--- | :--- |
| `0001_isolate_legacy_cwa_weather` | `raw_cwa_weather` 的列移入 `legacy_cwa_weather` 後移除該表（§3.1） |
| `0002_add_taipower_load_source_column` | `raw_taipower_load` 補上可為 `NULL` 的 `source` |
| `0003_migrate_taipower_load_subject` | `raw_taipower_load.location` 改名為 `subject`，`Taipei` 改為 `nationwide` |
| `0004_drop_cwa_header_status_columns` | 移除 `raw_cwa_observation_batch` 與 `raw_cwa_forecast_release` 的 `status` |
| `0005_add_cwa_township_forecast_location_name` | `raw_cwa_township_forecast` 補上 `location_name`（原為基線裡的 `ADD COLUMN IF NOT EXISTS`）；SQLite 不執行 |
| `0006_move_unit_generation_payload_to_batch` | 機組快照的完整回應移入 `raw_taipower_unit_generation_batch`，每個 `observed_at` 一筆，再移除 `raw_taipower_unit_generation_snapshot.raw_payload`（§3 第 8 項） |
| `0007_create_worktree_update` | 建立 append-only 的 `worktree_update` 與拒絕修改、刪除的 trigger（§3.5） |
| `0008_create_activation` | 建立 append-only 的 `activation` 與拒絕修改、刪除的 trigger（§3.6） |
| `0009_create_servability_report` | 建立 append-only 的 `servability_report` 與拒絕修改、刪除的 trigger（§3.7） |
| `0010_create_gate_verdict` | 建立 append-only 的 `gate_verdict` 與拒絕修改、刪除的 trigger（§3.8） |
| `0011_create_model_load` | 建立 append-only 的 `model_load` 與拒絕修改、刪除的 trigger（§3.9） |
| `0012_create_model_handoff` | 建立 append-only 的 `model_handoff` 與拒絕修改、刪除的 trigger（§3.10） |
| `0013_add_row_fetch_times` | 六張擷取資料表補上可為 `NULL` 的 `fetched_at`，`raw_cwa_station_observation` 另加 `temperature_c_fetched_at` 與 `relative_humidity_pct_fetched_at`；既有列不回填（§3 擷取資料表的寫入規則）。`raw_cwa_observation_batch` 與 `raw_cwa_forecast_release` 沿用原有的 `fetched_at` |
| `0014_allow_null_whole_responses` | `raw_cwa_observation_batch`、`raw_cwa_forecast_release`、`raw_taipower_supply_demand_snapshot`、`raw_taipower_unit_generation_batch` 的 `raw_payload` 改為可為 `NULL`；既有列不變。SQLite 不能移除欄位約束，改以重建資料表並搬移資料列達成 |
| `0015_add_issued_forecast_import_state` | `issued_forecast` 加上可為 `NULL` 的 `import_state`；既有列為 `NULL` |
| `0016_add_issued_forecast_task_id` | `issued_forecast` 與 `issued_forecast_step` 加上 `task_id` 並納入主鍵；既有列回填為 `dynamic_horizon_forecast`。SQLite 不能把欄位加進主鍵，改以重建資料表並搬移資料列達成。TimescaleDB 上 `issued_forecast_step` 仍以 `issued_at` 分區，新主鍵包含該欄 |

- **銜接**：`0001` 至 `0004` 早於紀錄表，各自檢視 schema 判斷是否已套用，因此紀錄表出現前的資料庫第一次執行時只補上紀錄、不重做變更。`0005` 起不寫檢視邏輯。
- **交易**：每筆遷移與它的紀錄列在同一個交易；失敗時一起回滾、例外往外拋，下次執行重試。TimescaleDB 與 SQLite 都保證此原子性，DDL 也包含在內；SQLite 的 driver 不會在 DDL 之前開啟交易，所以遷移先明確執行 `BEGIN`。
- **同時執行**：TimescaleDB 上，基線與每筆遷移共用同一把 advisory lock（`pg_advisory_xact_lock`）。基線在單一交易內先取鎖再執行，同時啟動的 process 因此不會同時建立基線新增的表。有未記錄的遷移時，該遷移的交易先取鎖，取得後重查紀錄表再決定是否執行，同一筆遷移只執行一次。SQLite 不加鎖。
- **不支援降版**：紀錄表出現程式不認得的 `id` 時，`ensure_timescale_hypertables` 拋出 `UnknownSchemaMigrationError`，不執行任何遷移；API 啟動失敗，Dagster run 失敗。

### 3.5 工作樹更新紀錄 `worktree_update`

主機更新指令（`make host-update`，`shiro_mlops.deployment.host_update`）每次在主要 checkout 執行都寫一列，被拒絕的執行除外；最新一列的 `to_commit` 是「主機目前在哪個 commit」的權威來源（[ADR-0020 §2.8](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#28-主機的部署分支與更新)）。在連結工作樹執行，或另一次更新還在執行時，指令拒絕執行，不套用 schema、不寫任何列；結束碼分別為 `2` 與 `3`。同一時間只有一次更新，以 git 目錄裡的 `shiro-host-update.lock` 上的 `flock` 保證，process 結束時鎖隨之釋放，檔案留著。操作步驟見 [如何更新地端主機的部署](../how-to/update-host-deployment.md)。

- **資料表**：一般資料表，非 hypertable，由遷移 `0007_create_worktree_update` 建立（§3.4）。
  - `id`（TimescaleDB 為 `BIGINT GENERATED ALWAYS AS IDENTITY`，SQLite 為 `INTEGER`，NOT NULL）：寫入順序。
  - `updated_at` (TIMESTAMPTZ, NOT NULL)：指令結束的時刻，經 `to_storage_time` 寫入。
  - `from_commit` (VARCHAR(64), NOT NULL)：執行前的 HEAD。
  - `to_commit` (VARCHAR(64), NOT NULL)：執行結束時的 HEAD，不論結果；中止時等於 `from_commit`。
  - `target_commit` (VARCHAR(64))：這次要移到的 commit，預設為 `origin/main` 的最新 commit，`--to` 指定時為該 commit；還沒解析出目標就中止時為 `NULL`。
  - `method` (VARCHAR(16))：`serving_only`（變更全部在 `serving/` 底下，不停服務）或 `full`（停 API 與 Dagster、移動、重建並啟動、smoke check；已在目標時不移動）；有未解決的失敗時一律為 `full`；還沒選定做法就結束時為 `NULL`。
  - `outcome` (VARCHAR(32), NOT NULL)：`succeeded`、`up_to_date`（已在目標且沒有未解決的失敗，什麼都沒動）、`aborted`（工作樹沒有移動，原因在 `detail`）、`failed`（工作樹在目標 commit，但重建、啟動或 smoke check 失敗；不自動退回）。資料庫不設 CHECK 約束，讀回時以 `UpdateOutcome` 驗證。
  - `forced` (BOOLEAN, NOT NULL)：是否以 `--force` 略過等待 run 與避開快照擷取。
  - `detail` (TEXT, NOT NULL)：中止或失敗的原因；`failed` 附上退回用的 `--to <from_commit>`；執行前已有未解決的失敗時，`from_commit` 本身也沒有通過，改為指向最新一筆 `succeeded` 的 `to_commit`。成功時為空字串。
  - **Constraint**: `PRIMARY KEY (id)`。
- **只能新增**：TimescaleDB 以 statement 層級的 trigger 拒絕 `UPDATE`、`DELETE` 與 `TRUNCATE`（函式 `reject_append_only_change`），SQLite 以 trigger 拒絕 `UPDATE` 與 `DELETE`，錯誤訊息為 `worktree_update is append-only`。永久保留。
- **未解決的失敗**：一列 `failed` 之後，還沒有 `method` 為 `full` 的 `succeeded`。`up_to_date`、`aborted` 與 `serving_only` 的列沒有重啟並檢查服務，不算解決。這段期間 Dagster 拒絕連線視為沒有執行中的 run；其他查詢失敗，或沒有未解決的失敗時拒絕連線，都記為 `aborted`。
- **讀取**：`shiro_mlops.data.worktree_update_store.WorktreeUpdateStore`。`append` 寫一列；`latest()` 回傳 `id` 最大的一列，沒有任何列時為 `None`；`latest_commit()` 回傳該列的 `to_commit`；`has_unresolved_failure()` 回傳是否有未解決的失敗。平台出處的 commit 取自 `latest_commit()`，不取映像建置時注入的 revision。
- **smoke check 的主機端檢查**：`make smoke-check` 先在主機上執行 `shiro_mlops.deployment.host_check`，再在 Dagster 容器內執行既有的 smoke check，任一邊有 `FAIL` 即回傳非零。主機端檢查一律看 repo 的主要 checkout，只回報、不修正：

| 檢查 | `FAIL` | `WARNING` |
| :--- | :--- | :--- |
| `host release branch` | 不在 `main` | — |
| `host uncommitted changes` | `git status --porcelain` 非空（含未追蹤的檔案） | — |
| `host recorded commit` | HEAD 不等於 `latest_commit()`，或還沒有任何紀錄 | — |
| `host behind release` | — | HEAD 落後最近一次 fetch 的 `origin/main`，或沒有 `origin/main` |

### 3.6 生效紀錄 `activation`

ML 任務的現役模型每更替一次寫一列；每個任務 `id` 最大的一列指出現役模型，API 在啟動與每次輪詢時載入它（§3.9），已發布預報也用它（[ADR-0020 §2.4](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#24-期望狀態在-repo平台紀錄在資料庫)）。模型存放以這一列的 `model_sha256` 找到模型目錄（[ML 任務設定 §4](ml-tasks.md#4-模型存放ml_tasksmodel_storepy)）。

- **資料表**：一般資料表，非 hypertable，由遷移 `0008_create_activation` 建立（§3.4）。
  - `id`（TimescaleDB 為 `BIGINT GENERATED ALWAYS AS IDENTITY`，SQLite 為 `INTEGER`，NOT NULL）：寫入順序；`rollback` 以它引用先前的生效紀錄。
  - `task_id` (VARCHAR(128), NOT NULL)：ML 任務。
  - `model_sha256` (CHAR(64), NOT NULL)：生效的模型目錄雜湊，64 字元小寫十六進位（`Activation` 建構時驗證）。
  - `provenance` (VARCHAR(16), NOT NULL)：出處種類，`platform`（平台訓練）或 `handoff`（模型交付包）。
  - `basis` (VARCHAR(16), NOT NULL)：依據，`gate`（通過的閘門判定）、`rollback`（退回）或 `grandfathered`（沒有判定）。
  - `basis_record_id` (BIGINT)：依據所引用的紀錄：`gate` 為閘門判定的 `id`，`rollback` 為同一 SHA 先前那一筆 `activation` 的 `id`，`grandfathered` 為 `NULL`。
  - `platform_commit` (VARCHAR(64))：生效時主機執行的 commit，取自 `WorktreeUpdateStore.latest_commit()`（§3.5）；主機還沒有工作樹更新紀錄時為 `NULL`，既有模型接軌也寫 `NULL`。
  - `activated_at` (TIMESTAMPTZ, NOT NULL)：生效時刻，經 `to_storage_time` 寫入。
  - **Constraint**: `PRIMARY KEY (id)`；`CHECK` 限定 `provenance` 與 `basis` 的值，以及「`basis` 為 `grandfathered` 恰好在 `basis_record_id` 為 `NULL` 時」；索引 `(task_id, id)`。`grandfathered` 只用於 `platform`，由 `Activation` 建構時檢查。
- **只能新增**：與 §3.5 相同的 trigger，錯誤訊息為 `activation is append-only`。永久保留，不受模型清理影響。
- **讀寫**：`shiro_mlops.data.activation_store.ActivationStore`。`append(Activation)` 回傳帶 `id` 的 `RecordedActivation`；`latest(task_id)` 回傳該任務 `id` 最大的一列，沒有時為 `None`；`history(task_id)` 依 `id` 由舊到新回傳全部。寫入只經 `ModelVersions`（[ML 任務設定 §4.2](ml-tasks.md#42-模型版本ml_tasksmodel_versionspy)），以它的時鐘為生效時刻。
- **寫入者**：
  - 既有模型接軌：`ModelVersions.adopt_existing`，寫 `platform`、`grandfathered`（[ML 任務設定 §4](ml-tasks.md#4-模型存放ml_tasksmodel_storepy)）。
  - reconciler：期望狀態（`serving/<task_id>.toml`）指到的模型驗證通過、而且還不是現役模型時寫一筆（[ML 任務設定 §9](ml-tasks.md#9-期望狀態與核對ml_tasksserving_statepyml_tasksreconcilerpy)）。沒有釘選時寫平台模型，出處種類 `platform`，依據沿用讓它成為平台模型的那一筆（通過的閘門判定為 `gate`）；釘選交付包時寫 `handoff`、`gate`，`basis_record_id` 為對目前現役模型仍然有效的 `passed` 判定。平台訓練本身不寫生效紀錄。
- **已發布預報的平台版本**：已發布預報以發布時刻對照 `worktree_update` 對回平台版本，不另加欄位。

### 3.7 可服務檢查報告 `servability_report`

平台每做一次可服務檢查寫一列（[ADR-0020 §2.4](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#24-期望狀態在-repo平台紀錄在資料庫)）；只有平台的檢查算數，研究空間的預檢不寫。規則代碼與三段見 [ML 任務設定 §7](ml-tasks.md#7-可服務檢查ml_tasksservabilitypy)。

- **資料表**：一般資料表，非 hypertable，由遷移 `0009_create_servability_report` 建立（§3.4）。
  - `id`（型別同 §3.6）：寫入順序。
  - `task_id` (VARCHAR(128), NOT NULL)、`model_sha256` (CHAR(64), NOT NULL)：受檢成品的 ML 任務與目錄雜湊。
  - `provenance` (VARCHAR(16), NOT NULL)：`platform` 或 `handoff`。
  - `servable` (BOOLEAN, NOT NULL)：沒有任何違規時為真（`ServabilityCheck` 建構時檢查兩者一致）。
  - `stage` (VARCHAR(16), NOT NULL)：最後執行的階段，`static`、`load` 或 `inference`。
  - `violations` (TEXT, NOT NULL)：違規清單的 JSON 陣列，每項含 `rule`、`path`、`message`。
  - `platform_commit` (VARCHAR(64))：檢查時主機執行的 commit，取自 `WorktreeUpdateStore.latest_commit()`（§3.5），沒有更新紀錄時為 `NULL`。
  - `checked_at` (TIMESTAMPTZ, NOT NULL)：檢查時刻。
  - **Constraint**: `PRIMARY KEY (id)`；`CHECK` 限定 `provenance`；索引 `(task_id, model_sha256, id)`。
- **只能新增**：與 §3.5 相同的 trigger，錯誤訊息為 `servability_report is append-only`。全部保留。
- **讀寫**：`shiro_mlops.data.servability_report_store.ServabilityReportStore`。`append(ServabilityCheck)` 回傳帶 `id` 的 `RecordedServabilityCheck`；`for_model(task_id, model_sha256)` 依 `id` 由舊到新回傳一份成品的全部檢查。
- **目前的寫入者**：平台訓練的 `{task_id}__model`，在進閘門之前；交付包的評估 run（`handoff_evaluation_job`），每次交付之後檢查一次（[Dagster 排程](dagster-schedules.md)）。兩者都經 `CandidateEvaluator`（[ML 任務設定 §8.5](ml-tasks.md#85-候選模型的評估ml_taskscandidate_evaluationpy)）寫入。退回的檢查由它的票接上。API 載入前的檢查不寫這張表，結果與違規記在載入紀錄（§3.9）。

### 3.8 閘門判定 `gate_verdict`

每評估一次候選對一個對手寫一列（[ADR-0020 §2.3](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#23-評估閘門) 與 2026-11-30 的 Notes）。判定的規則與評估窗見 [ML 任務設定 §8](ml-tasks.md#8-評估閘門ml_tasksgatepy)。

- **資料表**：一般資料表，非 hypertable，由遷移 `0010_create_gate_verdict` 建立（§3.4）。
  - `id`（型別同 §3.6）：寫入順序；`gate` 生效紀錄以它引用判定。
  - `task_id` (VARCHAR(128), NOT NULL)。
  - `candidate_sha256` (CHAR(64), NOT NULL)、`candidate_provenance` (VARCHAR(16), NOT NULL)：候選成品與其出處種類（`platform` 或 `handoff`）。
  - `opponent_sha256` (CHAR(64))：對手成品；對手是輸出契約的 naive 基準（冷啟動）時為 `NULL`。
  - `verdict` (VARCHAR(16), NOT NULL)：`passed`、`failed` 或 `inconclusive`。
  - `scorer_version` (INTEGER, NOT NULL)：評分所用輸出契約評分器的版本。
  - `core_metric` (VARCHAR(64), NOT NULL)：核心指標名稱，例如 `mape`。
  - `tolerance` (DOUBLE PRECISION)：平台訓練結果所用的相對容忍幅度；交付包必須嚴格優於對手，為 `NULL`。
  - `candidate_core_metric`、`opponent_core_metric`、`naive_core_metric` (DOUBLE PRECISION)：雙方在共同起點上的核心指標與 naive 基準的核心指標；無法計算或沒有對手時為 `NULL`。
  - `window_start`、`window_end` (TIMESTAMPTZ)：評估窗的第一個與最後一個起點；窗內沒有起點時為 `NULL`。
  - `report` (TEXT, NOT NULL)：JSON 物件，含 `reason`（決定判定的規則）、`origins`（評估窗的起點數）、`candidate` 與 `opponent`（`sha256`、`core_metric`、`qualified`、`metrics`、`admitted_origins`、被預測輸入關卡拒絕的 `rejected_origins`，每項含 `origin` 與 `reason`；沒有對手時 `opponent` 為 `null`）、`naive`（`core_metric`、`metrics`）。
  - `evaluated_at` (TIMESTAMPTZ, NOT NULL)：評估時刻。
  - **Constraint**: `PRIMARY KEY (id)`；`CHECK` 限定 `candidate_provenance` 與 `verdict`；索引 `(task_id, candidate_sha256, id)`。
- **只能新增**：與 §3.5 相同的 trigger，錯誤訊息為 `gate_verdict is append-only`。全部保留：`inconclusive` 重評時另寫一列，不改舊列。
- **讀寫**：`shiro_mlops.data.gate_verdict_store.GateVerdictStore`。`append(GateVerdict)` 回傳帶 `id` 的 `RecordedGateVerdict`；`get(id)`；`for_candidate(task_id, candidate_sha256)` 與 `history(task_id)` 依 `id` 由舊到新回傳。判定值為 `Verdict`（StrEnum）。
- **寫入者**：平台訓練的 `{task_id}__model` 與交付包的評估 run（`handoff_evaluation_job`），都由 `CandidateEvaluator`（[ML 任務設定 §8.5](ml-tasks.md#85-候選模型的評估ml_taskscandidate_evaluationpy)）經 `shiro_mlops.ml_tasks.gate.gate_candidate` 寫入（[Dagster 排程](dagster-schedules.md)）。交付包的判定 `candidate_provenance` 為 `handoff`，對手是評估當下的現役模型。

### 3.9 載入紀錄 `model_load`

API 每一次嘗試載入生效紀錄指到的模型寫一列，不論成功或失敗（[ADR-0020 §5](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#5-notes) 的 2026-11-30 註記）。API 有沒有換上新的模型，查這張表即可，不必手動檢查。載入與熱替換的行為見 [REST API §2](rest-api.md#2-就緒狀態檢查)。

- **資料表**：一般資料表，非 hypertable，由遷移 `0011_create_model_load` 建立（§3.4）。
  - `id`（型別同 §3.6）：寫入順序。
  - `task_id` (VARCHAR(128), NOT NULL)、`model_sha256` (CHAR(64), NOT NULL)：ML 任務與嘗試載入的模型目錄雜湊。
  - `activation_id` (BIGINT, NOT NULL)：指到這個模型的那一筆生效紀錄（§3.6）的 `id`。
  - `outcome` (VARCHAR(16), NOT NULL)：`loaded`（載入成功，此後由它服務）或 `failed`。
  - `reason` (TEXT)：失敗的原因，`outcome` 為 `loaded` 時為 `NULL`。模型不在存放區時為 `model <sha256> is not stored in <目錄>`；未通過可服務檢查時為 `not servable:` 之後接每項違規的 `<規則代碼> at <路徑>: <說明>`，各項以分號加空白分隔；其餘載入例外為 `<例外類型>: <訊息>`。
  - `attempted_at` (TIMESTAMPTZ, NOT NULL)：嘗試的時刻。
  - **Constraint**: `PRIMARY KEY (id)`；`CHECK` 限定 `outcome`，以及「`outcome` 為 `loaded` 恰好在 `reason` 為 `NULL` 時」；索引 `(task_id, id)`。
- **何時寫入**：API 啟動時每個有生效紀錄的任務寫一列；之後每次輪詢發現最新一筆生效紀錄的 SHA 與目前載入的不同時嘗試一次。同一個 process 對同一個 SHA 以同一個原因再次失敗時不重寫；原因改變或重試成功時再寫一列。API 重新啟動後的第一次嘗試照樣寫。
- **只能新增**：與 §3.5 相同的 trigger，錯誤訊息為 `model_load is append-only`。全部保留。
- **讀寫**：`shiro_mlops.data.model_load_store.ModelLoadStore`。`record(task_id, model_sha256, *, activation_id, reason)` 以 store 的時鐘寫一列，`reason` 為 `None` 時即成功；`append(ModelLoad)` 回傳帶 `id` 的 `RecordedModelLoad`；`latest(task_id)` 回傳 `id` 最大的一列，沒有時為 `None`；`history(task_id)` 依 `id` 由舊到新回傳全部。結果為 `LoadOutcome`（StrEnum）。
- **讀者**：smoke check 的 `{task_id} serving model`（[如何執行完整地端服務堆疊](../how-to/run-full-local-stack.md)）比對 API 回報的 `serving_sha` 與最新一筆生效紀錄，不一致時以這張表區分「API 還沒試」（`WAIT`）與「試過而失敗」（`FAIL`，附 `reason`）。

### 3.10 交付紀錄 `model_handoff`

研究者每執行一次 `submit`（[ML 任務設定 §10](ml-tasks.md#10-交付handoffpyml_taskshandoff_evaluationpy)）寫一列（[ADR-0020 §2.1](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#21-交付的是成品不是配方)）。相同位元組重新交付也寫一列。

- **資料表**：一般資料表，非 hypertable，由遷移 `0012_create_model_handoff` 建立（§3.4）。
  - `id`（型別同 §3.6）：寫入順序。
  - `task_id` (VARCHAR(128), NOT NULL)：宣告的 ML 任務。
  - `model_sha256` (CHAR(64), NOT NULL)：複製進 `DATA_DIR/handoffs/<task_id>/` 之後重新雜湊的目錄雜湊。
  - `source_revision` (VARCHAR(64), NOT NULL)：宣告的研究出處 commit。
  - `freeze_sha256` (CHAR(64), NOT NULL)：宣告的凍結檔 SHA-256；`submit` 已確認主機上的凍結檔與它相符。
  - `source_revision_on_dev` (BOOLEAN, NOT NULL)：fetch 之後 `source_revision` 是否為 `origin/dev` 的祖先。為假時正式的可服務檢查判 `servability-source-revision-not-on-dev`。
  - `submitted_at` (TIMESTAMPTZ, NOT NULL)：交付時刻。
  - **Constraint**: `PRIMARY KEY (id)`；索引 `(model_sha256, id)`。
- **只能新增**：與 §3.5 相同的 trigger，錯誤訊息為 `model_handoff is append-only`。全部保留：`delete` 只刪成品，紀錄留著。
- **讀寫**：`shiro_mlops.data.handoff_store.HandoffStore(engine, *, clock=)`。`record(task_id, model_sha256, *, source_revision, freeze_sha256, source_revision_on_dev)` 以 `clock` 蓋上交付時刻；`for_model(model_sha256)`、`referencing_freeze(freeze_sha256)` 與 `history()` 依 `id` 由舊到新回傳。
- **寫入者**：只有 `python -m shiro_mlops.handoff submit`。

### 3.11 匯入帳本 `raw_import_object`

[ADR-0021 §2.4](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#24-匯入與驗證) 的匯入帳本：每個原始回應物件（§7.2）一列，與該物件的資料列在同一個交易寫入。只有匯入（§9）寫這張表；讀取經 `shiro_mlops.raw_import.ledger` 的 `ImportLedger`。

- **資料表**：一般資料表，非 hypertable，由基線 DDL 建立。重新解析會改寫、重建會清空，所以不是 append-only 的紀錄表。
  - `object_key` (TEXT, NOT NULL)：物件 key。
  - `source_id` (VARCHAR(64), NOT NULL)：來源識別碼（§7.1）。
  - `etag` (VARCHAR(128), NOT NULL)、`size_bytes` (BIGINT, NOT NULL)：清單上的 ETag（去掉引號）與大小。物件來源是本機目錄時，ETag 記檔案位元組的 MD5；雲端以單一 `PutObject` 寫入，S3 的 ETag 也是同一個值。
  - `fetched_at` (TIMESTAMPTZ, NULL)：抓取時刻，取自中繼資料；中繼資料不可用時取自 key，key 也不是該來源會寫出的格式時為 `NULL`。
  - `slot` (TIMESTAMPTZ, NULL)：中繼資料的 slot，只有台電來源有。
  - `outcome` (VARCHAR(16), NOT NULL)：`imported`（已入庫，至少產出一列）或 `unparseable`（無法解析，產不出任何列）；資料庫以 CHECK 約束。
  - `unparseable_reason` (TEXT)：無法解析的原因；只有 `unparseable` 有值，資料庫以 CHECK 約束。
  - `warnings` (JSONB, NOT NULL)：字串陣列，列出已入庫的物件缺了什麼（§9.2）；沒有時為空陣列。
  - `imported_at` (TIMESTAMPTZ, NOT NULL)：匯入時刻。同一交易的物件相同；後一個交易必定晚於前一個，時鐘停住或倒退時以前一個交易的時刻加一微秒代替，重建後的第一個交易也晚於清空前的最後一個。它只存在帳本，不寫進擷取資料表。
  - **Constraint**: `PRIMARY KEY (object_key)`。
- **由資料列找物件**：擷取資料表不存 key。來源與該列的 `fetched_at` 以 `object_key` 算出 key，再對到帳本。
- **查詢某時刻之後匯入的物件**：`ImportLedger.entries_imported_after(moment, source_ids=...)` 取匯入時刻晚於 `moment` 的物件，`None` 取全部。`moment` 要取自先前的 `ImportLedger.latest_import_time()`，不取當下時刻：正在提交的交易帶著提交之前的匯入時刻，以當下時刻為界會漏掉它。重新解析的物件帶新的匯入時刻。

### 3.12 匯入狀態 `raw_import_status`

每個來源一列，由匯入在處理完該來源時改寫；讀取經 `shiro_mlops.raw_import.status` 的 `read_import_records`，只讀資料庫，不連 S3。

- **資料表**：一般資料表，非 hypertable，由基線 DDL 建立。
  - `source_id` (VARCHAR(64), NOT NULL)：來源識別碼。
  - `state` (VARCHAR(16), NOT NULL)：`verified`、`unreachable` 或 `inconsistent`，定義見下表；資料庫以 CHECK 約束。
  - `last_verified_at` (TIMESTAMPTZ)：最近一次判為已驗證的時刻；之後未驗證時保留。
  - `last_full_comparison_at` (TIMESTAMPTZ)、`last_full_comparison_passed` (BOOLEAN)：最近一次列完整個前綴的全量比對的時刻與結果。清單沒有列完或離線時不更新；只有離線匯入記進了任何物件，或略過損壞的鏡像檔案時，結果改記為未通過（§9.1）。
  - `last_error_at` (TIMESTAMPTZ)、`last_error_kind` (VARCHAR(32))、`last_error_message` (TEXT)：最近一次未驗證的時刻、種類與訊息；之後驗證通過時保留，所以要連同時刻一起看。訊息不含金鑰、帳號資訊與資料庫密碼。
  - `unparseable_count` (BIGINT, NOT NULL)：帳本裡該來源無法解析的物件總數。
  - **Constraint**: `PRIMARY KEY (source_id)`。

| 狀態 | 條件 | `last_error_kind` |
| :--- | :--- | :--- |
| 已驗證 `verified` | 這次列出的每個 key 都在帳本裡、ETag 與大小相同，而且最近一次全量比對通過 | 不更新 |
| 連不到 `unreachable` | 列不出清單、下載不到物件，或以離線模式執行 | `listing_failed`、`read_failed`、`offline` |
| 不一致 `inconsistent` | 因期限中止而沒有處理完（包括還沒輪到、連清單都沒列的來源）、有物件寫不進資料庫或鏡像（§9.2）、同一個 key 的 ETag 或大小與帳本不同，或最近一次全量比對沒有通過或不曾完成 | `time_limit`、`write_failed`、`object_changed`、`full_comparison_not_passed` |

- **還沒有紀錄**：來源沒有列時代表從未完成過一次匯入。`read_import_records` 對來源清單上的每個來源各回傳一筆 `SourceImportRecord`，沒有列時 `status` 為 `None`，不代填任何狀態。對外輸出的狀態一律取自 `SourceImportRecord.state`，沒有列時為 `never_imported`：監控報告、`GET /data/status`、run metadata 與 `issued_forecast.import_state` 用同一種寫法。
- **匯入結局**：一次匯入怎麼結束，`AttemptOutcome` 的值，不存進這張表；最近一次的結局另存在 `raw_import_last_outcome`（§3.15）。`completed`（判定了每個來源）、`lock_not_acquired`（期限內拿不到匯入鎖）或 `failed`（匯入無法執行：缺資料層的 key、資料庫連不上或中途斷線，或讀寫帳本與狀態時資料庫出錯）。單一來源的物件寫不進去不算 `failed`：它是該來源的 `inconsistent`，其餘來源照常處理。拿不到鎖時不更新任何來源的狀態，失敗時不更新還沒處理到的來源，所以只看狀態看不出最近一次匯入沒有做完；`raw_import_last_outcome`、`issued_forecast.import_state` 與監控報告另記它。
- **匯入水位**：`SourceImportRecord.watermark` 是帳本裡該來源最晚的抓取時刻，讀取時由帳本算出，不另存；帳本沒有該來源時為 `None`。
- **不影響狀態的情形**：無法解析的物件在帳本裡有著落，不擋驗證。全量比對發現帳本有、清單沒有的 key 時，只列在回報裡。

### 3.13 擷取資料表

重建（§9.4）清空、再由原始回應填滿的資料表，明列於 `shiro_mlops.raw_import.ingestion_tables.INGESTION_TABLES`：§3 寫入規則所列的八張表、匯入帳本 `raw_import_object` 與匯入狀態 `raw_import_status`。不在清單上的表一律不動，包括 `raw_taipower_load`（由推算產生）、最近一次匯入的結局 `raw_import_last_outcome`（§3.15）、推算記號 `hourly_load_import_marker`、`issued_forecast`、平台紀錄表與 `schema_migration`。重建不動的 `raw_*` 表列在 `RAW_TABLES_A_REBUILD_KEEPS`；新增 `raw_*` 表時必須放進兩份清單之一，否則測試失敗。

### 3.14 推算記號 `hourly_load_import_marker`

全台逐時實際負載的推算已涵蓋到匯入帳本的哪個匯入時刻（[Dagster 排程](dagster-schedules.md)第 5 項）。只有匯入啟用時的排程推算讀寫它，經 `shiro_mlops.raw_import.derivation_backlog` 的 `DerivationBacklog`。

- **資料表**：一般資料表，非 hypertable，由基線 DDL 建立。
  - `subject` (VARCHAR(64), NOT NULL)：預測對象，目前只有 `nationwide`。
  - `imported_through` (TIMESTAMPTZ, NOT NULL)：已涵蓋的最晚匯入時刻，取自帳本的 `imported_at`，不取當下時刻。
  - **Constraint**: `PRIMARY KEY (subject)`。
- **沒有列**代表帳本涵蓋的小時都還沒有依匯入推算過。
- **更新**：推算寫入負載之後才更新。準時的推算把記號推進到帳本最新的匯入時刻，還沒結束的小時由下一次的推算窗口涵蓋。遲了很久才執行或重新執行舊 tick 的 run（帳本裡有評估時刻所在小時結束後才匯入的物件），記號停在第一個 slot 落在該小時或之後的物件之前，後面的小時因此留給下一次推算，不會被略過。
- **重建不清空它**：重建後的匯入時刻必定晚於清空前的（§3.11），全部歷史因此重算一次。
- 凍結資料不含這張表的列。

### 3.15 最近一次匯入的結局 `raw_import_last_outcome`

這個資料庫最近一次匯入怎麼結束，至多一列。匯入無法執行時，逐來源的匯入狀態（§3.12）停在先前的匯入，要靠這一列才看得出來。營運資料檢視器與 smoke check 讀它；寫入與讀取經 `shiro_mlops.raw_import.status` 的 `keep_last_import` 與 `read_last_import`。

- **資料表**：一般資料表，非 hypertable，由基線 DDL 建立。
  - `id` (SMALLINT, NOT NULL)：恆為 1，資料庫以 CHECK 約束。
  - `outcome` (VARCHAR(16), NOT NULL)：`completed` 或 `failed`（§3.12 的匯入結局）；資料庫以 CHECK 約束。有來源未驗證，但每個來源都判定過，仍是 `completed`。
  - `ended_at` (TIMESTAMPTZ, NOT NULL)：這次匯入結束的時刻。
  - `error` (TEXT)：失敗的原因，`failed` 時必有，`completed` 時為 `NULL`，資料庫以 CHECK 約束。缺 key 時指出變數名稱，資料庫錯誤只記例外型別；不含金鑰、資料庫密碼、SQL 與寫入的值。
  - **Constraint**: `PRIMARY KEY (id)`。
- **哪些匯入會寫**：五種操作、凍結資料的指令與手動指令（§9.6），寫進該次匯入的目標資料庫，覆寫前一次。run 開頭的匯入有重試時只記最後一次嘗試。手動指令在匯入未啟用時也寫；檢視器與 smoke check 在未啟用時不讀它。
- **不寫的情形**：拿不到匯入鎖（另一個匯入正在執行，會留下自己的結局）、拒絕重建、沒有確認重建、用法錯誤，以及缺 key 與資料庫錯誤以外的例外（run 或指令直接以該例外結束）。原有的列不變。
- **寫不進去時**只記一則警告，匯入的結局與各操作的反應不變。資料庫連不上時因此可能留著舊的一列。表還不存在時也寫不進去：缺 key 的匯入在建立 schema 之前就失敗，所以對尚未初始化的資料庫執行手動指令時，失敗不會留下紀錄。
- **沒有列**代表還沒有記過任何匯入。
- **重建不清空它**：它記的是匯入本身，由原始回應重建不出來。凍結資料不含這張表的列。

---

## 4. Feast 特徵庫視圖 (Feature View Schema)

- **Entity**: `location` (Join Key: `location`)；schema 凍結為動態視界預報任務專屬匯出（ADR-0009），entity 名稱不變，值為預測對象（`nationwide`）。`cwa_weather_features` 以其代表的預測對象為 entity 值，使兩個 view 可依同一 entity join。
- **Features (`taipower_load_features`)**:
  - `load_mw`: float32
  - `load_mw_lag_1`, `load_mw_lag_2`, `load_mw_lag_24`: float32
  - `load_mw_rolling_mean_6`, `load_mw_rolling_mean_24`: float32
  - `hour`, `dayofweek`, `is_weekend`, `is_day_off`: int64（`is_day_off` 依 GLOSSARY「放假日」，以 `holidays` 套件 Taiwan 曆的 `is_working_day` 判定）
  - `hour_sin`, `hour_cos`: float32
- **Features (`cwa_weather_features`)**:
  - `temperature`: float32
  - `relative_humidity`: float32
- **匯出來源**：`cwa_weather_features` 為預測對象的加權天氣（[ML 任務設定 §3](ml-tasks.md#3-runnerml_tasksrunnerpy) runner 讀取觀測時合成）。Feast 凍結為動態視界預報任務專屬匯出，由 `dynamic_horizon_forecast__features` 的訓練表（[Dagster 排程](dagster-schedules.md)，經 [ML 任務設定 §3](ml-tasks.md#3-runnerml_tasksrunnerpy) `training_data_from_table` 還原為目標序列與觀測天氣）自行計算上列欄位，不共用任何任務的特徵配方；Feast 無正式讀取者。
- **時間正確性**：訓練資料由 runner 以明確 `as_of` 讀取 `as_of` 以前的目標序列，時間窗由已累積的目標列推導，任務設定訓練窗上限（`training.policies.max_training_hours`）時只讀該窗內的列；serving 只讀負載起點往前 `lookback_hours`（[ML 任務設定 §3](ml-tasks.md#3-runnerml_tasksrunnerpy)）的歷史，禁止無界歷史掃描。lag 依時間戳取前 `L` 小時的負載，rolling 只統計前 `W` 小時內已有的觀測；缺漏小時不得由相鄰資料列冒充。lag / rolling 缺值不得以未來用電負載（`bfill`）填補，warm-up 列使用非洩漏哨兵值 `0.0`。
- **訓練氣象缺口**：氣溫與相對濕度只能由較早觀測 forward-fill 最多兩小時；補值後仍缺少任一必要氣象欄位的 load row 必須移除。禁止 `bfill` 與固定氣象常數。

## 5. Dagster Artifact 序列化與信任邊界

本節的 artifact 指 Dagster 資產經 `io_manager` 保存的 I/O 產物，與成品（model artifact，也就是模型目錄，見 [ML 任務設定 §4](ml-tasks.md#4-模型存放ml_tasksmodel_storepy)）不同，兩者的格式與信任邊界各自規定。

- 本機 `DATA_DIR` 下的 artifact 視為讀取時的非信任位元組；檔案系統寫入權限不等同於可安全執行其內容。
- DataFrame artifact 使用 Parquet；非 DataFrame artifact 僅允許 JSON-compatible 值，並以 `SHIRO-JSON-V1` envelope 標記後保存。
- loader 僅接受 Parquet magic 或 `SHIRO-JSON-V1` envelope；未識別格式（包含既有未標記 pickle）必須失敗，禁止執行 pickle 反序列化。
- 既有 pickle artifact 不提供相容性載入；需重新 materialize Dagster asset 產生新的 JSON artifact。此為明確的遷移策略。

### 5.1 預報實績 `forecast_track_record`

每個 `[downstream] issued_forecast = true` 的 ML 任務有自己的資產 `{task_id}__forecast_track_record`（[Dagster 排程](dagster-schedules.md)第 7 項，[ADR-0013 §2.3](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md#23-預報檢視的最低呈現內容)、[ADR-0022 §2.2](../adr/0022-keep-issued-forecasts-per-ml-task-and-remove-single-task-api-aliases.md)）。配對只取同一個 ML 任務的已發布預報，並以該任務的預測對象讀取逐時實際負載。彙整結果是 `src/shiro_mlops/data/forecast_track_record.py` 的具名狀態：累積天數未滿 7 為 `InsufficientTrackRecord`（累積不足，`metrics` 為 `null`），滿 7 為帶誤差指標的 `ForecastTrackRecord`。滿 7 天卻無指標、未滿 7 天卻有指標，這兩種組合都建構不出來。還沒有已發布預報時照常彙整，結果是累積不足、0 天。JSON 物件與具名狀態的轉換都由這個 module 負責：資產輸出 `track_record_to_artifact` 的結果，由 `io_manager` 以 `SHIRO-JSON-V1` 保存；讀回用 `track_record_from_artifact`。下游的 `forecast_view_export` 以 input 讀取指名預報檢視的 ML 任務那一份並投影為公開的預報實績 JSON（第 6 節）；該資產尚未 materialize 時，匯出改從資料庫彙整同一份紀錄。累積天數未滿 7 時：

```json
{"cutoff": "2026-11-20T10:00:00", "accumulated_days": 3, "metrics": null}
```

累積天數滿 7 時（曲線與時序節錄）：

```json
{
  "cutoff": "2026-11-20T10:00:00",
  "accumulated_days": 9,
  "metrics": {
    "lead_time_curve": [
      {"lead_time_hours": 1, "mape": 2.41, "mae": 612.5},
      {"lead_time_hours": 168, "mape": null, "mae": null}
    ],
    "lead_24": {"lead_time_hours": 24, "mape": 4.87, "mae": 1240.3},
    "lead_24_series": [
      {"target_hour": "2026-11-13T09:00:00", "actual_load_mw": 25012.0, "predicted_load_mw": 25830.4}
    ]
  }
}
```

- `cutoff`（字串）：統計截至時刻，台灣本地時間的整點，ISO 8601 不帶時區。計入的目標小時為 `[cutoff − 720h, cutoff)`。
- `accumulated_days`（整數，0–31）：累積天數，即窗內有配對（任一提前時數）的目標小時取台灣日期去重後的天數。尚無已發布預報時為 `0`。一律輸出。
- `metrics`（物件或 `null`）：`accumulated_days` 未滿 7 時為 `null`，曲線、提前 24 指標與時序都不產出，由資料源頭決定，不交給前端隱藏。滿 7 時為下列三個欄位：
  - `lead_time_curve`（陣列）：提前時數 1–168 固定 168 格，依提前時數排序。每格 `mape`（%）= mean(|預測 − 實際| / 實際) × 100、`mae`（MW）= mean(|預測 − 實際|)；窗內同一提前時數的所有配對混在一起算，不先按日或按發布時刻平均。沒有配對的格子 `mape` 與 `mae` 皆為 `null`，不設每格最少配對數。實際值不大於 0 的配對沒有百分比誤差，只計入 `mae`；某格的配對實際值全都不大於 0 時，該格 `mape` 為 `null` 而 `mae` 有值。提前 168 在正常營運下恆為 `null`：負載起點至少落後發布時刻一小時，提前時數最大只到 167。
  - `lead_24`（物件）：提前 24 的 MAPE 與 MAE，即 `lead_time_curve` 第 24 格，欄位相同；窗內沒有提前 24 配對時 `mape` 與 `mae` 為 `null`。
  - `lead_24_series`（陣列）：窗內同時有提前 24 已發布預報與有效逐時觀測的目標小時，每點 `target_hour`（字串，格式同 `cutoff`）、`actual_load_mw`、`predicted_load_mw`（MW），依目標小時排序，每個目標小時恰好一點。缺的小時直接省略，不補 `null`。同一目標小時有兩份發布都落在提前 24 時（只在發布間隔不足一小時時發生）取發布時刻較晚者；曲線仍計入兩者。
- 不含運行狀態、天氣來源、模型版本與資料缺口；窗內配對數與提前 24 配對數只記在 materialization metadata，不在輸出內。

## 6. 預報檢視公開 JSON（`/published/`）

資產 `forecast_view_export`（[Dagster 排程](dagster-schedules.md)第 8 項，[ADR-0015 §2.4](../adr/0015-publish-forecast-view-as-static-precomputed-output.md#24-公開資料契約)）每次執行都覆寫下列兩個固定檔名，不保留歷史。預報檢視只以相對路徑 `/published/<檔名>` 讀取；地端由 Nginx 提供地端目錄，雲端由 CloudFront 提供 S3（[預報檢視託管](forecast-view-hosting.md)）。

| 檔名 | 內容 | 地端路徑 | S3 key |
| :--- | :--- | :--- | :--- |
| `latest_issued_forecast.json` | 最新已發布預報（§6.1） | `DATA_DIR/published/latest_issued_forecast.json` | `published/latest_issued_forecast.json` |
| `forecast_track_record.json` | 預報實績（§6.2） | `DATA_DIR/published/forecast_track_record.json` | `published/forecast_track_record.json` |

- **欄位逐一列舉**：兩份 JSON 由 `data/forecast_view.py` 逐欄投影產生，上游新增的欄位不會自動公開。運行狀態、負載起點、天氣值、天氣來源、模型版本與資料缺口都不輸出。
- **時刻格式**：所有時刻為台灣本地時間、ISO 8601 帶 `+08:00` offset（例如 `2026-11-20T10:15:00+08:00`），觀眾瀏覽器不論位於哪個時區都能換算距當下的時間。與 §5.1 的 Dagster artifact（不帶時區）不同。
- **編碼**：UTF-8 JSON，不含 `NaN` 或無限大；出現時匯出失敗，不寫出無效 JSON。HTTP `Content-Type` 為 `application/json`；`Cache-Control` 由 Nginx 與 CloudFront 決定，上傳端不設定物件 metadata。
- **空狀態只由內容決定**：還沒有已發布預報、或累積天數未滿 7 時，兩份 JSON 仍照常輸出（見各小節），前端不以 HTTP 狀態碼推斷空狀態。
- **前端只驗證文件本身表達得出的關係**：前端 schema（`frontend/apps/forecast-view/src/schemas/published.ts`）驗證欄位型別與 §6.1 的 `issued_at` 與 `steps` 關係，不重複累積天數門檻與統計期間長度這類匯出端的規則。網站與 JSON 分開部署（[預報檢視託管 §5](forecast-view-hosting.md#5-部署與驗證)），前端若內建這些數字，匯出端調整後、網站更新前的合法文件會被判為讀取失敗。預報實績是否累積不足因此只看 `metrics` 是否為 `null`，`accumulated_days` 只供顯示；兩者是否一致由匯出端保證。
- **fixtures**：`tests/fixtures/published/` 是兩份 JSON 的範例，由單元測試核對與匯出結果一致，也供 Nginx smoke check 掛載。前端的 Docker 建置只含 `frontend/`，因此預報檢視的 MSW 另存一份 `latest_issued_forecast.json` 副本於應用內，由前端單元測試核對與此 fixture 相同。

### 6.1 最新已發布預報 `latest_issued_forecast.json`

指名預報檢視的 ML 任務發布時刻最晚的一份已發布預報（[§3](#3-地端時序資料庫模型-timescaledb-hypertables) 的 `issued_forecast`），不論距今多久；過舊提示由前端依 `issued_at` 判斷。

```json
{
  "issued_at": "2026-11-20T10:15:00+08:00",
  "steps": [
    {"target_hour": "2026-11-20T11:00:00+08:00", "predicted_load_mw": 31250.5},
    {"target_hour": "2026-11-20T12:00:00+08:00", "predicted_load_mw": 31980.0}
  ]
}
```

- `issued_at`（字串或 `null`）：預報時刻，即發布時刻。
- `steps`（陣列）：只含目標小時晚於 `issued_at` 的步，依目標小時排序；每步 `target_hour`（字串）與 `predicted_load_mw`（MW）。篩選由 `data/issued_forecast.py` 的 `IssuedForecast.forecast_steps` 負責。負載起點落後 $k$ 小時時，目標小時不晚於發布時刻的前 $k$ 步不輸出，因此步數為 $168 - k$。
- 還沒有任何已發布預報時為 `{"issued_at": null, "steps": []}`。`issued_at` 為 `null` 時 `steps` 必為空，前端把 `issued_at` 為 `null` 卻帶有步的文件視為讀取失敗；反之不然，`issued_at` 有值時 `steps` 仍可為空，契約不保證步數下限。

### 6.2 預報實績 `forecast_track_record.json`

指名預報檢視的 ML 任務最近一次 `{task_id}__forecast_track_record` materialization（§5.1）的公開欄位，即 [ADR-0013 §2.3](../adr/0013-present-forecast-track-record-from-scheduled-issued-forecasts.md#23-預報檢視的最低呈現內容) 的公開欄位加上統計截至時刻。結構與 §5.1 相同，差別只在時刻帶 `+08:00`：

```json
{
  "cutoff": "2026-11-20T10:00:00+08:00",
  "accumulated_days": 9,
  "metrics": {
    "lead_time_curve": [
      {"lead_time_hours": 1, "mape": 2.41, "mae": 612.5},
      {"lead_time_hours": 168, "mape": null, "mae": null}
    ],
    "lead_24": {"lead_time_hours": 24, "mape": 4.87, "mae": 1240.3},
    "lead_24_series": [
      {"target_hour": "2026-11-13T09:00:00+08:00", "actual_load_mw": 25012.0, "predicted_load_mw": 25830.4}
    ]
  }
}
```

- `cutoff`：統計截至時刻；`accumulated_days`：累積天數；`metrics`：未滿 7 天時為 `null`。各欄位的計算規則見 §5.1，數值原樣輸出、不另行四捨五入。
- 還沒有已發布預報時為 `{"cutoff": "<統計截至時刻>", "accumulated_days": 0, "metrics": null}`。
- 指名預報檢視的 ML 任務的 `{task_id}__forecast_track_record` 從未 materialize 過時（全新環境，或資產改名後第一次匯出），匯出從資料庫彙整該任務的預報實績，`cutoff` 取匯出 run 建立時刻的整點（同一 run 內的重試不變）。資料庫已有該任務的已發布預報與有效逐時觀測時，公開文件不是累積不足、0 天。尚無配對時仍為此空狀態。
- 窗內配對數與提前 24 配對數不輸出（只在 §5.1 的 materialization metadata）。

### 6.3 跨版相容

網站（CloudFront）與 JSON（地端匯出後上傳）的生效時刻不同：發布後網站可能先換新版、JSON 仍是上一版匯出端寫的，止損時主機也可能退回較早的發布（[ADR-0020 §2.8](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#28-主機的部署分支與更新)）。每一版預報檢視都必須讀得懂上一版匯出端產生的 JSON。

- **新欄位在引入的那一版必須是選填**：前端 schema 要讀的新欄位，在第一次加入匯出的那一版以 `.optional()`（或 `.nullable().optional()`）宣告，網站在欄位缺席時照常顯示。要改成必填，等下一次發布、`main` 上的 fixture 已帶有這個欄位之後。
- **不刪除、不改型別**：匯出端不移除前端仍在讀的欄位，也不改變既有欄位的型別或意義；需要時新增欄位，舊欄位依上一條的節奏退場。前端 schema 會略去未知欄位，匯出端先加欄位不影響已部署的網站。
- **fixture 隨匯出端更新**：§6 的 fixtures 與匯出結果一致，因此 `main` 上的 fixture 代表上一版匯出端的輸出。
- **CI 驗證**：進入 `main` 的 PR，`frontend` job 以 `make published-compat-check BASE=<PR base 的 commit>`（`scripts/check_published_compat.sh`）取出 PR base（`main`）上的 `tests/fixtures/published/`，以 PR 的前端 schema 解析（`frontend/apps/forecast-view/tests/unit/published-compat.test.ts`，以環境變數 `PREVIOUS_PUBLISHED_DIR` 指定目錄）；任一份被拒即失敗；base 上還沒有這個目錄時（fixtures 進入 `main` 之前的第一次發布），沒有需要相容的已發布 JSON，檢查略過並印出原因。本機以 `make published-compat-check BASE=origin/main` 重現。檔名與 schema 的對照在 `src/schemas/published-compat.ts`，網站已不讀的檔案不檢查。其他 PR 以同一個測試檢查自己分支的 fixtures。

## 7. 外部資料原始回應（`shiro_mlops.raw_responses`）

[ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md) 的雲端抓取、歷史回填與地端匯入共用本節的來源清單、物件 key 與中繼資料。子套件只匯入標準函式庫、boto3／botocore 與頂層的 `shiro_mlops`（只取 `__version__`），不讀 `Settings`。**切換前現行擷取不變**：§1–§3 的資料仍由 `shiro_mlops.data` 的 client 與 Dagster 排程（[Dagster 排程](dagster-schedules.md)）擷取入庫；本節的程式只負責抓取與寫入，在雲端由資料層的 Lambda 依排程執行（[雲端抓取的資源](cloud-fetch.md)），也可在本機以 `python -m shiro_mlops.raw_responses --source <識別碼> --output-dir <目錄>` 執行。讀取這些物件並匯入資料庫的程式在另一個子套件，見 [§9](#9-原始回應的匯入shiro_mlopsraw_import)。

### 7.1 來源清單 `src/shiro_mlops/raw_responses/sources.json`

一份 JSON 物件，唯一的欄位 `sources` 是來源的陣列。Python 載入時驗證，任一來源不合即整份失敗；Terraform 以 `jsondecode(file())` 讀同一份檔案，所以每個來源都帶齊下列欄位，沒有選填欄位。

| 欄位 | 型態 | 說明 |
| :--- | :--- | :--- |
| `id` | 字串 | 來源識別碼，即物件 key 的 `source=` 前綴；定案後不得更改 |
| `url` | 字串 | 不含金鑰的 HTTPS URL，與現行 client 相同 |
| `format` | `json`／`csv`／`xml` | 格式檢查的依據（§7.4），也是物件副檔名 |
| `cron_minute` | 字串 | 每小時觸發的 cron 分鐘欄位：`*/N`（N 整除 60）或 `0`–`59` 的單一分鐘 |
| `retry_wait_seconds` | 正整數陣列，1–3 個 | 每次重試前的等待秒數；一次執行最多嘗試「個數 + 1」次 |
| `request_timeout_seconds` | 正整數 | 對 `url` 的請求逾時秒數，作用於每一次阻塞的 socket 操作 |
| `download_timeout_seconds` | 正整數或 `null` | 兩段式抓取中下載轉址目標的逾時秒數；`redirect_host` 不為 `null` 時必填，否則必須為 `null` |
| `has_slot` | 布林 | 物件是否帶 slot（§7.3） |
| `requires_cwa_api_key` | 布林 | 是否以查詢參數 `Authorization` 送出氣象署金鑰；為真時 `url` 必須在 `https://opendata.cwa.gov.tw/` 且不帶查詢字串 |
| `redirect_host` | 字串或 `null` | 只用於氣象署 file API：第一個請求回 302 後，只跟隨到這個 HTTPS 主機，且不帶金鑰；其他來源為 `null`，不跟隨轉址 |
| `notify_after_minutes` | 正整數 | 雲端抓取多久沒有格式正確的新回應就通知，單位為分鐘；必須是 5 的倍數，且不超過 1440（一天）。Terraform 由它產生這個來源的 alarm（[雲端抓取的資源 §8](cloud-fetch.md#8-通知)） |

六個來源：

| `id` | 格式 | 排程 | 重試前等待（累計） | 逾時 | slot | 金鑰 | 通知門檻 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `taipower_supply_demand` | JSON | `*/10` | 10／20／40 秒（10／30／70） | 10 秒 | 有 | 無 | 60 分鐘 |
| `taipower_regional_supply_demand` | CSV | `*/10` | 10／20／40 秒（10／30／70） | 10 秒 | 有 | 無 | 60 分鐘 |
| `taipower_unit_generation` | JSON | `*/10` | 10／20／40 秒（10／30／70） | 10 秒 | 有 | 無 | 60 分鐘 |
| `cwa_observation` | JSON | `10` | 30／60／120 秒（30／90／210） | 10 秒 | 無 | 有 | 180 分鐘 |
| `cwa_forecast_f_d0047_089` | XML | `40` | 30／60／120 秒（30／90／210） | file API 10 秒，下載 60 秒 | 無 | 有 | 180 分鐘 |
| `cwa_forecast_f_d0047_091` | XML | `40` | 30／60／120 秒（30／90／210） | file API 10 秒，下載 60 秒 | 無 | 有 | 180 分鐘 |

- **排程只有一個欄位**：每個排程都由 `cron_minute` 組出自己的 cron 運算式，不另存一份：EventBridge Scheduler 取 `cron(<cron_minute> * * * ? *)`（`infra/terraform/data/fetch.tf`）；之後在地端以 Dagster 排程抓取時，取五欄的 `<cron_minute> * * * *`。台灣沒有日光節約且與 UTC 相差整數小時，同一個分鐘欄位在 UTC 與 `Asia/Taipei` 代表相同的時刻。
- **兩段式抓取**：`redirect_host` 不為 `null` 的來源，每次嘗試送出兩個請求：file API 套用 `request_timeout_seconds`，下載套用 `download_timeout_seconds`。與現行 client 的差別：現行 client 兩個請求都以 60 秒為限。

### 7.2 物件 key 與內容

- **key**：`source=<id>/date=<UTC 日期>/<UTC 抓取時刻>.<format>.gz`，抓取時刻精確到微秒、固定六位小數，例如 `source=taipower_supply_demand/date=2026-12-28/20261228T155530.123456Z.json.gz`。同一來源前綴內的字典序等於時間序。產生函式為 `shiro_mlops.raw_responses.objects.object_key`。
- **內容**：來源回傳的原始位元組以 gzip 壓縮（gzip 標頭的時間固定為 0），不轉碼也不重新序列化；S3 的 `Content-Type` 為 `application/gzip`，不設 `Content-Encoding`。
- **抓取時刻**：收到完整回應的時刻（UTC），不是排定時刻，也不是發出請求的時刻；兩段式抓取取下載回應的時刻。
- **只存 HTTP 200**：每次拿到的 200 各存成一個物件，格式不符的也存；非 200、逾時、連線錯誤與未核准的轉址都不存，只記 log。

### 7.3 中繼資料

S3 物件以使用者中繼資料（`x-amz-meta-<欄位>`）保存下列欄位；本機目錄以相同欄位寫進 JSON 檔（§7.5）。值都是可列印的 ASCII 字串。

| 欄位 | 值 | 說明 |
| :--- | :--- | :--- |
| `schema-version` | `1` | 中繼資料格式版本；讀取時不認得的版本即失敗 |
| `source` | 來源識別碼 | 同 `id` |
| `fetched-at` | `2026-12-28T15:55:30.123456Z` | 抓取時刻（UTC），固定六位小數 |
| `slot` | `2026-12-28T15:50:00Z` | 抓取時刻向下取整到 10 分鐘（UTC）；只有 `has_slot` 為真的台電來源有這個欄位，氣象署的物件沒有。歷史回填取該列的 `observed_at`，可以不等於抓取時刻所在的 10 分鐘（§7.7） |
| `source-url` | 來源清單的 `url` | 不含金鑰；鄉鎮預報記 file API 的 URL，不記轉址後的 URL |
| `content-sha256` | 64 位小寫十六進位 | 原始內容（壓縮前）的 SHA-256 |
| `format-check` | `match`／`mismatch` | 格式檢查結果（§7.4） |
| `origin` | `cloud_fetch`／`local_fetch`／`backfill` | 產生方式：雲端抓取、本機抓取、歷史回填 |
| `code-version` | 字串 | 雲端抓取取 Lambda 環境變數 `CODE_VERSION`；本機抓取與歷史回填取 `shiro_mlops.__version__` |
| `original-fetched-at` | 同 `fetched-at` 的格式 | 選填，只有歷史回填的氣象署物件有：資料庫該列原本的 `fetched_at`。匯入不使用 |

不記 HTTP 狀態，因為只存 200。延誤或重送的執行寫入實際收到回應的 slot；同一 slot 可以有多個物件。`ObjectMetadata.from_mapping` 讀回 `to_mapping` 的輸出後與寫入前相等，缺欄位、多欄位或值不合時失敗。

### 7.4 成功條件與格式檢查

一次執行最多嘗試 `retry_wait_seconds` 個數加一次。HTTP 200 且通過格式檢查即保存並結束；重試用盡仍未成功、或寫入失敗時，以例外結束，讓 Lambda 的非同步重送接手。格式檢查只看格式，不看欄位：

- **JSON**：原始位元組能以 `json.loads` 解析。
- **CSV**：能以 UTF-8 解碼（可帶 BOM），略過空白列後至少兩列，每列欄數相同且不少於 2。HTML 維護頁因此判為不符。
- **XML**：能以標準函式庫 `xml.etree.ElementTree` 解析為 well-formed XML。不用 defusedxml，以免帶入第三方套件；惡意文件最壞讓該次執行記憶體用盡後失敗重送，內容不被解析，不會洩漏資料。
- **解析器放棄也算不符**：解析時拋出的任何例外都判為不符，包括格式錯誤以外的例外，例如巢狀極深的 JSON 讓 `json.loads` 拋出 `RecursionError`；這個 200 照樣保存，然後繼續重試。

log、中繼資料與例外訊息都不含金鑰、帶金鑰的 URL、轉址後的 URL 或回應內容；每次嘗試的結果只記 HTTP 狀態或例外的型別名稱。

### 7.5 寫入目的地

兩種目的地的 key 相同，對呼叫端的行為也相同：key 已存在時以 `ObjectExistsError` 失敗，既有內容不變。

- **S3**：`PutObject` 帶 `If-None-Match: *`。S3 回 `PreconditionFailed`（412）或 `ConditionalRequestConflict`（409，同一 key 的條件寫入正在進行）時視為 key 已存在。只有一種 412 例外：botocore 已自動重送過的請求（回應的 `RetryAttempts` 大於 0）收到 412 時視為寫入成功，並以 INFO 記下 key，因為那是先前的傳送已寫入物件、只是回應沒有送達。重送後收到 409 仍視為 key 已存在，另一個寫入的結果還不確定。
- **本機目錄**：物件寫在 `<目錄>/<key>`；中繼資料寫在同一目錄的 `<物件檔名>.metadata.json`，內容是 §7.3 欄位的 JSON 物件。兩個檔案都先寫完暫存檔，再以 hard link 排他建立；中繼資料先建立，所以物件存在時它的中繼資料必定已完整寫入。中繼資料檔已存在時同樣視為 key 已存在。

### 7.6 進入點

- **Lambda**：handler 為 `shiro_mlops.raw_responses.lambda_handler.handler`，事件為 `{"source": "<id>"}`。環境變數 `RAW_RESPONSES_BUCKET`（bucket 名稱）、`CWA_API_KEY_PARAMETER`（存放氣象署金鑰的 SSM SecureString 參數名稱）與 `CODE_VERSION`（程式版本）缺一即失敗，訊息列出缺漏的名稱；事件的來源不在清單上時同樣失敗。一次執行成功後送一個 CloudWatch 資料點，送不出去時只記警告（[雲端抓取的資源 §8](cloud-fetch.md#8-通知)）。金鑰在執行時以 `GetParameter`（`WithDecryption`）讀取，只有氣象署來源會讀。
- **本機**：`python -m shiro_mlops.raw_responses --source <id> --output-dir <目錄>`，逐行印出寫入的 key，`origin` 為 `local_fetch`。氣象署來源的金鑰讀環境變數 `CWA_API_KEY`，缺少時以結束碼 2 失敗；重試用盡時結束碼為 1。

### 7.7 歷史回填（`shiro_mlops.raw_backfill`）

由人執行的程式，把資料庫保存的歷史回應做成本節格式的物件，寫到指定的 bucket 或本機目錄（[ADR-0021 §2.10](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#210-歷史資料與切換)）。**回填物件的內容是重組的，不是來源回傳的原始位元組**：資料庫只存解析後的 JSON、XML 的文字與區域供需的逐列欄位。`content-sha256` 因此是重組內容的雜湊，不能拿來和雲端抓取的物件比對。程式以拒絕寫入的連線讀來源資料庫；TimescaleDB 為 `REPEATABLE READ READ ONLY` 的單一交易，檢查與寫入看到的是同一批列。

#### 物件與時刻

| 來源識別碼 | 一個物件 | 抓取時刻 | `slot` | `original-fetched-at` |
| :--- | :--- | :--- | :--- | :--- |
| `taipower_supply_demand` | 一列快照 | 該列的 `created_at` | `observed_at` | 無 |
| `taipower_regional_supply_demand` | 同一個 `observed_at` 的各列 | 各列共同的 `created_at` | `observed_at` | 無 |
| `taipower_unit_generation` | 一筆 batch header | 該 slot 機組列中最早的 `created_at` | `observed_at` | 無 |
| `cwa_observation` | 一筆觀測 batch | batch 的 `created_at` | 無 | batch 的 `fetched_at` |
| `cwa_forecast_f_d0047_089`、`cwa_forecast_f_d0047_091` | 一筆預報 release | release 的 `created_at` | 無 | release 的 `fetched_at` |

- **機組不用 header 的 `created_at`**：遷移 `0006_move_unit_generation_payload_to_batch` 之前的 header 都記成遷移執行的時刻。
- **其餘中繼資料**：`origin` 為 `backfill`，`source-url` 取自來源清單，`format-check` 以 §7.4 的檢查對重組的內容實際執行。不符的列不產生物件，列為 `unusable_payload`，所以寫出的物件都是 `match`。
- **匯入後與原資料庫的差異**：機組 header 的 `created_at`、觀測 batch 與預報 release 的 `fetched_at` 變成抓取時刻，四張完整回應表的 `raw_payload` 變成 `NULL`，各列的抓取時刻欄位（`fetched_at` 與 `*_fetched_at`）改為物件的抓取時刻。其餘欄位與 `created_at` 相同。

#### 重組規則

同一筆資料不論存在 SQLite 或 TimescaleDB、執行幾次，內容的位元組都相同。

- **JSON**：UTF-8，鍵依名稱排序，非 ASCII 字元不跳脫，分隔符為 `,` 與 `:`，不含空白。數值採兩種資料庫都還原得出的寫法：帶指數的整數值寫成整數（`1e+16` 寫成 `10000000000000000`），負零寫成 `0.0`。
- **XML**：資料庫存的字串以 UTF-8 編碼，不改動。
- **CSV**：UTF-8、不帶 BOM，換行為 CRLF。欄位依序為 `時間`、`區域`、`發電(萬瓩)`、`用電(萬瓩)`，其餘欄位接在後面並依名稱排序；來源沒有 `發電(萬瓩)` 時不補這一欄。列依北部、中部、南部、東部排序，值取各列 `raw_payload` 裡的字串。

#### 盤點項目

任何一項不為 0 就不能上傳，也不能切換：清空擷取資料表再匯入後，這些列會遺失或改變。程式不自動修正，由人決定。

| 項目 | 來源 | 計數的對象 |
| :--- | :--- | :--- |
| `key_collision` | 全部，逐來源計 | 與同一來源先前的物件抓取時刻相同的物件 |
| `unusable_payload` | 全部 | `raw_payload` 為空（SQL `NULL` 或 JSON `null`）、JSON 來源存的不是物件或陣列、預報存的不是文字、同一 slot 的區域供需欄位不一致或缺少必要欄位、內容通不過格式檢查 |
| `unusable_time` | 全部 | 取不到 `created_at`（機組為該 slot 沒有機組列，或任一列為 `NULL`），或 `observed_at` 不在整秒上，`slot` 記不下 |
| `regional_slot_mixed_created_at` | 區域供需 | 各列 `created_at` 不同的 slot |
| `regional_slot_mixed_source_time` | 區域供需 | 各列 `source_time` 不同的 slot |
| `unit_row_from_earlier_response` | 機組 | header 保存的回應裡沒有的機組列：`source_time` 早於同一 slot 最晚者、`fetched_at` 早於 header，或 header 有 `fetched_at` 而該列沒有 |
| `unit_row_added_later` | 機組 | `created_at` 晚於同一 slot 最早者的機組列，即同一 slot 重抓時才出現的機組。一個 slot 只有一個物件，重建後它的知悉時間會提前到該 slot 的第一次抓取 |
| `unit_slot_without_header` | 機組 | 沒有 batch header 的 slot |
| `response_without_rows` | 觀測、鄉鎮預報 | 沒有任何子列的 header：先前存過的測站全部列在 `missing_station_ids` 的觀測 batch，或沒有鄉鎮列的 release。回應裡沒有任何設定中的測站或鄉鎮時，地端擷取仍寫入 header，匯入則記為 `unparseable`（§9.2）而不寫 |
| `observation_without_batch` | 觀測 | `created_at` 對不到任何觀測 batch 的 `created_at` 的測站列 |
| `forecast_row_without_release` | 鄉鎮預報 | 沒有對應 release 的鄉鎮列 |
| `forecast_row_from_earlier_response` | 鄉鎮預報 | release 保存的回應裡沒有的鄉鎮列：`fetched_at` 早於其 release，或行政區列在 release 的 `missing_geocodes` |
| `forecast_row_added_later` | 鄉鎮預報 | `created_at` 為空或晚於其 release 的鄉鎮列 |

同時符合兩項的機組列或鄉鎮列只計入表中較前的一項。

**重抓後消失的列**：header 與 release 只保存最後一份回應，之前的回應才有的列無法重建。每次寫入都會更新回應中每一列的 `fetched_at`，值沒變也一樣；較早抓取的回應晚到時，header 與列都保留較晚的時刻（§3 擷取資料表的寫入規則）。`fetched_at` 較早的列因此不在 header 保存的回應裡。

盤點只看列與 header 的對應，不重新解析內容，以下情形看不出來：

- **沒有 `fetched_at` 的列**（遷移 `0013_add_row_fetch_times` 之前寫入，之後沒有再抓到）：同一 slot 少了某部機組而 `source_time` 相同，且 header 也沒有 `fetched_at`；或行政區還在，只少了部分有效時間。
- **解析結果和當時不同**：設定移除了鄉鎮或測站，或解析器改過。
- **沒有子列的觀測 batch，而更早存過的測站已從設定移除**：`missing_station_ids` 只列當時設定中的測站，分不出這個 batch 有沒有子列。

這些情形要由匯入後的切換模式逐表比對（§10.1）發現，而比對只涵蓋 `--before` 之前首次保存的列。落在範圍之後的，並行檢查（§10.2）只列得出檢查期間內首次保存而受檢缺少的 slot、測站觀測或預報版本，以及兩邊都有而值不同的列。其餘沒有任何檢查會列出，例如少了的機組列或鄉鎮列，以及上述沒有子列的觀測 batch。

盤點的結果型別是 `shiro_mlops.raw_backfill.audit` 的 `Audit`：`passed`、逐來源逐項的 `counts`，以及帶有問題鍵的 `problems`。

#### 上傳

- **先檢查，後寫入**：盤點不為 0 時停下；接著列出目的地的物件，key 已存在時比對中繼資料的 `content-sha256`，相同的略過，任何一個不同就列出全部衝突並停下。檢查都通過才寫第一個物件，一律經 §7.5 的目的地。寫入途中才發現 key 已存在時，同樣比對後略過或停下。不覆寫、不刪除，也不錯開相撞的時刻。
- **仍在重抓的預報版本**：預設略過每個資料集 `fetched_at` 最晚的版本，因為地端每小時的擷取可能再改寫它，而物件只能寫一次。地端停止擷取後，第二次上傳以 `--include-refetched-forecasts` 納入。盤點仍涵蓋它。
- **中斷後重跑**：已寫入的物件留著，重跑時比對後略過。本機目錄的寫入若恰好在兩個檔案之間中斷，會留下沒有物件的中繼資料檔，重跑時停在這個 key，由人移除該檔後再跑。

#### 進入點

`python -m shiro_mlops.raw_backfill <動作>`：

| 動作 | 說明 |
| :--- | :--- |
| `audit` | 盤點：各來源的物件數與每個項目的筆數 |
| `preview` | 預覽：上傳會選取的物件數與大小（gzip 後的位元組數），不連目的地 |
| `upload` | 上傳，結束時印出寫入、略過與排除的數量 |

| 選項 | 適用 | 說明 |
| :--- | :--- | :--- |
| `--database <URI>` | 全部 | 來源資料庫，預設為設定的 TimescaleDB。SQLite 檔案不存在時視為用法錯誤，不建立它 |
| `--all-rows` | 全部 | 列出每個有問題的鍵；預設每項只列前 10 個 |
| `--include-refetched-forecasts` | `preview`、`upload` | 納入仍在重抓的預報版本 |
| `--bucket <名稱>`、`--output-dir <目錄>` | `upload` | 目的地，必須且只能給一個；不從 `Settings` 取預設值 |

- **S3 的身分**：boto3 的預設憑證鏈與區域，由執行的人提供短期憑證；不使用 `Settings` 裡預報檢視或資料層的 key。環境變數 `AWS_ACCESS_KEY_ID` 也在預設憑證鏈裡，所以不要在帶有預報檢視 key 的容器內執行。需要的權限為 `s3:ListBucket`、`s3:GetObject` 與 `s3:PutObject`。
- **結束碼**：0 為完成且沒有問題；盤點或預覽發現問題、上傳停下、目的地或資料庫無法存取時為 1；用法錯誤（包括沒有指定目的地）為 2。
- 輸出不含金鑰、資料庫密碼或回應內容。

---

## 8. 地端自產資料的備份

`src/shiro_mlops/backup.py` 把只存在主機上的資料備份到資料層的備份 bucket（[ADR-0021 §2.7](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#27-地端自產資料的備份)）。執行時機見 [Dagster 排程](dagster-schedules.md)第 14 項，bucket 的保護與過期規則見 [Terraform state 與部署權責](terraform-state-and-deployment.md#備份-bucket)，還原步驟見[還原指南](../how-to/restore-on-prem-backup.md)。

| key | 內容 | 期限 |
| :--- | :--- | :--- |
| `dumps/daily/<時刻>.dump` | 整個資料庫的 `pg_dump` custom format，不以 `--table` 挑表 | 35 天 |
| `dumps/daily/<時刻>.json` | 該份 dump 的伺服器版本：`{"postgresql": "15.18", "timescaledb": "2.28.3"}` | 與 dump 相同 |
| `dumps/monthly/<時刻>.dump`、`.json` | 當月第一次存成的每月 dump，與同一次備份的每日 dump 內容與檔名都相同 | 365 天 |
| `files/<相對於 DATA_DIR 的路徑>` | `models/`、`handoffs/` 與 `lab/freezes/` 的檔案，例如 `files/models/<task_id>/<sha256>/declaration.json` | 不過期 |

- **時刻**：開始備份的台灣本地時間，格式 `YYYY-MM-DDTHHMMSS`，例如 `2027-01-03T044500`。月份也以它判定；`dumps/monthly/` 已有當月的 `.dump` 時不再寫。
- **資料表**：dump 不排除任何表。擷取資料表、匯入帳本（§3.11）與匯入狀態（§3.12）可由原始回應重建，一樣在 dump 裡；推算記號（§3.14）遺失時只會多重算一次。已發布預報的 `import_state`（§3）重建不出來，只能靠 dump。原始回應的本機鏡像 `raw-responses/` 不備份，它的正本在 S3。
- **順序**：先存 dump 再上傳檔案，dump 的紀錄指到的模型因此都在備份裡。每份 dump 的 `.json` 先寫，所以 bucket 裡的 dump 必定查得到版本。
- **略過的檔案**：三個目錄的第一層中以 `.` 開頭的項目，即模型儲存的鎖檔與暫存目錄、凍結進行中的 `.partial`。模型目錄之內以 `.` 開頭的檔案屬於模型的雜湊，照樣備份。
- **只新增**：這些檔案寫入後不再改變，所以只比對 key，bucket 已有的不重傳。本機刪除的檔案仍留在 bucket。
- **條件寫入**：每個物件都以單次 `PutObject` 帶 `If-None-Match: *` 建立。檔案的 key 已存在（412）視為已備份；dump 的 key 已存在則失敗，除非是 botocore 重送時遇到自己先前寫入的物件。409 一律失敗，因為另一個寫入的結果還不確定。
- **大小上限**：S3 的單次 `PutObject` 上限為 5 GB，任何一個檔案超過時該次備份失敗。

---

## 9. 原始回應的匯入（`shiro_mlops.raw_import`）

依 [ADR-0021 §2.4](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#24-匯入與驗證)，把 §7 的物件解析進擷取資料表（§3.13）、記進匯入帳本（§3.11），並逐來源判定狀態（§3.12）。由五種操作在 run 開頭執行（[Dagster 排程](dagster-schedules.md#run-開頭的匯入)），凍結資料的指令也在開頭執行（[`lab/` 契約 §1](lab.md#1-凍結資料srcshiro_mlopsfreezepy)），也可以手動執行（§9.6）。**切換前現行擷取不變**：沒有設定 bucket 的 stack 行為與加入匯入之前相同。

地端對原始回應只讀：匯入、重建與重新解析對 bucket 只發出 `ListObjectsV2` 與 `GetObject`，不寫入也不刪除。

### 9.1 物件來源與本機鏡像

| 情形 | 清單與物件來自 | 可達到的狀態 |
| :--- | :--- | :--- |
| 設定了 `RAW_RESPONSES_S3_BUCKET` | S3，經本機鏡像讀取 | 已驗證 |
| 沒有設定 bucket | 本機目錄，它就是正本 | 已驗證 |
| 以選項要求離線 | 只有本機鏡像 | 一律為連不到 |

只列出來源清單上六個來源的前綴。離線要明確指定，連不到 S3 時不會自動退回。

- **本機目錄**：`Settings.raw_responses_dir`，即 `DATA_DIR/raw-responses`，格式同 §7.5。目錄不存在時視為連不到；目錄在而來源的前綴不在時，視為該來源沒有物件。
- **鏡像**：從 S3 下載的物件連同中繼資料存進同一個目錄。讀物件時先讀鏡像，解壓後的 SHA-256 等於中繼資料所記，且檔案的 MD5 等於清單的 ETag，才採用；任一不符或缺少時從 S3 下載並覆寫鏡像。內容相同時不重寫。鏡像寫不進去時，該來源停在這個物件，記為不一致（`write_failed`，§9.2），其餘來源照常匯入。
- **鏡像的擁有者**：以 root 執行的匯入（Dagster 容器）在鏡像中新建的每一層目錄、物件檔與中繼資料檔，擁有者與群組都和所在的目錄相同，所以由它從頭建立的鏡像屬於 `DATA_DIR` 的擁有者，主機使用者也寫得進去。既有的目錄與檔案不修正：在先前屬於 root 的目錄裡新建的仍屬於 root，要先[改一次擁有者](../how-to/run-lab-study.md#指令以-not-frozen-拒絕時)。改擁有者失敗時只記警告，物件照常留在鏡像，不影響來源的狀態。
- **離線時的鏡像**：沒有清單可比對，只驗 SHA-256。不符的檔案不匯入也不記帳，數量寫進錯誤訊息；它在 S3 上可能是好的。鏡像缺了哪些檔案則無從得知。兩者都可能比匯入水位往前回看的範圍還早，增量列出不會再看到，所以離線匯入記進了任何物件（匯入水位可能因此前進）或略過損壞檔案的來源，最近一次全量比對改記為未通過，之後以全量比對補上才回到已驗證。

### 9.2 匯入一個物件

六個來源走同一條流程，`shiro_mlops.raw_import.declarations.SOURCE_IMPORTS` 逐來源宣告解析、寫入與警告三件事。寫入一律經 §3 的擷取資料表寫入規則。

- **時刻**：抓取時刻與 slot 取自中繼資料，不自行推算。
- **格式檢查結果不影響匯入**：`format-check` 為 `mismatch` 的物件照樣解析，以解析結果為準。
- **無法解析**：key 不是該來源會寫出的格式（不下載）；中繼資料缺漏、不合法，或與 key 的來源、抓取時刻不一致；解壓失敗；內容的 SHA-256 不符；解析拋出任何例外；沒有任何設定中的測站或鄉鎮。原因記進帳本。
- **已入庫但有警告**：氣象署缺測站（`missing station <編號>`）或鄉鎮（`missing township <代碼>`），區域供需或機組的個別列被略過（`skipped row <列號>: <原因>`）。
- **寫入失敗**不算無法解析，也不略過：物件的資料列寫不進資料庫（例如值超過欄位長度，或含有 PostgreSQL 存不了的 NUL 字元），或下載後存不進鏡像時，該來源停在這個物件，它與之後的物件都不記帳，下一次匯入從它重試。
  - 同一批裡排在它之前的物件照常提交：整批寫入失敗後改為逐一提交，直到失敗的那一個。
  - 該來源記為不一致，種類為 `write_failed`。訊息指出物件 key；資料庫錯誤另附例外型別與 SQLSTATE，不含寫入的值與 SQL。其餘來源照常匯入。手動執行時結束碼為 1。
  - 資料庫斷線例外：匯入鎖隨連線失去，所以整個匯入立刻失敗，不再寫入任何資料或狀態。
- **測站與鄉鎮清單改變後要重建**：氣象署以匯入當下的 `settings.cwa_locations` 解析。清單改變後，已入庫的物件不會自動重新解析；要讓新的測站或鄉鎮有歷史資料，須重建（§9.4）。

### 9.3 順序、交易、鎖與期限

- **順序**：來源依來源清單的順序處理；指定優先來源時，它們依給定的順序先處理，其餘接在後面，每次仍涵蓋全部六個來源。同一來源內依抓取時刻由早到晚。
- **交易**：每個交易含至多 20 個連續的物件，資料列與帳本列一起提交。帳本已有的 key 不再處理，中斷後再執行一次匯入即接著做。
- **清單範圍**：增量列出從匯入水位往前回看一段時間（預設 24 小時）開始；帳本沒有該來源時，列出的就是全部，並視為一次全量比對。更早才寫入的物件由全量比對找出。全量比對以選項要求；匯入函式的這個選項也接受一個函式，在取得鎖之後以當時的狀態決定，同時啟動的匯入因此不會各做一次。
- **鎖**：同一個資料庫同時只有一個匯入或重建。TimescaleDB 用 session 層級的 advisory lock（鍵值與 schema 遷移的不同），所有寫入都走持有鎖的那條連線；SQLite 用資料庫檔案旁 `<檔名>.import.lock` 的 `flock`。
- **期限**：選用，自呼叫起算，等鎖的時間計入，在物件之間檢查；單一 S3 請求有自己的逾時與重試上限，所以可能超過期限數十秒。送出成功訊號的時間也計入期限。到期時提交手上的物件後停止，還沒處理完的來源記為不一致。期限內拿不到鎖時不匯入，已持久化的狀態不變。

### 9.4 重建

清空 §3.13 的資料表，再走同一條流程從空帳本匯入。只在明確要求時清空；清空在取得鎖之後以單一交易進行。中斷後以一般的匯入接著做即可補齊資料；因為中斷的那次沒有通過全量比對，要再做一次全量比對才會回到已驗證。

清空之前先確認補得回來。下列任一情形拒絕重建（`RebuildRefusedError`），不清空任何表：任一來源列不出清單；六個來源都沒有物件；有來源沒有物件，資料庫卻還有它的列（訊息指出是哪些來源，例如回填漏掉的）；期限已過。兩個鄉鎮預報來源共用資料表，以 `dataset_id` 分辨。沒有物件也沒有列的來源不妨礙重建。

重建後，匯入寫入的列沒有完整回應（§3 Payload 契約），歷史回填須先完成。

### 9.5 重新解析

以選項要求，把帳本裡無法解析的物件再解析一次，成功的改記為已入庫。一般的匯入不會自動重試它們。

### 9.6 設定與進入點

| 變數 | 說明 |
| :--- | :--- |
| `RAW_RESPONSES_S3_BUCKET` | 原始回應 bucket；留空代表不使用 S3 |
| `DATA_AWS_ACCESS_KEY_ID`、`DATA_AWS_SECRET_ACCESS_KEY` | 資料層使用者的 key。設定了 bucket 而缺任一把時，在建立 client 之前以 `MissingDataLayerKeyError` 失敗並指出變數；不讀 `AWS_ACCESS_KEY_ID`，也不退回 boto3 的預設憑證鏈 |
| `AWS_DEFAULT_REGION` | bucket 的區域 |
| `SUCCESS_SIGNALS_ENABLED` | 匯入成功時是否送訊號到 CloudWatch，預設 `false`；條件見 [Dagster 排程](dagster-schedules.md#成功訊號) |

- **匯入是否啟用**：呼叫端以 `Settings.raw_import_enabled` 判斷，它由擷取模式 `Settings.ingestion_mode`（[Dagster 排程](dagster-schedules.md)）導出，bucket 設定只在那裡判定一次；目前等同設定了 bucket，不需要 key，也不建立 client。它只決定其他程式要不要呼叫匯入；未啟用時手動進入點仍可對本機目錄執行。Compose 把這些變數傳給 Dagster；API 只拿到 bucket 名稱，供這個判定使用。
- **run 開頭的匯入**：`shiro_mlops.raw_import.run_start` 的 `import_at_run_start(engine, *, reads, full_comparison_day, time_limit=None, mirror_directory=None, ...)`（`...` 是測試用來替換物件來源、時鐘與等待的參數），由呼叫端先以 `raw_import_enabled` 判斷。它負責重試與每日全量比對，規則見 [Dagster 排程](dagster-schedules.md#run-開頭的匯入)；不需要 Dagster。
- **指令**：`python -m shiro_mlops.raw_import`，逐來源印出狀態、數量與涵蓋範圍。

| 選項 | 說明 |
| :--- | :--- |
| `--database <URI>` | 目標資料庫，預設為設定的 TimescaleDB |
| `--full-comparison` | 列出每個物件 |
| `--rebuild`、`--confirm-rebuild` | 重建。兩者都給才會清空；執行前印出目標資料庫與要清空的表，只給前者時印出後結束 |
| `--reparse` | 重新解析；不能與 `--rebuild` 並用 |
| `--offline` | 只讀本機鏡像 |
| `--look-back-hours <小時>` | 增量列出的回看長度，預設 24 |
| `--time-limit-seconds <秒>` | 期限，預設不限 |
| `--mirror-dir <目錄>` | 本機目錄或鏡像的位置，預設 `DATA_DIR/raw-responses` |
| `--priority <來源識別碼>` | 優先來源，可重複，依給定順序 |

- **結束碼**：所有來源都已驗證時為 0；任一來源未驗證、拿不到鎖、拒絕重建、缺 key 或沒有確認重建時為 1；用法錯誤（包括不在來源清單上的優先來源）為 2，不匯入也不清空。
- **由誰執行**：Dagster 容器與主機使用者都可以執行，鏡像的擁有者依 §9.1 的規則時，兩者都寫得進去。在容器內執行時：`docker compose --env-file .env -f docker/docker-compose.yml exec dagster-webserver python -m shiro_mlops.raw_import`。
- 輸出不含金鑰與資料庫密碼。

---

## 10. 擷取資料表的比對（`shiro_mlops.ingestion_comparison`）

由人執行的兩個檢查，比較兩個資料庫的擷取資料表（§3.13）。逐表比對用在回填、切換與還原演練；並行檢查用在雲端與地端同時抓取的期間。

- **只讀取**：兩個資料庫都在唯讀的連線上讀取，不寫入、不取匯入鎖，也不建立或遷移 schema。TimescaleDB 一側是單一 `REPEATABLE READ` 交易，期間有其他程式寫入也不影響結果。
- **兩邊都要指定**：基準（可信的一側）與受檢各以參數給定，不取設定的資料庫。
- **schema 遷移紀錄**：兩邊的 `schema_migration` 不同時拒絕執行，並列出各自多出的遷移。
- **值的比較與資料庫種類無關**：時間比較同一個瞬間；JSON 比較解析後的內容，不受鍵的順序與數字寫法影響；空值只等於空值，JSON 的 `null` 不等於 SQL `NULL`。所有欄位都由 schema 讀出，遷移新增的欄位自動納入。
- **記憶體**：兩邊依同一個順序串流對齊，用量不隨列數成長。
- **沒有比對到資料就是失敗**：八張擷取資料表在兩邊都沒有任何列（匯入帳本不算），或基準在期間內沒有首次保存任何項目時，即使沒有差異也判為失敗，並說明原因。個別的資料表或來源為 0 時不算失敗，只標示 `NO ROWS COMPARED`、`NOTHING CHECKED` 或 `NOTHING COMPARED`；它沒有被驗證，由執行的人確認是否合理。

### 10.1 逐表比對

比對 `INGESTION_TABLES` 中的八張擷取資料表，嚴格模式另加匯入帳本 `raw_import_object`。匯入狀態 `raw_import_status` 與清單以外的表（包括 `raw_taipower_load`）不比。

函式為 `shiro_mlops.ingestion_comparison.tables` 的 `compare_ingestion_tables(baseline, candidate, *, mode=ComparisonMode.STRICT, before=None, keys_kept=20)`。每張表以主鍵對齊後回報四類問題，任一類都是失敗：只在基準、只在受檢、值不同（附欄位名稱）、`created_at` 不同。另輸出兩邊的列數，以及對所有比較過的列計算的 SHA-256；兩邊相同時雜湊相同。

| 模式 | 基準 | 受檢 | 判定 |
| :--- | :--- | :--- | :--- |
| `strict`（預設） | 由匯入寫成 | 由匯入寫成 | 所有欄位都要相同。匯入帳本也要相同，`imported_at` 除外 |
| `cutover` | 由地端擷取寫成 | 由 S3 重建 | 先依下表換算，其餘同嚴格模式；不比匯入帳本 |

切換模式的五種預期差異。每一項都輸出影響的列數，不算失敗；同樣的差異在嚴格模式是失敗：

| 預期差異 | 換算規則 | 影響的列數 |
| :--- | :--- | :--- |
| `raw_taipower_unit_generation_batch.created_at` | 基準改取該 slot 機組列最早的 `created_at`；受檢的值與它不同就是失敗 | 基準中換算後與原值不同的列 |
| `raw_cwa_observation_batch` 的主鍵 `fetched_at` | 基準以 `created_at` 代替來對齊 | 同上 |
| `raw_cwa_forecast_release.fetched_at` | 不比較 | 兩邊都有而值不同的列 |
| 四張存完整回應的表（§3 Payload 契約）的 `raw_payload` | 不比較，也不讀出內容。區域供需逐列的 `raw_payload` 照常比較 | 兩邊都有該列，且任一邊存有回應的列 |
| 遷移 `0013_add_row_fetch_times` 新增的抓取時刻欄位 | 不比較 | 兩邊都有而任一欄不同的列 |

**範圍**（`before`，選用）：只比對 `created_at` 早於指定時刻的列，兩邊各自套用；匯入帳本以 `fetched_at` 判斷。切換模式的機組 batch header 以換算後的 `created_at` 判斷。

- 某一列只在一邊落在範圍內時，回報為只在那一邊。
- 判斷用的時刻是空值的列一律在範圍內：無從得知它是否較晚，略過會掩蓋它。
- 範圍不看值來自哪一次抓取。範圍內的列仍可能被之後抓取的物件改寫（同一預報版本會重抓數小時），兩邊匯入的物件不同時，時刻要留餘裕。

### 10.2 並行檢查

基準由地端擷取寫成，受檢只匯入雲端的物件。函式為 `shiro_mlops.ingestion_comparison.parallel_period` 的 `check_parallel_period(baseline, candidate, start, end, *, keys_kept=20)`，期間為半開區間 `[start, end)`，兩者都必須給。

- **涵蓋**：基準在期間內首次保存的項目，受檢都要有；缺少的逐來源列出鍵，是失敗。一個項目有多列時，以最早的 `created_at` 為首次保存。

  | 來源 | 項目 |
  | :--- | :--- |
  | 全台供需、區域供需、機組 | 每個 `observed_at` |
  | 測站觀測 | 每個 `observed_at`、`station_id` |
  | 鄉鎮預報（兩個資料集各自回報） | 每個 `dataset_id`、`issued_at`、`source_updated_at` |

- **值**：基準在期間內保存的列，與受檢中來源時間相同的列，值必須相同；不同的列出資料表、鍵與欄位名稱，是失敗。受檢的列不限保存時刻。

  | 資料表 | 視為來源時間相同 |
  | :--- | :--- |
  | 區域供需 | `source_time`、`region` |
  | 機組 | `source_time`、`unit_type`、`unit_name` |
  | 測站觀測 | `observed_at`、`station_id` |
  | 鄉鎮預報 | 同一版本的 `valid_from`、`valid_to`、`geocode` |

  - 全台供需沒有可用的來源時間，只看涵蓋。
  - 不看 `created_at`、`raw_payload` 與各抓取時刻欄位；區域供需與機組也不看 `observed_at`，同一個來源時間可能在不同的 slot 抓到。
  - 同一個來源時間有多列時，所有列的值都要相同；來源在同一時間下改過值時因此會失敗。
- **只在受檢一側**：受檢在期間內首次保存、基準完全沒有的項目，只輸出筆數，不算失敗。
- 沒有 `created_at` 的列視為在期間內。
- **不涵蓋**：slot 或版本兩邊都有，而受檢少了其中某部機組、區域或鄉鎮列時，不會回報。

### 10.3 指令

`python -m shiro_mlops.ingestion_comparison <tables|parallel>`。

| 選項 | 適用 | 說明 |
| :--- | :--- | :--- |
| `--baseline <URI>`、`--candidate <URI>` | 兩者 | 必填，兩個資料庫；指向同一個時拒絕 |
| `--keys-shown <筆數>` | 兩者 | 每一類問題最多列出幾個鍵，預設 20；筆數一律是完整的 |
| `--mode <strict\|cutover>` | `tables` | 預設 `strict` |
| `--before <時刻>` | `tables` | 範圍；不給時比對全部 |
| `--start <時刻>`、`--end <時刻>` | `parallel` | 必填，期間的起訖 |

- **時刻**：ISO 8601；沒有時差時視為台灣本地時間。輸出的時刻一律為台灣時間並帶時差，例如 `2026-12-20T09:00:00+08:00`。
- **結束碼**：沒有任何失敗時為 0；有失敗、沒有比對到資料、遷移紀錄不同，或資料庫讀不到、途中出錯時為 1；用法錯誤（包括 SQLite 檔案不存在）為 2。資料庫的錯誤只印種類。
- 輸出不含資料庫密碼、`raw_payload` 的內容與其他欄位的值。
