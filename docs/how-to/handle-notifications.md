# 如何處理通知

> - Created: 2027-01-01
> - Last Updated: 2027-01-01
> - Related: [ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md)、[GitHub #599](https://github.com/shiroki9979/shiro-mlops/issues/599)

收到資料層的通知時，維護者可依本指南判斷它代表什麼、先查什麼、恢復時會收到什麼。同一則通知會同時送到 email 與 Discord；異常與恢復各通知一次，異常持續期間不會重複提醒。通知的設定與判定方式見[雲端抓取的資源 §8](../reference/cloud-fetch.md#8-通知)，決策與理由見 [ADR-0021 §2.9](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#29-失敗時主動通知)，webhook 網址與 email 訂閱的設定見[部署指南 §9](deploy-aws-infrastructure.md#9-套用資料層)。

以下指令以[部署指南 §2](deploy-aws-infrastructure.md#2-以-iam-identity-center-取得管理員短期憑證)的管理員短期憑證，在 `infra/terraform/data/` 執行，標明「從 repository 根目錄」的除外。新的 clone 要先依部署指南 §9 以 S3 backend 初始化這個目錄。

---

## 抓取中斷

### 這則通知代表什麼

項目是「外部資料的雲端抓取：`<來源識別碼>`」。狀態為「異常」時，這個來源在門檻時間內沒有任何一次抓取同時做到收到 HTTP 200、格式正確並存進 S3。錯過的資料多半補不回來：台電與氣象署都只提供當下的內容。

| 來源 | 門檻 | 預期收到通知的時間 |
| :--- | :--- | :--- |
| 台電（`taipower_*`，三個） | 60 分鐘 | 最後一次成功後約 65 分鐘 |
| 氣象署（`cwa_*`，三個） | 180 分鐘 | 最後一次成功後約 185 分鐘 |

預期的時間由設定推得，以[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/625)的實測為準。

### 先查什麼

把 `SOURCE` 設為通知裡的來源識別碼，依序檢查：

```bash
SOURCE=cwa_observation
```

1. **看有幾個來源異常**。只有一個，多半是來源本身的問題；氣象署三個一起，先懷疑金鑰；六個一起，先懷疑排程、Lambda 或 AWS 帳號：

   ```bash
   aws cloudwatch describe-alarms --alarm-name-prefix shiro-mlops-data-fetch- \
     --query 'MetricAlarms[].[AlarmName,StateValue,StateUpdatedTimestamp]' --output table
   ```

2. **看抓取 Lambda 的 log**。每次嘗試一行：

   ```bash
   aws logs tail "$(terraform output -raw fetch_log_group_name)" --since 4h \
     --filter-pattern "\"$SOURCE\""
   ```

   | log 的內容 | 代表 | 處理 |
   | :--- | :--- | :--- |
   | `failed: HTTP 401` 或 `HTTP 403`（氣象署） | 金鑰失效 | [更換氣象署金鑰](deploy-aws-infrastructure.md#寫入與更換氣象署金鑰) |
   | `failed: HTTP 5xx`、`TimeoutError`、`URLError` | 來源沒有回應或連不上 | 做第 3 步；來源恢復後會自行恢復 |
   | `saved … (format check: mismatch)` | 來源回傳了格式不對的內容，例如維護頁 | 做第 3 步；回應已存進 S3，可下載查看 |
   | `saved … (format check: match)`，接著 `its success metric was not sent` | 資料有抓到，只是訊號沒有送出 | 依該行的錯誤代碼檢查 Lambda 角色的權限 |
   | 沒有任何一行 | Lambda 沒有執行，或一開始就失敗 | 做第 4 步，並去掉 `--filter-pattern` 再看一次 log |

3. **確認來源本身是否正常**。從 repository 根目錄以同一支程式在本機抓一次，寫進暫存目錄；氣象署的來源要先設定環境變數 `CWA_API_KEY`：

   ```bash
   uv run python -m shiro_mlops.raw_responses --source "$SOURCE" --output-dir "$(mktemp -d)"
   ```

   本機也失敗，就是來源的問題，只能等它恢復；本機成功而雲端失敗，問題在雲端這一側。

4. **確認排程是否啟用**，應印出 `ENABLED`：

   ```bash
   aws scheduler get-schedule --name "shiro-mlops-data-fetch-$SOURCE" --query State --output text
   ```

   不是 `ENABLED`，或排程不存在時，依[部署指南 §9](deploy-aws-infrastructure.md#首次與之後的套用) plan 資料層，找出與 repo 的差異再套用。

需要改程式才能恢復時，依[部署指南的「緊急修正與回退」](deploy-aws-infrastructure.md#緊急修正與回退)處理。

### 恢復時會收到什麼

下一次抓取成功後 5 分鐘內，email 與 Discord 各收到一則狀態為「恢復」的通知，項目與異常時相同。已經抓取成功超過 10 分鐘仍沒有收到時，先以上面第 1 步的指令確認狀態是否已回到 `OK`；已是 `OK` 而只缺 Discord 時，見下一節。

---

## 收到 email 而 Discord 沒有訊息

轉送到 Discord 的 Lambda 出了問題。它失敗時不會另外通知，只有 email 會到。email 的說明欄有同樣的項目與連結，先照它處理，再回來修轉送。

1. **看轉送 Lambda 的 log**：

   ```bash
   aws logs tail "$(terraform output -raw notify_discord_log_group_name)" --since 3h
   ```

   | log 的內容 | 代表 | 處理 |
   | :--- | :--- | :--- |
   | `HTTP 404` 或 `HTTP 401` | webhook 已被刪除或網址不對 | 在 Discord 重建 webhook，再[更換網址](deploy-aws-infrastructure.md#寫入與更換-discord-webhook-網址) |
   | `the webhook URL is not a valid https URL` | 參數的值不完整，或混入空白與換行 | 重新寫入網址 |
   | `ParameterNotFound` | 參數還沒寫入 | 寫入網址 |
   | `HTTP 429`、`HTTP 5xx`、`TimeoutError`、`URLError` | Discord 限流或暫時無法連線；Lambda 會再重送最多兩次，之後放棄 | 查看 [Discord 的狀態頁](https://discordstatus.com/)，不需要改設定 |
   | 沒有任何一行 | SNS 沒有呼叫 Lambda | 做第 2 步 |

2. **確認 Lambda 仍訂閱 topic**。應有一筆 `Protocol` 為 `lambda` 的訂閱；沒有時重新 plan 並套用資料層：

   ```bash
   aws sns list-subscriptions-by-topic \
     --topic-arn "$(terraform output -raw notifications_topic_arn)" \
     --query 'Subscriptions[].[Protocol,SubscriptionArn]' --output table
   ```

3. **修好後送一則測試訊息**。它不是 alarm 的狀態改變，所以 email 收到 `test`，Discord 收到固定的「收到無法辨識的通知，請查看 email。」，兩邊都收到就是修好了：

   ```bash
   aws sns publish --topic-arn "$(terraform output -raw notifications_topic_arn)" --message test
   ```

錯過的訊息不會補送。
