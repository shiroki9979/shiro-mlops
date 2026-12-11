# 過渡期 Cloudflare Worker 的部署與拆除

> - Created: 2026-12-08
> - Last Updated: 2026-12-11
> - Related: [GitHub #496](https://github.com/shiroki9979/shiro-mlops/issues/496)、[預報檢視的雲端託管 §7](../../docs/reference/forecast-view-hosting.md#7-過渡期託管cloudflare-worker)

CloudFront 開通前，依本文件把預報檢視部署到 Cloudflare Worker，並在開通後拆除。設計與它和 CloudFront 的差異見[預報檢視的雲端託管 §7](../../docs/reference/forecast-view-hosting.md#7-過渡期託管cloudflare-worker)。

除特別註明外，指令都在本目錄（`infra/cloudflare-interim/`）執行。AWS 指令使用[部署指南第 2 節](../../docs/how-to/deploy-aws-infrastructure.md#2-以-iam-identity-center-取得管理員短期憑證)的管理員短期憑證（`export AWS_PROFILE=shiro-admin`）；主設定的 `terraform` 輸出以 `-chdir=../terraform` 讀取。

## 1. 前置準備

- 已完成部署指南第 1 到 4 節：S3 bucket 已建立。只有 CloudFront distribution 與 bucket policy 尚未建立。
- 已註冊 Cloudflare 帳號。Workers Free 方案即可，不需要購買網域。
- 確認 `wrangler.jsonc` 的 `AWS_REGION` 與 `terraform -chdir=../terraform output -raw aws_region` 相同。
- 在 repo 根目錄建置預報檢視，再回到本目錄安裝相依套件：

  ```bash
  make -C ../.. frontend-build
  ```

  ```bash
  npm ci
  ```

## 2. 建立唯讀 IAM 使用者

這個使用者只能讀取 `published/*`，供 Worker 讀 S3 使用。它不放進 Terraform，原因見[預報檢視的雲端託管 §7](../../docs/reference/forecast-view-hosting.md#7-過渡期託管cloudflare-worker)。

```bash
BUCKET="$(terraform -chdir=../terraform output -raw s3_bucket_name)"
```

```bash
aws iam create-user --user-name shiro-mlops-forecast-view-reader
```

```bash
aws iam put-user-policy \
  --user-name shiro-mlops-forecast-view-reader \
  --policy-name read-published \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"s3:GetObject\",\"Resource\":\"arn:aws:s3:::${BUCKET}/published/*\"}]}"
```

## 3. 首次部署

登入 Cloudflare。指令會開啟瀏覽器請你授權：

```bash
npx wrangler login
```

授權後 wrangler 會等瀏覽器連回本機的 `localhost:8976`。如果瀏覽器和終端機不在同一台機器，或這個連線被擋住，登入會卡住。這時改用 API token：

1. 在 Cloudflare 主控台的「My Profile → API Tokens」以「Edit Cloudflare Workers」範本建立 token，並設定到期日。token 值只會顯示一次。
2. 在要執行 wrangler 的 shell 設定環境變數。`read -rs` 讀入時不會顯示在畫面上，也不會留在 shell 歷史裡：

   ```bash
   read -rs CLOUDFLARE_API_TOKEN && export CLOUDFLARE_API_TOKEN
   ```

關掉終端機後，token 值就不在了。之後執行 `npm run deploy` 或 `wrangler secret put` 前，要在主控台 Roll 這個 token 取得新值，再設定一次。token 過期時重建一個新的。

部署。第一次部署時，wrangler 會請你為帳號選一個 `workers.dev` 子網域。完成後印出 Worker 的網址 `https://shiro-mlops-forecast-view.<子網域>.workers.dev`：

```bash
npm run deploy
```

部署時，wrangler 會先執行 `scripts/prepare-assets.mjs`，把預報檢視的建置產物與 `_headers` 複製到 `.assets/`。這時還沒設定 secret，所以 `/published/*` 會回 502。

## 4. 設定 Worker secret

建立 access key 後，直接傳給 `wrangler secret put`，key 不會出現在畫面上。這幾個指令要在同一個 shell 依序執行，`BUCKET` 沿用第 2 節設定的值：

```bash
printf '%s' "$BUCKET" | npx wrangler secret put S3_BUCKET
```

```bash
read -r KEY_ID KEY_SECRET < <(aws iam create-access-key \
  --user-name shiro-mlops-forecast-view-reader \
  --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)
```

```bash
printf '%s' "$KEY_ID" | npx wrangler secret put AWS_ACCESS_KEY_ID
```

```bash
printf '%s' "$KEY_SECRET" | npx wrangler secret put AWS_SECRET_ACCESS_KEY
```

再確認這把 key 不能寫入。指令應回 `AccessDenied`：

```bash
echo '{}' > /tmp/probe.json
AWS_ACCESS_KEY_ID="$KEY_ID" AWS_SECRET_ACCESS_KEY="$KEY_SECRET" \
  aws s3 cp /tmp/probe.json "s3://$BUCKET/published/probe.json"
```

```bash
unset KEY_ID KEY_SECRET
```

每次執行 `secret put`，Worker 都會部署一個新版本，不需要再執行 `npm run deploy`。

## 5. 驗證

部署指南第 6 節的地端匯出上傳 `published/` 之後，以第 3 節印出的網址執行雲端 smoke check：

```bash
make -C ../.. cloud-smoke ARGS="--base-url https://shiro-mlops-forecast-view.<子網域>.workers.dev"
```

全部通過時印出 `Forecast View smoke check passed`。`/published/*` 回 502 時，以 `npx wrangler tail` 查看 S3 的錯誤代碼。

## 6. 更新前端

CI 只把前端上傳到 S3 的 `site/`，不會更新 Worker。前端變更合併到 `main` 後，切到 `main` 重新建置並部署：

```bash
make -C ../.. frontend-build
```

```bash
npm run deploy
```

## 7. 本機預覽

建立 `.dev.vars`（已列入 `.gitignore`），填入與第 4 節相同的三個值：

```dotenv
S3_BUCKET=<s3_bucket_name 輸出值>
AWS_ACCESS_KEY_ID=<AccessKeyId>
AWS_SECRET_ACCESS_KEY=<SecretAccessKey>
```

```bash
npm run dev
```

## 8. 拆除

CloudFront 開通、部署指南第 4 到 8 節完成後，依下列步驟拆除（[GitHub #496](https://github.com/shiroki9979/shiro-mlops/issues/496)）：

1. 刪除 Worker：

   ```bash
   npx wrangler delete
   ```

2. 列出唯讀使用者的 access key，逐一刪除：

   ```bash
   aws iam list-access-keys --user-name shiro-mlops-forecast-view-reader
   ```

   ```bash
   aws iam delete-access-key --user-name shiro-mlops-forecast-view-reader --access-key-id <AccessKeyId>
   ```

3. 刪除 policy 與使用者：

   ```bash
   aws iam delete-user-policy --user-name shiro-mlops-forecast-view-reader --policy-name read-published
   ```

   ```bash
   aws iam delete-user --user-name shiro-mlops-forecast-view-reader
   ```

4. 開一個 PR 刪除本目錄、[預報檢視的雲端託管 §7](../../docs/reference/forecast-view-hosting.md#7-過渡期託管cloudflare-worker) 與 `scripts/infra_check.sh` 中標 `TODO(#496)` 的段落。以 `git grep -n '#496'` 確認沒有殘留。
