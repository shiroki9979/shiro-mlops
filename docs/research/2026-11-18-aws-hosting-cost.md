# 每月 10 美元以內的 AWS 運算託管選項

> - Created: 2026-11-18
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #125](https://github.com/shiroki9979/shiro-mlops/issues/125)、[GitHub #123](https://github.com/shiroki9979/shiro-mlops/issues/123)

本調查對應 [#125](https://github.com/shiroki9979/shiro-mlops/issues/125) 每月 10 美元以內的 AWS 運算託管選項（地圖 [#123](https://github.com/shiroki9979/shiro-mlops/issues/123)）。

結論先講：**App Runner 已於 2026-04-30 停止開放新客戶，尚未開立帳號的本專案無法使用。** ECS Fargate 只要 24/7 常駐，光是運算加公用 IPv4 就超過 10 美元，再加 ALB 或 NAT Gateway 更遠超預算。**Lambda 容器映像加 Function URL 是唯一穩態成本接近 0 美元、又能縮容至零的選項**，代價是冷啟動；前端用 S3 + CloudFront（OAC）在永久免費額度內也接近 0 美元。

## 查證方式與來源限制

- **價格**：全部取自 AWS 官方 [Price List Bulk API](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/index.json)（機器可讀的官方定價，查詢日期 2026-11-18；各服務檔案的 `publicationDate` 介於 2026-09-11 與 2026-11-18）。表中 SKU 的 usage type 與單價可在該 API 對應服務、區域的檔案重現，例如 `AWSAppRunner/current/ap-northeast-1/index.json`。
- **文件**：本研究環境的網路政策封鎖 `docs.aws.amazon.com` 與 `aws.amazon.com`，無法直接開啟官方文件頁面。文件類事實是以搜尋引擎索引中的官方頁面摘錄查證，下文以「（摘錄查證）」標示，連結仍指向官方頁面；決策前建議人工開啟頁面確認。
- **映像大小與記憶體**：於本機以 `uv.lock` 鎖定版本實際安裝並量測（見[映像大小與記憶體估算](#映像大小與記憶體估算)）。
- 所有連結的查詢日期皆為 **2026-11-18**。

## 前提與估算假設

- 限定 AWS、單一展示環境、低流量、AWS 預設網址、偶爾停機可接受、帳號尚未建立（見 #123）。
- 「穩態月費」指新帳號免費方案（抵用金）結束後、仍適用的**永久免費額度**（Always Free）之下的月費；1 個月以 730 小時計（Lightsail 以每月 744 小時封頂計價）。
- 流量假設：每月 1 萬次 API 呼叫、每次 0.3 秒；300 次冷啟動、每次 10 秒；前端與 API 合計傳出數 GB。即使放大到每月 10 萬次呼叫，結論不變（見 Lambda 一節）。
- **本調查不處理資料來源**：現行 API 只讀地端 TimescaleDB、模型由地端檔案系統載入（ADR-0006／0007），雲端 API 無法原樣搬上雲；資料與模型如何上雲屬 #124。本文的雲端 API 估算假設 API 改讀 S3 快照、不使用雲端資料庫。若改用 RDS 等受管資料庫，成本另計，且很可能單項就超出預算。

## 映像大小與記憶體估算

在 x86_64 Linux 上以 `uv export --frozen --no-dev --no-emit-workspace --package shiro-mlops`（與 `docker/Dockerfile.api` 相同）安裝 Python 3.11 正式相依，量測結果如下：

| 項目 | 現行全量相依（193 個套件） | 僅 serving 所需（fastapi、uvicorn、pydantic、pydantic-settings、lightgbm、pandas、numpy） |
| --- | --- | --- |
| `site-packages` 解壓後大小 | 約 1.3 GB | 約 243 MB |
| gzip 壓縮後（近似 ECR 儲存量） | 約 350 MB | 約 71 MB |
| 加上 `python:3.11-slim` 基底後的 ECR 儲存量（估） | 約 0.4 GB | 約 0.12 GB |
| `from shiro_mlops.service.api import app` 匯入時間（暖快取，4 vCPU 機器） | 約 4.4 秒（首次未編譯 `.pyc` 時 8.4 秒） | 約 0.5 秒（首次 1.8 秒） |
| 匯入後常駐記憶體（max RSS） | 約 310 MB | 約 105 MB |

觀察：

- 全量相依中最大的是 polars runtime（約 206 MB）、pyarrow（約 151 MB）、plotly、scipy、mlflow、dagster-webserver、feast、evidently 等；API 匯入路徑實際會載入 dagster、feast、pyarrow、sklearn、scipy。這些多半不是 serving 所需。
- `Dockerfile.api` 的 `uv pip install` 未加 `--compile-bytecode`（uv 預設不預先編譯）。在唯讀檔案系統（Lambda 映像只有 `/tmp` 可寫）上，每次冷啟動都得重新編譯 `.pyc`；本機量測首次匯入比暖快取慢約一倍。若走 Lambda，映像建置時應預先編譯位元組碼。
- 記憶體：全量映像加上模型與推論時的 pandas 資料，**0.5 GB 偏緊，建議至少 1 GB**；精簡 serving 映像則 0.5 GB 可能足夠（未實測推論尖峰）。
- LightGBM 4.7.0 在 PyPI 有 `manylinux_2_17_aarch64` wheel（[PyPI lightgbm](https://pypi.org/project/lightgbm/)），可建置 ARM64 映像以使用較便宜的 Graviton 價格。

## 各選項穩態月費估算

單位：美元／月，東京（`ap-northeast-1`）價格；台北差異見[區域比較](#區域比較東京與台北)。

| 選項 | 計費組成（估算） | 穩態月費 | 能否縮容至零 | 主要限制 |
| --- | --- | --- | --- | --- |
| **A. Lambda 容器映像 + Function URL**（+ CloudFront OAC） | 運算 1.2 萬 GB-秒（2 GB 記憶體）與 1 萬次請求皆在永久免費額度內 → 0；ECR 保留 3 版全量映像約 1.2 GB × 0.10 = 0.12；CloudWatch Logs 少量 | **約 0.1–0.5** | 是（閒置不計費） | 冷啟動數秒至十餘秒；Init 階段 10 秒上限；同步回應 6 MB；POST 經 OAC 需帶 body 雜湊 |
| A'. Lambda 容器映像 + API Gateway HTTP API | 同 A，另加 HTTP API 1.29／百萬次 → 1 萬次約 0.01 | **約 0.1–0.5** | 是 | HTTP API 整合逾時 30 秒（未在本次查證）；舊制 12 個月 API Gateway 免費額度不適用新帳號 |
| A+. A 加 SnapStart（需 Python 3.12+ 與 AWS 基底映像） | 快取 0.0000015046／GB-秒：2 GB 全月約 7.91、1 GB 約 3.95；另計還原費 0.00014／GB | 約 4–8.5 | 是 | 台北不支援 SnapStart；須升級 Python 至 3.12；吃掉大半預算 |
| B. App Runner（0.25 vCPU / 1 GB，最少 1 個佈建執行個體） | 閒置記憶體 0.00885／GB-時 × 730 = 6.46；每月 20 個活躍小時的 vCPU 約 0.40 | 約 6.9（0.5 GB 約 3.6） | **否**（最少 1 個佈建執行個體，僅閒置時免 vCPU 費） | **2026-04-30 起不開放新客戶**；台北無此服務 |
| C1. ECS Fargate，公用子網路 + 公用 IP、無 ALB、無 NAT（ARM 0.25 vCPU / 0.5 GB，24/7） | 運算 9.00 + 公用 IPv4 0.005／時 × 730 = 3.65 | **約 12.7** | 可手動或排程把 desired count 設 0，但無請求觸發的自動喚醒 | 任務重啟後公用 IP 改變，CloudFront 原點需跟著更新；與 HTTPS 前端整合脆弱 |
| C2. 同 C1，但 x86 0.25 vCPU / 1 GB | 運算 13.26 + IPv4 3.65 | 約 16.9 | 同上 | 同上 |
| C3. Fargate + ALB（含 ECS Express Mode） | C1 + ALB 0.0243／時 × 730 = 17.74 + LCU（0.008／LCU-時） | 約 31 以上 | 否（ALB 常駐計費） | Express Mode 本身不另收費，但會建立 ALB |
| C4. Fargate 私有子網路 + NAT Gateway | C1 + NAT 0.062／時 × 730 = 45.26 + 處理費 0.062／GB | 約 58 以上 | 否 | 遠超預算 |
| 參考：純靜態（不跑雲端 API，#124 做法 1） | S3 儲存數 MB + CloudFront 永久免費額度 | **約 0–0.1** | 不適用 | 無隨需推論 |

### 預算外的其他 AWS 選項（票面未要求，供參考）

| 選項 | 穩態月費（東京） | 備註 |
| --- | --- | --- |
| Lightsail 容器服務 Nano（0.25 vCPU / 0.5 GB） | 0.0094086／時 × 744 = 約 7.00 | 有 HTTPS 預設網址；0.5 GB 對全量映像不足；台北無 Lightsail |
| Lightsail 容器服務 Micro（0.25 vCPU / 1 GB） | 0.0134409／時 × 744 = 約 10.00 | 單項即達預算上限 |
| EC2 t4g.micro + 公用 IPv4 + 8 GB gp3 | 7.88 + 3.65 + 0.77 = 約 12.30（台北約 11.42） | 超出預算，且需自管 OS 與 TLS |

上表價格來源：[Price List API](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/index.json) 的 `AmazonLightsail`、`AmazonEC2` 檔案（查詢日期 2026-11-18）。

## App Runner

- **不再開放新客戶**：官方「AWS App Runner availability change」頁面說明 App Runner 自 **2026-04-30** 起不再開放新客戶；既有客戶可照常使用（含建立新服務），AWS 持續投入安全性與可用性但不規劃新功能，並建議遷移至 **Amazon ECS Express Mode**（[官方頁面（日文版 URL）](https://docs.aws.amazon.com/ja_jp/apprunner/latest/dg/apprunner-availability-change.html)，摘錄查證）。搜尋結果未見既有服務的終止日期。本專案帳號尚未建立，屬新客戶，**實務上已無法選用**。現行 Terraform 的 `apprunner_instance_role` 與 ADR-0001 的「App Runner / ECS Fargate」描述均需在新 ADR 中重新檢視。
- **能否縮容至零**：不能。閒置時縮回「佈建執行個體」（預設 1 個），只收記憶體費、不收 vCPU 費；可手動暫停服務（[App Runner 定價](https://aws.amazon.com/apprunner/pricing/)，摘錄查證）。
- **東京單價**：佈建記憶體與活躍記憶體皆 0.00885／GB-時、活躍 vCPU 0.0809／vCPU-時、自動部署 1／pipeline、建置 0.005／分鐘（Price List `AWSAppRunner`，`publicationDate` 2026-09-11）。
- **區域**：Price List 的 App Runner 區域索引有 `ap-northeast-1`，**沒有 `ap-east-2`**。
- **CloudFront 路由**：理論上可把 `*.awsapprunner.com` 設為自訂原點（不轉送檢視者的 `Host` 標頭）；因無法新開通，未進一步查證。

## Lambda 容器映像

- **映像大小上限**：容器映像程式碼套件上限 10 GB（所有層解壓後合計），映像存放於 ECR（[Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)，摘錄查證）。本專案全量映像約 1.4 GB 解壓後，遠低於上限。
- **逾時與酬載**：最長 900 秒；同步呼叫請求與回應各 6 MB（同上，摘錄查證；Function URL 為同步呼叫，6 MB 為推論，未見明文）。
- **Init 階段 10 秒上限**：Init（啟動擴充、引導 runtime、執行靜態程式碼）超過 10 秒時，Lambda 會在首次呼叫時以函式逾時重新執行 Init（[執行環境生命週期](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html)，摘錄查證）。全量映像在本機暖快取下匯入就需約 4.4 秒、未編譯 `.pyc` 時 8.4 秒；Lambda 的 CPU 份額與記憶體成正比，1 GB 以下會更慢，**全量映像有逼近 10 秒的風險**。對策依效益排序：精簡 serving 相依（匯入降至約 0.5 秒）、建置時預先編譯 `.pyc`、記憶體設 1.5–2 GB 以取得較多 CPU（仍在永久免費額度內）。
- **冷啟動時間**：官方未給容器映像冷啟動的固定數字；本研究未在 AWS 實測。依上述匯入時間推估，全量映像冷啟動約 5–15 秒、精簡映像約 1–3 秒（推估，需上線後以 `INIT_REPORT` 實測）。對「偶爾停機可接受」的展示站，首次載入等數秒通常可接受；前端應顯示載入狀態。
- **SnapStart**：AWS 已支援容器映像函式使用 SnapStart（[What's New：SnapStart for container images](https://aws.amazon.com/about-aws/whats-new/2026/07/aws-lambda-snapstart-container/)，摘錄查證），但限 Python 3.12 以上與 AWS 基底映像；**台北不支援 SnapStart**（[SnapStart 文件](https://docs.aws.amazon.com/lambda/latest/dg/snapstart.html)，摘錄查證）。東京快取費 0.0000015046／GB-秒（Price List `APN1-Lambda-SnapStart-Cached-GB-S`），2 GB 全月約 7.91 美元，不划算。
- **Lambda Web Functions**：2026-10 推出的原生 HTTP 函式型態目前**只支援 Node.js**（[What's New 2026-10](https://aws.amazon.com/about-aws/whats-new/2026/10/aws-lambda-web-functions/)，摘錄查證；[Lambda Web Adapter README](https://github.com/awslabs/aws-lambda-web-adapter/blob/main/README.md) 亦建議其他 runtime 與容器映像繼續用 Web Adapter），不適用 FastAPI。
- **轉接器**：
  - [AWS Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter)（README 標示 1.1.0）：Dockerfile 加一行 `COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 /lambda-adapter /opt/extensions/lambda-adapter`，程式不必改；支援 Function URL、API Gateway REST／HTTP API、ALB、回應串流、SnapStart，並以 `AWS_LWA_READINESS_CHECK_PATH` 設定就緒檢查路徑。同一映像也可在地端或 Fargate 執行，與現行 `uvicorn` 啟動方式最相容。
  - [Mangum](https://pypi.org/project/mangum/)（PyPI 最新 0.22.0，2026-08-22 發布）：ASGI → Lambda 事件轉接，需在程式加入 handler 進入點。
- **Function URL 與 API Gateway**：Function URL 免費；API Gateway HTTP API 東京 1.29／百萬次、台北 1.161／百萬次（Price List `ApiGatewayHttpRequest`），低流量下差額不到 0.1 美元。差別主要在功能：API Gateway 可做節流（throttling）與自訂授權，Function URL 搭配 CloudFront 時可交給 WAF 處理速率限制。
- **計價**：東京 0.0000166667／GB-秒、0.20／百萬次；台北 0.000015／GB-秒、0.18／百萬次。永久免費額度每月 100 萬次請求與 40 萬 GB-秒（Price List `Global-Request`、`Global-Lambda-GB-Second`）。假設情境用 1.2 萬 GB-秒；即使每月 10 萬次呼叫、1,000 次冷啟動也只有約 8 萬 GB-秒，仍在免費額度內（若不計免費額度，東京約 1.33 美元）。
- **網路**：Lambda 不放進 VPC 即可直接讀 S3，不需要 NAT Gateway。

## ECS Fargate

- **東京單價**：x86 0.05056／vCPU-時、0.00553／GB-時；ARM 0.04045／vCPU-時、0.00442／GB-時。台北 x86 0.045504／0.004977、ARM 0.036405／0.003978（Price List `AmazonECS`）。
- **公用 IPv4**：每個使用中的公用 IPv4 位址 0.005／時，約 3.65／月，東京與台北相同（Price List `AmazonVPC` `PublicIPv4:InUseAddress`）。
- **只用公用 IP（無 ALB、無 NAT）**：任務放公用子網路並啟用 `assignPublicIp`，經 Internet Gateway 直接拉 ECR 映像與存取 S3，不需 NAT。最便宜的 ARM 0.25 vCPU / 0.5 GB 24/7 仍約 12.7／月（台北約 11.7），**單項已超過 10 美元**。另有實務問題：任務重啟後公用 IP 改變；CloudFront 原點必須是網域名稱，需自動化更新原點（或改用 EC2 公用 DNS 名稱），HTTPS 前端也不能直接呼叫 HTTP 的 IP 位址（混合內容會被瀏覽器封鎖）。
- **ALB**：東京 0.0243／時（約 17.74／月）+ 0.008／LCU-時；台北 0.0219／時（約 15.99／月）（Price List `AWSELB`）。**單項即超出預算**。
- **NAT Gateway**：東京 0.062／時（約 45.26／月）+ 0.062／GB；台北 0.0558／時（約 40.73／月）（Price List `AmazonEC2` `NatGateway-Hours`）。**遠超預算**，必須避免私有子網路設計。
- **ECS Express Mode**：AWS 建議用來取代 App Runner；Express Mode 本身不另收費，但依底層資源計費（含 Fargate 與 ALB），ALB 可由最多 25 個 Express Mode 服務共用（[ECS Express Mode 文件](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-overview.html)、[What's New 2025-11](https://aws.amazon.com/about-aws/whats-new/2025/11/announcing-amazon-ecs-express-mode)，摘錄查證）。單一服務時 ALB 費用無法攤提，**不適合 10 美元預算**。
- **Fargate Spot**：官方稱最高可比隨需價格便宜 70%，但會被回收中斷（[ECS 定價](https://aws.amazon.com/ecs/pricing/)，摘錄查證）。Spot 價格不在 Price List API 中，本研究無法取得東京實價；即使打三折，加上公用 IPv4 仍約 6–7 美元，又有中斷與 IP 變動問題。
- **排程縮容**：可用排程把 desired count 在夜間設為 0，例如每天只開 12 小時可讓運算費減半，但沒有「有請求才喚醒」的機制，與 Lambda 的縮容至零性質不同。

## 靜態前端：S3 + CloudFront（OAC）

- **CloudFront 計價**（隨用隨付）：永久免費額度每月 1 TB 傳出與 1,000 萬次 HTTP/HTTPS 請求；超過後日本區 0.114／GB（前 10 TB）、HTTPS 0.012／萬次（Price List `AmazonCloudFront` `Global-DataTransfer-Out-Bytes`、`Global-Requests-Tier1`、`JP-*`，`publicationDate` 2026-10-19）。展示站流量遠低於免費額度，**約 0 美元**。
- **S3**：東京 Standard 0.025／GB-月、GET 0.00037／千次；台北 0.0225／GB-月、GET 0.000333／千次（Price List `AmazonS3`）。React 建置產物數 MB 的儲存費不到 0.01 美元。
- **從 AWS 原點到 CloudFront 的傳輸免費**：東京與台北的 `CloudFront-Out-Bytes` 皆為 0.00／GB（Price List `AWSDataTransfer`）。
- **CloudFront 統一費率方案**：有 Free（0 美元，含 100 萬次請求、100 GB）、Pro（15 美元）等方案，Free 方案含 WAF 與 DDoS 防護，每帳號最多 3 個 Free 方案，超量不收費；但**免費帳號方案（Free account plan）不能使用**，且統一費率方案不支援 Lambda@Edge（[Flat-rate plans 文件](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/flat-rate-pricing-plan.html)、[Pricing Plan Manager](https://docs.aws.amazon.com/PricingPlanManager/latest/UserGuide/plans.html)，摘錄查證）。升級付費帳號方案後，若 #127 決定公開隨需推論，可用 Free 方案取得 WAF 速率限制而不增加月費（需人工確認 Free 方案的 WAF 規則數與原點類型限制）。
- **以路徑 `/api/*` 分派到後端**：

  | 後端 | 可行性 | 注意事項 |
  | --- | --- | --- |
  | Lambda Function URL | 可行，且支援 OAC（`AuthType=AWS_IAM`，CloudFront 以 SigV4 簽署） | 經 OAC 的 PUT／POST 必須由用戶端計算 body 的 SHA256 並放入 `x-amz-content-sha256` 標頭，Lambda 不接受未簽署酬載（[限制 Lambda Function URL 原點存取](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-restricting-access-to-lambda.html)，摘錄查證）。自家前端可用 Web Crypto 計算；GET 不受影響。 |
  | API Gateway HTTP API | 可行（自訂原點） | 無 OAC，通常以 CloudFront 加入秘密標頭、後端驗證的方式避免繞過 CloudFront。 |
  | App Runner | 技術上可行（自訂原點） | 新客戶無法開通。 |
  | Fargate 公用 IP | 可行但脆弱 | 原點須是網域名稱，IP 變動需自動更新原點；原點多為 HTTP。 |
  | ALB | 可行（自訂原點或 VPC origin） | ALB 本身即超出預算。 |

## 區域比較：東京與台北

| 服務 | 東京 `ap-northeast-1` | 台北 `ap-east-2` | 價差（台北相對東京） |
| --- | --- | --- | --- |
| App Runner | 有（但不開放新客戶） | **無** | 不適用 |
| Lambda | 有；0.0000166667／GB-秒、0.20／百萬次 | 有；0.000015／GB-秒、0.18／百萬次 | 約 −10% |
| Lambda SnapStart | 有 | **無** | 不適用 |
| Lambda Web Functions | 二手來源列為首發區域（僅 Node.js） | 未見於首發區域（二手來源） | 不適用 |
| Fargate | 有；x86 0.05056 / 0.00553 | 有；x86 0.045504 / 0.004977 | 約 −10% |
| ALB | 0.0243／時 | 0.0219／時 | 約 −10% |
| NAT Gateway | 0.062／時 | 0.0558／時 | 約 −10% |
| 公用 IPv4 | 0.005／時 | 0.005／時 | 相同 |
| ECR | 0.10／GB-月 | 0.10／GB-月 | 相同 |
| API Gateway HTTP API | 1.29／百萬次 | 1.161／百萬次 | 約 −10% |
| S3 Standard | 0.025／GB-月 | 0.0225／GB-月 | −10% |
| 傳出至網際網路 | 0.114／GB（前 10 TB） | 0.1083／GB（前 10 TB） | 約 −5% |
| CloudWatch Logs 擷取 | 0.76／GB | 0.50／GB | 約 −34% |
| Lightsail | 有 | **無** | 不適用 |
| CloudFront | 全球服務 | 全球服務 | 不適用 |

區域可用性依據：Price List 各服務的 `region_index.json` 是否列出該區域（App Runner、Lightsail 無 `ap-east-2`）；SnapStart 與 Web Functions 依前述官方頁面摘錄。ECS Express Mode 官方宣布「所有 AWS 區域」可用（摘錄查證）。

對 Lambda 方案而言，兩區用量都在永久免費額度內，**價差實際上是 0**；選區應看功能（SnapStart 只在東京）、與既有 Terraform 預設值（`infra/terraform/variables.tf` 的 `aws_region` 預設為 `ap-northeast-1`）及 S3 資料桶同區（避免跨區傳輸費）。前端經 CloudFront 從台灣邊緣節點提供，區域差異只影響 API 延遲（本研究未量測）。

## 新帳號免費方案

- **適用對象**：2025-07-15 之後建立的新帳號；之前的帳號仍適用舊制 12 個月免費方案（[AWS Free Tier 文件](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier.html)，摘錄查證）。
- **抵用金**：註冊即得 100 美元，完成指定活動可再得最多 100 美元；抵用金自建立帳號起 **12 個月**到期（同上；[Free Tier FAQs](https://aws.amazon.com/free/free-tier-faqs/)，摘錄查證）。
- **兩種帳號方案**（[Choosing an AWS Free Tier plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)，摘錄查證）：
  - **Free account plan**：**6 個月或抵用金用完**（先到者）即結束；期間不會產生費用；部分會快速耗盡抵用金的服務與硬體購買不可用；結束後保留內容 90 天，未升級即永久刪除帳號與所有資源。加入 AWS Organizations、建立 Control Tower landing zone 等動作會自動升級，且抵用金立即失效。**也不能使用 CloudFront 統一費率方案**。
  - **Paid account plan**：隨用隨付，剩餘抵用金自動折抵帳單直到 12 個月期滿。
- **Free plan 可用服務清單**：官方頁面為 [Supported AWS services for Sign up for AWS (new)](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html)。摘錄可確認 Lambda 在免費方案可用；**ECS／Fargate、ECR、CloudFront、Lightsail 是否在 Free plan 清單內，本研究無法從摘錄確認**，開帳號前應人工核對。
- **永久免費額度（兩種方案皆適用）**：Lambda 每月 100 萬次請求與 40 萬 GB-秒；CloudFront 每月 1 TB 與 1,000 萬次請求；傳出至網際網路每月 100 GB（全球合計）（Price List `Global-*` 免費額度 SKU）。ECR 私有儲存 500 MB／月屬「新客戶一年」優惠，非永久（[ECR 定價](https://aws.amazon.com/ecr/pricing/)，摘錄查證）；新制下是否仍提供此一年額度未能確認，本文估算一律按 0.10／GB-月計。
- **期滿後穩態**：Lambda + CloudFront 方案主要靠永久免費額度，期滿後約 0.1–0.5 美元／月；Fargate 類方案期滿後即為上表的 12.7 美元以上。換言之，**抵用金只能延後 Fargate 超支，不能讓它符合預算**。

## ECR 儲存與資料傳出量級

- **ECR 儲存**：東京與台北皆 0.10／GB-月（Price List `AmazonECR` `TimedStorage-ByteHrs`）。全量映像約 0.4 GB → 每版約 0.04 美元／月；以生命週期規則保留 3 版約 0.12 美元。精簡 serving 映像約 0.12 GB，3 版約 0.04 美元。現行 Terraform 另有 `shiro-mlops-dagster` ECR 儲存庫，若推送 Dagster 映像也會計入。
- **ECR 傳輸**：同區域內 Lambda／Fargate 拉映像不收傳輸費（AWS 一般規則，本次未在 Price List 逐項核對）；跨區拉取會計費，故 ECR、運算、S3 應放同區。
- **資料傳出**：
  - 經 CloudFront：每月前 1 TB 免費，展示站約 0 美元；超過後日本區 0.114／GB。
  - 不經 CloudFront 直接從區域傳出：每月全球前 100 GB 免費，之後東京 0.114／GB、台北 0.1083／GB。
  - 量級感：每月 1,000 次頁面瀏覽 × 2 MB 約 2 GB，即使完全付費也只有約 0.23 美元。

## 建議（研究者建議，非決策）

以下僅為研究者依查證結果提出的建議，**最終決策屬 #127 grilling 票與後續 ADR**。

1. **若 #127 決定雲端需要 FastAPI**：研究者建議採「**S3 + CloudFront（OAC）前端，`/api/*` 路由到 Lambda 容器映像 Function URL（OAC），映像內用 Lambda Web Adapter**」，區域用東京（與現行 Terraform 預設一致，保留 SnapStart 選項）。穩態約 0.1–0.5 美元／月，是唯一能在 10 美元內同時做到縮容至零、免 ALB／NAT 的選項。
2. **配套**：拆出精簡的 serving 相依或映像（目前 API 匯入路徑會載入 dagster、feast 等，冷啟動有逼近 Init 10 秒上限的風險）；映像建置時預先編譯 `.pyc`；記憶體先設 1.5–2 GB；若需 POST `/predict`，前端須送 `x-amz-content-sha256`。
3. **不建議** App Runner（新客戶無法開通）、Fargate + ALB／NAT（單項即超預算）、Express Mode（含 ALB）。Fargate 只用公用 IP 的方案在預算與穩定性上都勉強，除非有 Lambda 無法滿足的需求（例如冷啟動完全不可接受）。
4. **若 #124／#127 選擇只公開預先算好的預報**：完全不需要雲端運算，S3 + CloudFront 即可，穩態約 0 美元；此時 Lambda 方案仍可作為日後加上隨需推論的擴充路徑。
5. **開帳號時**：若要用 CloudFront 統一費率 Free 方案（含 WAF），須選 Paid account plan 或日後升級；開帳號前人工核對 Free plan 可用服務清單，並設定 AWS Budgets 警示（屬 #123「成本護欄」，本研究未查其計價）。

## 未解問題

- 全量映像在 Lambda 上的實際冷啟動時間與 Init 是否超過 10 秒，需在帳號建立後以 `INIT_REPORT` 實測。
- Free account plan 是否允許 ECS／Fargate、ECR、CloudFront、Lightsail，需人工開啟官方清單確認。
- CloudFront Free 統一費率方案對原點類型（Lambda Function URL）與 WAF 規則數的限制，摘錄未涵蓋。
- Fargate Spot 在東京／台北的實際價格與 ARM64 支援，Price List API 未提供。
- 新制帳號是否仍享 ECR 私有儲存 500 MB 一年優惠。
