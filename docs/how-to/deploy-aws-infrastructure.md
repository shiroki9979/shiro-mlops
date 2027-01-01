# 如何部署 AWS 基礎設施 (Terraform & IAM OIDC)

> - Created: 2026-08-23
> - Last Updated: 2027-01-01

負責雲端基礎設施部署的 MLOps / DevOps 工程師可依本指南，以 IAM Identity Center 的短期憑證建立 Terraform 的 bootstrap 層與 S3 遠端 state、首次 apply 預報檢視的靜態託管資源（S3 與 CloudFront）、建立與輪替地端上傳用 access key、設定 CI 使用的 GitHub variables 與 secrets、取得預報檢視的網址並執行雲端 smoke check、套用資料層、寫入氣象署金鑰與 Discord webhook 網址並訂閱 email 通知，最後依序拆除三層。本指南假設讀者已熟悉 AWS 基本概念，也不涵蓋 AWS Organizations 與 IAM Identity Center 的開通、本機快速預測操作與 CD 管線設定。

依 [ADR-0015](../adr/0015-publish-forecast-view-as-static-precomputed-output.md)，雲端公開的只有預報檢視的發布產物；依 [ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md)，外部資料的雲端抓取與地端資料的備份另成資料層。Terraform 分成三層，結構、state 與各角色的信任與權限見 [Terraform state 與部署權責](../reference/terraform-state-and-deployment.md)：

- **bootstrap 層**（`infra/terraform/bootstrap/`）：只由人手動 apply。
  - state bucket（名稱見輸出 `state_bucket_name`）：存放三層的 state。
  - GitHub Actions OIDC provider。
  - plan 角色 `shiro-mlops-terraform-plan`：只信任 PR 的 token，唯讀，讀不到資料層的備份、機密參數的值與 Lambda 的 log。
  - apply 角色 `shiro-mlops-terraform-apply`：只信任 `main` 分支 push 的 token，用來 apply 主設定；不得修改資料層的 bucket 與 IAM 身分。
