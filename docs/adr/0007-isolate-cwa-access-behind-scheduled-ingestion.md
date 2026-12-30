# ADR-0007：將 CWA 外部存取隔離於排程式入庫邊界

> - Created: 2026-09-07
> - Last Updated: 2026-12-30
> - Author: Bo-Xue Huang
> - Status: Accepted
> - Related: [ADR-0006](0006-timescaledb-local-storage-layer.md)、[Issue #30](https://github.com/shiroki9979/shiro-mlops/issues/30)
> - Superseded by: [ADR-0021](0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md)
> - Revisions: [Notes](#5-notes)

---

## Plain Language Summary

訓練和線上預測原本各自直接呼叫氣象署的 API，所以外部服務的延遲、重試與資料解析散落在多處，也無法重現某次預測當時實際拿到的是哪一版天氣預報。因此決定只有定時執行的擷取工作可以呼叫氣象署，並把拿到的每一版資料都存進資料庫；訓練、監控與線上預測一律只讀資料庫，資料缺少時也不能繞過去直接呼叫。代價是資料庫與排程工具成為預測的前提，排程中斷時預測只能改用替代的天氣資料，並對外標示為降級。

## 1. Context

訓練與線上推論目前各自直接呼叫 CWA API，造成外部延遲、重試、解析版本與資料完整度分散在多個執行路徑，也無法重現某次預測當時實際可得的預報版本。系統需要在即時性、可重現性與服務可用性之間建立單一且可驗證的整合邊界。

## 2. Decision

CWA 外部 API 只允許由彼此獨立的 Dagster 測站觀測與鄉鎮預報 ingestion jobs 呼叫。jobs 將完整來源回應與 canonical typed records 寫入 TimescaleDB；訓練、drift 與 FastAPI serving 只讀 canonical tables，不得在資料缺少時繞過入庫邊界直接呼叫 CWA。

測站觀測以來源 `ObsTime` 與 `StationId` 識別；鄉鎮預報以資料集、`IssueTime`、`Update`、有效區間及 `Geocode` 保存所有版本。Serving 優先使用資料庫中的最新合格預報，過期或缺少時依明確常模策略降級，並透過 readiness 與 per-field provenance 揭露狀態。

### Rationale & Alternatives Considered

- **選定方案：排程入庫是唯一外部整合邊界**。集中授權碼、重試、資料品質與版本治理，提供穩定 serving latency 及 point-in-time correct 的回測來源。
- **候選方案 A：consumer 優先讀資料庫、缺少時 live fallback**。可縮短短暫資料缺口，但會重新引入多重擷取路徑，讓線上結果依外部網路狀態而變動。
- **候選方案 B：consumer 持續直接呼叫 CWA，入庫只作稽核**。改動較少，但無法保證訓練與 serving 使用相同版本，也無法隔離 CWA 故障與延遲。

## 3. Consequences

- **正面效益（Positive）**：CWA 解析與資料品質規則只有一份；預報版本可重現；FastAPI 不承受 CWA 網路延遲；排程失敗與 incomplete 批次可獨立監控。
- **代價與風險（Trade-offs & Risks）**：TimescaleDB 與 Dagster 成為預測前置相依；空資料庫需先完成 ingestion 與訓練；排程中斷可能使預報進入降級模式。
- **不做／延後範圍（Out of Scope / Deferred）**：三站加權特徵仍由 TICKET-301 處理；本決策不改變台電資料的外部存取邊界。

## 4. Compliance

- 離線測試必須驗證訓練與 FastAPI 路徑不建立或呼叫 `CWAClient`。
- repository 測試必須覆蓋 observation upsert、forecast-vintage 並存、incomplete batch 與 point-in-time 查詢。
- Dagster 測試必須驗證兩個 CWA jobs、錯峰 schedules、有限重試及其與訓練／台電 jobs 的選取隔離。
- API 測試必須覆蓋 `/ready` 的 200／503、正常／降級模式，以及逐欄天氣來源 provenance。
- `CWA_API_KEY` 只能由執行環境注入，不得寫入程式碼、fixture、文件範例值或資料庫。

## 5. Notes

- 本 ADR 補充 [ADR-0006](0006-timescaledb-local-storage-layer.md) 的 CWA 外部整合與消費邊界，不取代其 TimescaleDB／Parquet 分層決策。
- Issue #30 原本只涵蓋 CWA API key wiring；本次設計確認後將擴大為完整 CWA 本機 ingestion 垂直切片。
- 已於 2026-09-07 完成第一階段實作與離線測試；後續資料庫部署與歷史資料遷移依各環境 rollout 執行。
- 2026-12-30：部分被 [ADR-0021](0021-fetch-external-data-in-the-cloud-and-keep-raw-responses-in-s3.md) 取代。§2 的外部存取邊界由「只允許地端的 Dagster jobs 呼叫」改為「只允許雲端的抓取程式呼叫」，並擴及台電；地端從 S3 匯入原始回應後解析入庫，完整回應的正本在 S3，不再存進資料庫。§4 中 CWA jobs 的排程與重試測試改由抓取程式的測試取代，`CWA_API_KEY` 改存在雲端，由抓取程式讀取。訓練、drift 與 serving 只讀 canonical tables、缺資料時不得繞過入庫邊界的規則照舊有效。
