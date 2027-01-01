# 雲端資料庫託管選項、月費與帳號限制調查

> - Created: 2026-12-13
> - Last Updated: 2026-12-13
> - Status: Closed
> - Related: [GitHub #507](https://github.com/shiroki9979/shiro-mlops/issues/507)、[GitHub #506](https://github.com/shiroki9979/shiro-mlops/issues/506)、[GitHub #514](https://github.com/shiroki9979/shiro-mlops/issues/514)、[ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md)

本調查為 [#507](https://github.com/shiroki9979/shiro-mlops/issues/507) 比較雲端資料庫的託管方式，供決策票 [#514](https://github.com/shiroki9979/shiro-mlops/issues/514)「雲端擷取的運算、排程與資料庫組合及預算分配」使用。預算是雲端總額每月 30 美元（含既有預報檢視），資料庫是雲端正本，地端只透過 S3 上的 Parquet 與少量中繼資料查詢使用它（[#506](https://github.com/shiroki9979/shiro-mlops/issues/506)）。

**後續**：本調查完成後，地圖 [#506](https://github.com/shiroki9979/shiro-mlops/issues/506) 於同日改向為雲端不放資料庫、只抓取並把原始回應存進 S3，預算維持每月 10 美元；雲端資料庫列為該地圖的 Out of scope。本文保留作為「不在雲端放資料庫」的依據。

結論先講：

- **能放進 30 美元的只有自架**：EC2 Graviton 自架 TimescaleDB 每月約 13.6 美元（`t4g.micro`）到 21.5 美元（`t4g.small`），Lightsail 自架約 7 至 12 美元。RDS PostgreSQL 最小規格 `db.t4g.micro` 約 21 美元，只放得下資料庫，擷取運算幾乎沒有預算。
- **AWS 託管的 PostgreSQL 都不支援 TimescaleDB**：RDS 與 Aurora PostgreSQL 的官方 extension 清單都沒有 `timescaledb`。改用它們，基線 DDL 的 `create_hypertable` 就要依方言分支（[§4](#4-對-adr-0017-遷移機制的影響)）。
- **Aurora Serverless v2 的自動暫停對本專案無效**：每 10 分鐘寫入一次，而暫停前最少要閒置 300 秒，執行個體大半時間醒著。即使用最低容量估算，每月也要 27 美元以上（東京）；若不暫停，0.5 ACU 常駐要 54.75 美元。
- **Tiger Cloud（原 Timescale Cloud）超出預算**：付費服務的運算「from $30/month」，還不含儲存。免費服務只在 `us-east-1`，容量 1 GiB，用滿後轉為唯讀，而本專案資料庫一開始就約 1 GB。
- **建議排序**：EC2 `t4g` 自架 > Lightsail 自架 > RDS `db.t4g.micro` > Aurora Serverless v2、Tiger Cloud（後兩者排除）。理由與預算切分見 [§7](#7-建議排序與對-514-的輸入)。
- **區域**：台北 `ap-east-2` 的 EC2、RDS、Aurora 都比東京便宜約 10%，但它是需手動啟用的 opt-in 區域，也沒有 Lightsail 與 Tiger Cloud（[§5](#5-區域ap-northeast-1-與-ap-east-2)）。
- **帳號限制**：官方文件沒有針對 EC2、RDS 的「帳單紀錄不足」審核，但 Lambda 明載新帳號的並行數與記憶體配額較低；EC2 Standard 系列預設上限 5 vCPU，已夠用（[§6](#6-帳號限制與配額)）。

## 1. 範圍與方法

### 1.1 工作負載假設

依 #507 與 #506 已定案的前提：

- **資料量**：回收 [#503](https://github.com/shiroki9979/shiro-mlops/issues/503) 的 10 GB 殘值後，整庫約 1 GB；每月新增原文約 0.8 GB，壓縮後數十 MB。`raw_payload` 留在資料庫。
- **寫入**：每 10 分鐘三個台電來源，每小時兩個氣象署來源。
- **讀取**：地端每小時、每日查詢少量中繼資料（hash、水位線）；資料列以 Parquet 匯出到 S3 傳輸。
- **地端現況**：`timescale/timescaledb:2.28.3-pg15`，8 張 hypertable，schema 依 [ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md) 以基線 DDL 加遷移紀錄管理。

### 1.2 計價方法

- **價格來源**：AWS 價格一律取自 [AWS Price List bulk API](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-the-aws-price-list-bulk-api.html) 的區域 CSV，不取自行銷頁或第三方計算機。使用的檔案與發布時間見 [§9.1](#91-aws-price-list已下載並逐列查詢)。
- **計價口徑**：On-Demand、單一 AZ、未稅美元；每月以 730 小時計。
- **儲存假設**：EC2 與 RDS 都配 20 GiB gp3。RDS gp3 的最小配置就是 20 GiB；EC2 則需容納 OS、容器映像與一年的成長。EBS 快照採增量計費，以保存 3 GB 估算。
- **不計入**：S3 上 Parquet 與備份的費用（GB 等級，每月不到 0.1 美元）、資料傳出（月傳出量在 MB 等級）、Savings Plans 與 Reserved Instances。

## 2. 月費總表

最小可用規格的月費如下（美元，730 小時）。「公開 IPv4」一欄是執行個體自己需要連外或對外時的費用；擷取程式要連台電與氣象署，資料庫若與擷取程式同機，這筆費用由兩者分攤。

| 選項 | 規格 | 東京 `ap-northeast-1` | 台北 `ap-east-2` | TimescaleDB |
| :--- | :--- | ---: | ---: | :--- |
| EC2 自架 | `t4g.micro`（2 vCPU、1 GiB）＋20 GiB gp3＋IPv4＋快照 | 13.60 | 12.59 | 支援（與地端同一映像） |
| EC2 自架 | `t4g.small`（2 vCPU、2 GiB）＋同上 | 21.49 | 19.68 | 支援 |
| Lightsail 自架 | 1 GB 方案（2 vCPU、40 GB SSD、含 IPv4） | 6.86 | 無此服務 | 支援（自行安裝） |
| Lightsail 自架 | 2 GB 方案（2 vCPU、60 GB SSD、含 IPv4） | 11.77 | 無此服務 | 支援 |
| RDS PostgreSQL | `db.t4g.micro`（1 GiB）＋20 GiB gp3 | 21.01（公開存取再加 3.65） | 19.27（再加 3.65） | 不支援 |
| RDS PostgreSQL | `db.t4g.small`（2 GiB）＋20 GiB gp3 | 39.26 | 36.06 | 不支援 |
| Aurora Serverless v2 | 0 ACU 自動暫停，醒時以 0.5 ACU 估算 | ≥ 27.38（另計儲存與 I/O） | ≥ 24.64 | 不支援 |
| Aurora Serverless v2 | 0.5 ACU 常駐 | 54.75 | 49.28 | 不支援 |
| Lightsail 受管資料庫 | 1 GB 標準方案（PostgreSQL） | 14.72 | 無此服務 | 未見支援 |
| Tiger Cloud | Performance 方案 Standard 運算 | ≥ 30（不含儲存） | 無此區域 | 原生 |
| Tiger Cloud | 免費服務 | 0，但只在 `us-east-1` | 無此區域 | 原生，1 GiB 上限 |

各列的計算明細與來源見 [§3](#3-各選項)。

## 3. 各選項

### 3.1 EC2 自架 TimescaleDB（Graviton `t4g`）

**月費明細（東京／台北，每月）**：

| 項目 | 單價（東京） | 單價（台北） | 東京月費 | 台北月費 |
| :--- | :--- | :--- | ---: | ---: |
| `t4g.nano`（0.5 GiB） | 0.0054／小時 | 0.0049／小時 | 3.94 | 3.58 |
| `t4g.micro`（1 GiB） | 0.0108／小時 | 0.0097／小時 | 7.88 | 7.08 |
| `t4g.small`（2 GiB） | 0.0216／小時 | 0.0194／小時 | 15.77 | 14.16 |
| gp3 20 GiB | 0.096／GB-月 | 0.0864／GB-月 | 1.92 | 1.73 |
| 公開 IPv4（使用中） | 0.005／小時 | 0.005／小時 | 3.65 | 3.65 |
| EBS 快照 3 GB | 0.05／GB-月 | 0.045／GB-月 | 0.15 | 0.14 |

- **規格選擇**：`t4g.nano` 只有 0.5 GiB 記憶體，同時跑 PostgreSQL 與擷取程式太緊，不列為可用規格。只跑資料庫，`t4g.micro` 就夠；若同機還要跑 Dagster daemon 與 webserver，至少要 `t4g.small`。這是 #514 運算組合的決策。
- **CPU 額度**：`t4g` 預設為 unlimited 模式，基準效能 `t4g.micro` 每 vCPU 10%、`t4g.small` 20%（[T4g 產品頁](https://aws.amazon.com/ec2/instance-types/t4/)）。長期超過基準時，超出部分以每 vCPU 小時 0.04 美元計費（Price List `CPUCredits:t4g`）。本專案的寫入頻率遠低於基準。
- **`t4g.small` 免費試用**：每月 750 小時，只到 2026-12-31（[T4g 產品頁](https://aws.amazon.com/ec2/instance-types/t4/)）。距本調查不到三週，不影響長期預算。
- **TimescaleDB 支援**：完整支援，直接用地端的 `timescale/timescaledb:2.28.3-pg15` 映像（arm64）。雲端與地端同一版本，日後要以 `pg_dump` 搬移或還原都最單純。
- **備份到 S3**：
  - **EBS 快照**：快照存放在 AWS 管理的儲存，不是自己的 S3 bucket。排程與保留可交給 Amazon Data Lifecycle Manager，官方說明它「at no additional cost」（[DLM 文件](https://docs.aws.amazon.com/ebs/latest/userguide/snapshot-lifecycle.html)），只付快照儲存費。
  - **邏輯備份**：以 `pg_dump -Fc` 匯出整庫後上傳 S3。Tiger Data 的官方程序是：還原端先 `CREATE EXTENSION timescaledb`，呼叫 `timescaledb_pre_restore()`，執行 `pg_restore`，再呼叫 `timescaledb_post_restore()`。還原端要裝同一版 TimescaleDB；不要逐表 dump hypertable，要 dump 整庫（[Logical backup with pg_dump and pg_restore](https://www.tigerdata.com/docs/deploy/self-hosted/backup-and-restore/logical-backup)）。
- **維運負擔**：最高。OS 與 Docker 的更新、磁碟用量監控、PostgreSQL 小版本升級、備份與還原演練，都要自己做。單一 AZ、單一執行個體，執行個體或 AZ 故障時以快照重建，期間擷取中斷。
- **ADR-0017 影響**：無。基線 DDL、`create_hypertable` 與遷移紀錄的行為與地端完全相同。

### 3.2 Lightsail 自架

- **月費**：Lightsail 方案以小時計價，已含公開 IPv4、SSD 與資料傳輸額度（Price List `AmazonLightsail`，東京）：
  - 0.5 GB 方案：0.00672／小時，約 4.91（20 GB SSD）。
  - 1 GB 方案：0.0094／小時，約 6.86（40 GB SSD、2 TB 傳輸）。
  - 2 GB 方案：0.01612／小時，約 11.77（60 GB SSD、3 TB 傳輸）。
  - 只用 IPv6 的同級方案便宜 1.6 至 2.7 美元，但擷取程式要連的台電、氣象署端點是否支援 IPv6 未查證。
  - 快照：0.05／GB-月。
- **與 EC2 的差異**：同樣記憶體下，Lightsail 1 GB 方案（6.86）比 EC2 `t4g.micro` 組合（13.60）便宜約一半，因為 IPv4 與磁碟已含在方案內。
- **TimescaleDB 支援**：自行安裝 Docker 映像，與 EC2 相同。
- **備份到 S3**：Lightsail 有自動快照，但寫入一般 S3 bucket 要另外處理權限。Lightsail bucket 可以「attach instance」或用 access key 存取（[Lightsail bucket FAQ](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-faq-buckets.html)），但官方文件沒有讓 Lightsail 執行個體掛上自訂 IAM 角色、寫入一般 S3 bucket 的通用程序，只找到特定藍圖的例子。若只能用長期 access key，對公開 repo 與憑證管理都是額外風險（[§8](#8-限制與未查證)）。
- **維運負擔**：與 EC2 自架相同，另加一層：Lightsail 的網路、IAM 與 Terraform 支援都與 EC2 和 VPC 分開。
- **區域**：Price List 沒有 `ap-east-2` 的 Lightsail 價目檔（HTTP 404），台北不可用。
- **ADR-0017 影響**：無，理由同 EC2。

### 3.3 RDS for PostgreSQL

- **月費明細**：

| 項目 | 東京單價 | 台北單價 | 東京月費 | 台北月費 |
| :--- | :--- | :--- | ---: | ---: |
| `db.t4g.micro`（1 GiB），Single-AZ | 0.025／小時 | 0.023／小時 | 18.25 | 16.79 |
| `db.t4g.small`（2 GiB），Single-AZ | 0.050／小時 | 0.046／小時 | 36.50 | 33.58 |
| gp3 20 GiB | 0.138／GB-月 | 0.124／GB-月 | 2.76 | 2.48 |
| 超出免費額度的備份儲存 | 0.095／GB-月 | 0.086／GB-月 | 約 0 | 約 0 |
| 快照匯出到 S3 | 0.012／GB | 0.011／GB | 依次數 | 依次數 |

- **最小儲存**：gp3 的配置範圍是 20 至 65,536 GiB（[RDS DB instance storage](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html)），1 GB 的資料也要付 20 GiB。
- **TimescaleDB 支援**：無。官方 [RDS for PostgreSQL extension 版本表](https://docs.aws.amazon.com/AmazonRDS/latest/PostgreSQLReleaseNotes/postgresql-extensions.html) 涵蓋所有主版本，全文找不到 `timescaledb`（2026-12-13 下載全文 grep，0 筆）。可用的時序替代是 `pg_partman` 與 `pg_cron`，兩者在 PostgreSQL 15、16、17 都有。
- **備份到 S3**：
  - **自動備份**：可做 PITR。超出免費額度的備份儲存才計費；免費額度的大小，Price List 只寫「exceeding free allocation」，本調查未查到原文。20 GiB 配置、1 GB 資料的規模，估計不會超出。
  - **快照匯出到 S3**：把快照轉成 Parquet 寫入自己的 bucket，每 GB 0.012 美元。它是非同步的整份匯出，不適合每小時給地端拉取。
  - **`aws_s3` extension**：PostgreSQL 15 至 17 都支援，可把查詢結果匯出到 S3，但格式不是 Parquet。
- **維運負擔**：低。OS、修補、備份、PITR 都由 AWS 管理，但大版本升級與參數調整仍需人工。PostgreSQL 15 的標準支援期限，本調查未查到原文。
- **連線**：若地端要直接查詢中繼資料、而 RDS 不公開，就需要跳板機或 VPN；設成公開存取則再加 3.65 美元的 IPv4 費用。連線安全是 #506 尚未決定的事項。
- **ADR-0017 影響**：見 [§4](#4-對-adr-0017-遷移機制的影響)。
- **新帳號免費方案**：2025 年 7 月以後的新帳號改為抵用金制（[§6.1](#61-aws-免費方案)）。RDS 定價頁仍寫「750 hours」與「20 GB」的免費額度，但沒有指明適用的執行個體等級，本調查不把它計入預算。

### 3.4 Aurora Serverless v2（含 0 ACU 自動暫停）

- **單價**：Aurora PostgreSQL Serverless v2 每 ACU 小時東京 0.15、台北 0.135；儲存每 GB-月 0.12，I/O 每百萬次 0.24；Snapshot export to S3 每 GB 0.012（Price List `AmazonRDS`）。
  - 台北的儲存與 I/O 在 Price List 的單價欄（0.12、0.24）與說明文字（0.126、0.252）不一致，以 AWS 帳單為準。
- **自動暫停的規則**（[Aurora 自動暫停文件](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)）：
  - 最低容量設為 0 ACU 才會暫停。暫停前的閒置時間最少 300 秒，最多 86,400 秒。
  - 只要有使用者連線就不暫停；任何連線嘗試都會喚醒，即使憑證錯誤也一樣。
  - 恢復時間通常約 15 秒；暫停超過 24 小時可能要 30 秒以上。
  - 暫停時不收執行個體費用，儲存照收。
  - 暫停時 `pg_cron` 工作會被跳過，autovacuum 遇到暫停也會被取消。
  - PostgreSQL 版本至少要 16.3、15.7、14.12 或 13.15。
- **為何對本專案無效**：
  - 台電來源每 10 分鐘寫入一次，閒置 300 秒就暫停的話，每個 10 分鐘週期至少醒著 5 分鐘以上，暫停比例最多一半。
  - 以醒著時 0.5 ACU 計，東京每月至少 27.38 美元；文件範例的恢復容量是 2 ACU，實際只會更高。不暫停時，0.5 ACU 常駐要 54.75 美元。
  - 每次寫入前還要等約 15 秒恢復，擷取程式必須加連線重試。
- **TimescaleDB 支援**：無。官方 [Aurora PostgreSQL extension 版本表](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html) 全文找不到 `timescaledb`（0 筆）。
- **維運負擔**：最低，但成本不可預測，而且受喚醒行為牽制。
- **ADR-0017 影響**：與 RDS 相同（[§4](#4-對-adr-0017-遷移機制的影響)）。
- **結論**：排除。

### 3.5 Tiger Cloud（原 Timescale Cloud）

- **方案與價格**（[Tiger Cloud pricing](https://www.tigerdata.com/pricing)、[Billing and account management](https://www.tigerdata.com/docs/about/latest/pricing-and-account-management)）：
  - Performance 方案的 Standard 運算「from $30/month」，Scale 方案「from $36/month」。
  - 運算價格依區域不同，儲存各區同價；Standard 的每 GB 儲存單價未公開在定價頁。
  - Performance 方案含 3 天 PITR。
  - 試用：30 天，含 1,000 美元抵用金，不需信用卡。
- **免費服務**（[About Tiger Cloud services](https://www.tigerdata.com/docs/deploy/tiger-cloud/tiger-cloud-aws/service-management)）：
  - 每個帳號可有兩個「limited Standard service at zero cost」，使用共享運算。
  - 每個 1 GiB 儲存，只在 AWS `us-east-1`。
  - 用滿儲存後轉為唯讀。本專案一開始就約 1 GB，免費服務撐不過第一個月。
- **區域**：Standard 服務支援 `ap-northeast-1`，不支援 `ap-east-2`（[Supported regions](https://www.tigerdata.com/docs/learn/tiger-cloud/regions)）。
- **TimescaleDB 支援**：原生，含欄式壓縮與分層到物件儲存。
- **備份到 S3**：由平台管理 PITR，但備份不在自己的 S3。若要在自己的 bucket 留一份，仍要自行 `pg_dump` 再上傳。
- **維運負擔**：低。
- **ADR-0017 影響**：小。基線與遷移可照常執行；需確認 `pg_advisory_xact_lock` 與 `CREATE ... IF NOT EXISTS` 在託管權限下可用（本調查未實測）。
- **結論**：運算底價就等於總預算，排除。

### 3.6 其他：Lightsail 受管資料庫

- **月費**：1 GB 標準方案每小時 0.02016，約 14.72 美元（東京），含 40 GB 儲存。
- **TimescaleDB 支援**：Lightsail 文件沒有列出 PostgreSQL extension 清單，本調查找不到支援 `timescaledb` 的證據。
- **結論**：價格低於 RDS，但同樣不支援 TimescaleDB，S3 整合也更弱，不列入建議。

## 4. 對 ADR-0017 遷移機制的影響

本專案的 TimescaleDB 依賴集中在兩處：

- **基線 DDL**：`src/shiro_mlops/core/sql/01_init_hypertables.sql` 的 8 個 `create_hypertable(..., if_not_exists => TRUE)`。
- **Data Explorer 的 `time_bucket`**：留在地端，不上雲。

擷取的寫入路徑沒有用到 hypertable 專屬函式，遷移 `0001` 至 `0006` 也只用一般 DDL 與 `pg_advisory_xact_lock`。

| 選項 | 基線 DDL | 遷移紀錄與 advisory lock | 一次性搬遷 |
| :--- | :--- | :--- | :--- |
| EC2／Lightsail 自架 | 不變 | 不變 | 同版本 `pg_dump`／`pg_restore`（含 pre/post restore），或依表匯出匯入 |
| Tiger Cloud | 不變 | 不變（權限待實測） | 同上 |
| RDS／Aurora | `create_hypertable` 會失敗，要加第三種方言分支 | 可用（PostgreSQL 原生） | 不能直接 `pg_restore` 含 TimescaleDB 目錄的 dump，要逐表 `COPY` 或改由應用程式搬移，並保留每列 `created_at` |

**RDS／Aurora 的方言分支**：

- **做法**：ADR-0017 已有 TimescaleDB 與 SQLite 兩種方言，SQLite 轉換時去掉 `create_hypertable`。RDS 要比照這種做法，成為第三種：PostgreSQL 但沒有 TimescaleDB。
- **成本**：
  - 測試矩陣多一個方言。
  - 雲端與地端的實體結構不同：雲端是一般表，地端是 hypertable。
  - 往後新增 hypertable 時，兩邊都要考慮。
- **效能影響**：以 1 GB、每月成長數十 MB 的規模，一般表加上 `(time, ...)` 主鍵索引已足夠，hypertable 不是效能必需。

## 5. 區域：`ap-northeast-1` 與 `ap-east-2`

| 項目 | 東京 `ap-northeast-1` | 台北 `ap-east-2` |
| :--- | :--- | :--- |
| 啟用 | 預設啟用 | opt-in，需先在帳號啟用（[AWS Regions](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html)） |
| EC2 `t4g`、EBS gp3、快照 | 有 | 有，約便宜 10% |
| RDS PostgreSQL、Aurora PostgreSQL Serverless v2 | 有 | 有（Price List 有價目），約便宜 8 至 10% |
| Lightsail | 有 | 無（Price List 404） |
| Tiger Cloud | 有 | 無 |
| 公開 IPv4 | 0.005／小時 | 0.005／小時 |

台北對 `t4g.small` 組合每月只省約 1.8 美元，對 `t4g.micro` 組合約 1 美元。

- **留在東京的理由**：現行資源（預報檢視的 S3、Terraform state）都在東京，跨區要多管一套 provider 與 state。
- **選台北的理由**：台電與氣象署端點在台灣，連線延遲較低；但本專案每 10 分鐘才擷取一次，延遲不是瓶頸。
- **建議**：除非 #514 另有理由，留在東京。

## 6. 帳號限制與配額

### 6.1 AWS 免費方案

依 [Choosing a plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)：

- **兩種方案**：新帳號註冊時選 Free plan 或 Paid plan，兩者都先拿 100 美元抵用金，完成活動可再拿最多 100 美元。
- **Free plan 的限制**：
  - 六個月或抵用金用完即結束，帳號自動關閉。
  - 只能使用部分服務，不能買 Savings Plans 與 Reserved Instances。
- **對本專案的影響**：要長期運行雲端正本，帳號必須是 Paid plan。

### 6.2 各服務的新帳號限制

| 服務 | 官方文件的說法 | 對本專案的影響 |
| :--- | :--- | :--- |
| EC2 | Running On-Demand Standard（A、C、D、H、I、M、R、T、Z）預設 5 vCPU；「Amazon EC2 automatically increases your On-Demand Instance quotas based on your usage」（[EC2 quotas](https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-instance-quotas.html)、[On-Demand Instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-on-demand-instances.html)） | 一台 `t4g`（2 vCPU）在上限內 |
| RDS | DB instances 預設 40（`ap-south-1` 為 20），未提到新帳號另有限制（[RDS quotas](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Limits.html)） | 無影響 |
| Lambda | 「New AWS accounts have reduced concurrency and memory quotas … AWS raises these quotas automatically based on your usage」；文件表列的並行預設是 1,000（[Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)） | 擷取函式並行數極低，但記憶體上限可能低於 10,240 MB，要在 Service Quotas 確認 |
| CloudFront | 「Your account must be verified before you can add new CloudFront resources」只見於 re:Post 社群討論，沒有找到 AWS 官方文件說明審核條件 | 本專案已遇到；EC2、RDS 沒有找到同類審核的官方說明 |

- **結論**：EC2 與 RDS 沒有文件化的「帳單紀錄」審核，配額也夠本專案使用；但 CloudFront 的審核同樣沒有文件化，不能排除其他服務也有未公開的風控。建議 #514 選定組合後，先在帳號實際建立一次最小資源。
- **Lambda 的網路成本**：如果 #514 用 Lambda 擷取並寫入 VPC 內的資料庫，Lambda 要掛 VPC；掛 VPC 的 Lambda 要經 NAT Gateway 才能連外，「Connecting a function to a public subnet doesn't give it internet access」（[Lambda VPC internet access](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc-internet.html)）。NAT Gateway 東京每小時 0.062 美元，約每月 45 美元，單項就超過總預算。可行的避法：
  - 資料庫設為公開存取，加 TLS 與安全群組。
  - 擷取與資料庫放在同一台 EC2。

## 7. 建議排序與對 #514 的輸入

| 排序 | 選項 | 東京月費 | 主要理由 | 主要代價 |
| :--- | :--- | ---: | :--- | :--- |
| 1 | EC2 `t4g.micro`／`t4g.small` 自架 TimescaleDB | 13.60／21.49 | 與地端同映像，ADR-0017 不變；IAM 角色直接寫 S3；可與擷取程式同機，共用 IPv4 | OS、Docker、備份都自管；單機單 AZ |
| 2 | Lightsail 1 GB／2 GB 自架 | 6.86／11.77 | 最便宜，含 IPv4 與磁碟 | 寫入一般 S3 bucket 的權限方式不明；網路與 IaC 與 VPC 分開；台北不可用 |
| 3 | RDS `db.t4g.micro` | 21.01 | 託管備份與修補 | 不支援 TimescaleDB，要加方言分支；擷取運算只剩約 9 美元 |
| 排除 | Aurora Serverless v2 | ≥ 27.38 | — | 每 10 分鐘寫入使暫停失效，且不支援 TimescaleDB |
| 排除 | Tiger Cloud | ≥ 30 | — | 運算底價就等於總預算；免費服務只在 `us-east-1`、1 GiB |

**預算切分範例**（東京，每月 30 美元）：

- **EC2 `t4g.small` 同機執行資料庫與擷取**：約 21.5 美元，剩約 8.5 美元給預報檢視的 S3、S3 上的 Parquet 與備份、CloudWatch 告警等。
- **EC2 `t4g.micro` 只放資料庫，擷取另選**：約 13.6 美元，剩約 16 美元給擷取運算。若擷取用 Lambda，要避開上述 NAT Gateway 陷阱。
- **RDS `db.t4g.micro` 加 EC2 `t4g.nano` 擷取**：21.01 加 9.66，約 30.7 美元，已超出預算。

## 8. 限制與未查證

- **免費額度**：RDS 免費備份額度的確切大小，以及 RDS 定價頁「750 hours」免費額度適用的執行個體等級，都未查到原文。
- **Tiger Cloud**：Standard 的每 GB 儲存單價、東京的實際運算單價、最小運算規格，定價頁都未公開。
- **Lightsail**：
  - 執行個體掛自訂 IAM 角色、寫入一般 S3 bucket 的通用程序，沒有找到官方文件。
  - 受管資料庫的 extension 清單沒有找到官方文件。
- **IPv6**：台電與氣象署端點是否支援 IPv6 未查證，因此不能假設只用 IPv6 的方案可行。
- **帳號審核**：CloudFront 帳號審核的依據只有社群來源。EC2、RDS、Lambda 是否有同類審核，只能確認官方文件沒有寫，無法證明不存在。
- **Aurora 估算**：月費只是下限，實際醒著的比例與 ACU 要實測。
- **免費方案**：沒有確認本專案帳號屬於哪一種方案；公開 repo 不記錄帳號資訊。
- **未實測**：本調查沒有執行任何 AWS 指令，全部月費都是依公開單價推算。

## 9. 來源

### 9.1 AWS Price List（已下載並逐列查詢）

| 檔案 | 發布時間（UTC） |
| :--- | :--- |
| [AmazonEC2 `ap-northeast-1`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/ap-northeast-1/index.csv)、[AmazonEC2 `ap-east-2`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/ap-east-2/index.csv) | 2026-12-11T17:48:25Z |
| [AmazonRDS `ap-northeast-1`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/ap-northeast-1/index.csv)、[AmazonRDS `ap-east-2`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/ap-east-2/index.csv) | 2026-12-11T21:59:08Z |
| [AmazonLightsail `ap-northeast-1`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonLightsail/current/ap-northeast-1/index.csv)（`ap-east-2` 回應 404） | 2026-12-07T22:03:56Z |
| [AmazonVPC `ap-northeast-1`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/ap-northeast-1/index.csv)、[AmazonVPC `ap-east-2`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/ap-east-2/index.csv)（公開 IPv4） | 2026-12-10T17:55:46Z |
| [AmazonS3 `ap-northeast-1`](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/ap-northeast-1/index.csv) | 2026-12-10T17:55:31Z |

### 9.2 官方文件

- AWS：
  - [Aurora Serverless v2 自動暫停](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)
  - [RDS for PostgreSQL extension 版本](https://docs.aws.amazon.com/AmazonRDS/latest/PostgreSQLReleaseNotes/postgresql-extensions.html)
  - [Aurora PostgreSQL extension 版本](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html)
  - [RDS DB instance storage](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html)
  - [RDS quotas](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Limits.html)
  - [RDS for PostgreSQL pricing](https://aws.amazon.com/rds/postgresql/pricing/)
  - [EC2 instance type quotas](https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-instance-quotas.html)
  - [EC2 On-Demand Instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-on-demand-instances.html)
  - [T4g 產品頁](https://aws.amazon.com/ec2/instance-types/t4/)
  - [Amazon Data Lifecycle Manager](https://docs.aws.amazon.com/ebs/latest/userguide/snapshot-lifecycle.html)
  - [Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)
  - [Lambda VPC internet access](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc-internet.html)
  - [AWS Free Tier 方案](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)
  - [AWS Regions](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html)
  - [Lightsail bucket FAQ](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-faq-buckets.html)
- Tiger Data：
  - [Tiger Cloud pricing](https://www.tigerdata.com/pricing)
  - [Billing and account management](https://www.tigerdata.com/docs/about/latest/pricing-and-account-management)
  - [About Tiger Cloud services](https://www.tigerdata.com/docs/deploy/tiger-cloud/tiger-cloud-aws/service-management)
  - [Supported regions](https://www.tigerdata.com/docs/learn/tiger-cloud/regions)
  - [Logical backup with pg_dump and pg_restore](https://www.tigerdata.com/docs/deploy/self-hosted/backup-and-restore/logical-backup)
