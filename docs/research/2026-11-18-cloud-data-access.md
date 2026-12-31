# 雲端如何取得預報所需的資料與模型

> - Created: 2026-11-18
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #124](https://github.com/shiroki9979/shiro-mlops/issues/124)、[GitHub #125](https://github.com/shiroki9979/shiro-mlops/issues/125)

本調查對應 [#124 雲端如何取得預報所需的資料與模型](https://github.com/shiroki9979/shiro-mlops/issues/124)（`wayfinder:research`）；運算託管成本另見 [#125](https://github.com/shiroki9979/shiro-mlops/issues/125)。

- 性質：比較與研究者建議，**不是決策**。決策留待後續 grilling 工單與使用者確認。

結論先講：四種做法中，只有「預算靜態輸出」與「雲端 API 讀 S3 快照」能在每月 10 美元內且不讓地端對外暴露入口；兩者的資料與模型傳輸費用都低於每月 0.1 美元。通道類做法（3、4）光是 AWS 端的中繼就約每月 8.4 美元，而 Site-to-Site VPN／Client VPN 本身已超出預算。

## 1. 問題與前提

預報檢視（GLOSSARY §7：`/` 與 `/history`，可對外公開、不揭露入庫資料明細、資料缺口或系統狀態）要放到 AWS 上。工程主控台（含營運資料檢視器）不對外公開，預設留在地端。

使用者已定的限制：

| 限制 | 內容 |
| --- | --- |
| 雲端 | 只用 AWS |
| 預算 | 每月 ≤ 10 美元（含運算；運算細節見 #125） |
| 環境 | 單一展示環境，使用 AWS 預設網址（不買網域） |
| 地端 | 工作站 24/7 運行 |
| 資料時效 | 展示資料可落後數小時至一天 |
| 範圍 | 只展示 `dynamic_horizon_forecast` |

本文的價格一律取 `ap-northeast-1`（東京，`infra/terraform/variables.tf` 的預設區域），以 730 小時／月換算。`ap-east-2`（台北）的價差由 #125 處理。

## 2. 現況：為何現行 API 不能直接搬上雲

ADR-0001 寫「App Runner／ECS Fargate 託管 FastAPI 隨需推論服務」，後續決策與程式卻把 serving 綁在地端：

1. **資料只來自地端 TimescaleDB。** ADR-0006 讓時序資料留在地端 TimescaleDB，ADR-0007 規定「訓練、drift 與 FastAPI serving 只讀 canonical tables」。`service/api.py` 的 `_runtime()` 每次請求都建立 `TimeSeriesRepository()`，`lifespan` 在非測試環境還會執行 `init_db()`（DDL）。
2. **模型只來自地端檔案系統。** `lifespan` 以 `settings.models_dir`（`DATA_DIR/models`）呼叫 `tasks/model_store.py` 的 `load_model`；該模組以 `fcntl.flock` 與 Linux `renameat2` 做原子交換，假設訓練行程與 serving 共用同一個本機檔案系統。
3. **每次預報都依「請求當下」判定時效。** `api.py` 的 `request_clock = taiwan_now`，runner 以它作為 `as_of`：
   - 負載起點過舊：`dynamic_horizon_forecast.toml` 的 `stale_anchor_max_lag_hours = 3`，最新推算負載落後請求時間超過 3 小時即回 503（`runner._fresh_load_anchor`）。
   - 降級預報：`data/weather_resolution.py` 的 `FORECAST_STALE_AFTER = 7h`，提供數值的預報版本發布超過 7 小時即改以測站觀測或常模填補，`mode` 變成 `degraded`。
4. **單次預報讀取量不小。** `resolve_weather` 每個氣象代表點都讀取「預報版本（含相鄰點）」及「起點前 366 天的測站觀測」（常模填補用）；遞迴回歸另需起點前 `max(lags, rolling_windows) = 168` 小時的負載。`/ready` 會以 `MAX_HORIZON_HOURS = 168` 做同樣的完整解析。

所以「資料延遲數小時至一天」的展示前提，若直接套用現行 serving 語意（`as_of = 現在`），會在落後超過 3 小時後一律 503，落後超過 7 小時後一律降級。**這是四個做法都必須回答的語意問題，不只是搬運問題。**

另外兩個與四種做法都相關的事實：

- `/history` 前端目前是瀏覽器產生的示範序列（`frontend/README.md`），正式環境**沒有任何回測結果的產生者**。滾動起點回測只存在於 `lab/backtest.py`，而 ADR-0011 規定 `src/` 不得 import `lab`；SPEC §7.2 也註明回測使用觀測氣象，屬「氣象已知」的條件式數字，不代表正式 serving 誤差。
- `infra/terraform/main.tf` 的 S3 bucket 已開啟 versioning，且以 public access block 封鎖公開存取，所以靜態內容須經 CloudFront（OAC 細節見 #125）提供；每小時覆寫的物件會累積非現行版本，必須搭配 lifecycle 規則。

## 3. 四種做法

1. **預算靜態輸出**：地端 Dagster 定時以現有 runner 與本機模型算出預報（以及 `/history` 要用的結果），輸出靜態 JSON 至 S3，經 CloudFront 提供。雲端不跑推論，也沒有 API。
2. **雲端 API 讀 S3 快照**：地端定時把 serving 所需的資料切片（負載起點與 168 小時歷史、預報版本、366 天測站觀測、回測結果）與模型檔匯出至 S3；雲端 FastAPI 改以快照取代 TimescaleDB 與本機模型目錄。
3. **雲端 API 經通道連回地端 TimescaleDB**：雲端 FastAPI 照舊查 DB，但連線經由 VPN、SSM 或反向 SSH 通道到地端；模型仍須另行送到雲端。
4. **地端 API 經通道對外**：地端 FastAPI 照舊運作，AWS 只負責轉發（CloudFront → 中繼 → 通道 → 地端）。

## 4. 比較總表

| 面向 | 1 預算靜態輸出 | 2 雲端 API 讀 S3 快照 | 3 雲端 API 連回地端 DB | 4 地端 API 經通道對外 |
| --- | --- | --- | --- | --- |
| 資料／模型傳輸月費（不含運算） | ≈ 0.01 美元 | ≈ 0.02–0.1 美元 | 中繼 ≈ 8.4 美元；VPN 方案 ≥ 35 美元 | 中繼 ≈ 8.4 美元（不需雲端 API 運算） |
| 雲端運算（#125） | 無 | 需要（Lambda／App Runner／Fargate 擇一） | 需要，且須能進入 VPC | 無（中繼即轉發） |
| 主要 ADR 衝突 | ADR-0001（雲端不再跑推論） | ADR-0007（serving 改讀匯出快照）、ADR-0001 需補「資料來源」 | ADR-0001 理由（「不需在地端設定複雜的 Port Forwarding」）、ADR-0007 精神（serving latency 不受網路影響） | ADR-0001（推論不在雲端且需通道） |
| serving 程式邊界 | 不動（只留地端） | 新增 repository 抽象與快照實作、`as_of` 改取快照時間、跳過 `init_db`、模型自 S3 載入 | 改 `DATABASE_URL`、跳過 `init_db`、DB 唯讀角色、模型送雲 | 另起一個對外實例（關閉 Data Explorer、限制路徑） |
| Dagster 資產 | 新增每任務「發布預報」資產／job／排程 | 新增「serving 快照匯出」與「模型同步」資產 | 只需模型同步 | 不需 |
| `model_store` | 不動 | 需「自 S3 下載後載入」的雲端路徑 | 需模型同步（同 2） | 不動 |
| 降級／readiness 語意 | 以發布時刻為 `as_of`，語意完全保留；雲端沒有 `/ready` | 只有 `as_of` = 快照時刻才保留；用「現在」會誤判 | 完全保留（即時） | 完全保留（即時） |
| 資料延遲上限（地端正常時） | 發布週期 + 執行時間 + CloudFront TTL（每小時發布約 1–1.5 小時） | 快照週期 + 執行時間（約 1–1.5 小時） | 與地端相同（分鐘級） | 與地端相同（分鐘級） |
| 地端斷線時 | 持續顯示最後一版預報與其發布時間 | 持續以最後一份快照回應（若 `as_of` 取快照時間） | `/predict` 503（Persistence unavailable） | 整個預報檢視 API 失效（5xx） |
| 地端入口暴露 | 無（只有對 S3 的寫出） | 無（只有對 S3 的寫出） | DB 連接埠經通道對雲端開放 | API 經通道對公網開放 |

## 5. 各做法細節

### 5.1 做法 1：預算靜態輸出

**運作方式。** 新增每任務一組「發布」資產（命名可依 SPEC §3 的 `{task_id}__…` 規則，例如 `dynamic_horizon_forecast__published_forecast`），由排程在地端擷取之後觸發：`hourly_actual_load_job` 在每小時 :05、CWA 預報擷取在 :40（SPEC §3），所以每小時 :45–:50 發布可同時拿到最新負載與最新預報版本。資產呼叫既有 `runner.predict_task(task, model, runtime, as_of=排程 tick, horizon_hours=168)`，把結果寫成 JSON。

**每月成本。** 以每小時發布 1 份最新預報（約 50 KB）＋保存 1 份歷史封存，每日 1 份 `/history` 檔估算：

| 項目 | 用量 | 單價（東京） | 月費 |
| --- | --- | --- | --- |
| S3 PUT | ≈ 1,500 次 | 0.0047 美元／1,000 次 | ≈ 0.007 美元 |
| S3 儲存（封存 + 非現行版本） | < 0.1 GB | 0.025 美元／GB-月 | < 0.003 美元 |
| 上傳流量（地端 → AWS） | MB 級 | 0 美元／GB（傳入免費） | 0 |
| S3 → CloudFront | MB 級 | 0 美元／GB | 0 |
| CloudFront → 觀眾 | 低流量 | 永久免費 1 TB／月；超出 0.114 美元／GB（日本） | 0 |
| CloudFront 失效（invalidation） | ≤ 1,000 路徑 | 前 1,000 路徑／月免費 | 0 |
| 雲端運算 | 無 | — | 0 |

合計約 **0.01 美元／月**（CloudFront 與前端託管由 #125 細算）。

**ADR 衝突。** 與 ADR-0001 的「FastAPI 推論服務在 AWS」直接衝突，需新 ADR 取代該段：雲端只提供靜態預報檢視，推論留在地端。與 ADR-0006（雲端零常駐 DB）、ADR-0007（serving 只讀 canonical tables，因為發布資產就經 runner 讀它）、ADR-0010（模型不離開地端）皆無衝突。SPEC §1.5「S3 內容視為非信任位元組」對前端同樣適用：前端已使用 Zod，可在讀取時驗證 JSON 契約。

**程式邊界。**

- serving：`api.py` 不動，只在地端給工程主控台與本機使用。
- Dagster：新增發布資產、job 與排程；新增 S3 寫出（可比照 `core/io_managers.py` 的 `FeastParquetIOManager`，以 `boto3` 寫入、由設定切換本機或 S3）。發布 job 不得選取擷取資產，維持 SPEC §3 的邊界。
- `model_store`：不動；發布資產在地端以 `load_model(settings.models_dir, task)` 取得現行模型。
- 前端：`/` 改讀靜態 JSON，不再 `POST /predict`（`frontend/src/lib/api-client.ts`）；SPEC 需新增 JSON 契約一節。

**降級與 readiness 語意。** `as_of` 就是發布時刻，`mode`、`weather_sources`、負載起點過舊的判定與地端 `/predict` 完全一致。差別在於「就緒」從即時探測變成「發布成敗」：地端遇到負載起點過舊或尚未訓練時 runner 會拋 `TaskUnavailableError`，發布資產必須決定「保留上一版」或「發布無預報標記」。GLOSSARY §7 說預報檢視不揭露系統狀態，那麼 `mode: degraded` 與「預報發布時間」算不算系統狀態，需要在 grilling 時定義。

**資料延遲上限。** 地端正常時為「發布週期 + 執行時間 + CloudFront 快取 TTL」。每小時發布、TTL 數分鐘或發布後失效，約 1–1.5 小時。

**地端斷線時。** S3 上最後一版持續可讀，延遲無上限地增加。由於 JSON 帶發布時間與負載起點，前端可以自行判斷「超過 N 小時即標示過時或隱藏」；N 建議取使用者接受的「一天」。

**安全面。** 地端不開任何入口，只需要一組權限縮到 `s3:PutObject` 於特定前綴的上傳憑證。雲端沒有可被呼叫的運算，也就沒有被灌流量拖垮地端或產生費用的路徑。

### 5.2 做法 2：雲端 API 讀 S3 快照

**運作方式。** 地端每小時匯出「在 `as_of` 時刻 runner 會讀到的資料」：

- 負載：`as_of` 前最新推算列，及其前 168 小時（`source = 'regional_snapshot_sum'`）。
- 預報：每個代表點、含相鄰點、`issued_before = as_of` 的預報版本列，涵蓋未來 168 小時，且包含版本回退（GLOSSARY「預報版本回退」）可能用到的較舊版本。
- 觀測：起點前 366 天的測站觀測（常模填補）。
- 模型：`DATA_DIR/models/dynamic_horizon_forecast/` 的 LightGBM 原生文字檔與 metadata。
- `/history` 結果。

雲端 FastAPI 啟動時讀入快照與模型，以快照實作 runner 需要的五個查詢（`fetch_latest_load`、`fetch_load_range`、`fetch_cwa_forecast_rows`、`fetch_cwa_station_observations`，觀測任務才用的 `fetch_weather_range` 可不實作）。

**每月成本。** 快照大小以估算為準：單一代表點的 366 天逐時觀測約 8,800 列，168 小時負載、預報版本列與模型檔（100 棵樹、31 葉）都在數百 KB 到數 MB 之間，合計約 2–5 MB。

| 項目 | 用量 | 單價（東京） | 月費 |
| --- | --- | --- | --- |
| S3 PUT | ≈ 730 × 4 物件 ≈ 2,900 次 | 0.0047 美元／1,000 次 | ≈ 0.014 美元 |
| S3 儲存（現行） | ≈ 5 MB | 0.025 美元／GB-月 | ≈ 0 |
| S3 儲存（非現行版本，無 lifecycle） | 每月新增 ≈ 3.6 GB | 0.025 美元／GB-月 | 每月累加 ≈ 0.09 美元 |
| S3 GET | ≈ 10 萬次 | 0.0037 美元／10,000 次 | ≈ 0.04 美元 |
| 上傳流量 | ≈ 3.6 GB | 傳入免費 | 0 |
| 雲端運算 | 見 #125 | — | — |

資料與模型部分約 **0.02–0.1 美元／月**；若不設非現行版本 lifecycle，儲存費會逐月累加。

**ADR 衝突。**

- ADR-0007：「FastAPI serving 只讀 canonical tables」。快照是 canonical tables 的衍生物，需在新 ADR 寫明「雲端 serving 讀 point-in-time 匯出，匯出本身經 runner 同一套查詢產生」，否則形成第二條讀取路徑。
- ADR-0001：方向一致（雲端 API、S3 集中儲存），但需補上資料來源。
- ADR-0010：模型檔是原生非執行格式，放上 S3 不違反；但 ADR-0010 延後的「模型檔簽章或完整性雜湊」在此變得相關，因為能寫入 bucket 就能替換雲端模型。

**程式邊界。**

- serving：
  - `TaskRuntime.repository` 型別是具體類別 `TimeSeriesRepository`，需抽出 Protocol 讓快照實作可替換。
  - `request_clock` 在雲端改取快照的 `as_of`（見下段）。
  - `lifespan` 在 `ENVIRONMENT = "aws"` 時跳過 `init_db()`。
  - Data Explorer 維持關閉（`DATA_EXPLORER_ENABLED` 預設 `False`）。
- Dagster：新增快照匯出與模型同步資產。匯出必須與 runner 的查詢共用同一份程式碼，才不會產生「快照與 DB 對同一 `as_of` 給出不同列」的漂移。
- `model_store`：`load_model` 依賴本機目錄與 `fcntl` 鎖，雲端應先把模型目錄下載到暫存目錄再呼叫 `load_model`；上傳端則以「先傳檔案、最後寫 manifest」切換版本，因為 S3 只保證單一物件的強一致讀寫，不提供多物件原子更新。

**降級與 readiness 語意。** 這是本做法的關鍵：

- 若雲端以「現在」作為 `as_of`：快照落後 3 小時後 `/predict` 與 `/ready` 一律 503（負載起點過舊）；落後 7 小時後，即使地端預報版本新鮮，也會判為降級。這會把「搬運延遲」誤報成領域狀態。
- 若以快照的 `as_of` 作為 `as_of`：語意與地端完全一致，但回應代表的是「快照時刻的預報」，與做法 1 的差別只剩可選視界長度（1–168 小時）與可展示的 REST API。
- 放寬 `stale_anchor_max_lag_hours` 以容納搬運延遲，會改變 GLOSSARY「負載起點過舊」的業務定義，不建議。

**資料延遲上限。** 快照週期加執行時間，約 1–1.5 小時。

**地端斷線時。** 雲端 API 持續以最後一份快照回應。若 `as_of` 取快照時間，預報內容逐漸過時但仍可用；`/ready` 也會一直顯示「快照時刻就緒」，需在回應中揭露快照時間。

**安全面。** 地端只對 S3 寫出、不開入口；雲端 API 只需 `s3:GetObject` 唯讀權限。公開的 `POST /predict` 會消耗雲端運算，濫用防護與費用上限由 #125 的託管選項決定。

### 5.3 做法 3：雲端 API 經通道連回地端 TimescaleDB

**可用的 AWS 通道與成本。**

| 通道 | AWS 費用（東京） | 月費 | 評估 |
| --- | --- | --- | --- |
| Site-to-Site VPN | 0.048 美元／連線-小時 | ≈ 35 美元 | 超出預算 |
| Client VPN | 端點關聯 0.15 美元／小時 + 0.05 美元／連線-小時 | ≈ 146 美元 | 超出預算 |
| SSM Session Manager 連接埠轉送（地端註冊為混合受管節點） | 混合節點 0 美元／小時；Session Manager 每工作階段 0.05 美元 | 每日重連一次 ≈ 1.5 美元；每小時重連 ≈ 36 美元 | Lambda 或 App Runner 無法常駐 `session-manager-plugin`，需要中繼主機 |
| 反向 SSH 到 EC2 中繼（OpenSSH，地端主動連出） | t4g.nano 0.0054 美元／小時 + 公有 IPv4 0.005 美元／小時 + 8 GB gp3 0.096 美元／GB-月 | ≈ 3.94 + 3.65 + 0.77 ≈ 8.4 美元 | 最便宜的可行組合，但已用掉大半預算 |

SSM 混合節點的計價在 2026 年改變：AWS 公告自 2026-06-30 起移除 advanced-instances tier，2026-09-30 起改為 Session Manager 工作階段與 Run Command 呼叫按次計費。Price List API 目前列 `APN1-MI-AdvInstances-Hrs` 為 0 美元／小時、`APN1-HybridSession` 為 0.05 美元／工作階段。Session Manager 的閒置逾時可設 1–60 分鐘，最長工作階段可設 1–1,440 分鐘；長駐轉送至少每天重建一次，每次都算一個工作階段。若改經 EC2 Instance Connect Endpoint 打通道，單一通道上限 3,600 秒，需每小時重連。

加上雲端 API 本身的運算（#125），且該運算必須能進入 VPC 以連到中繼，**合計接近或超過 10 美元**。

**ADR 衝突。** ADR-0001 的取捨理由是「不需在地端設定複雜的 Port Forwarding 或動態 DNS」，本做法正好相反。ADR-0007 的正面效益「FastAPI 不承受外部網路延遲」被跨網 DB 查詢抵銷：每次 `/predict` 或 `/ready` 都會讀取 366 天觀測與多個預報版本，經家用上行頻寬與通道往返。ADR-0006 不衝突（雲端仍無 DB）。

**程式邊界。**

- serving 幾乎不動：只改 `DATABASE_URL`，並在雲端跳過 `init_db()`；DB 端另建唯讀角色。
- 模型仍須送到雲端，所以做法 2 的模型同步（Dagster 資產 + `model_store` 雲端載入）一樣要做。
- 基礎設施：中繼 EC2、Security Group、通道常駐服務（systemd 自動重連）；TimescaleDB 的 `listen_addresses`／`pg_hba.conf` 需允許通道來源。

**降級與 readiness 語意。** 完全保留：`as_of` 是即時時間，查的是即時 DB。

**資料延遲上限。** 與地端相同（分鐘級，受擷取排程限制）。

**地端斷線時。** DB 連不到時 `_predict` 回 503（`Persistence unavailable`），`/ready` 回 503。預報檢視整個失效，除非前端另有快取。

**安全面。** 這是四者中風險最高的：

- DB 連接埠經通道對雲端開放，雲端 API 持有 DB 憑證。雲端 API 一旦被入侵，等同取得地端 DB 的讀取權，若未另設唯讀角色則可寫入。
- 公開的 `POST /predict` 每次都觸發跨網重查詢，容易被放大成地端負載。

### 5.4 做法 4：地端 API 經通道對外，雲端只轉發

**運作方式與成本。** CloudFront 以 VPC origin 指向私有子網中的中繼 EC2（VPC origins 不另收費），中繼再經反向 SSH 或 SSM 轉送到地端 API。但中繼本身需要對外連線：反向 SSH 要讓地端連得到它，SSM 要讓它連得到 SSM 端點，實務上仍需公有 IPv4（或改走 NAT／介面端點，更貴）。成本同上表約 **8.4 美元／月**。資料路徑上，地端 → 中繼為傳入（免費），EC2 → CloudFront 為 0 美元／GB，CloudFront → 觀眾在永久免費額度內。

**ADR 衝突。** 直接違反 ADR-0001（推論在雲端、不需 Port Forwarding）。ADR-0006／0007／0010 不衝突，因為一切留在地端。

**程式邊界。**

- serving：程式不變，但需另起一個「對外實例」。工程主控台在地端需要 `DATA_EXPLORER_ENABLED`，而對外實例必須關閉它，所以不能共用同一個行程或連接埠。
- CloudFront：快取行為只放行預報檢視需要的路徑；GLOSSARY §7 規定預報檢視不揭露系統狀態，所以 `/health`、`/ready`、`/data/*`、`/docs` 都要擋掉。
- Dagster 與 `model_store`：不動。

**降級與 readiness 語意。** 完全保留。

**資料延遲上限。** 與地端相同。

**地端斷線時。** CloudFront 回 502／504，預報檢視的資料全部失效；靜態前端仍可載入，但沒有內容。

**安全面。**

- 地端 API 實質上對公網開放（隔著 CloudFront 與中繼）。每個未快取的 `POST /predict` 都在工作站上執行 LightGBM 遞迴推論與 366 天觀測查詢，限流需靠 CloudFront 或 WAF 設定。
- FastAPI 或相依套件的漏洞會直接落在工作站上；工作站同時也是 TimescaleDB 與 Dagster 的主機。

## 6. 四種做法共通的未決問題

1. **`/history` 的資料來源。** 正式環境沒有回測產生者，可選：
   - 把滾動起點回測搬進 `src/`。違反 ADR-0011 的依賴方向前，需先決定回測是否屬平台功能。
   - 由 `lab/` 腳本手動上傳。上傳會落在 Dagster 外、不受排程與測試保護。
   - 改用「已發布預報 vs. 事後實際負載」的封存比對。做法 1 天然具備此資料，且反映真實 serving 誤差，而非 SPEC §7.2 所說的「氣象已知」條件式數字。

   這三者對使用者呈現的意義不同，需在 grilling 決定。
2. **上傳憑證。** 做法 1、2、3 的地端都需要 AWS 寫入憑證。最簡單是權限縮到前綴的 IAM 使用者金鑰（長期金鑰）；改用 IAM Roles Anywhere 或 SSM 混合節點角色可換成短期憑證，但本次未查證其設定成本。
3. **非現行版本 lifecycle。** bucket 已開 versioning，每小時覆寫的物件需設 `NoncurrentVersionExpiration`，否則儲存量只增不減。
4. **預報檢視要揭露什麼。** `mode`（正常／降級）、`weather_sources`、預報發布時間與負載起點時間，哪些屬「預報結果」可公開，哪些屬「系統狀態」不公開，會影響 JSON 或 API 回應的契約。

## 7. 研究者建議（非決策）

> 以下是研究者的建議，供 grilling 工單討論，不代表已採納。

- **建議以做法 1（預算靜態輸出）為主。**
  - 它是唯一同時滿足「近乎零成本、地端零入口、降級與 readiness 語意完全保留、地端斷線時仍有內容可看」的做法。
  - 它完全沿用現有 runner、`model_store` 與 ADR-0007 的讀取邊界。
  - 代價是 ADR-0001 的「雲端推論」需要被新 ADR 取代，且雲端不再有可互動的 REST API。
- **若作品展示需要「雲端有 API」，建議把做法 2 當成做法 1 的下一步，而非替代。**
  - 兩者共用「地端定時把 point-in-time 結果匯出到 S3」這條管線。
  - 做法 2 必須以快照時刻作為 `as_of`，否則會把搬運延遲誤報成負載起點過舊或降級預報。
  - 它還需要 repository Protocol、模型自 S3 載入與 ADR-0007 修訂。
- **不建議做法 3。** 它同時需要通道與模型同步，成本逼近預算上限、每次請求都跨網重查詢，而且讓 DB 對雲端開放，集合了 2 與 4 的缺點。
- **不建議做法 4。** 它語意最完整、改動最少，但地端斷線即全站無資料，也讓工作站直接承受公網流量，並與 ADR-0001 的核心理由衝突。

## 8. 來源

查詢日期皆為 2026-11-18。本次研究環境無法直接連線 `aws.amazon.com` 與 `docs.aws.amazon.com`（代理拒絕連線），因此：

- 價格一律取自 AWS 官方 **Price List API**（`pricing.us-east-1.amazonaws.com`）的機器可讀檔案。
- 文件類事實取自 AWS 官方頁面的搜尋引擎摘錄，標為「摘錄」，正式採用前宜開啟原頁複核。

### 8.1 AWS Price List API（價格，直接取得）

| 檔案 | 發布時間 | 取用的項目 |
| --- | --- | --- |
| [AmazonS3 / ap-northeast-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/ap-northeast-1/index.json) | 2026-11-16T21:17:45Z | `APN1-TimedStorage-ByteHrs` 0.025 美元／GB-月（前 50 TB）；`APN1-Requests-Tier1` 0.0047 美元／1,000 PUT；`APN1-Requests-Tier2` 0.0037 美元／10,000 GET |
| [AWSDataTransfer / ap-northeast-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/ap-northeast-1/index.json) | 2026-11-17T18:40:39Z | `APN1-DataTransfer-In-Bytes` 0 美元／GB；`APN1-DataTransfer-Out-Bytes` 0.114 美元／GB（「超出全球免費額度後」前 10 TB）；`APN1-CloudFront-Out-Bytes` 0 美元／GB |
| [AmazonCloudFront（全域）](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudFront/current/index.json) | 2026-10-19T15:05:00Z | `JP-DataTransfer-Out-Bytes` 0.114 美元／GB（前 10 TB）；`JP-Requests-Tier2-HTTPS` 0.012 美元／10,000；`Invalidations` 前 1,000 路徑／月 0 美元 |
| [AmazonVPC / ap-northeast-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/ap-northeast-1/index.json) | 2026-11-17T01:14:03Z | `APN1-VPN-Usage-Hours:ipsec.1` 0.048 美元／小時；`APN1-ClientVPN-EndpointHours` 0.15 美元／小時；`APN1-ClientVPN-ConnectionHours` 0.05 美元／小時；`APN1-PublicIPv4:InUseAddress` 0.005 美元／小時 |
| [AWSSystemsManager / ap-northeast-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSSystemsManager/current/ap-northeast-1/index.json) | 2026-11-03T18:35:38Z | `APN1-MI-AdvInstances-Hrs` 0 美元／小時；`APN1-HybridSession` 0.05 美元／工作階段；`APN1-HybridInvocation` 0.002 美元／次 |
| [AmazonEC2 / ap-northeast-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/ap-northeast-1/index.json) | 2026-11-17T23:50:55Z | `APN1-BoxUsage:t4g.nano`（Linux、共用租用）0.0054 美元／小時；`APN1-EBS:VolumeUsage.gp3` 0.096 美元／GB-月 |
| [AmazonApiGateway / ap-northeast-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonApiGateway/current/ap-northeast-1/index.json) | 2026-11-12T21:59:20Z | `APN1-ApiGatewayHttpRequest` 1.29 美元／百萬次（供 #125 參考） |

### 8.2 AWS 官方文件與公告（摘錄）

- [AWS Systems Manager simplifies Azure VM management and hybrid node pricing](https://aws.amazon.com/about-aws/whats-new/2026/06/aws-systems-manager-multicloud-vm/)：自 2026-09-30 起，非 EC2 節點的 Session Manager 工作階段與 Run Command 呼叫按次計費。
- [Configuring instance tiers](https://docs.aws.amazon.com/systems-manager/latest/userguide/fleet-manager-configure-instance-tiers.html)：自 2026-06-30 起移除 Advanced Instances Tier，非 EC2 機器使用 Session Manager 不再需要啟用付費 tier。
- [Specify an idle session timeout value](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-timeout.html)：閒置逾時預設 20 分鐘，可設 1–60 分鐘。
- [Specify maximum session duration](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-preferences-max-timeout.html)：最長工作階段可設 1–1,440 分鐘。
- [Grant permissions to use EC2 Instance Connect Endpoint](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/permissions-for-ec2-instance-connect-endpoint.html)：`maxTunnelDuration` 為 1–3,600 秒，預設 3,600 秒。
- [Amazon CloudFront announces VPC origins](https://aws.amazon.com/about-aws/whats-new/2024/11/amazon-cloudfront-vpc-origins)：可指向私有子網中的 ALB、NLB 或 EC2，使用 VPC origins 不另收費。
- [Introducing flat-rate pricing plans with no overages](https://aws.amazon.com/blogs/networking-and-content-delivery/introducing-flat-rate-pricing-plans-with-no-overages)：Free 方案每月 0 美元（100 萬次請求、100 GB）；按量計費的 1 TB 永久免費額度持續適用。
- [Amazon S3 now delivers strong read-after-write consistency automatically for all applications](https://aws.amazon.com/about-aws/whats-new/2020/12/amazon-s3-now-delivers-strong-read-after-write-consistency-automatically-for-all-applications)：物件 PUT／DELETE 與 LIST 皆為強一致。

### 8.3 儲存庫內一手來源

- [ADR-0001](../adr/0001-hybrid-topology-boundary.md)、[ADR-0006](../adr/0006-timescaledb-local-storage-layer.md)、[ADR-0007](../adr/0007-isolate-cwa-access-behind-scheduled-ingestion.md)、[ADR-0010](../adr/0010-persist-models-in-native-non-executable-formats.md)、[ADR-0011](../adr/0011-co-locate-lab-workspace-with-unidirectional-dependency.md)
- [SPEC §1.5、§2.2、§3、§7.2](https://github.com/shiroki9979/shiro-mlops/blob/5ee287440b/docs/SPEC.md)
- `src/shiro_mlops/service/api.py`（`lifespan`、`request_clock`、`_runtime`）
- `src/shiro_mlops/tasks/runner.py`（`_fresh_load_anchor`、`_resolve_future_weather`、`TaskRuntime`）
- `src/shiro_mlops/data/weather_resolution.py`（`FORECAST_STALE_AFTER`、366 天觀測讀取）
- `src/shiro_mlops/tasks/model_store.py`（`fcntl` 鎖與 `renameat2` 原子交換）
- `src/shiro_mlops/tasks/dynamic_horizon_forecast.toml`（`stale_anchor_max_lag_hours = 3`、`lags`）
- `src/shiro_mlops/pipelines/schedules.py`（擷取排程時刻）
- `infra/terraform/main.tf`（S3 versioning 與 public access block）
- `frontend/README.md`（`/history` 仍為示範資料）
