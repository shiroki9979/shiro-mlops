# 雲端擷取的運算與排程選項、網路成本與區域調查

> - Created: 2026-12-13
> - Last Updated: 2026-12-13
> - Status: Closed
> - Related: [GitHub #508](https://github.com/shiroki9979/shiro-mlops/issues/508)、[GitHub #506](https://github.com/shiroki9979/shiro-mlops/issues/506)、[GitHub #514](https://github.com/shiroki9979/shiro-mlops/issues/514)、[Dagster 排程](../reference/dagster-schedules.md)、[ADR-0015](../adr/0015-publish-forecast-view-as-static-precomputed-output.md)、[ADR-0016](../adr/0016-make-repository-public.md)

本調查為 [#508](https://github.com/shiroki9979/shiro-mlops/issues/508) 比較雲端擷取的運算與排程做法，列出各自的月費、網路成本陷阱與維運負擔，並比較 `ap-northeast-1`（東京，現行預報檢視所在）與 `ap-east-2`（台北）。結果供決策票 [#514](https://github.com/shiroki9979/shiro-mlops/issues/514)「雲端擷取的運算、排程與資料庫組合及預算分配」使用。資料庫本身的選項由 [#507](https://github.com/shiroki9979/shiro-mlops/issues/507) 調查，從 AWS 區域實際連到台電與氣象署端點的可達性由 [#509](https://github.com/shiroki9979/shiro-mlops/issues/509) 實測，本文不重複。

**後續**：本調查完成後，地圖 [#506](https://github.com/shiroki9979/shiro-mlops/issues/506) 於同日改向為雲端不放資料庫、只抓取並把原始回應存進 S3，預算維持每月 10 美元；決策票 [#514](https://github.com/shiroki9979/shiro-mlops/issues/514) 改為「雲端抓取的執行環境、排程與 S3 配置」。本文關於資料庫連線與 EC2 同機的段落因此不再適用，NAT Gateway、Lambda 重試與區域的結論仍有效。

結論先講：

- **擷取本身的運算費幾乎可以忽略，網路拓撲才決定月費。** 每月約 5,760 次 run（照現行 job 切法），Lambda 落在免費額度內，Fargate 約 1.6 至 3.4 美元。真正的成本來自讓運算同時連得到外網（台電、氣象署）和私有資料庫的網路配置。
- **NAT Gateway 單一項就超出預算。** 只算時費，東京每月 45.26 美元，台北 40.73 美元，一台就超過雲端總額 30 美元。凡是「Lambda 放進 VPC 連私有資料庫」的設計，都必須換掉 NAT Gateway。
- **IPv6 繞不過 NAT。** 台電 `service.taipower.com.tw` 與氣象署 `opendata.cwa.gov.tw` 在 2026-12-13 查詢時都沒有 AAAA 紀錄，只能走 IPv4 出網，所以不能用免費的 egress-only internet gateway 取代 NAT。
- **不需要 NAT 的三條路**：(1) Fargate 排程任務放在 public subnet 並配 public IPv4，同一個 ENI 既能出網、也能連 VPC 內的資料庫；(2) 擷取直接跑在資料庫所在的 EC2 上；(3) Lambda 不進 VPC，資料庫對外開放連線。第三條要用安全性換成本。
- **單台 EC2 跑 Dagster 是最貴的擷取選項。** Dagster 需要常駐 daemon 與 code server，本機實測各程序 RSS 合計約 0.9 GiB，至少要 t4g.small（2 GiB）。加上 public IPv4 與 EBS，東京每月約 21 美元，還沒算資料庫。除非資料庫也放在同一台，否則會吃掉大半預算。
- **台北的單價普遍比東京低約 10%**，CloudWatch Logs 寫入費低約 34%，需要的服務都有。但台北是 opt-in 區域，帳號要先啟用；帳號曾被拒用 CloudFront，啟用新區域是否受限無法事先確認。

## 1. 範圍、工作量與方法

### 1.1 擷取工作量

排程與重試取自 [Dagster 排程參考](../reference/dagster-schedules.md)第 2 至 4 項：

| 擷取 job | cron（`Asia/Taipei`） | 同一 run 內的重試 | 每月 run 數（30 日） |
| :--- | :--- | :--- | ---: |
| 台電全台供需、區域供需、機組發電（同一 job 三個資產） | `*/10 * * * *` | 全台、機組最多兩次、間隔 10 秒；區域最多三次，10／30／70 秒指數退避，約 110 秒內結束 | 4,320 |
| 氣象署測站觀測 | `10 * * * *` | 最多三次，30 秒起算指數退避，約 5.5 分鐘內結束 | 720 |
| 氣象署鄉鎮預報（`F-D0047-089`、`F-D0047-091`） | `40 * * * *` | 最多三次，30 秒起算指數退避 | 720 |

- 照現行 job 切法，每月共 5,760 次 run；若台電三個來源拆成各自的排程以隔離故障，則為 14,400 次。下文估算兩種都列。
- 每次 run 數秒至數十秒，記憶體需求小（解析數 MB 的 XML）。最壞情況是區域快照用盡重試（約 110 秒），或測站觀測用盡重試（約 5.5 分鐘）。
- 解析與寫入程式在 `src/shiro_mlops/data/`，本身不依賴 Dagster。依賴 Dagster 的部分是 `pipelines/` 的排程、`RetryPolicy` 與 tick 語意（見 §3.1 的語意對齊）。

### 1.2 方法與來源等級

- **單價**：全部取自 AWS Price List bulk API（`pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<service>/current/<region>/index.json`），版本為 2026-12-10 至 2026-12-11 發布的檔案。這是 AWS 定價頁背後的一手資料，取 On-Demand 價格，未稅、美元計價。
- **月費換算**：一個月以 730 小時、30 日計。
- **服務行為**：取自 AWS 官方文件與 Dagster 官方文件，連結列在各段與 [§10](#10-來源清單)。
- **本機觀測**（非一手來源，已標示）：Dagster 各程序的記憶體來自本機 `docker top` 的 RSS；來源端點有無 IPv6 來自本機 `dig AAAA` 查詢。
- 沒有執行任何 AWS 指令，也沒有讀取帳號資料；帳號的免費方案狀態未知，估算不計 EC2 與 public IPv4 的免費額度。

## 2. 單價對照

| 項目 | `ap-northeast-1` 東京 | `ap-east-2` 台北 | 每月（730 小時）東京／台北 |
| :--- | ---: | ---: | ---: |
| Lambda 運算，arm64（每 GB-秒，首段） | 0.0000133334 | 0.0000120 | — |
| Lambda 運算，x86_64（每 GB-秒，首段） | 0.0000166667 | 0.0000150 | — |
| Lambda 請求（每次） | 0.0000002 | 0.00000018 | — |
| Lambda 免費額度（全球合計） | 每月 1,000,000 次請求、400,000 GB-秒 | 同左 | — |
| EventBridge Scheduler（每次排程呼叫） | 前 1,400 萬次免費，之後每百萬次 1.25 | 前 1,400 萬次免費，之後每百萬次 1.125 | — |
| Fargate arm64 vCPU（每 vCPU-小時） | 0.04045 | 0.036405 | — |
| Fargate arm64 記憶體（每 GB-小時） | 0.00442 | 0.003978 | — |
| EC2 t4g.nano（2 vCPU、0.5 GiB） | 0.0054／時 | 0.0049／時 | 3.94／3.58 |
| EC2 t4g.micro（2 vCPU、1 GiB） | 0.0108／時 | 0.0097／時 | 7.88／7.08 |
| EC2 t4g.small（2 vCPU、2 GiB） | 0.0216／時 | 0.0194／時 | 15.77／14.16 |
| EC2 t4g.medium（2 vCPU、4 GiB） | 0.0432／時 | 0.0389／時 | 31.54／28.40 |
| EBS gp3（每 GB-月） | 0.096 | 0.0864 | — |
| NAT Gateway 時費 | 0.062／時 | 0.0558／時 | **45.26／40.73** |
| NAT Gateway 資料處理（每 GB） | 0.062 | 0.0558 | — |
| Public IPv4（使用中或閒置，每個） | 0.005／時 | 0.005／時 | 3.65／3.65 |
| Interface VPC endpoint（每個、每 AZ） | 0.014／時 | 0.0126／時 | 10.22／9.20 |
| Interface VPC endpoint 資料處理（每 GB，首 1 PB） | 0.01 | 0.01 | — |
| CloudWatch Logs 寫入（Standard，每 GB） | 0.76 | 0.50 | — |
| CloudWatch Logs 儲存（每 GB-月） | 0.033 | 0.03 | — |
| CloudWatch Logs 免費額度（全球合計） | 每月寫入 5 GB、儲存 5 GB | 同左 | — |
| 傳到網際網路（每 GB，首 10 TB） | 0.114 | 0.1083 | — |
| 傳到網際網路免費額度（全球合計） | 每月 100 GB | 同左 | — |

- 上表全部取自 Price List 檔案中的 usagetype，例如 `APN1-NatGateway-Hours`、`APE2-NatGateway-Hours`、`APN1-PublicIPv4:InUseAddress`、`APE2-ScheduledInvocation`、`Global-Lambda-GB-Second`。
- ECR 私有儲存庫的儲存費是每 GB-月 0.10 美元；同區域內 Lambda、Fargate、EC2 從 ECR 拉映像不收傳輸費（[ECR 定價](https://aws.amazon.com/ecr/pricing/)）。
- Public IPv4 以秒計費、最少 60 秒（[VPC 定價](https://aws.amazon.com/vpc/pricing/)），所以短命的 Fargate 任務只付執行期間的 IPv4 費用。

## 3. 選項比較

### 3.1 EventBridge Scheduler 加 Lambda

#### 觸發與重試語意

- EventBridge Scheduler 以**非同步**方式呼叫 Lambda（[Lambda 文件](https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html)：「EventBridge Scheduler invokes your Lambda Event Function asynchronously」）。因此 Scheduler 自己的重試政策只管「交付給 Lambda」這一步；函式執行失敗後的重試由 Lambda 的非同步佇列負責。
- Scheduler 的 `RetryPolicy`：`MaximumRetryAttempts` 為 0 至 185，`MaximumEventAgeInSeconds` 為 60 至 86,400，以指數退避重試，直到次數或時限用盡（[API 參考](https://docs.aws.amazon.com/scheduler/latest/APIReference/API_RetryPolicy.html)）。
- Lambda 非同步呼叫在函式出錯時，預設再重試兩次：第一、二次之間等 1 分鐘，第二、三次之間等 2 分鐘。遇到節流（429）或系統錯誤（5xx）時，事件會放回佇列，預設最多重試 6 小時。即使函式沒出錯，佇列本身也可能把同一事件送達多次（[Lambda 非同步錯誤處理](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html)）。
- Scheduler 可以在 payload 裡注入 `<aws.scheduler.scheduled-time>`（排定時刻）與 `<aws.scheduler.attempt-number>` 等 context attribute（[context attributes](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html)），可以取代 Dagster 的 tick 標籤。

#### 語意對齊（實作票必須處理）

- 現行台電快照的 10 分鐘觀測 slot 取自排程 tick；重新執行的 run 刻意不沿用原 tick，因為台電即時 API 只回傳當下的值，寫回原 slot 會產生標錯時間的快照（[Dagster 排程參考第 2 項「冪等性」](../reference/dagster-schedules.md)）。
- Lambda 的非同步重試會帶著同一份 payload，也就是同一個 `scheduled-time`，在 1 至 3 分鐘後、節流時甚至最多 6 小時後再執行。若直接用 `scheduled-time` 決定 slot，就會重現上面那個問題。可行的做法有兩種：(a) 把 Lambda 非同步設定的 `MaximumRetryAttempts` 設為 0、`MaximumEventAgeInSeconds` 設為下限 60 秒，只保留程式內的重試，與現行「同一 run 內重試」一致；(b) 保留 Lambda 重試，但開始執行時若已超出 `scheduled-time` 所在的 slot，就以明確錯誤結束、不寫入。
- 重複送達的事件：現有三張台電快照表與氣象署資料表的寫入都是 `ON CONFLICT ... DO UPDATE` 的 upsert（`src/shiro_mlops/data/*_repository.py`、`repository.py`），同一 slot 重複寫入不會產生重複列。重複寫入是否改動 `created_at`（[ADR-0018](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md) 的知悉時間），留給實作票確認。

#### 封裝、冷啟動與限制

- 函式最長可執行 1,800 秒，記憶體 128 至 10,240 MB；zip 部署套件解壓後上限 250 MB（含 layer），容器映像上限 10 GB（[Lambda 配額](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)）。區域快照約 110 秒、測站觀測約 5.5 分鐘的最壞情況都在上限內。
- `pyproject.toml` 目前只有一份依賴清單，包含 dagster、mlflow、lightgbm、feast、evidently、pyarrow 等。整包安裝必然超過 250 MB 的 zip 上限。擷取模組實際只用到 httpx、pandas、sqlalchemy、psycopg2、defusedxml 與設定模組。用 zip 部署就得另外切出只給擷取用的依賴組；用容器映像可以避開大小限制，但映像越大、冷啟動越慢。
- 冷啟動：`Init` 階段上限 10 秒，逾時會在第一次呼叫時以函式逾時重跑；冷啟動時間會計費，官方描述為通常少於 1% 的呼叫、從不到 100 毫秒到超過 1 秒不等（[執行環境生命週期](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html)）。每 10 分鐘一次的頻率不一定能保持熱啟動，但對擷取來說，幾秒延遲不影響 10 分鐘 slot。本調查沒有實測冷啟動時間。

#### 網路：三種子方案

Lambda 預設跑在 AWS 管理、可以上網的 VPC。一旦掛進自己的 VPC 去連私有資料庫，就只能透過 NAT 上網；官方明文寫著「Connecting a function to a public subnet doesn't give it internet access」（[VPC 內 Lambda 的網際網路存取](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc-internet.html)）。

| 子方案 | 做法 | 擷取網路月費（東京／台北） | 取捨 |
| :--- | :--- | ---: | :--- |
| A1 | Lambda 進 VPC，private subnet 經 NAT Gateway 出網 | 約 45.9／41.3（時費加約 10 GB 處理費） | 單一 AZ 就超出總預算；不可行 |
| A2 | Lambda 進 VPC，以 t4g.nano 自建 NAT instance | 約 8.36／7.92（t4g.nano、public IPv4、8 GB gp3） | 官方 NAT AMI 已停止支援，要自己做 AMI、自己更新；單點故障 |
| A3 | Lambda 不進 VPC，直連對外開放的資料庫 | 0（資料庫的 public IPv4 每月 3.65 算在資料庫） | Lambda 沒有固定來源 IP，安全群組只能對大範圍開放資料庫連接埠；只能靠 TLS 與強認證 |

- A2 的 NAT instance 須放在 public subnet、具備 public IP，官方建議改用 NAT Gateway，並說明現成的 NAT AMI 建立在已停止支援的 Amazon Linux 2018.03 上（[NAT instances](https://docs.aws.amazon.com/vpc/latest/userguide/VPC_NAT_Instance.html)）。
- Lambda 本身的運算費：以 5,760 次、1 GB、平均 15 秒計為 86,400 GB-秒；以 14,400 次、1 GB、平均 30 秒計為 432,000 GB-秒，超出免費額度的部分在東京 arm64 約 0.43 美元。Scheduler 呼叫次數遠低於 1,400 萬次的免費額度。

**維運負擔**：沒有伺服器要維護，但要自己補回 Dagster 提供的東西：run 紀錄、重試、slot 語意，以及失敗告警（地圖 [#506](https://github.com/shiroki9979/shiro-mlops/issues/506) 的「雲端擷取失敗的監控與告警」仍未定）。

### 3.2 單台 EC2 上跑 Dagster

#### Dagster 的常駐需求

- Dagster OSS 部署需要三種長時間執行的服務：webserver（UI 與 GraphQL）、daemon（「operates schedules, sensors, and run queuing」，不支援多副本），以及 code location server（[Dagster OSS 部署架構](https://dagster.io/docs/deployment/oss/oss-deployment-architecture)）。
- 排程由 daemon 發起 run，不經 webserver；schedules、sensors 與 run queue 都「require a long-running `dagster-daemon` process」（[dagster-daemon](https://dagster.io/docs/deployment/execution/dagster-daemon)）。所以平時可以只跑 daemon 與 code server，需要看 UI 時才啟動 webserver。這是依文件推論，未實測。
- 預設的 `DefaultRunLauncher`「spawns a new process per run on the same node as the job's code location」（[run launchers](https://dagster.io/docs/deployment/execution/run-launchers)），所以每個 run 都會在同一台機器上多開一個 Python 程序。
- 本機的 `docker/docker-compose.yml` 用 `dagster dev` 啟動，但 Dagster 文件註明 `dg dev`「is intended for local development only」（[running Dagster locally](https://dagster.io/docs/deployment/oss/deployment-options/running-dagster-locally)）。雲端要改成 daemon 與 code server 分開起，並以 Postgres 作 run storage（預設是 SQLite）。

**記憶體（本機觀測，非一手來源）**：2026-12-13 本機 `shiro_dagster_webserver` 容器內，各程序 RSS 約為：webserver 183 MiB、daemon 174 MiB、`dagster dev` 主程序 36 MiB、code server 98 MiB 加上 gRPC 程式載入程序 379 MiB。後者載入的是完整 definitions，包含任務、MLflow 與 Feast 相關模組。只載入擷取資產的 code location 應該會小一些，但每個 run 還要再加一個程序。照這個量級，t4g.micro（1 GiB）不夠，t4g.small（2 GiB）可以單獨跑擷取；若資料庫也放在同一台，至少要 t4g.medium（4 GiB）。

**網路**：EC2 放在 public subnet 並配 public IPv4，就能直接出網，也能連同一個 VPC 內的資料庫，不需要 NAT。來源端點只有 IPv4（§4.2），所以 public IPv4 省不掉。

**月費**（運算、public IPv4、20 GB gp3，不含資料庫）：

| 規格 | 東京 | 台北 |
| :--- | ---: | ---: |
| t4g.small（只跑擷取） | 21.34 | 19.54 |
| t4g.medium（擷取加同機資料庫） | 37.11 | 33.78 |

t4g.medium 同機方案光這一台就超過 30 美元總額；t4g.small 本身要 19.5 至 21.3 美元，剩下的預算不夠付託管資料庫。

**維運負擔**：OS 與 Dagster 版本更新、磁碟、程序監控都要自己來；不過擷取的排程、重試與 tick 語意可以直接沿用現有的 `pipelines/`，改動最少。

### 3.3 ECS Fargate 排程任務

- EventBridge Scheduler 的 templated target 支援 Amazon ECS `RunTask`（[templated targets](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-templated.html)）。任務以容器的結束碼表示成敗；Scheduler 的重試只涵蓋 `RunTask` 呼叫本身，任務執行失敗不會自動重跑，重試要留在程式內，與現行「同一 run 內重試」相同。
- 計費：以秒計、最少 1 分鐘，從開始拉映像算到任務結束；最小規格為 0.25 vCPU 加 0.5 GB（[Fargate 定價](https://aws.amazon.com/fargate/pricing/)）。
- 網路：Fargate 任務要拉映像必須能連到網際網路，可以是 public subnet 加 public IP、private subnet 加 NAT Gateway，或 ECR 的 interface endpoint（[Fargate 任務網路](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-networking.html)）。**和 Lambda 不同，Fargate 任務放在 public subnet 並指派 public IP 就能出網**，而這個 ENI 也在 VPC 內，可以直接連私有資料庫，不需要 NAT。
- 月費（arm64、0.25 vCPU、0.5 GB，每次計 1 至 2 分鐘，含拉映像）：

| run 數／月 | 東京運算 | 台北運算 | 任務期間的 public IPv4 | 合計（東京／台北） |
| ---: | ---: | ---: | ---: | ---: |
| 5,760 | 1.18–2.37 | 1.06–2.13 | 0.48–0.96 | 約 1.8–3.4／1.6–3.2 |
| 14,400 | 2.96–5.92 | 2.66–5.32 | 1.20–2.40 | 約 4.3–8.4／3.9–7.8 |

上表合計已含 1 GB 映像的 ECR 儲存費 0.10 美元。記憶體改成 1 GB 時，每小時多 0.00221 美元（東京），影響在 1 美元以內。

**維運負擔**：沒有伺服器要維護；每次都是全新容器，沒有冷熱之分，但每次都要拉映像。和 Lambda 一樣，要自己補回 run 紀錄與告警。

### 3.4 其他選項

- **擷取與資料庫同機（不跑 Dagster）**：如果 [#507](https://github.com/shiroki9979/shiro-mlops/issues/507) 選擇在 EC2 上自架資料庫，擷取可以用 systemd timer 直接在同一台執行 `src/shiro_mlops/data/` 的進入點，不必常駐 Dagster。不需要另外付運算與網路費，和資料庫共用一個 public IPv4；代價是要自己寫排程、重試與告警，且資料庫和擷取共用同一個故障點。不過資料庫停擺時，擷取本來就寫不進去，共用故障點並沒有讓整體可用性變差。
- **Lambda 不進 VPC，先寫 S3 再由 VPC 內的程序載入**：可以避開 NAT 與資料庫對外開放，但要多一個 VPC 內的載入程序；入庫時刻會晚於擷取時刻，`created_at`（知悉時間）的意義隨之改變。複雜度高，不建議。
- **IPv6 egress-only internet gateway**：免費，但台電與氣象署端點沒有 AAAA 紀錄（§4.2），不可行。
- **Dagster 配 `EcsRunLauncher`**：每個 run 開一個 ECS 任務（[run launchers](https://dagster.io/docs/deployment/execution/run-launchers)），但 daemon 仍然要常駐在某台機器上，成本不比 §3.2 低，不建議。

## 4. 網路成本陷阱

### 4.1 NAT Gateway

- 時費從建立就開始計，不足一小時以一小時計；資料處理費「regardless of the traffic's source or destination」，連經 NAT 傳到同區域 S3 的流量也要收（[VPC 定價](https://aws.amazon.com/vpc/pricing/)）。
- 一個 AZ 一台，每月就是 45.26 美元（東京）或 40.73 美元（台北）；官方 Lambda 教學建議「1 per AZ」，照做就是兩倍。
- 處理費以每月 10 GB 估算約 0.6 美元，主要成本是時費，不是流量。

### 4.2 Public IPv4 與 IPv6

- 每個 public IPv4 不論使用中或閒置都是每小時 0.005 美元，以秒計、最少 60 秒；兩個區域同價（[VPC 定價](https://aws.amazon.com/vpc/pricing/)）。常駐的 EC2、NAT instance 與對外開放的資料庫，每個每月 3.65 美元。
- 2026-12-13 本機 `dig AAAA` 查詢：`service.taipower.com.tw` 與 `opendata.cwa.gov.tw` 都沒有 AAAA 紀錄（A 紀錄分別為 `203.74.177.5`／`203.74.176.5` 與 `61.56.14.16`）。因此 IPv6-only subnet 搭 egress-only internet gateway 連不到來源，至少要有一個 public IPv4 或一台 NAT。

### 4.3 VPC endpoint 的替代範圍

- S3 gateway endpoint 免費（「There is no additional charge for using gateway endpoints」），可以讓 VPC 內的 Parquet 匯出直接寫 S3，不經 NAT；但只能在同一區域、同一個 VPC 內使用（[S3 gateway endpoints](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-endpoints-s3.html)）。
- Interface endpoint（Secrets Manager、ECR、CloudWatch Logs、SSM 等）每個、每 AZ 每月 10.22 美元（東京）或 9.20 美元（台北），另收每 GB 0.01 美元。只要開兩、三個，就和 NAT Gateway 差不多貴。
- **VPC endpoint 只能連 AWS 服務，連不到台電與氣象署。** 它只能減少經過 NAT 的 AWS 流量，不能取代擷取所需的對外連線。

### 4.4 CloudWatch Logs 保留期

- Log group 預設「stored in CloudWatch Logs indefinitely」（[log group 保留期](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/Working-with-log-groups-and-streams.html)）。Lambda 自動建立的 `/aws/lambda/<function>` 預設為 Never Expire，要在 Terraform 裡明確設定保留天數。
- 正常 log 量很小：每次 run 約 2 KB、每月 14,400 次，約 29 MB，在每月 5 GB 的免費寫入額度內。真正的陷阱是把來源回應印進 log：若每次 run 印出 5 MB 的 XML，每月約 7 GB，已超出免費額度；不計免費額度時，東京的寫入費約 5.3 美元，而且保留期越長，儲存費越高。
- 原始回應已經存進資料庫的 `raw_payload`，log 不應該再存一份。

### 4.5 資料傳出與跨區

- 地端同步會把 Parquet 從 S3 下載到網際網路，每 GB 0.114 美元（東京）或 0.1083 美元（台北），但每月前 100 GB 全球合計免費。現行資料量的增量同步遠低於這個額度；一次性搬遷與首次全量同步要另外估算，屬於 [#515](https://github.com/shiroki9979/shiro-mlops/issues/515) 與 [#511](https://github.com/shiroki9979/shiro-mlops/issues/511) 的範圍。
- 擷取若選台北、預報檢視留在東京，兩者之間沒有資料流（預報檢視由地端發布），不會產生跨區傳輸費。

## 5. 區域：`ap-northeast-1` 與 `ap-east-2`

### 5.1 價格

本文用到的每個單價，台北都比東京低或相同：Lambda、Fargate、t4g、EBS gp3、NAT Gateway、interface endpoint 低約 10%；CloudWatch Logs 寫入費低約 34%（0.50 對 0.76）；public IPv4 與 interface endpoint 的資料處理費相同。在 30 美元的預算下，差距每月約 1 至 3 美元，不足以單獨決定區域。

### 5.2 服務可用性

- AWS 區域服務表（`api.regional-table.region-services.aws.a2z.com`，source version 20251113）在 `ap-east-2` 列有 AWS Lambda、Amazon EventBridge、Amazon ECS、Amazon ECR、Amazon EC2、Amazon RDS for PostgreSQL、Amazon Aurora PostgreSQL、NAT Gateway、AWS Secrets Manager、AWS Systems Manager 與 Amazon CloudWatch Logs。
- 該表沒有單獨列出 EventBridge Scheduler 與 Fargate。但台北的 Price List 有 `APE2-ScheduledInvocation`（Scheduler）、`APE2-Fargate-ARM-vCPU-Hours`（Fargate arm64）與 t4g 各規格的價格，`scheduler.ap-east-2.amazonaws.com` 也能解析。據此判斷四個比較對象（Lambda、EventBridge Scheduler、ECS Fargate、EC2）在台北都可用。這是依定價與端點推論，不是官方的功能清單。
- 東京也列有上述全部服務。

### 5.3 帳號與部署面的差異

- `ap-east-2` 的 opt-in status 為「Required」，要先在帳號啟用區域才能使用；東京預設啟用（[AWS Regions](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html)）。啟用區域是帳號層級的寫入，要由使用者本人執行。帳號曾被拒用 CloudFront，啟用新區域或在新區域開服務是否會受到類似限制，事前無法確認。
- 現行預報檢視的 S3 與 Terraform state 在東京（[Terraform state 與部署](../reference/terraform-state-and-deployment.md)）。擷取選台北時，Terraform 要多一個區域的 provider，GitHub OIDC 角色的權限也要涵蓋新區域。
- 從各區域到台電、氣象署端點的延遲與可達性，等 [#509](https://github.com/shiroki9979/shiro-mlops/issues/509) 實測。

## 6. 月費總表（只算擷取的運算與網路，不含資料庫）

| 選項 | 東京 | 台北 | 是否需要資料庫對外 |
| :--- | ---: | ---: | :--- |
| A1：Scheduler + Lambda（VPC 內）+ NAT Gateway | 約 45.9 | 約 41.3 | 否 |
| A2：Scheduler + Lambda（VPC 內）+ NAT instance t4g.nano | 約 8.4 | 約 7.9 | 否 |
| A3：Scheduler + Lambda（VPC 外） | 約 0 | 約 0 | 是（public IPv4 每月 3.65，算在資料庫） |
| B：單台 EC2 t4g.small 跑 Dagster | 約 21.3 | 約 19.5 | 否 |
| C：Scheduler + Fargate（public subnet、public IP），5,760 次 | 約 1.8–3.4 | 約 1.6–3.2 | 否 |
| C'：同 C，台電三來源拆開，14,400 次 | 約 4.3–8.4 | 約 3.9–7.8 | 否 |
| D：擷取跑在資料庫的 EC2 上（systemd timer） | 0（與資料庫共用） | 0（與資料庫共用） | 否 |

CloudWatch Logs 在正常 log 量下都落在免費額度內，表中未列。

## 7. 公開 repo 下的部署差異

repo 公開（[ADR-0016](../adr/0016-make-repository-public.md)），部署走 GitHub OIDC，Actions log 公開、要假設有 fork PR。各選項的部署差異如下：

- **Lambda（zip）**：workflow 建置 zip，再以 OIDC 角色更新函式程式碼。OIDC 角色只需要該函式的更新權限，不需要網路進入點。zip 的依賴組必須控制在 250 MB 以內（§3.1）。
- **Lambda（容器映像）與 Fargate**：workflow 建置映像並推到 ECR，再更新函式或註冊新的 task definition revision；Scheduler 的 ECS target 要指向新 revision，或改用不帶 revision 的 family。OIDC 角色要多 ECR 推送權限。
- **EC2（Dagster 或 systemd timer）**：Actions 不能用 SSH 部署（金鑰與連線資訊不得出現在公開 log，fork PR 也不應碰到）。可行的做法有兩種：OIDC 角色呼叫 SSM Run Command，讓機器自己拉新版；或機器定期從 ECR／S3 拉版本。前者要 SSM agent 能出網，public IPv4 已經滿足；OIDC 角色要有 `ssm:SendCommand`，範圍限定在該 instance。
- 不論哪種，帳號 ID 與 ARN 都不寫進 workflow 檔，沿用既有 OIDC 角色的設定方式。

## 8. 給 #514 的建議

### 8.1 建議排序

選哪種擷取運算，取決於 [#507](https://github.com/shiroki9979/shiro-mlops/issues/507) 選的資料庫形態：

1. **資料庫自架在 EC2（public subnet）**：選 D，擷取以 systemd timer 跑在同一台。不必另外付擷取的運算或網路費，30 美元可以幾乎全部留給資料庫主機、EBS 與快照。若要保留 Dagster 的 UI 與 run 紀錄，可以改在同一台只跑 daemon 與 code server，但要升到 t4g.medium，東京約 37 美元，超出預算。
2. **資料庫為 RDS 等託管服務（private subnet）**：選 C，Fargate 排程任務放在 public subnet、配 public IP，每月約 2 至 8 美元，不需要 NAT，資料庫也不必對外。A2（NAT instance）約 8 美元，但多一台要維護的機器，不如 C。
3. **A3（Lambda 不進 VPC）**：只有在資料庫本來就必須對外（例如地端要直接連雲端查詢 hash 與水位線），而且決定以 TLS 加強認證承擔風險時才考慮。它的成本最低，安全面最弱。
4. **A1（NAT Gateway）與 B（獨立 EC2 跑 Dagster）**：前者單項超出預算，後者佔掉大半預算，都不建議。

### 8.2 區域

台北便宜約 10%、離來源近，需要的服務都有。但它是 opt-in 區域，帳號有被拒用服務的前例。建議 #514 先請使用者確認能否啟用 `ap-east-2`，再參考 #509 的可達性實測：兩者都沒問題就選台北，否則留在東京。價差每月只有 1 至 3 美元，不值得為它承擔帳號風險。

### 8.3 不論選哪個都要做的事

- 擷取不再由 Dagster 排程時，把 tick 與 slot 語意、同一 run 內重試、不補寫過去 slot 的規則，搬到新的進入點（§3.1 的語意對齊）。
- 所有 log group 明確設定保留期，不把來源回應寫進 log。
- 不建立 NAT Gateway。可以在 AWS Budgets 或 IAM policy 層加護欄，屬於地圖的「成本護欄」未定項。
- 告警：地端停機時，要有雲端側的失敗通知（地圖未定項）。Lambda 與 Fargate 可以用 CloudWatch 指標加 alarm，EC2 上的 systemd timer 要自己回報。

## 9. 限制

- 價格是 Price List 中的 On-Demand 牌價，未稅，未計 Savings Plans 或 Reserved Instances；帳號的免費方案狀態未查證，估算不計 EC2 與 public IPv4 的免費額度。
- Dagster 的記憶體數字來自本機 `dagster dev` 載入完整 definitions 的觀測，不是只含擷取的 code location，也不是官方的規格需求。
- Lambda 冷啟動、Fargate 拉映像的時間與各來源的回應大小都沒有實測；Fargate 每次 1 至 2 分鐘、NAT 每月 10 GB、log 每次 2 KB 都是估計值。
- EventBridge Scheduler 使用指南的重試政策頁抓取失敗，重試範圍改依 API 參考的 `RetryPolicy`；「Scheduler 的重試只涵蓋交付這一步」是依 Lambda 文件「以非同步方式呼叫」推論。
- AWS 區域服務表的資料版本是 2025-11-13，聲明僅供 aws.amazon.com 使用、不保證準確；台北的服務可用性另以 Price List 與端點 DNS 交叉確認。
- 來源端點的 AAAA 查詢是 2026-12-13 從本機網路做的單次查詢，來源日後可能加上 IPv6。

## 10. 來源清單

- AWS Price List bulk API：`https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{AWSLambda,AmazonEC2,AmazonECS,AmazonVPC,AmazonCloudWatch,AWSEvents,AWSDataTransfer}/current/region_index.json` 及其 `ap-northeast-1`、`ap-east-2` 檔案（2026-12-10 至 2026-12-11 版）
- [Invoke a Lambda function on a schedule（Lambda）](https://docs.aws.amazon.com/lambda/latest/dg/with-eventbridge-scheduler.html)
- [How Lambda handles errors and retries with asynchronous invocation](https://docs.aws.amazon.com/lambda/latest/dg/invocation-async-error-handling.html)
- [Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)
- [Understanding the Lambda execution environment lifecycle](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html)
- [Enable internet access for VPC-connected Lambda functions](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc-internet.html)
- [EventBridge Scheduler RetryPolicy（API Reference）](https://docs.aws.amazon.com/scheduler/latest/APIReference/API_RetryPolicy.html)
- [Using templated targets in EventBridge Scheduler](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-templated.html)
- [Adding context attributes in EventBridge Scheduler](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html)
- [Amazon ECS task networking options for Fargate](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-networking.html)
- [AWS Fargate pricing](https://aws.amazon.com/fargate/pricing/)
- [Amazon ECR pricing](https://aws.amazon.com/ecr/pricing/)
- [Amazon VPC pricing](https://aws.amazon.com/vpc/pricing/)
- [Gateway endpoints for Amazon S3](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-endpoints-s3.html)
- [NAT instances](https://docs.aws.amazon.com/vpc/latest/userguide/VPC_NAT_Instance.html)
- [Working with log groups and log streams（保留期）](https://docs.aws.amazon.com/AmazonCloudWatch/latest/logs/Working-with-log-groups-and-streams.html)
- [AWS Regions（opt-in status）](https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html)
- AWS 區域服務表資料：`https://api.regional-table.region-services.aws.a2z.com/index.json`
- [Dagster OSS deployment architecture](https://dagster.io/docs/deployment/oss/oss-deployment-architecture)
- [Dagster daemon](https://dagster.io/docs/deployment/execution/dagster-daemon)
- [Dagster run launchers](https://dagster.io/docs/deployment/execution/run-launchers)
- [Running Dagster locally](https://dagster.io/docs/deployment/oss/deployment-options/running-dagster-locally)