- **主設定**（`infra/terraform/`）：
  - S3 bucket（名稱取自變數 `s3_bucket_name`）：`site/` 放前端建置產物、`published/` 放匯出的 JSON（配置見[預報檢視的雲端託管 §1](../reference/forecast-view-hosting.md#1-s3-配置與寫入權限)）；保留 versioning，舊版本 30 天後過期。
  - 網站上傳角色 `shiro-mlops-site-deploy`：信任 bootstrap 層建立的 OIDC provider，只接受 `shiroki9979/shiro-mlops` 的 `main` 分支 push 所取得的 token，只能列出、寫入與刪除 `site/*`。
  - 地端上傳用 IAM 使用者（名稱見輸出 `onprem_publisher_user_name`）：只能 `PutObject` 到 `published/*`。
  - CloudFront distribution：經 Origin Access Control（OAC）讀取 bucket 的 `site/` 與 `published/`，含 SPA 改寫函式 `spa-rewrite` 與各 behavior 的 cache policy（配置見[預報檢視的雲端託管 §2](../reference/forecast-view-hosting.md#2-origin-與-behavior)、[§3](../reference/forecast-view-hosting.md#3-distribution-其他設定)）；bucket policy 只授權這個 distribution 讀取這兩個 prefix。
  - AWS Budgets：月實際支出達 5 美元、預測支出達 10 美元時寄 email 警示。
- **資料層**（`infra/terraform/data/`）：只由人手動 apply。
  - 資料層使用者（名稱見輸出 `onprem_user_name`）：地端主機在這一層的身分，只能列出與下載原始回應、列出與上傳備份，以及送出匯入與備份的成功訊號。
  - 原始回應 bucket（名稱見輸出 `raw_responses_bucket_name`）：只寫一次，拒絕覆寫與刪除，物件永不過期。
  - 抓取 Lambda（名稱見輸出 `fetch_function_name`）與六個 EventBridge Scheduler 排程：依來源清單定時抓取外部資料寫進 bucket；log 寫在輸出 `fetch_log_group_name` 的 log group，保留 30 天。
  - 氣象署金鑰：SSM 參數 `/shiro-mlops/data/cwa-api-key`，由人寫入，不由 Terraform 建立。
  - 抓取中斷的通知：每個來源一個 CloudWatch alarm、SNS topic（ARN 見輸出 `notifications_topic_arn`）與轉送到 Discord 的 Lambda；webhook 網址是 SSM 參數 `/shiro-mlops/data/discord-webhook-url`，email 由人訂閱，兩者都不由 Terraform 建立。
  - 地端停擺的通知：地端匯入與地端備份各一個 CloudWatch alarm，預設不建立，由第 9 節「啟用地端匯入與備份的通知」啟用。
  - 各資源的設定與保護見[雲端抓取的資源](../reference/cloud-fetch.md)。
  - 備份 bucket（名稱見輸出 `backups_bucket_name`）：存放地端自產資料的每日備份，拒絕覆寫，只有資料庫的 dump 會過期（設定見 [Terraform state 與部署權責](../reference/terraform-state-and-deployment.md#備份-bucket)）。

第 3 節與第 10 節「拆除 bootstrap 層」的指令從 `infra/terraform/bootstrap/` 執行，第 9 節與第 10 節「拆除資料層」從 `infra/terraform/data/` 執行，標明「從 repository 根目錄」的除外；第 4 節以後的其餘指令從 `infra/terraform/` 執行：bucket、使用者與 region 一律以 `terraform output` 從該目錄的 state 取值，不另行手寫。

---

## 1. 前置準備

- 已安裝 [Terraform](https://developer.hashicorp.com/terraform/downloads) ($\ge 1.11.0$) 與 AWS CLI v2
- AWS 帳號為 Paid 方案，已以該帳號為 management account 建立 AWS Organizations 與 IAM Identity Center organization instance，並把 `AdministratorAccess` permission set 指派給自己；root 只開 MFA，不用來執行本指南
- 已確定目標 GitHub repository；不是 `shiroki9979/shiro-mlops` 時，先完成下方「部署其他 repository 時」
- 已確定接收成本警示的 email 地址

### 部署其他 repository 時

三個 GitHub Actions 角色只信任一個 repository 的 token，由 bootstrap 層與主設定的變數 `github_repo` 決定。直接修改預設值，不要用 `terraform.tfvars` 或其他方式覆寫：

1. **查出 `sub` 的前綴**：輸出去掉開頭的 `repo:`，就是 `github_repo` 的值：

   ```bash
   gh api repos/<owner>/<repo>/actions/oidc/customization/sub --jq .sub_claim_prefix
   ```

2. **修改兩層的預設值**：`infra/terraform/bootstrap/variables.tf` 與 `infra/terraform/variables.tf` 的 `github_repo` 改成同一個值。
3. **修改測試的預期值**：`infra/terraform/bootstrap/tests/bootstrap.tftest.hcl` 與 `infra/terraform/tests/main.tftest.hcl` 中三個角色的 `sub` 改成新的完整字串，再從 repository 根目錄執行 `make infra-check`，應全部通過。

---

## 2. 以 IAM Identity Center 取得管理員短期憑證

除第 6 節以地端 key 執行的權限確認外，本指南的指令都以這組短期憑證執行，工作站上不放長期的管理員 key。

1. **建立 profile**（每台工作站一次）：依提示填入 Identity Center 的 start URL 與區域，選擇目標帳號與 `AdministratorAccess` permission set；以下假設 profile 名稱為 `shiro-admin`：

   ```bash
   aws configure sso
   ```

2. **登入並使用該 profile**：憑證過期後重新執行 `aws sso login` 即可：

   ```bash
   aws sso login --profile shiro-admin
   export AWS_PROFILE=shiro-admin
   ```

3. **確認身分**：輸出的 `Arn` 應含 `AWSReservedSSO_AdministratorAccess`：

   ```bash
   aws sts get-caller-identity
   ```

---

## 3. 建立 bootstrap 層並把 state 搬進 state bucket

state bucket 由 bootstrap 層自己建立，因此第一次以本機 state apply，再把 state 搬進 state bucket。

1. **以本機 state 初始化**：從 repository 根目錄切換至 `infra/terraform/bootstrap/`，建立暫時的 `backend_override.tf` 改用本機 backend（`.gitignore` 已排除 `*_override.tf`）：

   ```bash
   cd infra/terraform/bootstrap
   cat <<'EOF' > backend_override.tf
   terraform {
     backend "local" {}
   }
   EOF
   terraform init
   ```

2. **預覽並套用**：plan 應只有新增，沒有修改或刪除：

   ```bash
   terraform plan
   terraform apply
   ```

3. **建立 backend 設定檔**：兩層共用 `infra/terraform/state.s3.tfbackend`，內容只有 state bucket 名稱（`.gitignore` 已排除 `*.tfbackend`，勿提交）：

   ```bash
   echo "bucket = \"$(terraform output -raw state_bucket_name)\"" > ../state.s3.tfbackend
   ```

4. **把 state 搬進 state bucket**：刪除 `backend_override.tf` 後以 `-migrate-state` 初始化，詢問是否複製既有 state 時回答 `yes`：

   ```bash
   rm backend_override.tf
   terraform init -migrate-state -backend-config=../state.s3.tfbackend
   ```

5. **確認並刪除本機 state**：以下指令應印出 `bootstrap/terraform.tfstate`，`terraform plan` 應顯示 `No changes.`；確認後刪除本機的 state 檔：

   ```bash
   aws s3 ls "s3://$(terraform output -raw state_bucket_name)/bootstrap/"
   terraform plan
   rm terraform.tfstate terraform.tfstate.backup
   ```

### 之後修改 bootstrap 層時

CI 沒有任何角色能修改 bootstrap 層。它有變更時，release PR 的 `terraform-plan` job 會在 bootstrap 層那一步失敗，摘要列出待套用的資源與 output；以第 2 節的短期憑證套用後重跑。

變更涉及 plan 角色的信任條件時，不能等 job 列出變更，要在開 release PR 之前先從 `dev` 完成步驟 1 與 2：job 以 AWS 上現有的信任條件取得 plan 角色，token 的 `sub` 不符時，取得角色就會失敗，不會執行 plan。

1. **從 release PR 的 head 存下 plan**：在本機 checkout release PR 的 head（`dev`），從 repository 根目錄執行。有變更時結束碼為 1，stdout 的摘要列出它們，確認正是預期的那些：

   ```bash
   scripts/plan_terraform.sh --layer bootstrap --no-changes state.s3.tfbackend
   ```

2. **套用剛檢視過的 plan**：

   ```bash
   cd infra/terraform/bootstrap
   terraform apply tfplan
   ```

3. **重跑 release PR 的 `terraform-plan` job**：bootstrap 層那一步通過後才合併。

---

## 4. 主設定首次 apply

1. **配置 Terraform 變數**：切換至 `infra/terraform/` 並建立 `terraform.tfvars`（`.gitignore` 已排除 `*.tfvars`）：

   ```bash
   cd ..
   cat <<EOF > terraform.tfvars
   aws_region         = "ap-northeast-1"
   environment        = "dev"
   s3_bucket_name     = "shiro-mlops-forecast-view"
   budget_alert_email = "ops@example.com"
   EOF
   ```

   `budget_alert_email` 沒有預設值，必須提供；它標為 sensitive，`plan` 與 `apply` 的輸出不會顯示這個地址。主設定不使用 AWS 帳號 ID，不需要設定對應的變數。

   不要在這個檔案設定 `github_repo`，已有這一行時先刪除：檔案不進版控，CI 也不傳入這個變數，本機的值與預設值不同時，本機與 CI 的 apply 會互相改回對方的信任條件。

2. **以 backend 設定檔初始化**：曾以 `make infra-check` 或 `terraform init -backend=false` 初始化過這個目錄時，加上 `-reconfigure`：

   ```bash
   terraform init -backend-config=state.s3.tfbackend
   ```

3. **預覽並套用**：主設定以 data source 引用第 3 節建立的 OIDC provider，bootstrap 層尚未 apply 時 plan 會失敗：

   ```bash
   terraform plan
   terraform apply
   ```

首次 apply 之後，主設定的變更由 CI 以 apply 角色套用；需要刪除或替換資源時由人在本機以第 2 節的憑證執行（權責見 [Terraform state 與部署權責 §1](../reference/terraform-state-and-deployment.md#1-三層結構)）。

---

## 5. 取得輸出並設定 GitHub Variables 與 Secrets

主設定 apply 完成後，Terraform 會輸出以下值（bootstrap 層的輸出 `state_bucket_name`、`terraform_plan_role_arn` 與 `terraform_apply_role_arn` 在 `infra/terraform/bootstrap/` 以 `terraform output` 取得）：

- `s3_bucket_name`
- `aws_region`
- `site_deploy_role_arn`
- `onprem_publisher_user_name`
- `forecast_view_url`
- `cloudfront_distribution_id`

前往 GitHub Repository 設置（**Settings > Secrets and variables > Actions**），新增以下 Repository Variables 與 Actions secret（各值的用途見 [Terraform state 與部署權責 §8](../reference/terraform-state-and-deployment.md#8-repository-variables-與-secrets)）：

- Repository Variables：
  - `AWS_REGION`: `ap-northeast-1`
  - `TF_STATE_BUCKET`: `<bootstrap 層 state_bucket_name 輸出值>`
  - `AWS_TERRAFORM_PLAN_ROLE_ARN`: `<bootstrap 層 terraform_plan_role_arn 輸出值>`
  - `AWS_SITE_DEPLOY_ROLE_ARN`: `<site_deploy_role_arn 輸出值>`
  - `AWS_TERRAFORM_APPLY_ROLE_ARN`: `<bootstrap 層 terraform_apply_role_arn 輸出值>`；最後設定，見下方提醒
- Actions secret：
  - `BUDGET_ALERT_EMAIL`: 與第 4 節 `terraform.tfvars` 的 `budget_alert_email` 相同

設定 `AWS_TERRAFORM_PLAN_ROLE_ARN` 後，base 為 `main` 的 PR 會附上三層的 plan 摘要；資料層尚未依第 9 節套用時，資料層那一步會失敗。plan 角色只接受 PR 的 token；apply 角色與網站上傳角色只接受 `main` 分支 push 的 workflow 執行，PR 或其他分支的 workflow 無法 assume。

> [!IMPORTANT]
> **第一次 release 前，地端 key 與匯出須先上線**：設定 `AWS_TERRAFORM_APPLY_ROLE_ARN` 後，每次 `main` push 都會 apply、上傳 `site/` 並執行雲端 smoke check（見 [Terraform state 與部署權責 §9](../reference/terraform-state-and-deployment.md#9-cd-部署-main)）。先依第 6 節建立地端 access key，並確認匯出已上傳到 `published/`，再設定這個變數並合併第一次 release；否則 smoke check 的 `/published/` JSON 與預報時刻新鮮度項目會失敗，workflow 標紅。

---

## 6. 建立地端上傳用 access key

access key 由人工建立與輪替，不經 Terraform（見 [ADR-0015 §2.3](../adr/0015-publish-forecast-view-as-static-precomputed-output.md#23-地端到雲端的匯出)）。以第 2 節的管理員短期憑證建立：

```bash
aws iam create-access-key \
  --user-name "$(terraform output -raw onprem_publisher_user_name)"
```

把回傳的 `AccessKeyId` 與 `SecretAccessKey` 寫入地端主機的 `.env`（勿提交），`FORECAST_VIEW_S3_BUCKET` 填 `terraform output -raw s3_bucket_name` 的值，`AWS_DEFAULT_REGION` 填 `terraform output -raw aws_region` 的值。`FORECAST_VIEW_S3_BUCKET` 留空時匯出只寫地端目錄，不會上傳：

```dotenv
FORECAST_VIEW_S3_BUCKET=<s3_bucket_name 輸出值>
AWS_ACCESS_KEY_ID=<AccessKeyId>
AWS_SECRET_ACCESS_KEY=<SecretAccessKey>
AWS_DEFAULT_REGION=<aws_region 輸出值>
```

確認 key 只能寫入 `published/`。兩個上傳指令以新 key 執行：第一個應印出 `upload:`，第二個應回 `AccessDenied`：

```bash
BUCKET="$(terraform output -raw s3_bucket_name)"
echo '{}' > /tmp/probe.json
AWS_ACCESS_KEY_ID=<AccessKeyId> AWS_SECRET_ACCESS_KEY=<SecretAccessKey> \
  aws s3 cp /tmp/probe.json "s3://$BUCKET/published/probe.json"
AWS_ACCESS_KEY_ID=<AccessKeyId> AWS_SECRET_ACCESS_KEY=<SecretAccessKey> \
  aws s3 cp /tmp/probe.json "s3://$BUCKET/site/probe.json"
```

`published/` 會公開提供，且這把 key 不能刪除物件。確認後以管理員短期憑證逐一刪除 `published/probe.json` 的所有版本；指定 `--version-id` 是永久刪除，不會留下 delete marker：

```bash
BUCKET="$(terraform output -raw s3_bucket_name)"
for v in $(aws s3api list-object-versions --bucket "$BUCKET" \
    --prefix published/probe.json \
    --query "Versions[?Key=='published/probe.json'].VersionId" --output text); do
  aws s3api delete-object --bucket "$BUCKET" \
    --key published/probe.json --version-id "$v"
done
```

再執行一次迴圈中的 `list-object-versions`，應沒有任何輸出。

最後在地端專案根目錄重建執行匯出的 `dagster-webserver` 容器，讓它讀入 `.env` 的新設定（`restart` 不會重新讀取 `.env`）：

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d --force-recreate dagster-webserver
```

下一次每小時匯出（每小時第 35 分）後，地端 Dagster 中 `forecast_view_export` 的 materialization metadata `uploaded_to_s3` 應為 `true`。

---

## 7. 輪替地端 access key

地端主機有兩把 key，都在主機的 `.env`：

| key | IAM 使用者 | `.env` 的變數 | 指令的執行目錄 |
| :--- | :--- | :--- | :--- |
| 上傳預報檢視 | 輸出 `onprem_publisher_user_name` | `AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY` | `infra/terraform/` |
| 資料層 | 輸出 `onprem_user_name` | `DATA_AWS_ACCESS_KEY_ID`、`DATA_AWS_SECRET_ACCESS_KEY` | `infra/terraform/data/` |

**每年輪替一次**，兩把一起換，與[還原備份](restore-on-prem-backup.md)的年度演練同時進行。主機更換、送修或報廢時立即輪替；懷疑外洩時見本節最後一段。

IAM 使用者最多同時有兩把 access key，新舊 key 並存時憑證不中斷。步驟 1、4、5 對兩個使用者各做一次；下列指令以上傳預報檢視的使用者為例，輪替資料層的 key 時換成 `onprem_user_name`，並在 `infra/terraform/data/` 執行：

1. **建立新 key**：上傳預報檢視的 key 以第 6 節的 `create-access-key` 指令建立，資料層的 key 以第 9 節「建立資料層使用者的 access key」的指令建立。把新的值寫入地端 `.env`。

2. **重建容器**：重建 `dagster-webserver` 容器才會讀入新的 `.env`（`restart` 不會重新讀取），但會打斷執行中的 run。先在地端 Dagster 的 **Runs** 頁面確認沒有執行中的 run，並避開每小時第 35 分的匯出、00:00–01:00 的每日訓練與 04:45 的每日備份，再從專案根目錄執行：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml up -d --force-recreate dagster-webserver
   ```

3. **確認新 key 可用**：手動備份一次，指令應以結束碼 `0` 結束；再等下一次每小時的匯出，`forecast_view_export` 的 materialization metadata `uploaded_to_s3` 應為 `true`：

   ```bash
   make backup
   ```

4. **停用舊 key**：列出 key，找出舊的 `AccessKeyId` 並停用：

   ```bash
   aws iam list-access-keys \
     --user-name "$(terraform output -raw onprem_publisher_user_name)"
   aws iam update-access-key \
     --user-name "$(terraform output -raw onprem_publisher_user_name)" \
     --access-key-id <舊 AccessKeyId> --status Inactive
   ```

5. **刪除舊 key**：觀察至少一次每日備份與每小時的匯出，確認沒有服務仍使用舊 key 後刪除：

   ```bash
   aws iam delete-access-key \
     --user-name "$(terraform output -raw onprem_publisher_user_name)" \
     --access-key-id <舊 AccessKeyId>
   ```

懷疑 key 外洩時順序相反：先依步驟 4 停用外洩的 key，再依步驟 1 至 3 換上新 key，最後依步驟 5 刪除；期間的匯出上傳與備份會失敗。兩把 key 在同一份 `.env`，主機遭入侵時兩把都要處理。上傳預報檢視的 key 外洩的影響與復原方式見 [ADR-0015 §2.3](../adr/0015-publish-forecast-view-as-static-precomputed-output.md#23-地端到雲端的匯出)，資料層的 key 見 [ADR-0021 §3](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#3-consequences)。

---

## 8. 取得預報檢視網址

預報檢視以 AWS 預設的 `*.cloudfront.net` 網址提供，以 `terraform output` 取得完整的 `https://` 網址：

```bash
terraform output -raw forecast_view_url
```

首次建立 distribution 時，`terraform apply` 會等到 distribution 部署完成才結束，可能需要數分鐘。之後若要確認狀態，以下指令應印出 `Deployed`：

```bash
aws cloudfront get-distribution \
  --id "$(terraform output -raw cloudfront_distribution_id)" \
  --query Distribution.Status --output text
```

bucket 剛建立時 `site/` 與 `published/` 都是空的，缺檔回 403 屬預期結果，不是設定錯誤（原因見[預報檢視的雲端託管 §1](../reference/forecast-view-hosting.md#1-s3-配置與寫入權限)）：

- `site/` 還沒上傳前，首頁 `/` 與 `/history` 回 403。
- `published/` 還沒上傳前，`/published/` 下的 JSON 回 403；第 6 節的地端匯出上傳後，約一分鐘內生效。

### 執行雲端 smoke check

以 `forecast_view_url` 的值，透過 repo 根目錄的 Makefile target 驗證網址符合[預報檢視的雲端託管 §5](../reference/forecast-view-hosting.md#5-部署與驗證)：

```bash
make -C ../.. cloud-smoke ARGS="--base-url $(terraform output -raw forecast_view_url)"
```

腳本只用 Python 標準函式庫，不需先執行 `uv sync`。全部通過時印出 `Forecast View smoke check passed`；任一項未通過時，列出每一項未通過的檢查與實際狀態碼或原因。

`site/` 與 `published/` 上傳前，smoke check 預期會失敗：空的 bucket 讓首頁、`/history` 與兩份 JSON 都回 403，屬上一段所述的預期結果。前端建置產物上傳到 `site/`、地端匯出上傳到 `published/` 之後再執行，結果才有意義。已發布預報的預報時刻距執行當下超過 24 小時也會失敗，表示地端匯出或上傳中斷。

---

## 9. 套用資料層

資料層只由人以第 2 節的短期憑證套用，CI 不套用它；release PR 的 `terraform-plan` job 在它有未套用的變更時失敗，擋下合併。保護資料層的 Deny 在 bootstrap 層，因此同一個 release 也改了 bootstrap 層時，先依第 3 節「之後修改 bootstrap 層時」套用 bootstrap 層。

### 首次與之後的套用

首次與之後的套用步驟相同。首次套用前資料層的 state 不存在，release PR 的 plan 會顯示建立資料層使用者而失敗，這是預期的結果。首次套用前先依下方「寫入與更換氣象署金鑰」寫入金鑰：套用後排程立刻開始，金鑰不存在時氣象署來源的每次執行都會失敗。webhook 網址也要在套用建立通知的變更之前，先依「寫入與更換 Discord webhook 網址」寫入：alarm 建立後很快就會送出第一則通知，網址不存在時這則通知到不了 Discord。

Lambda 的 zip 由 plan 從 `src/` 組出，寫到不進版控的 `infra/terraform/data/build/`，不需要另外建置（[雲端抓取的資源 §3](../reference/cloud-fetch.md#3-lambda)）。

1. **從 release PR 的 head 存下 plan**：在本機 checkout release PR 的 head（`dev`），從 repository 根目錄執行。腳本以第 3 節的 `state.s3.tfbackend` 初始化資料層，資料層的 state 存放在 state bucket 的 `data/terraform.tfstate`，不需要搬移 state。有變更時結束碼為 1，stdout 的摘要列出待套用的資源與 output，確認正是預期的那些：

   ```bash
   scripts/plan_terraform.sh --layer data --no-changes state.s3.tfbackend
   ```

2. **套用剛檢視過的 plan**：

   ```bash
   cd infra/terraform/data
   terraform apply tfplan
   ```

3. **重跑 release PR 的 `terraform-plan` job**：資料層那一步通過後才合併。

4. **確認抓取**：套用後等過下一個排程時刻（台電每 10 分鐘），在 `infra/terraform/data/` 查看 log 與 bucket。log 每次嘗試一行；bucket 依 `source=<來源識別碼>/` 分前綴：

   ```bash
   aws logs tail "$(terraform output -raw fetch_log_group_name)" --since 30m
   aws s3 ls "s3://$(terraform output -raw raw_responses_bucket_name)/" --recursive | tail
   ```

5. **訂閱 email 並確認通知**：首次建立通知的套用之後，依「訂閱 email 通知」訂閱。alarm 建立時還沒有資料，會先進入異常，抓取成功後恢復，因此**每個來源各收到一則異常與一則恢復**，這是預期的結果，不需要處理：Discord 應收到全部，email 從確認訂閱之後開始收。台電在 10 分鐘內、氣象署在一小時內輪到下一次排程，抓取成功後就恢復；之後仍異常的，依[如何處理通知](handle-notifications.md)檢查。

#### AWS 拒絕對齊時鐘的視窗時

alarm 使用對齊時鐘的評估視窗（`evaluation_window`）。套用時 AWS 若以驗證錯誤拒絕它，其他資源已經建立，只缺 alarm。退回預設的滑動視窗：

1. 在修正分支刪除 `infra/terraform/data/notifications.tf` 中 `aws_cloudwatch_metric_alarm.fetch` 的 `evaluation_window` 區塊，以及 `infra/terraform/data/tests/notifications.tftest.hcl` 檢查它的斷言，並更新[雲端抓取的資源 §8](../reference/cloud-fetch.md#8-通知)與[如何處理通知](handle-notifications.md)的預期時間。`onprem_notifications.tf` 的 `aws_cloudwatch_metric_alarm.onprem` 用同一種視窗，一併修改；它的判定方式記在 [Terraform state 與部署權責](../reference/terraform-state-and-deployment.md#地端停擺的通知)。
2. 依「緊急修正與回退」推送、套用，再合進 `main`。
3. 把 AWS 回傳的錯誤與結果記在[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/625)。

退回後 alarm 在缺資料時會多看更早的時段，通知會晚於門檻，晚多久 AWS 沒有載明，以實測為準。

### 寫入與更換氣象署金鑰

氣象署的 `CWA_API_KEY` 放在 SSM 參數 `/shiro-mlops/data/cwa-api-key`（SecureString，使用預設的 `aws/ssm` 金鑰），由人以第 2 節的短期憑證寫入，不經 Terraform，值不進 state。區域與 Lambda 相同。以 `read -rs` 讀入，金鑰不回顯，也不留在 shell 歷史：

```bash
read -rs CWA_API_KEY
aws ssm put-parameter --region ap-northeast-1 \
  --name /shiro-mlops/data/cwa-api-key \
  --type SecureString \
  --value "$CWA_API_KEY"
unset CWA_API_KEY
```

- **更換**：同一個指令加上 `--overwrite`。Lambda 每次執行時讀取參數，不快取，更換後的下一次氣象署執行就用新值，不必重新部署或套用資料層。
- **確認已寫入**：以下指令只顯示參數的版本與最後修改時間，不顯示值：

  ```bash
  aws ssm describe-parameters --region ap-northeast-1 \
    --parameter-filters Key=Name,Values=/shiro-mlops/data/cwa-api-key
  ```

- **金鑰失效時**：氣象署來源每次執行都失敗，log 只記 HTTP 狀態；更換金鑰後下一次排程即恢復。台電來源不讀金鑰，不受影響。

### 寫入與更換 Discord webhook 網址

在 Discord 的伺服器設定 → **整合** → **Webhook** 為接收通知的頻道建立一個 webhook，複製它的網址。網址本身就是憑證，拿到的人都能在該頻道發言，不要貼進 issue、PR 或聊天。它放在 SSM 參數 `/shiro-mlops/data/discord-webhook-url`（SecureString，使用預設的 `aws/ssm` 金鑰），寫入方式與氣象署金鑰相同：

```bash
read -rs DISCORD_WEBHOOK_URL
aws ssm put-parameter --region ap-northeast-1 \
  --name /shiro-mlops/data/discord-webhook-url \
  --type SecureString \
  --value "$DISCORD_WEBHOOK_URL"
unset DISCORD_WEBHOOK_URL
```

- **更換**：同一個指令加上 `--overwrite`。轉送 Lambda 每次執行時讀取參數，下一則通知就用新網址，不必重新部署或套用資料層。網址外洩時，先在 Discord 刪除舊的 webhook，再寫入新的。
- **確認送得到**：套用資料層之後，在 `infra/terraform/data/` 送一則測試訊息，Discord 應收到「收到無法辨識的通知，請查看 email。」，已訂閱的 email 收到 `test`：

  ```bash
  aws sns publish --topic-arn "$(terraform output -raw notifications_topic_arn)" --message test
  ```

  Discord 沒有收到時，依[如何處理通知](handle-notifications.md#收到-email-而-discord-沒有訊息)檢查。

### 訂閱 email 通知

email 的訂閱由人以指令建立，不經 Terraform，位址因此不進 state，也不進 GitHub；之後的 plan 不會因此有差異。在 `infra/terraform/data/` 執行：

1. **訂閱**：回傳的 `SubscriptionArn` 為 `pending confirmation`：

   ```bash
   aws sns subscribe --topic-arn "$(terraform output -raw notifications_topic_arn)" \
     --protocol email --notification-endpoint <email>
   ```

2. **確認**：AWS 寄出確認信，在 48 小時內點選其中的 **Confirm subscription**；逾期後 AWS 會刪除這筆訂閱，要重新訂閱。沒有確認之前收不到任何通知。

3. **檢查**：這個 email 的 `SubscriptionArn` 應是一個 ARN，而不是 `PendingConfirmation`：

   ```bash
   aws sns list-subscriptions-by-topic \
     --topic-arn "$(terraform output -raw notifications_topic_arn)" \
     --query 'Subscriptions[].[Protocol,Endpoint,SubscriptionArn]' --output table
   ```

- **取消訂閱**：以上一步查到的 ARN 執行下列指令。每封通知信的頁尾也有取消訂閱的連結，任何拿到信的人都能點，轉寄通知信前先刪掉它：

  ```bash
  aws sns unsubscribe --subscription-arn <SubscriptionArn>
  ```

### 緊急修正與回退

抓取正在失敗、等不及一般的 release 時：

1. **從已推送的修正分支套用**：修正先推送到 GitHub 的分支，讓套用的程式碼有紀錄可查。在本機 checkout 這個分支，依「首次與之後的套用」的步驟 1、2 plan 並套用，確認 plan 只含預期的變更（通常只有 Lambda 的程式碼與 `CODE_VERSION`）。
2. **隨後經一般流程合進 `main`**：修正分支經 PR 合進 `dev`，再由 release PR 合進 `main`。合回前 release PR 的資料層 plan 會顯示與已套用版本的差異而失敗，合進 `main` 的程式碼等於已套用的版本後才通過（[Terraform state 與部署權責 §6](../reference/terraform-state-and-deployment.md#6-pr-plan)）。

套用後的版本反而出錯時，**回退**：checkout 前一個正常的版本（例如上一次的 `main`），同樣以步驟 1、2 plan 並套用。接著把出錯的變更 revert 並經一般流程合進 `main`，否則下一個 release PR 的資料層 plan 會失敗。

### 清理寫錯的物件

bucket policy 對所有身分拒絕刪除物件與物件版本，管理員也不例外，因此清理前要先暫時改 policy（原因見[雲端抓取的資源 §2](../reference/cloud-fetch.md#2-原始回應-bucket)）。需要清理寫錯的物件時，從 `infra/terraform/data/` 依序執行：

1. **暫時移除刪除的 Deny**：取出目前的 policy，去掉 `DenyObjectDeletion` 後寫回，`DenyWritesWithoutIfNoneMatch` 保留：

   ```bash
   BUCKET="$(terraform output -raw raw_responses_bucket_name)"
   aws s3api get-bucket-policy --bucket "$BUCKET" --query Policy --output text |
     python3 -c 'import json, sys; p = json.load(sys.stdin); p["Statement"] = [s for s in p["Statement"] if s["Sid"] != "DenyObjectDeletion"]; print(json.dumps(p))' \
     > raw-responses-policy.json
   aws s3api put-bucket-policy --bucket "$BUCKET" --policy file://raw-responses-policy.json
   rm raw-responses-policy.json
   ```

2. **刪除指定的版本**：bucket 開啟 versioning，不指定 `--version-id` 只會加上 delete marker，物件仍在；指定 `--version-id` 才是永久刪除。先列出要清理的 key 的版本，再逐一刪除：

   ```bash
   aws s3api list-object-versions --bucket "$BUCKET" --prefix "<key>"
   aws s3api delete-object --bucket "$BUCKET" --key "<key>" --version-id "<VersionId>"
   ```

3. **以套用資料層還原 policy**：在目前已套用的版本（`main`）依「首次與之後的套用」的步驟 1、2 執行；plan 應只顯示更新 `aws_s3_bucket_policy.raw_responses`，套用後 `DenyObjectDeletion` 恢復。release PR 的資料層 plan 也因此回到沒有變更。

### 建立資料層使用者的 access key

地端的每日備份與[原始回應的匯入](../reference/data-contracts.md#9-原始回應的匯入shiro_mlopsraw_import)都用這把 key。access key 由人以 AWS CLI 建立，不經 Terraform，key 因此不進 state。以第 2 節的管理員短期憑證，在 `infra/terraform/data/` 執行：

```bash
aws iam create-access-key \
  --user-name "$(terraform output -raw onprem_user_name)"
```

把回傳的 `AccessKeyId` 與 `SecretAccessKey` 寫入地端主機的 `.env`（勿提交），`BACKUP_S3_BUCKET` 填 `terraform output -raw backups_bucket_name` 的值。`BACKUP_S3_BUCKET` 留空時不備份；填了它卻缺任一個 key 時，備份會失敗：

```dotenv
BACKUP_S3_BUCKET=<backups_bucket_name 輸出值>
DATA_AWS_ACCESS_KEY_ID=<AccessKeyId>
DATA_AWS_SECRET_ACCESS_KEY=<SecretAccessKey>
```

`RAW_RESPONSES_S3_BUCKET`（`terraform output -raw raw_responses_bucket_name` 的值）在切換之前不要填進正式 stack 的 `.env`：填了它的 stack 會改為 S3 匯入模式，不再註冊現行擷取的排程，現行擷取資產也拒絕執行（[Dagster 排程](../reference/dagster-schedules.md#擷取模式)）。要先試匯入時，另備一份環境變數，並以 `--database` 指向臨時資料庫。

確認這把 key 列得出原始回應；同樣在 `infra/terraform/data/` 執行，應印出至多一個物件：

```bash
AWS_ACCESS_KEY_ID=<AccessKeyId> AWS_SECRET_ACCESS_KEY=<SecretAccessKey> \
  aws s3api list-objects-v2 --bucket "$(terraform output -raw raw_responses_bucket_name)" \
  --prefix "source=cwa_observation/" --max-items 1
```

確認 key 只能新增備份。以新 key 依序執行四個指令：第一個應成功並印出 `ETag`；第二個寫入同一個 key，應回 `PreconditionFailed`；第三個不帶條件標頭，第四個讀取，都應回 `AccessDenied`：

```bash
BUCKET="$(terraform output -raw backups_bucket_name)"
echo '{}' > /tmp/probe.json
export AWS_ACCESS_KEY_ID=<AccessKeyId> AWS_SECRET_ACCESS_KEY=<SecretAccessKey>
aws s3api put-object --bucket "$BUCKET" --key probe.json --body /tmp/probe.json --if-none-match '*'
aws s3api put-object --bucket "$BUCKET" --key probe.json --body /tmp/probe.json --if-none-match '*'
aws s3api put-object --bucket "$BUCKET" --key probe-2.json --body /tmp/probe.json
aws s3api get-object --bucket "$BUCKET" --key probe.json /tmp/probe-read.json
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
```

以環境變數設定的 key 優先於 `AWS_PROFILE`，`unset` 之後恢復使用管理員憑證。以管理員憑證刪除 `probe.json` 的版本：

```bash
aws s3api delete-object --bucket "$BUCKET" --key probe.json \
  --version-id "$(aws s3api list-object-versions --bucket "$BUCKET" --prefix probe.json \
    --query 'Versions[0].VersionId' --output text)"
```

最後在地端專案根目錄重建 `dagster-webserver` 容器，在 Dagster UI 開啟 `on_prem_backup_schedule`，並手動備份一次：

```bash
docker compose --env-file .env -f docker/docker-compose.yml up -d --force-recreate dagster-webserver
make backup
make smoke-check
```

`make backup` 的輸出應有一行 `stored dumps/daily/...`，列出 dump 的大小與上傳的檔案數；smoke check 的 `on-prem backup` 應為 `PASS`。

### 啟用地端匯入與備份的通知

主機在匯入與備份成功時各送一個訊號到 CloudWatch，訊號中斷太久時由雲端的 alarm 通知（[Terraform state 與部署權責](../reference/terraform-state-and-deployment.md#地端停擺的通知)）。開關與兩個 alarm 預設都關閉，依序啟用。

#### 在主機開啟訊號

先套用資料層，資料層使用者才有送出訊號的權限；也要先完成上一節，訊號用同一把 key。

1. **在主機的 `.env` 開啟**。只有主機可以開啟：另一個 stack 的訊號會蓋掉主機停擺的事實。

   ```dotenv
   SUCCESS_SIGNALS_ENABLED=true
   ```

2. **重建容器並手動備份一次**，從地端專案根目錄執行。輸出應有 `stored dumps/daily/...`，而且沒有 `was not sent to CloudWatch`；有這行警告時，依[如何處理通知](handle-notifications.md#地端匯入停擺)的第 4 步處理：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml up -d --force-recreate dagster-webserver
   make backup
   ```

3. **確認 metric 有資料點**，在 `infra/terraform/data/` 以管理員憑證執行，送出幾分鐘後應列出至少一筆。匯入的 metric 是 `ImportSucceeded`，主機切換為從 S3 匯入、且六個來源都已驗證之後才會有：

   ```bash
   aws cloudwatch get-metric-statistics --region ap-northeast-1 \
     --namespace ShiroMlops/OnPrem --metric-name BackupSucceeded \
     --start-time "$(date -u -d '24 hours ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)" \
     --period 3600 --statistics Sum
   ```

#### 啟用 alarm

兩個 alarm 各自啟用；對應的 metric 有資料點之後才啟用，否則 alarm 一建立就進入異常並送出通知。匯入的 alarm 因此要等主機切換為從 S3 匯入之後。

1. **開 PR 修改 repo 裡的值**：在 `infra/terraform/data/variables.tf` 把 `onprem_import_alarm_enabled` 或 `onprem_backup_alarm_enabled` 的 `default` 改為 `true`，並同步更新 `infra/terraform/data/tests/notifications.tftest.hcl` 的 `neither_on_prem_alarm_exists_by_default` 所預期的預設值與 alarm。不要用本機的 `.tfvars` 或 `-var`：release PR 的 plan 讀不到它們，會一直顯示差異而失敗。

2. **套用**：PR 合進 `dev` 之後，依「首次與之後的套用」的步驟 1 至 3 套用。plan 應只新增所啟用的 `aws_cloudwatch_metric_alarm.onprem`。套用前再執行一次上面的第 3 步，確認最近 24 小時（備份為 48 小時）內有資料點，而且它所在的整點小時已經結束：alarm 只計入已結束的小時。

3. **確認狀態為正常**，應為 `OK`。匯入的 alarm 幾分鐘內就有結果；備份的 alarm 每小時只評估一次，最多等一小時，在那之前是 `INSUFFICIENT_DATA`：

   ```bash
   aws cloudwatch describe-alarms --region ap-northeast-1 \
     --alarm-name-prefix shiro-mlops-data-onprem- \
     --query 'MetricAlarms[].[AlarmName,StateValue,StateUpdatedTimestamp]' --output table
   ```

   第一次進入 `OK` 也會送出一則「恢復」的通知，這是預期的結果。

4. **確認沒有殘留差異**：立刻再執行「首次與之後的套用」的步驟 1，應印出沒有變更，結束碼為 0。

要停用時，以同樣的步驟把值改回 `false`。

---

## 10. 資源銷毀 (Teardown)

先拆資料層與主設定，最後拆 bootstrap 層：兩者的 state 都存放在 bootstrap 層的 state bucket，主設定引用的 OIDC provider 也由 bootstrap 層建立。資料層與主設定互不依賴，順序不拘。指令都以第 2 節的短期憑證執行。

### 拆除資料層

從 `infra/terraform/data/` 執行。原始回應 bucket 是抓取結果唯一的一份，拆除會永久刪除所有原始回應；備份 bucket 存放地端自產資料在主機以外唯一的一份。確認兩者都不再需要後才執行。

1. **以 S3 backend 初始化**：在這個目錄還沒以 S3 backend 初始化過時（例如新的 clone）：

   ```bash
   terraform init -backend-config=../state.s3.tfbackend
   ```

2. **刪除資料層使用者的 access key**：使用者仍有 key 時 `terraform destroy` 無法刪除它。列出所有 key 後逐一刪除：

   ```bash
   aws iam list-access-keys \
     --user-name "$(terraform output -raw onprem_user_name)"
   aws iam delete-access-key \
     --user-name "$(terraform output -raw onprem_user_name)" \
     --access-key-id <AccessKeyId>
   ```

3. **停止寫入並清空原始回應 bucket**：先只銷毀排程，避免清空時又寫入新物件；再刪除 bucket policy（它拒絕刪除物件），最後逐一刪除所有物件版本與 delete marker，指定 `--version-id` 是永久刪除：

   ```bash
   terraform destroy -target=aws_scheduler_schedule.fetch
   # 等 20 分鐘
   BUCKET="$(terraform output -raw raw_responses_bucket_name)"
   aws s3api delete-bucket-policy --bucket "$BUCKET"
   aws s3api list-object-versions --bucket "$BUCKET" \
       --query '[Versions, DeleteMarkers][][].[Key, VersionId]' --output text |
     while read -r key version; do
       aws s3api delete-object --bucket "$BUCKET" --key "$key" --version-id "$version"
     done
   ```

   銷毀排程後已排入的執行與 Lambda 的非同步重送仍可能寫入，事件最多保留 10 分鐘、每次執行最多約 9 分鐘，因此銷毀排程後等 20 分鐘再清空。清空後再執行一次 `list-object-versions`，應沒有任何輸出。

4. **清空備份 bucket**：步驟 2 已刪除地端的 key，不會再有新的備份。它的 bucket policy 不擋刪除，直接逐一刪除所有物件版本與 delete marker：

   ```bash
   BUCKET="$(terraform output -raw backups_bucket_name)"
   aws s3api list-object-versions --bucket "$BUCKET" \
       --query '[Versions, DeleteMarkers][][].[Key, VersionId]' --output text |
     while read -r key version; do
       aws s3api delete-object --bucket "$BUCKET" --key "$key" --version-id "$version"
     done
   ```

5. **解除 `prevent_destroy`**：兩個 bucket 都設有 `prevent_destroy`，任何會刪除它們的 plan 都失敗。在本機把 `raw_responses.tf` 中 `aws_s3_bucket.raw_responses` 與 `backups.tf` 中 `aws_s3_bucket.backups` 的 `prevent_destroy = true` 改為 `false`；這個修改只為這次拆除，不提交。

6. **銷毀資源**：

   ```bash
   terraform destroy
   ```

   排程停止後到 alarm 銷毀之前，可能收到抓取中斷的通知，不需要處理。氣象署金鑰與 Discord webhook 網址的 SSM 參數不由 Terraform 管理，要另外刪除：

   ```bash
   aws ssm delete-parameters --region ap-northeast-1 \
     --names /shiro-mlops/data/cwa-api-key /shiro-mlops/data/discord-webhook-url
   ```

### 拆除主設定

從 `infra/terraform/` 執行：

1. **刪除地端 access key**：Terraform 不管理 access key，使用者仍有 key 時 `terraform destroy` 無法刪除該使用者。以第 7 節步驟 4 的 `list-access-keys` 列出所有 key，再以步驟 5 的 `delete-access-key` 逐一刪除。

2. **銷毀資源**：

   ```bash
   terraform destroy
   ```

distribution 須先停用才能刪除，`terraform destroy` 會自動停用並等它完成，可能需要數分鐘。`environment` 為 `dev` 以外的值時，bucket 不會強制刪除；須先清空 bucket（含所有舊版本）才能銷毀。

### 拆除 bootstrap 層

從 `infra/terraform/bootstrap/` 執行。state bucket 存放 bootstrap 層自己的 state，因此先把 state 搬回本機，再清空並刪除 bucket。

1. **把 state 搬回本機**：在這個目錄還沒以 S3 backend 初始化過時（例如新的 clone），先執行 `terraform init -backend-config=../state.s3.tfbackend`。接著建立第 3 節步驟 1 的 `backend_override.tf`，再以 `-migrate-state` 初始化，詢問是否複製既有 state 時回答 `yes`：

   ```bash
   cat <<'EOF' > backend_override.tf
   terraform {
     backend "local" {}
   }
   EOF
   terraform init -migrate-state
   ```

2. **清空 state bucket**：bucket 開啟 versioning，須逐一刪除所有物件版本與 delete marker；指定 `--version-id` 是永久刪除：

   ```bash
   BUCKET="$(terraform output -raw state_bucket_name)"
   aws s3api list-object-versions --bucket "$BUCKET" \
       --query '[Versions, DeleteMarkers][][].[Key, VersionId]' --output text |
     while read -r key version; do
       aws s3api delete-object --bucket "$BUCKET" --key "$key" --version-id "$version"
     done
   ```

   再執行一次 `list-object-versions`，應沒有任何輸出。

3. **銷毀資源**：

   ```bash
   terraform destroy
   ```

4. **刪除本機檔案**：

   ```bash
   rm backend_override.tf ../state.s3.tfbackend terraform.tfstate terraform.tfstate.backup
   ```
