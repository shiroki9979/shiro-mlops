# 如何處理通知

> - Created: 2027-01-01
> - Last Updated: 2027-01-01
> - Related: [ADR-0021](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md)、[GitHub #599](https://github.com/shiroki9979/shiro-mlops/issues/599)、[GitHub #600](https://github.com/shiroki9979/shiro-mlops/issues/600)

收到資料層的通知時，維護者可依本指南判斷它代表什麼、先查什麼、恢復時會收到什麼。同一則通知會同時送到 email 與 Discord；異常與恢復各通知一次，異常持續期間不會重複提醒。雲端抓取的通知設定與判定方式見[雲端抓取的資源 §8](../reference/cloud-fetch.md#8-通知)，地端匯入與備份的見 [Terraform state 與部署權責](../reference/terraform-state-and-deployment.md#地端停擺的通知)，決策與理由見 [ADR-0021 §2.9](../adr/0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md#29-失敗時主動通知)，webhook 網址與 email 訂閱的設定見[部署指南 §9](deploy-aws-infrastructure.md#9-套用資料層)。

以下指令以[部署指南 §2](deploy-aws-infrastructure.md#2-以-iam-identity-center-取得管理員短期憑證)的管理員短期憑證，在 `infra/terraform/data/` 執行，標明「從 repository 根目錄」的除外。新的 clone 要先依部署指南 §9 以 S3 backend 初始化這個目錄。

---

## 抓取中斷

### 這則通知代表什麼

項目是「外部資料的雲端抓取：`<來源識別碼>`」。狀態為「異常」時，這個來源在門檻時間內沒有任何一次抓取同時做到收到 HTTP 200、格式正確並存進 S3。錯過的資料多半補不回來：台電與氣象署都只提供當下的內容。

| 來源 | 門檻 | 預期收到通知的時間 |
| :--- | :--- | :--- |
| 台電（`taipower_*`，三個） | 60 分鐘 | 最後一次成功後約 65 分鐘 |
| 氣象署（`cwa_*`，三個） | 180 分鐘 | 最後一次成功後約 185 分鐘 |

門檻與時間的由來見[雲端抓取的資源 §8](../reference/cloud-fetch.md#8-通知)，以[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/625)的實測為準。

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
   | `saved … (format check: match)`，接著 `its success metric was not sent` | 資料有抓到，只是訊號沒有送出 | 錯誤代碼是 `AccessDenied` 時，檢查 Lambda 角色的權限；`within 10 seconds` 或連線錯誤是暫時連不到 CloudWatch，等下一次抓取 |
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

下一次抓取成功後約 5 至 6 分鐘，email 與 Discord 各收到一則狀態為「恢復」的通知，項目與異常時相同；時間同樣以[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/625)的實測為準。已經抓取成功超過 10 分鐘仍沒有收到時，先以上面第 1 步的指令確認狀態是否已回到 `OK`；已是 `OK` 而只缺 Discord 時，見下一節。

---

## 地端匯入停擺

### 匯入停擺代表什麼

項目是「地端匯入」。狀態為「異常」時，主機連續 24 小時沒有任何一次匯入同時做到從 S3 讀取、寫進正式的資料庫、六個來源都已驗證。雲端的抓取不受影響，原始回應仍存在 S3，恢復匯入後會補齊；在那之前，訓練會失敗，已發布預報可能降級或缺漏。

- **預期收到通知的時間**：最後一次成功的匯入之後 24 至 25 小時。實際觸發可能晚於門檻，量到的值由[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/624)補在這裡。
- **計畫中的停機**超過 24 小時也會收到，不需要處理；主機恢復並匯入成功後會收到恢復的通知。
- **只通知一次**：異常與恢復各發一次，中間不重複提醒。主機仍停著時，超過 48 小時另會收到「地端備份」的通知，它是同一次停擺的第二次提醒。

### 匯入停擺時先查什麼

第一步都是查看主機。在主機的專案根目錄執行：

1. **主機是否開機、Dagster 是否在執行**。主機連不上就先開機；`dagster-webserver` 應為 `running`，不是的話以 `make compose-up` 啟動：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml ps
   ```

   容器在執行而 Dagster UI 沒有新的 run 時，是排程的 daemon 停了，重新啟動容器：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml restart dagster-webserver
   ```

2. **smoke check 與匯入狀態**：

   ```bash
   make smoke-check
   ```

   先看 `last import`，它回報最近一次匯入怎麼結束：

   | `last import` 的內容 | 代表 | 處理 |
   | :--- | :--- | :--- |
   | `failed` | 匯入無法執行；後面是結束時刻與原因，這時各來源的狀態可能是先前的匯入留下的 | 依原因處理：指出變數名稱是 `.env` 缺 key，例外型別是資料庫連不上或出錯。再做第 3 步 |
   | `no import recorded` | 這個資料庫還沒有記過任何匯入 | 做第 3 步，並確認讀擷取資料的排程已開啟 |
   | `completed`，但結束時刻早於 24 小時 | 沒有匯入在執行，或匯入沒有留下結局 | 在 Dagster UI 看排程是否開啟，以及最近的 run 的錯誤與 `raw_import_result` |
   | `completed`，結束時刻在 24 小時內 | 匯入有做完 | 看下面各來源的狀態 |

   再看每個來源的 `import <來源識別碼>`：

   | `import <來源識別碼>` 的內容 | 代表 | 處理 |
   | :--- | :--- | :--- |
   | `never imported` | 這個來源還沒有匯入過 | 做第 3 步 |
   | `unreachable` | 連不到 S3，或 key 被拒絕 | 檢查主機的網路，並確認 `.env` 的 `DATA_AWS_*` 仍有效（[輪替 key](deploy-aws-infrastructure.md#7-輪替地端-access-key)） |
   | `inconsistent` | 有物件寫不進資料庫或鏡像，或與帳本不同 | 依最後錯誤的種類處理（[資料契約 §9](../reference/data-contracts.md#9-原始回應的匯入shiro_mlopsraw_import)），再做第 3 步 |
   | 全部 `verified`，最後驗證時刻也在 24 小時內 | 匯入正常，只是訊號沒有送出 | 做第 4 步 |

   只有一行 `import states` 時：`not enabled` 是 `.env` 沒有設定 `RAW_RESPONSES_S3_BUCKET`，主機不從 S3 匯入；`FAIL` 是讀不到資料庫裡的匯入狀態，依後面的原因檢查資料庫。

   只有一個來源未驗證也會觸發這則通知，即使沒有任何操作讀它。

3. **手動匯入一次**，印出每個來源的狀態；全部是 `verified` 時結束碼為 0，也會送出訊號：

   ```bash
   docker compose --env-file .env -f docker/docker-compose.yml exec dagster-webserver \
     python -m shiro_mlops.raw_import --full-comparison
   ```

4. **確認訊號有送出**。第 3 步的輸出若有 `ImportSucceeded was not sent to CloudWatch`，後面就是原因：`AccessDenied` 是資料層使用者缺少權限，重新 plan 並套用資料層；指出變數名稱是 `.env` 缺 key；其餘是主機連不到 CloudWatch。沒有這行警告而仍然異常時，確認 `.env` 的 `SUCCESS_SIGNALS_ENABLED` 為 `true`，且容器在修改之後重建過。

### 匯入恢復時會收到什麼

下一次成功的匯入之後約一小時內，email 與 Discord 各收到一則狀態為「恢復」的通知。

---

## 地端備份停擺

### 備份停擺代表什麼

項目是「地端備份」。狀態為「異常」時，主機連續 48 小時沒有任何一次成功的備份。地端自產的資料（已發布預報、平台紀錄、模型）在主機以外只有備份這一份，主機若在此時損壞，最後一次備份之後的資料無法復原。

- **先看有沒有「地端匯入」的通知**：主機停擺超過 48 小時時，兩者都會收到，這則是第二次提醒，恢復主機即可。只收到這一則，問題在備份本身。
- **預期收到通知的時間**：最後一次成功的備份之後 48 至 50 小時。備份在每日 04:45 開始，通常是兩天後的 05:00 至 06:00（台灣時間）。實際觸發可能晚於門檻，量到的值由[營運驗收](https://github.com/shiroki9979/shiro-mlops/issues/624)補在這裡。
- **計畫中的停機**超過 48 小時也會收到，不需要處理。
- **只通知一次**：異常與恢復各發一次，中間不重複提醒。
- **很快就恢復的一對通知**：前一天的備份失敗，當天的備份又拖過 05:00 才完成時，會先收到異常，一兩個小時後恢復。查前一天失敗的原因即可。

### 備份停擺時先查什麼

第一步都是查看主機。在主機的專案根目錄執行：

1. **主機是否開機、Dagster 是否在執行**：同[地端匯入停擺](#地端匯入停擺)的第 1 步。

2. **smoke check**：看 `on-prem backup` 這一行，以及 `on_prem_backup_schedule` 是否已開啟：

   ```bash
   make smoke-check
   ```

3. **備份 job 最近的 run**：在 Dagster UI 開啟 `on_prem_backup_job` 的 **Runs**：

   | 情形 | 代表 | 處理 |
   | :--- | :--- | :--- |
   | 沒有新的 run | 排程未開啟，或 Dagster 曾停止 | 開啟 `on_prem_backup_schedule`，再做第 4 步 |
   | run 失敗，訊息為 `pg_dump exited with …` | 資料庫匯不出來 | 依訊息檢查資料庫與磁碟空間 |
   | run 失敗，訊息提到 `AccessDenied` 或 `DATA_AWS_*` | key 失效或沒有設定 | [輪替 key](deploy-aws-infrastructure.md#7-輪替地端-access-key)，或[補上 key](deploy-aws-infrastructure.md#建立資料層使用者的-access-key) |
   | run 成功，但沒有 `stored dumps/daily/…` | `BACKUP_S3_BUCKET` 是空的 | [填入 bucket 名稱](deploy-aws-infrastructure.md#建立資料層使用者的-access-key) |
   | run 成功，也有 `stored dumps/daily/…` | 備份正常，只是訊號沒有送出 | 做第 4 步，查看警告 |

4. **手動備份一次**，成功時印出 `stored dumps/daily/…`，也會送出訊號：

   ```bash
   make backup
   ```

   輸出若有 `BackupSucceeded was not sent to CloudWatch`，原因的判讀同[地端匯入停擺](#地端匯入停擺)的第 4 步。

### 備份恢復時會收到什麼

下一次成功的備份之後約兩小時內，email 與 Discord 各收到一則狀態為「恢復」的通知。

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
