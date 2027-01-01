-- Initialize TimescaleDB Extension and Hypertables for Shiro MLOps Platform
--
-- 本檔是凍結的基線（ADR-0017）：既有表的 CREATE TABLE 不再修改，對既有表的變更一律寫成
-- src/shiro_mlops/core/schema_migrations.py 的遷移。新增整張表仍直接加在本檔。
-- 每次啟動都執行本檔，所以只能有建立缺少物件的語句（IF NOT EXISTS）；ALTER TABLE 即使
-- 什麼都不改也會鎖住整張表（#374）。
CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;

-- 0. Schema 遷移紀錄：每筆已套用的遷移一列，由 shiro_mlops.core.schema_migrations 寫入。
-- 不是 hypertable。查詢資料庫所在版本：SELECT * FROM schema_migration ORDER BY id。
CREATE TABLE IF NOT EXISTS schema_migration (
    id VARCHAR(128) NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (id)
);

-- 1. Raw Taipower Load Table & Hypertable
-- 既有資料庫由 shiro_mlops.core.schema_migrations 補上 nullable source，NULL 標示 d015046 時期舊列；
-- 並將 location 改名為 subject（預測對象），全台負載由 'Taipei' 遷移為 'nationwide'（ADR-0009）。
CREATE TABLE IF NOT EXISTS raw_taipower_load (
    time TIMESTAMPTZ NOT NULL,
    subject VARCHAR(64) NOT NULL,
    load_mw DOUBLE PRECISION NOT NULL,
    source VARCHAR(32) NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (time, subject)
);

