# Terraform state 與部署權責

> - Created: 2026-11-21
> - Last Updated: 2027-01-01

---

依 [ADR-0015](../adr/0015-publish-forecast-view-as-static-precomputed-output.md)，雲端公開的只有預報檢視的靜態託管資源；依 [ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md) §2.8，外部資料的雲端抓取與地端資料的備份另成一層。本文件記錄這些資源的 Terraform 分層、state 的存放與鎖定，以及 GitHub Actions 三個 OIDC 角色的信任與權限；決策經 [GitHub #129](https://github.com/shiroki9979/shiro-mlops/issues/129) 定案，實作於 [GitHub #186](https://github.com/shiroki9979/shiro-mlops/issues/186)，資料層與保護它的規則實作於 [GitHub #620](https://github.com/shiroki9979/shiro-mlops/issues/620)，雲端抓取的資源實作於 [GitHub #590](https://github.com/shiroki9979/shiro-mlops/issues/590)。部署與拆除的操作步驟見[如何部署 AWS 基礎設施](../how-to/deploy-aws-infrastructure.md)。

## 1. 三層結構

| 層 | 目錄 | 資源 | 由誰 apply |
| :--- | :--- | :--- | :--- |
| bootstrap 層 | `infra/terraform/bootstrap/` | state bucket、GitHub OIDC provider、plan 角色、apply 角色及其 policy | 只由人以 IAM Identity Center 的管理員短期憑證在本機 apply；CI 沒有任何角色能修改它 |
| 主設定 | `infra/terraform/` | 預報檢視的 bucket、CloudFront、網站上傳角色、地端上傳用 IAM 使用者、AWS Budgets | CI 以 apply 角色 apply；需要刪除或替換資源時由人在本機 apply |
| 資料層 | `infra/terraform/data/` | 資料層使用者 `shiro-mlops-data-onprem`（輸出 `onprem_user_name`）；雲端抓取的原始回應 bucket、Lambda、排程、log group 與角色，以及抓取中斷的通知：alarm、SNS topic 與轉送到 Discord 的 Lambda（[雲端抓取的資源](cloud-fetch.md)）；備份 bucket（下方「備份 bucket」）；地端匯入與備份停擺的兩個 alarm，預設不建立（下方「地端停擺的通知」） | 只由人以管理員短期憑證在本機 apply；release PR 的 plan 在它有未套用的變更時失敗（第 6 節） |

- 主設定不建立 OIDC provider，以 data source `aws_iam_openid_connect_provider` 依 URL `https://token.actions.githubusercontent.com` 引用 bootstrap 層建立的 provider；因此必須先 apply bootstrap 層。
- Terraform 只管理長期資源；`site/` 與 `published/` 的物件不由 Terraform 管理。
- 只有 bootstrap 層用到帳號 ID（state bucket 名稱與 CI 角色 policy 的 ARN），由目前憑證的身分（`aws_caller_identity`）推得，沒有對應的變數；主設定不需要帳號 ID。資料層的資料 bucket 名稱含帳號 ID，同樣由目前憑證推得，不寫進 repo。
- 變數 `github_repo` 是角色信任的 `sub` 中 `repo:` 之後、事件或分支之前的部分，只用來組出 `sub`；bootstrap 層與主設定都預設為 `shiroki9979@92085403/shiro-mlops@1343924879`，`@` 之後分別是帳號 ID 與 repo ID。值只由預設值決定，CI 不傳入這個變數；兩處預設值以 `SYNC` 註解互相指向，須一起修改。查詢方式見[如何部署 AWS 基礎設施 §1](../how-to/deploy-aws-infrastructure.md#部署其他-repository-時)。資料層只有兩個 bool 變數，各自決定一個地端 alarm 是否建立（下方「地端停擺的通知」），沒有 sensitive 變數，plan 它不需要任何 secret。
- **資料層使用者**：地端主機在資料層的身分（[ADR-0021 §2.8](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#28-程式部署與身分)）。Terraform 不替它建立 access key，key 由人以 AWS CLI 建立，不進 state；需要權限的票各自替它加一份自己的 policy，不預留共用的 policy；目前有讀取原始回應的 `shiro-mlops-data-onprem-read-raw-responses`（[雲端抓取的資源 §7](cloud-fetch.md#7-角色與權限)）、上傳備份的 `shiro-mlops-data-onprem-write-backups`（下方「備份 bucket」）與送出成功訊號的 `shiro-mlops-data-onprem-send-success-signals`（下方「地端停擺的通知」）。

### 名稱的契約

bootstrap 層的 Deny（第 3 節）依名稱比對資料層的資源，下列規則因此是契約：資料層的資源必須照它命名，改名前要先改 Deny。

| 對象 | 規則 |
| :--- | :--- |
| 原始回應 bucket | `shiro-mlops-data-raw-responses-<帳號 ID>` |
| 備份 bucket | `shiro-mlops-data-backups-<帳號 ID>` |
| 機密參數 | SSM 的 `/shiro-mlops/data/` 路徑下；氣象署金鑰是 `/shiro-mlops/data/cwa-api-key`，Discord webhook 網址是 `/shiro-mlops/data/discord-webhook-url` |
| IAM 的 user、role 與 policy | `shiro-mlops-data-*`，位於預設的路徑 `/` |
| Lambda 的 log group | `/aws/lambda/shiro-mlops-data-*` |

Deny 比對的是前綴：資料 bucket 為 `shiro-mlops-data-*`，備份 bucket 為 `shiro-mlops-data-backup*`。名稱以 `shiro-mlops-data-backup` 開頭的 bucket 一律視為備份。這些前綴寫在 `infra/terraform/bootstrap/main.tf` 的 `locals`。

### 備份 bucket

`infra/terraform/data/backups.tf` 建立存放地端自產資料備份的 bucket（輸出 `backups_bucket_name`）。物件的配置見[資料契約 §8](data-contracts.md#8-地端自產資料的備份)。

- **設定**：私有，public access block 四項全開；開啟 versioning，以 SSE-S3（`AES256`）預設加密；設有 `prevent_destroy`。
- **強制條件寫入**：bucket policy 只有一項 Deny：任何身分建立物件時不帶 `If-None-Match` 就拒絕，既有的備份因此無法被覆寫。`s3:ObjectCreationOperation` 為假的請求不受限，即分段上傳中不接受條件標頭的步驟；完成分段上傳的請求仍要帶條件標頭。
- **刪除**：bucket policy 不擋刪除，管理員可以清理；地端的 key 沒有刪除權限。
- **過期規則**：

  | 規則 | 範圍 | 內容 |
  | :--- | :--- | :--- |
  | `expire-daily-dumps` | `dumps/daily/` | 目前版本 35 天後過期，非目前版本 1 天後刪除 |
  | `expire-monthly-dumps` | `dumps/monthly/` | 目前版本 365 天後過期，非目前版本 1 天後刪除 |
  | `remove-expired-dump-delete-markers` | `dumps/` | 清除 dump 過期後留下的 delete marker |
  | `abort-incomplete-multipart-uploads` | 整個 bucket | 未完成的分段上傳 7 天後中止 |

  `files/` 之下的模型、交付包與凍結資料沒有過期規則：現役模型可能早於任何期限，按上傳時間過期會刪掉仍在使用的檔案。
- **資料層使用者的權限**：只有 `s3:ListBucket` 與 `s3:PutObject`，不能讀取、刪除或變更設定。還原由管理員以短期憑證下載。

### 地端停擺的通知

依 [ADR-0021 §2.9](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#29-失敗時主動通知)，主機在匯入與備份成功時各送一個 CloudWatch 資料點（送出的條件見 [Dagster 排程](dagster-schedules.md#成功訊號)），訊號中斷太久時由雲端通知，主機停機時也通知得到。資源在 `infra/terraform/data/onprem_notifications.tf`；topic、轉送到 Discord 的 Lambda 與 email 的訂閱和雲端抓取共用（[雲端抓取的資源 §8](cloud-fetch.md#8-通知)）。啟用的步驟見[部署指南 §9](../how-to/deploy-aws-infrastructure.md#啟用地端匯入與備份的通知)，收到通知時的處理見[如何處理通知](../how-to/handle-notifications.md#地端匯入停擺)。

| | 地端匯入 | 地端備份 |
| :--- | :--- | :--- |
| alarm | `shiro-mlops-data-onprem-import` | `shiro-mlops-data-onprem-backup` |
| 啟用的變數（預設 `false`） | `onprem_import_alarm_enabled` | `onprem_backup_alarm_enabled` |
| metric（namespace `ShiroMlops/OnPrem`，沒有 dimension） | `ImportSucceeded` | `BackupSucceeded` |
| 門檻 | 24 小時沒有資料點 | 48 小時沒有資料點 |
| period、評估時段數與異常資料點數 | 3600 秒，24、24 | 3600 秒，48、48 |
| 進入異常 | 最後一次成功後 24 至 25 小時 | 最後一次成功後 48 至 50 小時 |
| 回到正常 | 下一次成功後約 1 小時內 | 下一次成功後約 2 小時內 |

- **共同的設定**：統計取 Sum，小於 1 為異常，沒有資料視為異常；評估視窗對齊時鐘，時區 `UTC`。進入異常與回到正常都發布到 topic，資料不足的狀態沒有動作。說明欄第一行是項目名稱，第二行是如何處理通知對應章節的網址，不含帳號 ID 與 ARN。
- **為什麼是 1 小時的 period**：AWS 規定 period 短於 1 小時的 alarm 最多看一天（[PutMetricAlarm](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_PutMetricAlarm.html)），48 小時無法以一個 alarm 表達；對齊時鐘的視窗在 1 小時之上只支援 1 天與 1 週，用 1 天會多晚將近一天才通知。
- **為什麼對齊時鐘**：與雲端抓取的 alarm 相同，滑動視窗在缺資料時會多取更早的資料點，晚多久 AWS 沒有載明。
- **時間的由來**：對齊時鐘的視窗只計入已結束的整點小時，所以異常與恢復都要等到整點，最多晚 1 小時。評估範圍超過一天的 alarm 每小時只評估一次（[AWS 文件](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/alarm-evaluation.html)），備份的 alarm 因此再多最多 1 小時；匯入的範圍剛好一天，每分鐘評估。以[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/624)的實測為準。
- **不設 warm-up**：metric 有資料點之後才啟用，不需要暖機期。
- **啟用**：在 PR 修改 `infra/terraform/data/variables.tf` 的預設值，再由人套用。變數的值只放在 repo 裡；本機的變數檔會讓 release PR 的 plan 一直顯示差異。
- **資料層使用者的權限**：`shiro-mlops-data-onprem-send-success-signals` 只能 `cloudwatch:PutMetricData`，以 `cloudwatch:namespace` 條件限定 `ShiroMlops/OnPrem`。這個 namespace 與雲端抓取的不同，主機的 key 外洩時只能偽造地端的訊號。
- **數量**：兩個 alarm 都啟用後，資料層的 metric 與 alarm 總數各 8 個（雲端抓取各 6 個，這裡各 2 個），在每月各 10 個的免費額度內。

## 2. State 與鎖定

三層的 state 都放在 bootstrap 層建立的同一個 state bucket，以不同 key 區分：

| 層 | state key | lockfile |
| :--- | :--- | :--- |
| bootstrap 層 | `bootstrap/terraform.tfstate` | `bootstrap/terraform.tfstate.tflock` |
| 主設定 | `forecast-view/terraform.tfstate` | `forecast-view/terraform.tfstate.tflock` |
| 資料層 | `data/terraform.tfstate` | `data/terraform.tfstate.tflock` |

- **state bucket**：名稱為 `shiro-mlops-tfstate-<帳號 ID>`（含帳號 ID 以確保全域唯一），位於 `ap-northeast-1`；開啟 versioning、以 SSE-S3（`AES256`）預設加密，public access block 四項全開。bootstrap 層輸出 `state_bucket_name`。
- **與預報檢視 bucket 分開**：CloudFront 讀不到 state，預報檢視 bucket 的 30 天舊版本過期規則也不會刪掉 state 的舊版本；state 損壞時以 bucket 的舊版本復原。
- **鎖定**：三層的 backend 都設定 `use_lockfile = true`，以 S3 原生 lockfile 鎖定，不使用 DynamoDB。原生 lockfile 自 Terraform 1.11 GA，三層的 `required_version` 因此為 `>= 1.11.0`；AWS provider 為 `~> 6.73`，區域都是 `ap-northeast-1`。
- **backend 採 partial configuration**：backend 區塊只寫 `key`、`region`、`encrypt` 與 `use_lockfile`，bucket 名稱不寫進程式碼。本機以不提交的 backend 設定檔 `infra/terraform/state.s3.tfbackend`（內容只有一行 `bucket = "<state_bucket_name>"`，三層共用；`.gitignore` 已排除 `*.tfbackend`）以 `-backend-config` 傳入。
- **bootstrap 層的雞生蛋問題**：state bucket 由 bootstrap 層自己建立，因此 bootstrap 層第一次以本機 state apply，再以 `terraform init -migrate-state` 把 state 搬進 state bucket 的 `bootstrap/terraform.tfstate`。拆除時反向把 state 搬回本機。本機 state 以不提交的 `backend_override.tf`（`.gitignore` 已排除 `*_override.tf`）切換。
- **資料層沒有雞生蛋問題**：state bucket 已存在，資料層第一次 apply 就以 S3 backend 執行。首次 apply 前它的 state 不存在，release PR 的 plan 會顯示建立資料層使用者而失敗；人 apply 後重跑才轉綠（第 6 節）。
- **離線檢查**：`make infra-check` 對三層都以 `terraform init -backend=false` 初始化，不讀 state，也不需要 AWS 憑證。
- **provider lock 檔**：三層各自提交 `.terraform.lock.hcl`，記錄 AWS provider 的確切版本與 `linux_amd64`、`linux_arm64`、`darwin_amd64`、`darwin_arm64` 的 hash，三層鎖在同一版本。資料層另外以 `hashicorp/archive`（`~> 2.8`）在 plan 時組出 Lambda 的 zip，只有它的 lock 檔有這個 provider，同樣記錄四個平台的 hash；`pin-sync` 逐一比對各 provider 在所有 lock 檔中的版本，只出現在一個 lock 檔的 provider 不受影響。`make infra-check` 與 `scripts/plan_terraform.sh`（PR plan 與 `main` 的部署）都以 `terraform init -lockfile=readonly` 執行：lock 檔缺少或不再滿足 `required_providers` 時 init 失敗，不會改寫它，因此 release PR 上看到的 plan 與合併後 apply 的 plan 用同一版 provider。`make infra-check` 另外檢查三個 lock 檔都已入版控。Dependabot 每月提出 provider 更新，在同一個 PR 更新三層的 lock 檔（[GitHub 儲存庫設定 §3](github-repository-settings.md#dependabot-version-updates-的範圍)），版本不一致時 `scripts/check_conventions.py pin-sync` 讓 CI 失敗。手動升級 provider 時在三層各執行 `terraform init -backend=false -upgrade`，再以 `terraform providers lock -platform=linux_amd64 -platform=linux_arm64 -platform=darwin_amd64 -platform=darwin_arm64` 補齊各平台的 hash，三個 lock 檔在同一個 PR 提交。
- **已存 plan 不進版控**：`scripts/plan_terraform.sh` 預設把 plan 存成各層目錄的 `tfplan` 與 `tfplan.json`。`.gitignore` 在任何目錄都排除這兩個名稱，`scripts/check_conventions.py blob-limits` 也擋下加入它們的 commit。

## 3. 角色的信任與權限

三個角色都只接受 `token.actions.githubusercontent.com:aud` 為 `sts.amazonaws.com` 的 token，且以 `StringEquals` 比對單一的 `sub`；任何角色都不接受 `repo:<repo>:*`。

| 角色 | 名稱（輸出） | 信任的 `sub` | 權限 |
| :--- | :--- | :--- | :--- |
| plan 角色（bootstrap 層） | `shiro-mlops-terraform-plan`（`terraform_plan_role_arn`） | `repo:shiroki9979@92085403/shiro-mlops@1343924879:pull_request` | AWS 託管 `ReadOnlyAccess`；inline policy `shiro-mlops-terraform-plan-state` 允許 state bucket 的 `s3:ListBucket` 與三層 state key 的 `s3:GetObject`；inline policy `shiro-mlops-terraform-plan-data-denials` 只有下方「資料層的 Deny」中兩個角色共用的五項。沒有任何寫入權限，也沒有 lockfile 權限 |
| apply 角色（bootstrap 層） | `shiro-mlops-terraform-apply`（`terraform_apply_role_arn`） | `repo:shiroki9979@92085403/shiro-mlops@1343924879:ref:refs/heads/main` | 見下方 |
| 網站上傳角色（主設定） | `shiro-mlops-site-deploy`（`site_deploy_role_arn`） | 同 apply 角色 | 只能列出、寫入與刪除預報檢視 bucket 的 `site/*`（[預報檢視的雲端託管 §1](forecast-view-hosting.md#1-s3-配置與寫入權限)） |

- **plan 角色**：本儲存庫分支開的任何 PR 都能 assume，因此不得有寫入權限。fork 開的 PR 拿不到 `id-token: write`，無法 assume（[GitHub 儲存庫設定 §2](github-repository-settings.md#2-actions)）；PR 上的 plan 以 `-lock=false` 執行，不需要寫 lockfile。`ReadOnlyAccess` 目前已涵蓋 state 的讀取，inline policy 以明確的 Allow 讀取 bootstrap 層、主設定與資料層的 state（Sid `ReadLayerStates`），讓 AWS 日後縮減託管 policy 的 S3 讀取時 release PR 的 plan 仍可運作。`ReadOnlyAccess` 讀得到帳號內所有 bucket 的物件、SSM 參數的值與 CloudWatch Logs 的事件，下方的 Deny 把資料層的機密排除在外。
- **apply 角色**：只有合併進 `main` 的程式碼能 assume。inline policy `shiro-mlops-terraform-apply` 的 statement：

  | Sid | 效果 | 內容 |
  | :--- | :--- | :--- |
  | `ManageS3` | Allow | `s3:*`，以 `NotResource` 排除 state bucket 與其所有物件 |
  | `ListStateBucket` | Allow | state bucket 的 `s3:ListBucket` |
  | `ReadWriteForecastViewState` | Allow | `forecast-view/terraform.tfstate` 與其 `.tflock` 的 `s3:GetObject`、`s3:PutObject`、`s3:DeleteObject` |
  | `ManageCloudFront` | Allow | `cloudfront:*` |
  | `ManageBudgets` | Allow | `budgets:*` |
  | `ManageProjectIam` | Allow | `iam:*`，只限名稱為 `shiro-mlops-*` 的 role、policy 與 user |
  | `LookUpOidcProvider` | Allow | `iam:GetOpenIDConnectProvider`、`iam:ListOpenIDConnectProviderTags`、`iam:ListOpenIDConnectProviders`（主設定的 data source 依 URL 查找 provider） |
  | `DenyStateBucketChanges` | Deny | state bucket 本身除 `s3:ListBucket` 以外的所有動作：刪除 bucket、修改 versioning、加密、public access block、bucket policy 等設定 |
  | `DenyOidcProviderChanges` | Deny | OIDC provider 除 `iam:GetOpenIDConnectProvider` 與 `iam:ListOpenIDConnectProviderTags` 以外的所有動作 |
  | `DenyBootstrapRoles` | Deny | plan 與 apply 角色本身的 `iam:*` |
  | `DenyDataBucketChanges` 等七項 | Deny | 見下方「資料層的 Deny」 |

  `LookUpOidcProvider` 是 IAM 權限「只限 `shiro-mlops-*`」以外刻意加上的例外：主設定的 data source 依 URL 查找 OIDC provider 時須列出帳號內所有 provider，這三個動作都是唯讀，且無法限定在 `shiro-mlops-*` 名稱的資源上，因此 `Resource` 為 `*`；provider 的修改仍由 `DenyOidcProviderChanges` 禁止。

  apply 角色因此碰不到 bootstrap 層的 state，也無法放寬自己或 plan 角色的信任與權限。policy 採 inline 而非 managed：名稱為 `shiro-mlops-*` 的 managed policy 會落在 `ManageProjectIam` 內，角色就能為自己的 policy 發布更寬的版本。
- **網站上傳角色**：與地端上傳用 IAM 使用者的 `published/*` 權限互不重疊。

### 資料層的 Deny

資料層只由人套用，CI 的角色不得改動它，也不得讀到它的機密（[ADR-0021 §2.8](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#28-程式部署與身分)）。bootstrap 層以明確 Deny 依第 1 節的名稱比對；Deny 優先於任何 Allow，包括 `ReadOnlyAccess`、`ManageS3` 與 `ManageProjectIam`。

| Sid | 角色 | 禁止的動作 | 範圍 |
| :--- | :--- | :--- | :--- |
| `DenyDataBucketChanges` | apply | `s3:Get*` 與 `s3:List*` 以外的所有 S3 動作：寫入、刪除、建立 bucket 與設定變更 | `arn:aws:s3:::shiro-mlops-data-*` 與其物件 |
| `DenyDataBackupReads` | plan、apply | `s3:GetObject`、`s3:GetObjectVersion` | `arn:aws:s3:::shiro-mlops-data-backup*/*` |
| `DenyDataParameterValues` | plan、apply | `ssm:GetParameter`、`ssm:GetParameters`、`ssm:GetParametersByPath`、`ssm:GetParameterHistory` | `/shiro-mlops/data` 路徑本身與其下的參數，任何區域 |
| `DenyParameterPathReads` | plan、apply | `ssm:GetParametersByPath` | 所有路徑 |
| `DenyDataLambdaLogEvents` | plan、apply | `logs:GetLogEvents`、`logs:FilterLogEvents`、`logs:StartQuery`、`logs:StartLiveTail` | log group `/aws/lambda/shiro-mlops-data-*` 與其 log stream，任何區域 |
| `DenyLogQueryResults` | plan、apply | `logs:GetQueryResults`、`logs:GetLogRecord` | 所有資源 |
| `DenyDataLayerIam` | apply | `iam:*` | 名稱為 `shiro-mlops-data-*` 的 user、role 與 policy |

- **`DenyParameterPathReads`**：對上層路徑（`/` 或 `/shiro-mlops`）遞迴呼叫 `GetParametersByPath` 會回傳下層的參數，AWS 不逐一檢查下層參數的權限，只擋 `/shiro-mlops/data/*` 擋不住這條路。Terraform 不為任何一層呼叫它，因此對所有路徑禁止。
- **`DenyLogQueryResults`**：Logs Insights 查詢的結果含 log 事件，`ReadOnlyAccess` 允許這兩個動作；管理員查過資料層 Lambda 的 log group 後，查詢結果裡就有它的 log 行。這兩個動作的請求只帶查詢 ID 或紀錄指標，不帶 log group 名稱，因此對所有資源禁止，不依賴 AWS 如何把請求對應到 log group。Terraform 不為任何一層呼叫它們。
- **刻意不擋的**：plan 角色讀取原始回應的物件（公開資料）；兩個角色讀取資料 bucket、參數與 log group 的設定，例如 `s3:GetBucketPolicy`、`ssm:DescribeParameters` 與 `logs:DescribeLogGroups`，plan 資料層需要它們。plan 角色的 Deny 一律列出動作名稱，不用萬用字元或 `NotAction`，以免連設定的讀取一起擋掉。
- **`DenyDataLayerIam`**：資料層的身分也符合 `ManageProjectIam` 的 `shiro-mlops-*`；沒有這項，apply 角色就能放寬資料層使用者與 Lambda 角色的權限，或替資料層使用者建立 access key，繞過對資料 bucket 的 Deny。
- **apply 角色本來就沒有** SSM 與 CloudWatch Logs 的權限，共用的 Deny 中這兩個服務的四項對它是防範日後放寬 policy 時漏掉。
- 這些 Deny 以管理員執行 IAM 政策模擬實測，屬於營運驗收。

### 殘餘風險

不加 permissions boundary。apply 角色仍可建立名稱為 `shiro-mlops-*` 的新角色、讓它信任任意主體並掛上高權限 policy（例如 `AdministratorAccess`），再 assume 它取得帳號的完整權限，資料層的 Deny 也擋不住這條路。這需要合併進 `main` 的程式碼或遭竊的 `main` workflow token；此風險已接受，影響範圍仍小於直接給 apply 角色 `AdministratorAccess`。apply 角色也能為地端上傳用 IAM 使用者建立 access key。

- **Deny 依名稱比對**：資料 bucket、機密參數、資料層身分與 Lambda log group 的名稱（第 1 節「名稱的契約」）不能隨意更改；不照規則命名的資源不受保護。
- **plan 角色讀得到原始回應**：本儲存庫任何分支開的 PR 都能下載原始回應的物件。原始回應是公開資料，此風險已接受。

job 取得 `id-token: write` 後，其中每個 step 都能自行請求 OIDC token，`configure-aws-credentials` 之後的 step 也讀得到匯出的 `AWS_*`。因此 `terraform-plan` 與 `deploy` 不安裝任何 npm 或 PyPI 套件，也不在執行期下載 uv：只用 `actions/checkout`、`actions/download-artifact`、`aws-actions/configure-aws-credentials`、`hashicorp/setup-terraform` 這四個 action，只用標準函式庫的腳本以 runner 內建的 `python3` 執行。兩個 job 的 `terraform init` 另外下載並執行 provider：各層都有 `hashicorp/aws`，資料層的 plan 步驟還有組出 Lambda zip 的 `hashicorp/archive`。provider 不是套件也不是 action，但同樣在持有 token 的 job 中執行；它們的版本與 hash 由已審查的 lock 檔固定，以 `-lockfile=readonly` 安裝（第 2 節），新增或升級 provider 時要像新增 action 一樣審查。`tests/unit/test_workflow_permissions.py` 檢查這兩個 job 的 action 與 `run:` 指令，以及這些指令呼叫的 `scripts/*.sh`。預報檢視改由沒有 `id-token` 的 `frontend` job 建置（第 9 節），被入侵的前端相依套件仍能竄改上傳的 bundle，但拿不到 AWS 角色；`site/` 的影響範圍限於網站內容，可用 bucket 的舊版本復原。

## 4. 離線驗證

`make infra-check`（`scripts/infra_check.sh`）對三層都確認 `.terraform.lock.hcl` 已入版控（第 2 節），再執行 `terraform fmt -check`、`terraform validate`（`init -backend=false -lockfile=readonly`）與 `terraform test`。`terraform test` 以 `mock_provider "aws"` 執行 `plan`，不需要 AWS 憑證或 state backend；斷言的項目見 `infra/terraform/tests/`、`infra/terraform/bootstrap/tests/` 與 `infra/terraform/data/tests/`：

- plan、apply 與網站上傳角色的 `sub` 與 `aud` 各等於第 3 節的值，沒有 `repo:<repo>:*`；網站上傳角色信任 data source 引用的 provider。
- plan 角色除了 `ReadOnlyAccess`，只有 state bucket 的列出與三層 state 的讀取，另一份 inline policy 只有 Deny。
- apply 角色的 IAM 權限只限 `shiro-mlops-*`，並對 state bucket、OIDC provider、plan 與 apply 角色有明確 Deny；在 state bucket 內只能存取主設定的 state 與 lockfile。
- 「資料層的 Deny」每一項的角色、動作與範圍；plan 角色的 Deny 不涵蓋非備份 bucket 的物件，也不涵蓋 bucket、參數與 log group 設定的讀取。
- state bucket 開啟 versioning、SSE 與完整的 public access block。
- 網站上傳角色只能寫 `site/*`；`budget_alert_email` 為 sensitive。
- 資料層使用者名稱為 `shiro-mlops-data-onprem`，並輸出為 `onprem_user_name`；雲端抓取與通知的資源的斷言見[雲端抓取的資源 §9](cloud-fetch.md#9-驗證)。Terraform 測試無法列出設定中的資源，資料層的資源清單（沒有 access key）、bucket 的 `prevent_destroy` 與沒有讀取機密參數的區塊由 `tests/unit/test_terraform_data_layer.py` 讀取 `.tf` 檔確認。三層的測試之後，`make infra-check` 再以 `scripts/check_lambda_zip.py` 檢查資料層測試組出的兩份 Lambda zip 的實際項目（[雲端抓取的資源 §9](cloud-fetch.md#9-驗證)）。
- 備份 bucket 的名稱、不公開、versioning 與加密；bucket policy 拒絕不帶條件標頭的物件建立；只有 dump 的前綴有過期規則；資料層使用者對它只能列出與上傳。
- 兩個地端 alarm 在變數為預設值時都不建立，各自啟用時只建立對應的一個；評估的時數、沒有資料視為異常、動作與說明欄；資料層使用者只能對地端專用的 namespace 送 metric（`infra/terraform/data/tests/notifications.tftest.hcl`）。Python 與 Terraform 的 namespace 與 metric 名稱是否一致，以及 Discord 訊息的內容，由 `tests/unit/test_terraform_data_layer.py` 比對。

## 5. Plan 安全檢查

`scripts/check_plan_safety.py` 判斷一份已存 plan 能否通過，只用 Python 標準函式庫。PR plan、`main` 的部署 job 與本機（第 7 節）都經由 `scripts/plan_terraform.sh` 以 `python3` 呼叫它，該腳本對一層依序執行 `terraform init`、`terraform plan -out`、`terraform show -json` 與本檢查，本身從不 apply：

```bash
scripts/plan_terraform.sh [--layer main|bootstrap|data] [--no-changes] [--lock=false] \
  [--out <plan-file>] [--summary <file>] <backend-config>
```

- **`--layer`**：要 plan 的層，`main` 為 `infra/terraform/`、`bootstrap` 為 `infra/terraform/bootstrap/`、`data` 為 `infra/terraform/data/`。未指定時 plan 主設定，摘要的標題不標層；指定時摘要的標題標出該層的目錄。
- **`--no-changes`**：改用下述「不得有任何變更」的規則，供只由人套用的 bootstrap 層與資料層使用。
- **`<backend-config>`**：傳給 `terraform init -backend-config=`，CI 為 `bucket=<TF_STATE_BUCKET>`；本機為相對於 `infra/terraform/` 的 `state.s3.tfbackend`，不論 plan 哪一層，三層共用這一個檔。init 帶 `-reconfigure`，以 `make infra-check`（`-backend=false`）初始化過的目錄也能直接使用，不搬移任何 state。
- **`--lock=false`**：plan 不取得 state lock，只供沒有寫入權限的 plan 角色使用。
- **`--out`**：已存 plan 的路徑，預設為該層目錄的 `tfplan`；JSON 寫在同一路徑加上 `.json`。
- **`--summary`**：把下述 Markdown 摘要附加到該檔（CI 為 `$GITHUB_STEP_SUMMARY`）；未指定時寫到 stdout。
- **結束碼**：同下表；terraform 指令失敗時以該指令的結束碼停止，不執行後續步驟。

- **輸入**：`terraform show -json` 對已存 plan 的輸出。沒有任何資源的設定不含 `resource_changes`，視為沒有資源變更；`output_changes` 依 output 名稱列出動作。
- **安全規則（預設，主設定）採白名單**：每個 resource change 的 `actions` 只能由 `no-op`、`create`、`read`、`update` 組成。出現 `delete`（包括替換時的 `delete`＋`create` 與 `create`＋`delete`）或 `forget`（從 state 移除）都視為不安全，其他未知的動作也一樣。output 不檢查。
- **不得有任何變更（`--no-changes`）**：resource change 的 `actions` 只能由 `no-op` 與 `read` 組成，output change 的 `actions` 只能是 `no-op`；建立、更新、刪除、替換、`forget` 或任何 output 的新增、修改與移除都判為失敗。只有 output 變更的 plan 也失敗。resource change 帶 `change.importing`（`import` 區塊的匯入）或 `previous_address`（`moved` 區塊的搬移）時，即使 `actions` 只有 `no-op` 也判為失敗：套用它仍會改寫 state。摘要以 `import`、``move from `<舊位址>` `` 標出，不列匯入的 ID。安全規則不看這兩個欄位，主設定照常可由 CI 套用匯入與搬移。
- **輸出**：stdout 為 Markdown 摘要，寫進 job summary。安全規則列出結果（safe／unsafe）、各類動作的計數表與資源位址，不安全時另列出每個違規的資源位址與動作；不得有任何變更的規則列出結果（no changes／changes pending）與每個變更的資源位址或 output 名稱及動作。摘要只含資源位址、output 名稱與動作，不含屬性值。錯誤訊息寫到 stderr。

| 結束碼 | 意義 |
| :--- | :--- |
| `0` | 通過：安全規則下沒有刪除、替換或 `forget`；`--no-changes` 下沒有任何資源或 output 變更，也沒有匯入或搬移 |
| `1` | 不通過：安全規則下至少一個 resource change 刪除、替換或 `forget` 資源；`--no-changes` 下至少一個資源或 output 變更、匯入或搬移 |
| `2` | 參數錯誤、檔案無法讀取、JSON 無法解析，或不是 `terraform show -json` 的 plan |

## 6. PR plan

`.github/workflows/ci.yml` 的 `terraform-plan` job 讓 release 審查者在合併前看到雲端會怎麼變，並在只由人套用的層還有未套用的變更時擋下合併：

- **觸發**：只在 base 為 `main` 的 PR（`dev` → `main` 的 release PR）執行；base 為 `dev` 的 PR 不執行。
- **權限**：除了第 9 節的部署 job，只有這個 job 取得 `id-token: write`，以 GitHub OIDC assume plan 角色（第 3 節）；plan 角色沒有寫入權限，因此 plan 以 `-lock=false` 執行，不寫 lockfile。job 不安裝任何套件，只用第 3 節「殘餘風險」列出的四個 action。
- **步驟**：依序對三層各執行一次 `scripts/plan_terraform.sh --layer <層> --lock=false --summary "$GITHUB_STEP_SUMMARY" "bucket=$TF_STATE_BUCKET"`（第 5 節），每一步各自 init、`plan -lock=false -out`、`show -json` 與檢查，已存 plan 存在各層的目錄：

  | 順序 | 層 | 規則 |
  | :--- | :--- | :--- |
  | 1 | bootstrap 層 | `--no-changes`：任何資源或 output 變更都失敗 |
  | 2 | 主設定 | 安全規則：刪除、替換或 `forget` 才失敗 |
  | 3 | 資料層 | `--no-changes`：任何資源或 output 變更都失敗 |

- **每一層都跑完**：三個 plan 步驟的條件都是 `!cancelled() && steps.terraform.outcome == 'success'`，某一層失敗不略過其餘層；任何一層失敗，job 失敗。
- **結果**：每一層各寫一段摘要到 job summary，標題標出該層的目錄；不寫 PR comment，因此不需要 `pull-requests: write` 或第三方 action。
- **`budget_alert_email`**：只由 Actions secret `BUDGET_ALERT_EMAIL` 以 `TF_VAR_budget_alert_email` 傳入主設定的步驟，另兩層不需要任何 secret。變數標為 sensitive，plan 輸出顯示為 `(sensitive value)`；已存 plan 與其 JSON 含明文，只留在 runner 上，不上傳為 artifact。
- **bootstrap 層或資料層失敗時**：表示它有尚未套用的變更，由人依第 7 節從 release PR 的 head 套用後重跑。資料層首次套用前 state 不存在，plan 顯示建立資料層使用者而失敗，人套用後重跑才轉綠；這是設計，沒有例外。
- **AWS 尚未設定時略過**：repository variable `AWS_TERRAFORM_PLAN_ROLE_ARN` 未設定時，job 以 `scripts/check_aws_configured.sh` 寫一行 notice 與 job summary「AWS 尚未設定，略過 Terraform plan」後成功結束，PR 不因此變紅；營運驗收設定變數後自動啟用。

## 7. 需要刪除或替換時，以及 bootstrap 層與資料層的變更

CI 不套用含刪除、替換或 `forget` 的主設定 plan，也從不套用 bootstrap 層與資料層，這些變更一律由人執行：

1. 以 IAM Identity Center 的管理員短期憑證登入（見[如何部署 AWS 基礎設施](../how-to/deploy-aws-infrastructure.md)）。
2. 在本機 checkout release PR 的 head，也就是 `dev` 的程式碼，在 repo 根目錄執行 `scripts/plan_terraform.sh state.s3.tfbackend`（主設定），或 `scripts/plan_terraform.sh --layer bootstrap --no-changes state.s3.tfbackend`、`--layer data --no-changes`（第 5 節）。有違規或變更時腳本以結束碼 1 結束，stdout 的摘要列出它們；確認正是預期的那些後，在該層的目錄（`infra/terraform/`、`infra/terraform/bootstrap/` 或 `infra/terraform/data/`）執行 `terraform apply tfplan`，套用剛檢視過的那份 plan。本機的 plan 與 apply 會取得 state lock，與 CI 的 apply 互斥。
3. 重跑 release PR 的 `terraform-plan` job。state 已反映變更，三層都通過，job 轉綠後才合併。

替換 CloudFront distribution 會改變公開的 `*.cloudfront.net` 網址；合併前確認這是刻意的變更。`terraform destroy` 與既有的拆除步驟不經 CI，照舊在本機執行。

## 8. Repository variables 與 secrets

CI 用到的值都放在 GitHub 的 **Settings > Secrets and variables > Actions**。非機密值放 repository variables，機密值放 Actions secrets；來源都是 Terraform 的輸出或營運者自己的設定。

| 名稱 | 種類 | 值的來源 | 使用的 job |
| :--- | :--- | :--- | :--- |
| `AWS_REGION` | variable | `ap-northeast-1` | `terraform-plan`、`deploy` |
| `TF_STATE_BUCKET` | variable | bootstrap 層輸出 `state_bucket_name` | `terraform-plan`、`deploy` |
| `AWS_TERRAFORM_PLAN_ROLE_ARN` | variable | bootstrap 層輸出 `terraform_plan_role_arn` | `terraform-plan` |
| `AWS_TERRAFORM_APPLY_ROLE_ARN` | variable | bootstrap 層輸出 `terraform_apply_role_arn` | `deploy` |
| `AWS_SITE_DEPLOY_ROLE_ARN` | variable | 主設定輸出 `site_deploy_role_arn` | `deploy` |
| `BUDGET_ALERT_EMAIL` | secret | 接收 AWS Budgets 成本警示的 email；以 `TF_VAR_budget_alert_email` 傳入 | `terraform-plan`、`deploy` |

job 所需的角色 ARN variable 未設定時，該 job 寫 notice 後略過並成功結束。

儲存庫是 public（[ADR-0016](../adr/0016-make-repository-public.md)），Actions log 與 job summary 人人可讀。repository variables 的值不會被遮蔽，會出現在步驟標頭與 `terraform plan` 的輸出中，因此角色 ARN、state bucket 名稱與其中的 AWS 帳號 ID 都視為公開資訊，這是 ADR-0016 接受的結果。機密值只能放 Actions secrets，例如 `BUDGET_ALERT_EMAIL`；它同時以 `sensitive` 變數傳入 Terraform，在 log 與 plan 輸出中都會被遮蔽。

## 9. CD 部署 (main)

`.github/workflows/ci.yml` 的 `deploy` job 在 release 合併到 `main` 後 apply 主設定並部署預報檢視；實作於 [GitHub #188](https://github.com/shiroki9979/shiro-mlops/issues/188)。這個 job 的順序、`needs` 與 `concurrency` 不做離線測試，由營運驗收的第一次 release 驗證。

- **觸發條件**：只在 `main` 分支的 push 執行；每次 push 都執行，不加 path filter，沒有基礎設施變更時 apply 是 no-op，同時能發現 drift。
- **`needs`**：`lint-and-test`、`frontend`、`nginx`、`backend`、`infra`、`docs` 全部通過才執行，任一失敗就不部署。不依賴 PR plan job：它只在 pull request 執行，push 時被略過，依賴被略過的 job 會讓部署 job 一起被略過。
- **權限**：這個 job 與第 6 節的 PR plan 授予 `id-token: write`（另有 `contents: read`）；workflow 層級不另授權限。job 不設定 Node.js、pnpm 或 uv，不安裝任何套件（第 3 節「殘餘風險」）。
- **預報檢視 bundle**：由 `frontend` job 在 `main` push 時建置、通過 `make frontend-bundle-check` 後以 artifact `forecast-view-dist` 上傳（保留 1 天），這個 job 在 assume 任何角色前下載到 `frontend/apps/forecast-view/dist`。部署的就是通過檢查的那份 bundle。

步驟依序執行，任一步失敗即停止：

| 順序 | 角色 | 步驟 |
| :--- | :--- | :--- |
| 1 | apply 角色 | `scripts/plan_terraform.sh`（第 5 節）對主設定 `terraform init`（state bucket 以 `-backend-config="bucket=…"` 從 repository variable `TF_STATE_BUCKET` 傳入）→ `plan -out=tfplan`（取得 lockfile）→ `show -json` → plan 安全檢查（摘要寫進 job summary）；下一步才 `apply tfplan`。套用的是剛通過檢查的那份已存 plan；含刪除、替換或 `forget` 時檢查以結束碼 1 失敗，不 apply |
| 2 | apply 角色 | 以 `terraform output -raw` 讀取 `s3_bucket_name` 與 `forecast_view_url`；網站上傳角色讀不到 state，因此在換角色前讀取 |
| 3 | 網站上傳角色 | `scripts/upload_forecast_view_site.sh` 依[預報檢視的雲端託管 §5](forecast-view-hosting.md#5-部署與驗證) 上傳 `site/`：先上傳 `index.html` 以外的檔案，再上傳 `index.html`，最後以 `sync --delete` 刪除前一版的 assets；不做 invalidation。建置目錄沒有 `index.html` 時以結束碼 2 停止，不執行 `sync --delete` |
| 4 | 無（環境中仍有網站上傳角色的憑證） | 以 `forecast_view_url` 執行 `scripts/smoke_cloudfront.sh`，它以 `python3` 執行 `scripts/smoke_cloudfront.py`、原樣傳回結束碼，跑完整項目（含 `/published/` 新鮮度） |

`budget_alert_email` 由 Actions secret `BUDGET_ALERT_EMAIL` 以環境變數 `TF_VAR_budget_alert_email` 傳入；變數與 secret 的完整清單見第 8 節。

- **串行**：`concurrency` group `deploy-forecast-view`，`cancel-in-progress: false`，兩次部署不會同時寫 state 或 `site/`，執行中的部署不會被取消。GitHub 每個 group 只保留一個等待中的執行，排隊期間又有新的 push 時，較舊的等待中執行會被取消，由較新的 `main` 取代。
- **失敗不回滾**：任一步失敗只讓 workflow 失敗。apply 之後的步驟失敗時，已套用的基礎設施變更與已上傳的 `site/` 維持原狀；需要復原時由人以 bucket 的舊版本手動處理。plan 含刪除或替換時改由人在本機 apply（第 7 節）。
- **略過條件**：repository variable `AWS_TERRAFORM_APPLY_ROLE_ARN` 未設定時，job 在 checkout 後以 `scripts/check_aws_configured.sh` 寫一行 `::notice::` 與一行 job summary，其餘步驟都不執行，job 以成功結束，`main` 不因尚未開通 AWS 而變紅。營運驗收設定這個變數後，下一次 `main` push 起自動部署；其他變數或 secret 缺漏時，對應步驟失敗。
