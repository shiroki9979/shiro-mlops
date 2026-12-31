# 雲端抓取的資源

> - Created: 2026-12-31
> - Last Updated: 2026-12-31
> - Related: [ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md)、[GitHub #590](https://github.com/shiroki9979/shiro-mlops/issues/590)

依 [ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md) §2.2、§2.3 與 §2.8，外部資料由雲端的 Lambda 依排程抓取，原始回應寫進只寫一次的 S3 bucket。本文件記錄 Terraform 資料層（`infra/terraform/data/`）裡抓取用的資源與它們的保護；抓取程式本身、來源清單、物件 key 與中繼資料見[資料契約 §7](data-contracts.md#7-外部資料原始回應shiro_mlopsraw_responses)，資料層的分層、名稱的契約與 CI 角色的 Deny 見 [Terraform state 與部署權責](terraform-state-and-deployment.md)。套用、金鑰的寫入與更換、緊急修正與清理寫錯的物件見[如何部署 AWS 基礎設施 §9](../how-to/deploy-aws-infrastructure.md#9-套用資料層)。

**切換前現行擷取不變**：套用資料層後雲端開始抓取並寫進 bucket，沒有設定 `RAW_RESPONSES_S3_BUCKET` 的地端 stack 仍依 [Dagster 排程](dagster-schedules.md) 自行抓取入庫，兩者互不影響。設定後改由匯入把 bucket 裡的物件寫進地端資料庫：讀擷取資料的操作與凍結資料的指令在開頭匯入，也可以手動執行，見[資料契約 §9](data-contracts.md#9-原始回應的匯入shiro_mlopsraw_import)。

## 1. 資源清單

| 資源 | 名稱 | 說明 |
| :--- | :--- | :--- |
| 原始回應 bucket | `shiro-mlops-data-raw-responses-<帳號 ID>`（輸出 `raw_responses_bucket_name`） | 第 2 節 |
| Lambda | `shiro-mlops-data-fetch`（輸出 `fetch_function_name`） | 第 3 節 |
| log group | `/aws/lambda/shiro-mlops-data-fetch`（輸出 `fetch_log_group_name`） | 第 6 節 |
| 排程 | `shiro-mlops-data-fetch-<來源識別碼>`，每個來源一個 | 第 4 節 |
| Lambda 的角色與 inline policy | `shiro-mlops-data-fetch` | 第 7 節 |
| 排程的角色與 inline policy | `shiro-mlops-data-fetch-scheduler` | 第 7 節 |
| 資料層使用者的 inline policy | `shiro-mlops-data-onprem-read-raw-responses` | 第 7 節 |
| 氣象署金鑰 | SSM 參數 `/shiro-mlops/data/cwa-api-key` | 不由 Terraform 建立，第 5 節 |

帳號 ID 由目前憑證的身分（`aws_caller_identity`）推得，不寫進 repo。所有名稱都符合[名稱的契約](terraform-state-and-deployment.md#名稱的契約)，bootstrap 層的 Deny 依此保護它們。資料層沒有變數，output 都不是機密。

## 2. 原始回應 bucket

- **設定**：public access block 四項全開；開啟 versioning；以 SSE-S3（`AES256`）預設加密。沒有任何 lifecycle 規則，物件與舊版本永不過期，也不轉移儲存類別。
- **`prevent_destroy`**：任何會刪除或替換 bucket 的 plan 都失敗；拆除前要先改 `.tf`（[部署指南 §10](../how-to/deploy-aws-infrastructure.md#拆除資料層)）。`force_destroy` 不設，維持預設的 `false`。
- **bucket policy 只有 Deny**，`Principal` 為 `*`，對所有身分生效，包括管理員：

  | Sid | 動作 | 條件 | 效果 |
  | :--- | :--- | :--- | :--- |
  | `DenyWritesWithoutIfNoneMatch` | `s3:PutObject`（`<bucket>/*`） | `Null`：`s3:if-none-match` 為 `true`，即請求不帶 `If-None-Match` | 每次建立物件都必須是帶 `If-None-Match: *` 的單次寫入，既有的 key 不會被覆寫 |
  | `DenyObjectDeletion` | `s3:DeleteObject`、`s3:DeleteObjectVersion`（`<bucket>/*`） | 無 | 物件與物件版本都刪不掉 |

- **不放行分段上傳**：不加 `s3:ObjectCreationOperation` 的例外。`UploadPart` 也是 `s3:PutObject`，而且不帶 `If-None-Match`，因此被拒絕，分段上傳無法完成。抓取程式只做單次 `PutObject`（[資料契約 §7.5](data-contracts.md#75-寫入目的地)），回應的大小遠低於單次上傳的上限。
- **權限來自身分**：policy 沒有 Allow；誰能寫入、誰能讀取由第 7 節各身分的 policy 決定。
- **刻意保留的餘地**：bucket policy 本身沒有被 Deny 保護，管理員清理寫錯的物件時，先手動移除 `DenyObjectDeletion`，清理後以套用資料層還原（[部署指南 §9](../how-to/deploy-aws-infrastructure.md#清理寫錯的物件)）。CI 的角色改不動它（bootstrap 層的 `DenyDataBucketChanges`）。

## 3. Lambda

| 項目 | 值 |
| :--- | :--- |
| runtime | `python3.13`，架構 `arm64` |
| 記憶體 | 256 MB |
| 網路 | 不接 VPC |
| 並行 | 不設保留並行數 |
| handler | `shiro_mlops.raw_responses.lambda_handler.handler`（[資料契約 §7.6](data-contracts.md#76-進入點)） |
| timeout | 由來源清單算出，見下方 |
| 非同步重送 | 設定為最多 2 次，事件最多保留 600 秒（10 分鐘）；氣象署來源重試用盡時只輪得到 1 次（第 4 節「兩層重試」）。不設 DLQ 與失敗目的地 |

- **環境變數**：只有名稱與版本，不含機密的值。

  | 變數 | 值 |
  | :--- | :--- |
  | `RAW_RESPONSES_BUCKET` | 原始回應 bucket 的名稱 |
  | `CWA_API_KEY_PARAMETER` | `/shiro-mlops/data/cwa-api-key` |
  | `CODE_VERSION` | zip 的 SHA-256（64 位小寫十六進位），寫進物件中繼資料的 `code-version` |

- **zip**：Terraform 以 `hashicorp/archive` 的 `archive_file` 在 plan 時直接從 `src/` 組成，寫到不進版控的 `infra/terraform/data/build/fetch.zip`；沒有建置步驟，不含第三方套件，執行時用 runtime 內建的 boto3。內容只有 `shiro_mlops/__init__.py`，以及 `shiro_mlops/raw_responses/` 這一層的 `*.py` 與 `sources.json`；bytecode、測試與其他子套件都不在其中。
- **zip 的雜湊可重現**：`src/` 下不屬於上述清單的檔案（包括 `__pycache__`）都列為排除，每個項目的權限固定為 `0644`，時間戳記由 provider 固定。同一個 commit 在不同 umask、有無 `__pycache__` 下產生相同的雜湊，CI 在 Ubuntu 上 plan 的雜湊因此等於人在本機套用的雜湊；不一致時 release PR 的資料層 plan 會一直顯示更新而失敗（[Terraform state 與部署權責 §6](terraform-state-and-deployment.md#6-pr-plan)）。
- **timeout**：對每個來源算出最壞情況，取最大值再加 30 秒：

  ```text
  最壞情況 = sum(retry_wait_seconds)
           + (len(retry_wait_seconds) + 1) × (request_timeout_seconds + download_timeout_seconds 或 0)
  ```

  鄉鎮預報的一次嘗試含 file API 與下載兩段，因此兩個逾時相加。目前的值以 `terraform plan` 中 `aws_lambda_function.fetch` 的 `timeout` 為準，算式在 `infra/terraform/data/fetch.tf` 的 `fetch_worst_case_seconds`。30 秒的餘裕涵蓋逾時沒有限制的部分：urllib 的逾時作用於每一次阻塞的 socket 操作，而非整個請求，另有 S3 寫入與冷啟動。結果超過 Lambda 的上限 900 秒時 plan 失敗，要先縮短該來源的重試或逾時。
- **冷啟動的 log**：載入 handler 模組時記一行 runtime 的 boto3 與 botocore 版本。只寫一次的寫入需要 botocore 1.35 以上。

## 4. 排程

- **由來源清單產生**：Terraform 以 `jsondecode(file())` 讀 `src/shiro_mlops/raw_responses/sources.json`，每個來源一個 EventBridge Scheduler 排程，位於 `default` 排程群組。清單增減來源時排程跟著增減，不必改 HCL；排程、重試與逾時都只定義在這份清單。
- **表示式**：`cron(<cron_minute> * * * ? *)`，時區為 `UTC`，不設彈性時間窗（`OFF`）。分鐘欄位在 UTC 與台灣時間代表相同的時刻；各來源的分鐘欄位見[資料契約 §7.1](data-contracts.md#71-來源清單-srcshiro_mlopsraw_responsessourcesjson)。
- **事件**：`{"source": "<來源識別碼>"}`，以非同步方式呼叫 Lambda。

### 兩層重試

| 層 | 涵蓋 | 設定 |
| :--- | :--- | :--- |
| 抓取程式 | 一次執行內的 HTTP 失敗與格式不符 | 依來源清單的 `retry_wait_seconds`（[資料契約 §7.4](data-contracts.md#74-成功條件與格式檢查)） |
| Lambda 的非同步重送 | 執行以例外結束：重試用盡或寫入失敗 | 最多 2 次，事件最多保留 10 分鐘；實際輪得到幾次見下方 |
| Scheduler | 呼叫 Lambda 本身失敗，例如被節流 | 最多 3 次，事件最多保留 10 分鐘 |

Lambda 在第一次重送前等 1 分鐘，第二次重送前等 2 分鐘；事件滿 10 分鐘就丟棄，不再重送。第二次重送因此不是每次都輪得到：

- **氣象署來源重試用盡**：一次執行光是等待就要 30 + 60 + 120 = 210 秒，第二次重送最早在事件滿 600 秒時才輪到，事件已經逾期。每次嘗試都在等待後失敗時只重送 1 次，合計 8 次嘗試。
- **台電來源重試用盡**：一次執行等待 10 + 20 + 40 = 70 秒，兩次重送都輪得到，合計 12 次嘗試。
- **立刻失敗的執行**：例如設定錯誤，不論來源，兩次重送都輪得到。

事件丟棄後由下一次排程重新抓取：台電來源每 10 分鐘一次，下一個時段也已開始；氣象署來源每小時一次。不設 DLQ，失敗的通知屬於之後的票（[ADR-0021 §2.9](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#29-失敗時主動通知)）。

## 5. 金鑰

- **參數**：`/shiro-mlops/data/cwa-api-key`，SecureString，使用預設的 `aws/ssm` 金鑰，由人以 AWS CLI 寫入與更換（[部署指南 §9](../how-to/deploy-aws-infrastructure.md#寫入與更換氣象署金鑰)）。
- **Terraform 只引用名稱**：以名稱組出參數的 ARN 授權給 Lambda，不建立參數，也沒有讀它的 data source，值不進 plan 也不進 state。CI 的角色讀不到它的值（bootstrap 層的 `DenyDataParameterValues`）。
- **每次執行時讀取**：Lambda 只在氣象署來源的執行中以 `GetParameter`（`WithDecryption`）讀取，不快取；更換後下一次執行就用新值，不必重新部署。

## 6. log

- **log group**：`/aws/lambda/shiro-mlops-data-fetch`，由 Terraform 建立，保留 30 天。Lambda 的角色因此不需要建立 log group 的權限。
- **內容限制**：每次嘗試一行，只記 HTTP 狀態或例外的型別名稱；不含金鑰、帶金鑰的 URL、轉址後的 URL 或回應內容（[資料契約 §7.4](data-contracts.md#74-成功條件與格式檢查)）。
- **誰讀得到**：CI 的角色讀不到 log 事件（bootstrap 層的 `DenyDataLambdaLogEvents`），也讀不到任何 Logs Insights 查詢的結果（`DenyLogQueryResults`），包括管理員查這個 log group 留下的；管理員以短期憑證讀取。

## 7. 角色與權限

- **Lambda 的角色** `shiro-mlops-data-fetch`：只信任 `lambda.amazonaws.com`，沒有託管 policy。inline policy 只有：

  | Sid | 動作 | 範圍 |
  | :--- | :--- | :--- |
  | `WriteRawResponses` | `s3:PutObject` | 原始回應 bucket 的物件 |
  | `ReadCwaApiKey` | `ssm:GetParameter` | `/shiro-mlops/data/cwa-api-key` 這一個參數 |
  | `WriteOwnLogs` | `logs:CreateLogStream`、`logs:PutLogEvents` | 自己的 log group 的 log stream |

  不能列出、讀取或刪除物件。沒有 KMS 的 statement：AWS 文件載明 `aws/ssm` 這類 AWS 託管金鑰不能另設存取政策，解密是否成功由營運驗收確認。
- **排程的角色** `shiro-mlops-data-fetch-scheduler`：只信任 `scheduler.amazonaws.com`，且以 `aws:SourceAccount` 限定本帳號的排程；inline policy 只能對這一個 function `lambda:InvokeFunction`。Scheduler 以角色呼叫，function 不需要另加 resource-based permission。
- **資料層使用者** `shiro-mlops-data-onprem`：讀取原始回應的 inline policy 只能 `s3:ListBucket` 原始回應 bucket 與 `s3:GetObject` 它的物件，沒有寫入權限。其他用途各自加上自己的 policy。

## 8. 驗證

`make infra-check` 對資料層執行 `terraform test`（`infra/terraform/data/tests/`），以 mock 的 AWS provider plan，archive provider 照實組出 zip。斷言的項目：

- bucket 的名稱、不公開、versioning 與加密；bucket policy 只有兩項 Deny，沒有分段上傳的例外，沒有任何 Allow。
- Lambda 的 runtime、架構、記憶體、VPC、保留並行數、環境變數與非同步重送；交給 archive provider 的檔案只有第 3 節所列，權限為 `0644`。
- timeout 不小於由來源清單算出的最壞情況加 30 秒，且不超過 900 秒。
- 排程的數量與識別碼等於來源清單，表示式由清單導出、以 UTC 表示、沒有彈性時間窗，Scheduler 的重試為 10 分鐘與 3 次。
- 各角色與資料層使用者的權限如第 7 節；log group 保留 30 天；名稱符合名稱的契約；output 的值。

Terraform 測試看不到 zip 裡實際寫了什麼，`make infra-check` 因此在 `terraform test` 之後以 `scripts/check_fetch_zip.py` 讀取它組出的 `build/fetch.zip`：項目恰為第 3 節的檔案，沒有 bytecode、測試、其他子套件或目錄項目；每個項目都是權限 `0644` 的一般檔案，內容與 `src/` 的檔案相同。

Terraform 測試也無法列出設定中的資源，也讀不到 `lifecycle`，下列項目由 `tests/unit/test_terraform_data_layer.py` 讀取 `.tf` 檔確認：資料層的資源清單（因此原始回應 bucket 沒有 lifecycle 規則，整層沒有託管 policy 與 access key）、bucket 的 `prevent_destroy`，以及沒有任何建立或讀取 SSM 參數的區塊。