SELECT create_hypertable(
    'raw_taipower_load',
    'time',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 2. 舊版 CWA 氣象資料。這些列缺乏可信的 StationId provenance，
-- 僅為稽核保留；canonical 消費端使用下方的測站觀測資料。
CREATE TABLE IF NOT EXISTS legacy_cwa_weather (
    time TIMESTAMPTZ NOT NULL,
    location VARCHAR(64) NOT NULL,
    temperature DOUBLE PRECISION,
    relative_humidity DOUBLE PRECISION,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (time, location)
);

SELECT create_hypertable(
    'legacy_cwa_weather',
    'time',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 3. Canonical CWA observation batches and typed station observations
CREATE TABLE IF NOT EXISTS raw_cwa_observation_batch (
    fetched_at TIMESTAMPTZ NOT NULL,
    missing_station_ids JSONB NOT NULL,
    raw_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (fetched_at)
);

CREATE TABLE IF NOT EXISTS raw_cwa_station_observation (
    observed_at TIMESTAMPTZ NOT NULL,
    station_id VARCHAR(16) NOT NULL,
    station_name VARCHAR(128),
    town_code VARCHAR(16),
    temperature_c DOUBLE PRECISION,
    relative_humidity_pct DOUBLE PRECISION,
    air_pressure_hpa DOUBLE PRECISION,
    precipitation_mm DOUBLE PRECISION,
    wind_speed_m_s DOUBLE PRECISION,
    wind_direction_deg DOUBLE PRECISION,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (observed_at, station_id)
);

SELECT create_hypertable(
    'raw_cwa_station_observation',
    'observed_at',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 4. Canonical CWA forecast releases and typed township forecast rows
CREATE TABLE IF NOT EXISTS raw_cwa_forecast_release (
    dataset_id VARCHAR(16) NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL,
    source_updated_at TIMESTAMPTZ NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL,
    missing_geocodes JSONB NOT NULL,
    raw_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (dataset_id, issued_at, source_updated_at)
);

CREATE TABLE IF NOT EXISTS raw_cwa_township_forecast (
    dataset_id VARCHAR(16) NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL,
    source_updated_at TIMESTAMPTZ NOT NULL,
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ NOT NULL,
    geocode VARCHAR(16) NOT NULL,
    location_name VARCHAR(128),
    temperature_c DOUBLE PRECISION,
    dew_point_c DOUBLE PRECISION,
    apparent_temperature_c DOUBLE PRECISION,
    relative_humidity_pct DOUBLE PRECISION,
    probability_of_precipitation_pct DOUBLE PRECISION,
    wind_speed_m_s DOUBLE PRECISION,
    wind_direction VARCHAR(64),
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (dataset_id, issued_at, source_updated_at, valid_from, valid_to, geocode)
);

SELECT create_hypertable(
    'raw_cwa_township_forecast',
    'valid_from',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 5. Read-only archive target for ambiguous legacy weather rows
CREATE TABLE IF NOT EXISTS legacy_cwa_weather (
    time TIMESTAMPTZ NOT NULL,
    location VARCHAR(64) NOT NULL,
    temperature DOUBLE PRECISION,
    relative_humidity DOUBLE PRECISION,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (time, location)
);

-- 3. 台電電力供需快照：與逐時負載分表保存，避免快照資料混入訓練序列。
CREATE TABLE IF NOT EXISTS raw_taipower_supply_demand_snapshot (
    observed_at TIMESTAMPTZ NOT NULL,
    source_publish_time TIMESTAMPTZ,
    curr_load_wan_kw DOUBLE PRECISION NOT NULL,
    curr_util_rate_pct DOUBLE PRECISION NOT NULL,
    fore_maxi_sply_capacity_wan_kw DOUBLE PRECISION,
    fore_peak_dema_load_wan_kw DOUBLE PRECISION,
    fore_peak_resv_capacity_wan_kw DOUBLE PRECISION,
    fore_peak_resv_rate_pct DOUBLE PRECISION,
    fore_peak_resv_indicator VARCHAR(8),
    fore_peak_hour_range VARCHAR(32),
    yday_date DATE,
    yday_maxi_sply_capacity_wan_kw DOUBLE PRECISION,
    yday_peak_dema_load_wan_kw DOUBLE PRECISION,
    yday_peak_resv_capacity_wan_kw DOUBLE PRECISION,
    yday_peak_resv_rate_pct DOUBLE PRECISION,
    yday_peak_resv_indicator VARCHAR(8),
    real_hr_maxi_sply_capacity_wan_kw DOUBLE PRECISION,
    real_hr_peak_time TIMESTAMPTZ,
    raw_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (observed_at)
);

SELECT create_hypertable(
    'raw_taipower_supply_demand_snapshot',
    'observed_at',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 4. 台電區域供需快照：北中南東分區發電／用電成對保存，不進入訓練特徵。
CREATE TABLE IF NOT EXISTS raw_taipower_regional_supply_demand_snapshot (
    observed_at TIMESTAMPTZ NOT NULL,
    region VARCHAR(16) NOT NULL,
    source_time TIMESTAMPTZ NOT NULL,
    generation_wan_kw DOUBLE PRECISION,
    load_wan_kw DOUBLE PRECISION NOT NULL,
    raw_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (observed_at, region)
);

SELECT create_hypertable(
    'raw_taipower_regional_supply_demand_snapshot',
    'observed_at',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 5. 台電機組即時淨發電量快照：與供需／逐時負載分表保存，不進入訓練特徵。
--    完整來源回應每個觀測時刻只在 batch header 保存一次；機組列的 raw_payload 由遷移 0006 移除。
CREATE TABLE IF NOT EXISTS raw_taipower_unit_generation_batch (
    observed_at TIMESTAMPTZ NOT NULL,
    raw_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (observed_at)
);

CREATE TABLE IF NOT EXISTS raw_taipower_unit_generation_snapshot (
    observed_at TIMESTAMPTZ NOT NULL,
    unit_type VARCHAR(128) NOT NULL,
    unit_name VARCHAR(128) NOT NULL,
    source_time TIMESTAMPTZ NOT NULL,
    capacity_mw DOUBLE PRECISION,
    net_generation_mw DOUBLE PRECISION,
    capacity_ratio_pct DOUBLE PRECISION,
    remark VARCHAR(256),
    raw_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (observed_at, unit_type, unit_name)
);

SELECT create_hypertable(
    'raw_taipower_unit_generation_snapshot',
    'observed_at',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 6. 已發布預報（ADR-0013）：每個發布時刻一份 header 與其步數，同一 transaction 只新增、不更新。
CREATE TABLE IF NOT EXISTS issued_forecast (
    issued_at TIMESTAMPTZ NOT NULL,
    load_anchor TIMESTAMPTZ NOT NULL,
    status VARCHAR(16) NOT NULL,
    model_sha256 VARCHAR(64) NOT NULL,
    mlflow_model_version VARCHAR(64),
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (issued_at)
);

CREATE TABLE IF NOT EXISTS issued_forecast_step (
    issued_at TIMESTAMPTZ NOT NULL,
    target_hour TIMESTAMPTZ NOT NULL,
    predicted_load_mw DOUBLE PRECISION NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (issued_at, target_hour)
);

SELECT create_hypertable(
    'issued_forecast_step',
    'issued_at',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE,
    migrate_data => TRUE
);

-- 7. 原始回應的匯入帳本（ADR-0021 §2.4）：每個物件一列。重建會清空、重新解析會改寫，所以不是只新增的紀錄表。
--    fetched_at 只在 key 與中繼資料都讀不出抓取時刻時為空。
CREATE TABLE IF NOT EXISTS raw_import_object (
    object_key TEXT NOT NULL,
    source_id VARCHAR(64) NOT NULL,
    etag VARCHAR(128) NOT NULL,
    size_bytes BIGINT NOT NULL,
    fetched_at TIMESTAMPTZ,
    slot TIMESTAMPTZ,
    outcome VARCHAR(16) NOT NULL CHECK (outcome IN ('imported', 'unparseable')),
    unparseable_reason TEXT CHECK ((outcome = 'imported') = (unparseable_reason IS NULL)),
    warnings JSONB NOT NULL,
    imported_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (object_key)
);

-- 8. 逐來源的匯入狀態（ADR-0021 §2.4）：每個來源一列；沒有列代表還沒有匯入紀錄。
CREATE TABLE IF NOT EXISTS raw_import_status (
    source_id VARCHAR(64) NOT NULL,
    state VARCHAR(16) NOT NULL CHECK (state IN ('verified', 'unreachable', 'inconsistent')),
    last_verified_at TIMESTAMPTZ,
    last_full_comparison_at TIMESTAMPTZ,
    last_full_comparison_passed BOOLEAN,
    last_error_at TIMESTAMPTZ,
    last_error_kind VARCHAR(32),
    last_error_message TEXT,
    unparseable_count BIGINT NOT NULL,
    PRIMARY KEY (source_id)
);

-- 9. 逐時負載的推算記號（ADR-0021 §2.5）：推算已涵蓋到匯入帳本的哪個匯入時刻，每個對象一列。
--    沒有列代表帳本涵蓋的小時都還沒推算。重建不清空它：重建後的匯入時刻較晚，會全部重算一次。
CREATE TABLE IF NOT EXISTS hourly_load_import_marker (
    subject VARCHAR(64) NOT NULL,
    imported_through TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (subject)
);

-- 10. 最近一次匯入的結局（ADR-0021 §2.4）：至多一列，逐來源的狀態看不出整次匯入無法執行。
--     重建不清空它：它記的是匯入本身，由原始回應重建不出來。
CREATE TABLE IF NOT EXISTS raw_import_last_outcome (
    id SMALLINT NOT NULL CHECK (id = 1),
    outcome VARCHAR(16) NOT NULL CHECK (outcome IN ('completed', 'failed')),
    ended_at TIMESTAMPTZ NOT NULL,
    error TEXT CHECK ((outcome = 'completed') = (error IS NULL)),
    PRIMARY KEY (id)
);
