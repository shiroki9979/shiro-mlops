# 颱風警報與停班停課公告的取得方式調查

> - Created: 2026-11-22
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #250](https://github.com/shiroki9979/shiro-mlops/issues/250)、[GitHub #247](https://github.com/shiroki9979/shiro-mlops/issues/247)

本調查對應 [#250](https://github.com/shiroki9979/shiro-mlops/issues/250) 調查颱風警報與停班停課公告的取得方式（地圖 [#247](https://github.com/shiroki9979/shiro-mlops/issues/247) M10 預報實績回顧）。

結論先講：**颱風警報可沿用現有 CWA 授權碼以排程擷取，但開放資料只給「目前」狀態、沒有短期過去資料 API，必須從開始擷取起自己累積；停班停課沒有官方結構化 API，人事總處只有 HTML 頁面與逐日 HTML 存檔，其開放資料集實際指向需會員登入的 NCDR CAP 饋送。** 兩者都能自動取得並以顯名方式儲存與引用；M6 之後的回溯只能靠颱風資料庫網頁、人事總處逐日存檔或 NCDR 會員歷史下載。

本文只整理事實與取捨，不設計擷取管線。查證日期皆為 2026-11-22。CWA 開放資料平台與 NCDR 網站是前端渲染的單頁應用，「頁面」欄位的內容取自該頁載入的官方 JSON 端點或前端資源，兩者皆標於來源。本次查證沒有 CWA 或 NCDR 會員授權碼，所以沒有實際呼叫需要授權的端點。

## 1. 颱風警報與天氣特報（中央氣象署）

### 1.1 資料集一覽

資料集代碼、名稱、格式與更新頻率皆取自各資料集頁面載入的 `datasetMetadata` JSON；「短期過去資料」欄的判斷依據見 §1.3。

| 代碼 | 官方名稱 | 格式 | 更新頻率 | 短期過去資料 | 來源 |
| --- | --- | --- | --- | --- | --- |
| `W-C0034-001` | 颱風消息與警報-颱風警報 | CAP、API | 不定期 | 無 | [頁面](https://opendata.cwa.gov.tw/dataset/warning/W-C0034-001)、[metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0034-001) |
| `W-C0034-002` | 颱風消息與警報-颱風消息 | KMZ | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0034-002) |
| `W-C0034-003` | 颱風消息與警報-颱風侵襲機率 | KMZ | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0034-003) |
| `W-C0034-005` | 颱風消息與警報-熱帶氣旋路徑 | JSON、XML、API | 6 小時（西北太平洋有熱帶氣旋活動時才更新） | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0034-005)、[說明文件](https://opendata.cwa.gov.tw/opendatadoc/Warning/W-C0034-005.pdf) |
| `W-C0033-001` | 天氣特報-各別縣市地區目前之天氣警特報情形 | JSON、XML、API | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0033-001)、[說明文件](https://opendata.cwa.gov.tw/opendatadoc/Warning/W-C0033-001.pdf) |
| `W-C0033-002` | 天氣特報-各別天氣警特報之內容及所影響之區域 | JSON、XML、API | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0033-002)、[說明文件](https://opendata.cwa.gov.tw/opendatadoc/Warning/W-C0033-002.pdf) |
| `W-C0033-003` | 天氣特報-豪大雨特報 | CAP、API | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0033-003) |
| `W-C0033-006` | 天氣特報-陸上強風特報 | CAP、API | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0033-006) |
| `W-C0033-008` | 天氣特報-颱風強風告警訊息 | CAP | 不定期 | 無 | [metadata](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0033-008) |

- 同系列另有 `W-C0033-004`（低溫特報）、`W-C0033-005`（高溫資訊）、`W-C0033-007`（大雷雨即時訊息，ZIP）、`W-C0033-009`（山區暴雨警示訊息，CAP）、`W-C0033-010`（濃霧特報），格式與頻率同樣列在各自的 `datasetMetadata` 中，例如 [W-C0033-005](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0033-005)。
- `W-C0034-004` 在平台上查無此代碼：[`datasetMetadata/W-C0034-004`](https://opendata.cwa.gov.tw/webapi/datasetMetadata/W-C0034-004) 回傳 `{"success":false}`。
- 所有標示「API」的資料集在 [OpenAPI 規格](https://opendata.cwa.gov.tw/apidoc/v1)（[Swagger UI](https://opendata.cwa.gov.tw/dist/opendata-swagger.html)）都有 `/v1/rest/datastore/{代碼}` 端點，且 `Authorization`（「氣象開放資料平台會員授權碼」）為必填。

### 1.2 欄位與粒度

- **`W-C0034-001` 颱風警報（CAP 1.2）**：[CAP 範例](https://opendata.cwa.gov.tw/webapi/datasetExample/W-C0034-001/CAP)含 `identifier`、`sent`、`msgType`（範例為 `Cancel`）、`references`（指向前一則警報的 identifier 與時間）。`info` 內有 `effective`、`onset`、`expires`、`headline`，以及 `typhoon-info`（警報報數、警報類別、颱風編號、分析與預測的位置、氣壓、風速、七級風半徑）和各段文字說明（命名與位置、颱風動態、警戒區域及事項、豪雨特報、強風特報、注意事項）。`area` 以縣市為單位，每區有 `areaDesc` 與 `Taiwan_Geocode_112` 代碼（例如臺北市 `63000000`、臺中市 `66000000`），見[預覽 JSON](https://opendata.cwa.gov.tw/webapi/datasetContent/W-C0034-001)。
  - 依 [OpenAPI 規格](https://opendata.cwa.gov.tw/apidoc/v1)，datastore 端點可依 `headline`（`海上颱風警報`／`海上陸上颱風警報`／`解除颱風警報`）、`areaDesc`、`geocode`、`cwaTyNo`、`typhoonName`、`expires`（是否排除已過期警報）篩選。
- **`W-C0034-005` 熱帶氣旋路徑**：[說明文件](https://opendata.cwa.gov.tw/opendatadoc/Warning/W-C0034-005.pdf)指出有熱帶氣旋活動時每 6 小時更新，發布颱風警報期間每 3 小時更新。內容是每個氣旋的 `Year`、英文與中文名、`CwaTdNo`／`CwaTyNo`，`AnalysisData` 為過去與現在的定位（時間、經緯度、近中心最大風速與陣風、氣壓、移速移向、暴風半徑），`ForecastData` 為未來預報與 70% 侵襲機率半徑，見[預覽 JSON](https://opendata.cwa.gov.tw/webapi/datasetContent/W-C0034-005)。資料集只涵蓋「目前所有活動中」的熱帶氣旋，不是颱風是否影響臺灣的判定。
- **`W-C0033-001`**：以縣市為主體，欄位為 `locationName`、`geocode`、`phenomena`、`significance`、`startTime`、`endTime`，涵蓋颱風警報、豪(大)雨、陸上強風、濃霧 4 類（[說明文件](https://opendata.cwa.gov.tw/opendatadoc/Warning/W-C0033-001.pdf)）。預覽中的 `geocode` 是 5 碼數值（新竹縣 `10004`），與 CAP 的 8 碼 `10004000` 寫法不同（[預覽 JSON](https://opendata.cwa.gov.tw/webapi/datasetContent/W-C0033-001)）。
- **`W-C0033-002`**：以警特報事件為主體，欄位為 `datasetDescription`、`issueTime`、`update`、`validTime`（`startTime`／`endTime`）、`contentText` 全文，以及 `hazards` 中的 `phenomena`、`significance`、`affectedAreas`（[說明文件](https://opendata.cwa.gov.tw/opendatadoc/Warning/W-C0033-002.pdf)、[預覽 JSON](https://opendata.cwa.gov.tw/webapi/datasetContent/W-C0033-002)）。兩份說明文件都寫明「目前以縣市為單位發布」。

### 1.3 歷史可得性

- **開放資料平台沒有這些資料集的短期過去資料**：平台另有「[短期過去資料下載 API](https://opendata.cwa.gov.tw/historyapidoc/v1)」（`/historyapi/v1/getDataId`、`/getMetadata/{data_id}`，使用說明在[開發指南](https://opendata.cwa.gov.tw/devManual/instruction)），資料集頁面只在 `datasetMetadata.format` 含 `historyAPI` 時才顯示這個入口。全測站逐時資料 [`O-A0001-001`](https://opendata.cwa.gov.tw/webapi/datasetMetadata/O-A0001-001) 的 `format` 含 `historyAPI`，§1.1 所有 `W-C` 資料集都沒有。
- **資料集只保留最新訊息（依預覽判斷）**：2026-11-22 查詢時，`W-C0034-001` 的預覽仍只有一則訊息，即 2026-10-24 20:30 對薔琵颱風（CHAMPI，第 29 號）發布的「解除颱風警報」，其「警報報數」為 24。前 23 報已不在資料集中，只能從 `references` 得知前一則的 identifier（[預覽 JSON](https://opendata.cwa.gov.tw/webapi/datasetContent/W-C0034-001)、[CAP 範例](https://opendata.cwa.gov.tw/webapi/datasetExample/W-C0034-001/CAP)）。由此推論，2026-10-24 之後到查證日之間沒有再發布颱風警報（推論，未另行核對）。
- **颱風資料庫（網頁）**：[有發警報颱風列表](https://rdc28.cwa.gov.tw/TDB/public/warning_typhoon_list/)的年份選單從 1958 年起，欄位有颱風編號、中英文名、侵臺路徑分類、警報期間起訖（`sea_start_datetime`／`sea_end_datetime`）、警報報數、強度、最大風速、最低氣壓（取自頁面載入的 [`warning_typhoon_list.js`](https://rdc28.cwa.gov.tw/TDB/pages/public/warning_typhoon_list/warning_typhoon_list.js)）。資料是頁面內 AJAX 載入，該端點拒絕非頁面發出的直接請求，沒有公開的 API 文件。本次未以程式取得 2026 年的列表內容。

### 1.4 能否沿用現有 CWA 授權碼與擷取方式

- **授權碼可沿用**：現有 [`cwa_client.py`](../../src/shiro_mlops/data/cwa_client.py) 以 `Authorization` 參數呼叫 `opendata.cwa.gov.tw` 的 datastore（`O-A0001-001`）與 fileapi（`F-D0047-089`／`-091`）。`W-C0033-001`／`-002`、`W-C0034-001`／`-005` 都在同一平台、同一份 [OpenAPI 規格](https://opendata.cwa.gov.tw/apidoc/v1)下，使用同一種會員授權碼。只有 CAP、KMZ 格式的資料集（如 `W-C0033-008`、`W-C0034-002`）要走 fileapi（`downloadURL` 為 `https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/{代碼}`）。
- **用量上限共用**：依[常見問答](https://opendata.cwa.gov.tw/faq)，一般會員 24 小時內 2 萬次、每日 2G，資料擷取 API 與檔案下載分開計算。對相同資料的存取間隔建議「視資料性質與使用情況間隔 10 秒至 1 分鐘以上」。現有觀測與預報 job 會和新來源共用這個額度。
- **與現有 job 不同之處**（事實層面的差異，不是設計）：
  - 現有來源是固定頻率更新的觀測與預報版本。`W-C` 系列為「不定期」，資料集只保留目前狀態，所以只有輪詢期間觀察到的版本會留下。
  - 颱風警報有 `references` 串起前後報，可用來檢查漏接，但前提是每一報都被擷取到。
  - 現有程式預期 fileapi 以 HTTP 302 轉址到儲存位置，且只允許轉址到 `cwaopendata.s3.ap-northeast-1.amazonaws.com`，CAP 檔是否轉址到同一主機，本次沒有授權碼無法驗證。

## 2. 停班停課（行政院人事行政總處）

### 2.1 取得方式

| 管道 | 格式 | 授權／存取 | 粒度 | 歷史 | 來源 |
| --- | --- | --- | --- | --- | --- |
| 人事總處「天然災害停止上班及上課情形」即時頁 | HTML（另有英文版 `ndse.html`） | 公開，無需帳號 | 縣市一列，內文為自由文字 | 只有當下 | [nds.html](https://www.dgpa.gov.tw/typh/daily/nds.html) |
| 人事總處「歷次天然災害停止上班上課訊息」 | 每日一則公告，附件為當日 `nds.html`／`ndsE.html` 的 HTML 存檔 | 公開，無需帳號 | 同即時頁 | 至少回溯到民國 102 年（2013） | [列表](https://www.dgpa.gov.tw/informationlist?uid=374) |
| data.gov.tw 資料集 20457「天然災害停止上班、停止上課情形」 | 資源為 NCDR 的 CAP Atom 饋送與 KMZ | 政府資料開放授權條款第 1 版；饋送需 NCDR 會員登入 | 見 §2.3 | 見 §2.3 | [資料集頁](https://data.gov.tw/dataset/20457)、[API metadata](https://data.gov.tw/api/v2/rest/dataset/20457) |
| 地方政府資料集（臺北、臺南、桃園、高雄） | CSV／JSON | 政府資料開放授權條款第 1 版 | 單一縣市、每場災害一列 | 依各市，年度更新 | 見 §2.4 |
| RSS | 無 | — | — | — | [RSS 訂閱說明](https://www.dgpa.gov.tw/rss) |

- 人事總處 [RSS 訂閱說明](https://www.dgpa.gov.tw/rss)列出的 11 個頻道（最新消息、新聞稿、公告、法規等）都不含停班停課。以同一網址格式查詢停班停課列表的 `rsscon?uid=374`，回應內容為空。

### 2.2 人事總處頁面的欄位粒度

- **即時頁**（[nds.html](https://www.dgpa.gov.tw/typh/daily/nds.html)）：表頭為「縣市名稱」與「是否停止上班上課情形」，另有頁面層級的「更新時間」，並註明「資料來源：各縣市政府」。無訊息時顯示「無停班停課訊息。」
- **內文是自由文字**，粒度隨縣市而異，以歷次存檔為例：
  - 縣市層級：「今天停止上班、停止上課。」（[115 年 10 月 23 日存檔](https://www.dgpa.gov.tw/information?uid=374&pid=13129)）
  - 鄉鎮或村層級：「豐濱鄉:今天下午01:00起停止上班、停止上課。」（[115 年 10 月 22 日](https://www.dgpa.gov.tw/information?uid=374&pid=13128)）、「春日鄉士文村:今天停止上班、停止上課。」（[115 年 9 月 2 日](https://www.dgpa.gov.tw/information?uid=374&pid=13097)）
  - 個別學校層級：「復興區立幼兒園華陵分班:今天中午12:00起照常上班、停止上課。」（[115 年 10 月 22 日](https://www.dgpa.gov.tw/information?uid=374&pid=13128)）
  - 上班與上課分開陳述，生效時段（全日、下午、某時起）寫在文字中，沒有獨立欄位。
- **發布時限**（[nds.html](https://www.dgpa.gov.tw/typh/daily/nds.html) 頁尾）：全日或上午半日停班停課應在前一日晚間 7 時至 10 時前發布；前一日未發布而當日 0 時後風雨增強者，應在當日上午 4 時 30 分前發布；下午半日或晚間停班停課應在當日上午 10 時 30 分前發布；其餘時間得隨時發布。
- **適用範圍**：各級政府機關及公私立學校。民間事業單位依勞動部要點處理，不在此頁範圍內（同頁備註）。
- **歷次存檔是每日一份快照**：各存檔的「更新時間」分別為 2026/10/22 20:04:07、2026/10/23 20:21:50、2026/10/24 00:09:41。快照之後當日的變更不會反映在存檔中。存檔公告日期也可能晚於事件數日，例如 10 月 22–24 日三則都在 115.10.27 公告（[列表](https://www.dgpa.gov.tw/informationlist?uid=374)）。
- **回溯深度**：列表第 40 頁已是 102 年 6–8 月的公告，例如「102年08月29日天然災害停止上班及上課情形」（[第 40 頁](https://www.dgpa.gov.tw/informationlist?uid=374&page=40)）。2026 年在 M6 前後的條目包括 115 年 10 月 22、23、24 日與 9 月 1、2 日。截至查證日，最新一則為 10 月 24 日。

### 2.3 data.gov.tw 資料集 20457 與 NCDR 民生示警公開資料平台

- data.gov.tw 資料集 20457 的提供機關為人事總處，`coverageStartedDate` 為 2015-08-07，更新頻率標示「每 1 年」。兩個資源分別是 CAP 饋送 `https://alerts.ncdr.nat.gov.tw/RssAtomFeed.ashx?AlertType=33` 與 KMZ `https://alerts.ncdr.nat.gov.tw/DownLoadNewAssistData.ashx/81`，授權為 `license: 1`（[API metadata](https://data.gov.tw/api/v2/rest/dataset/20457)），即[政府資料開放授權條款－第 1 版](https://data.gov.tw/license)。
- 直接請求該 CAP 饋送與對應的 JSON 饋送，回應都是「請先登入會員。」（[RssAtomFeed AlertType=33](https://alerts.ncdr.nat.gov.tw/RssAtomFeed.ashx?AlertType=33)、[JSONAtomFeed AlertType=33](https://alerts.ncdr.nat.gov.tw/JSONAtomFeed.ashx?AlertType=33)）。不分類型的總饋送 [RssAtomFeeds.ashx](https://alerts.ncdr.nat.gov.tw/RssAtomFeeds.ashx) 不需登入，查證時只有一則中央氣象署強風訊息，其中 `<rights>` 為 `Public Domain`。有停班停課訊息時是否出現在總饋送，本次無法驗證。
- 平台說明（取自 [NCDR 網站](https://alerts.ncdr.nat.gov.tw/web/)的前端資源）：
  - JSON 饋送「顯示最新一則CAP時間起回溯七天內的所有CAP連結」，平台每分鐘更新。
  - 「示警查詢API」需註冊會員取得 API Key。
  - 「歷史資料下載」需註冊會員並登入，自訂條件的資料時間「起訖30天內」，另有依年份列出的事件列表。
  - 停班停課 CAP 的保存深度、歷史下載是否涵蓋 AlertType 33，都需要會員帳號才能驗證，本次未驗證。

### 2.4 地方政府資料集（data.gov.tw）

以下 metadata 取自 data.gov.tw API（`/api/v2/rest/dataset/{id}`），本次未下載各市的檔案內容。

| 資料集 | 欄位 | 最後修改 | 來源 |
| --- | --- | --- | --- |
| 臺北市歷次天然災害停止上班上課訊息（CSV） | 民國年、月、日、天然災害名稱、臺北市停止上班上課情形 | 2026-10-29 | [132177](https://data.gov.tw/dataset/132177)（[API](https://data.gov.tw/api/v2/rest/dataset/132177)） |
| 臺南市天然災害停止上班上課日數統計一覽表（JSON、CSV） | 年度、天然災害類別或名稱、照常或停止上班上課情形、備註 | 2025-05-29 | [108279](https://data.gov.tw/dataset/108279)（[API](https://data.gov.tw/api/v2/rest/dataset/108279)） |
| 桃園市天然災害停止上班上課訊息每年統計（每年一個 CSV，105 年起） | 年度、天然災害名稱、本市停止上班上課情形、備註 | 2026-11-20 | [161017](https://data.gov.tw/dataset/161017)（[API](https://data.gov.tw/api/v2/rest/dataset/161017)） |
| 高雄市歷次發布天然災害停止上班上課相關訊息一覽表（JSON、CSV） | Seq、年度、天然災害類別或名稱、照常或停止上班上課情形、備註 | 2026-10-15 | [127872](https://data.gov.tw/dataset/127872)（[API](https://data.gov.tw/api/v2/rest/dataset/127872)） |

- 臺中市的同類資料集只在搜尋摘錄中出現（國網中心 SciDM 鏡像 [best_wish84387](https://scidm.nchc.org.tw/en/dataset/best_wish84387)），未以官方頁面確認。
- 這些資料集只涵蓋單一縣市，且只有臺北市帶有月、日。其餘以年度與災害名稱為單位，沒有發布時刻。

## 3. 授權與使用條款

| 來源 | 條款 | 自動擷取 | 儲存與引用 |
| --- | --- | --- | --- |
| CWA 開放資料平台 | [氣象資料開放平臺使用規範](https://opendata.cwa.gov.tw/about/rules)：依政府資料開放授權條款訂定，授權使用者不限目的、時間與地域、非專屬、不可撤回、免授權金利用，包括重製與改作 | 平台設計即為程式介接。規範保留對「異常使用行為嚴重影響本平臺服務」者終止資格的權利；超過 1 年未登入且未下載的帳號視為閒置，可能被刪除 | 須依附件「顯名聲明」標示「提供機關／交通部中央氣象署 [資料名稱]」，未顯名視為自始未取得授權 |
| CWA 全球資訊網（含颱風資料庫頁尾連結的同一宣告） | [政府網站資料開放宣告](https://www.cwa.gov.tw/V8/C/information.html)：無償、非專屬、可再授權 | 宣告明文：「不建議您連結至特定檔案(如html)或採用自動擷取方式取用相關資訊」，因檔名、位置與格式會不定期異動 | 使用時應註明出處 |
| 人事總處全球資訊網 | [政府網站資料開放宣告](https://www.dgpa.gov.tw/archive?uid=75)（106.03.28）：無償、非專屬、可再授權，不限時間及地域重製、改作、公開傳輸；[網站著作權聲明](https://www.dgpa.gov.tw/archive?uid=76) | 宣告未限制自動擷取；[robots.txt](https://www.dgpa.gov.tw/robots.txt) 對一般 User-agent 只禁止 `/302` | 應註明出處，不得惡意變更 |
| data.gov.tw（20457 與各市資料集） | [政府資料開放授權條款－第 1 版](https://data.gov.tw/license) | — | 須顯名；與 CC BY 4.0 相容 |
| NCDR 民生示警公開資料平台 | 網站「服務條款」（[NCDR 網站](https://alerts.ncdr.nat.gov.tw/web/)內）：會員帳號不可轉讓，平台可隨時修改或停止服務；未另訂資料授權。資料集 20457 本身標示政府資料開放授權條款 | 停班停課饋送、API 與歷史下載都需會員帳號或 API Key | 依資料集 20457 的授權條款顯名 |

## 4. 回溯能力：能否涵蓋 M6 之後的期間

M6 起全台逐時實際負載才開始累積（約 2026 年 10–11 月起），確切起點依 M6 營運紀錄。

| 來源 | 能否補回擷取開始前、M6 之後的事件 | 說明 |
| --- | --- | --- |
| CWA `W-C0034-001`、`W-C0033-*`（開放資料） | **否** | 沒有短期過去資料 API，只保留目前狀態（§1.3） |
| CWA `W-C0034-005`（熱帶氣旋路徑） | **部分** | 只含「目前活動中」的氣旋，例如查證時有 2026 年第 31 號颱風查帕卡（CEMPAKA）自 2026-11-06 起的定位；氣旋結束後即不保留 |
| CWA 颱風資料庫 | **是（網頁）** | 1958 年起每個發警報颱風的警報期間與報數；需由網頁取得，沒有公開 API |
| 人事總處歷次存檔 | **是（HTML）** | 逐日快照回溯至 2013 年，已含 2026-10-22–24。每日一份快照，內文為自由文字 |
| NCDR 歷史下載 | **可能** | 需會員登入，單次查詢 30 天內。保存深度與是否涵蓋停班停課未驗證 |
| 地方政府資料集 | **部分** | 單一縣市、多為年度粒度，更新頻率為每年或不定期 |

- **M6 窗口內事件稀少**：依上述來源，2026-10 以來的颱風事件只有薔琵颱風（警報至 2026-10-24 解除），對應人事總處 10 月 22、23、24 日三份存檔；之後到查證日沒有新的停班停課存檔，CWA 最新的颱風警報訊息也仍是 10-24 那則解除。M6 起點若晚於 10 月 24 日，窗口內就沒有颱風或停班停課事件。

## 5. 取捨

1. **颱風警報：前瞻累積與回溯補齊各需一個來源。** CWA 開放資料能以現有授權碼、現有 HTTP 介接方式穩定取得結構化的 CAP 或 JSON，但只能從開始擷取起往後累積，且輪詢間隔決定能否接到每一報。過去事件只有颱風資料庫網頁有警報期間，它沒有 API，CWA 宣告也不建議自動擷取其網站。
2. **選 CAP（`W-C0034-001`）還是縣市警特報（`W-C0033-001`／`-002`）。** CAP 有報數、`msgType`、`references`、颱風強度與逐縣市 geocode，適合重建一場颱風的時間線。`W-C0033-001` 以縣市為主體，一次涵蓋颱風、豪雨、強風、濃霧，較貼近「某縣市某時段處於什麼警特報」的問法，但 geocode 寫法與現有鄉鎮預報代碼不同。兩者都只有縣市粒度。
3. **停班停課：官方唯一公開、免帳號的來源是 HTML。** 人事總處即時頁與逐日存檔免登入、授權寬鬆、回溯深，但要從自由文字解析鄉鎮、學校、上班或上課、生效時段，而且每日存檔只是一份快照。結構化的 CAP 經 NCDR 提供，需要另一組會員帳號與 API Key，等於新增一個外部相依與憑證。
4. **粒度與電力負載的對應。** 停班停課的縣市列與 CWA 縣市 geocode 可以對上；鄉鎮、村、學校層級的局部停班停課，在全台負載上的影響可能遠小於縣市全面停班停課。這是事件證據要保留多細的取捨，本文不決定。
5. **發布時刻與生效時刻是兩件事。** 人事總處頁只有頁面層級的「更新時間」，各縣市的發布時刻沒有獨立欄位；CAP 則有 `sent` 與 `effective`。回顧引用事件時若要區分「預報當時是否已知」，CWA 來源較容易做到。

## 6. 未能確認或只取得摘錄的事項

- CWA fileapi 的 CAP 檔轉址目標主機，以及 datastore 實際回傳筆數（例如多個颱風同時發警報時）：沒有會員授權碼，未實際呼叫。
- 颱風資料庫 2026 年列表內容：頁面以 AJAX 載入，端點拒絕直接請求，未取得。
- NCDR 停班停課 CAP（AlertType 33）的歷史保存深度，以及總饋送是否包含停班停課：需會員登入，未驗證。
- 臺中市同類資料集：只見於搜尋摘錄（SciDM 鏡像），未以官方頁面確認。
- 地方政府資料集的檔案內容（是否已含 2026 年事件）：data.taipei 等主機不在本次查證範圍，只讀了 data.gov.tw 的 metadata。
