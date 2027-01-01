# ADR-0022：不使用特徵庫，模型的輸入由訓練與推論共用的程式在讀取資料時計算

> - Created: 2027-01-01
> - Last Updated: 2027-01-01
> - Status: Accepted
> - Related: [ADR-0003](0003-recursive-multi-step-forecasting.md)、[ADR-0009](0009-decouple-ml-tasks-via-task-config-and-task-types.md)、[ADR-0015](0015-publish-forecast-view-as-static-precomputed-output.md)、[ADR-0018](0018-access-research-data-through-data-freezes-and-knowledge-time.md)、[ADR-0019](0019-serve-models-by-declaration-with-platform-owned-inference.md)、[GLOSSARY.md](../../GLOSSARY.md)
> - Supersedes: [ADR-0002](0002-feast-storage-layer-strategy.md)、[ADR-0006](0006-timescaledb-local-storage-layer.md)

---

## Plain Language Summary

專案原本規劃用特徵庫 Feast 保存模型的輸入資料，讓訓練和預測從同一個地方取值，也讓雲端的預測服務查得到。後來雲端不再做即時預測，訓練和預測也都改成直接讀資料庫、用同一段程式現算，特徵庫只剩一份每天寫出、卻沒有任何程式讀取的檔案，內容還和模型實際使用的輸入不同。因此決定移除特徵庫和只為它而設的 Redis 快取服務，模型的輸入一律在讀取資料時由訓練與預測共用的程式計算。代價是日後若需要預先算好大量輸入供快速查詢，或讓多組人共用同一批輸入，必須重新評估並引入特徵庫。

## 1. Context

[ADR-0002](0002-feast-storage-layer-strategy.md) 選定 Feast 作為特徵庫：離線資料與登記檔存成檔案，線上查詢用 Redis。它的前提是雲端的推論服務要和地端讀到同一份特徵。這個前提與 Feast 原本要解決的問題，後來都不存在了：

- **雲端不再推論**：[ADR-0015](0015-publish-forecast-view-as-static-precomputed-output.md) 之後，雲端只公開預先算好的預報，沒有任何雲端程式需要查特徵。
- **訓練與推論的一致性已由別處保證**：每個 **ML 任務**（定義見 [GLOSSARY.md](../../GLOSSARY.md)）的特徵配方寫在任務設定，訓練後連同模型存成宣告，推論由平台依宣告執行（[ADR-0019](0019-serve-models-by-declaration-with-platform-owned-inference.md)）。每一種特徵只有一份計算程式，訓練、推論與研究都呼叫它。
- **遞迴預報的特徵無法預先存好**：動態視界預報從第二步起，前幾小時的負載來自模型自己上一步的預測（[ADR-0003](0003-recursive-multi-step-forecasting.md)），這些值只存在於推論當下。
- **時間點的判定方式不同**：研究與回測以知悉時間（系統何時拿到這筆資料）判定當時看得到什麼（[ADR-0018](0018-access-research-data-through-data-freezes-and-knowledge-time.md)）；Feast 的時間點查詢以資料時間判定，要繞路建模才對得上。
- **規模用不到**：目前只有一個預測對象（全台）、逐時資料，請求當下現算的成本可以忽略。

[ADR-0009](0009-decouple-ml-tasks-via-task-config-and-task-types.md) 因此把 Feast 凍結為動態視界預報專屬的匯出，是否移除留待評估。評估時的狀況是：匯出每天寫出兩份檔案，沒有任何程式讀取，倉庫外也沒有使用者；匯出自己算一套固定的特徵，與任務設定的配方不同；線上儲存從未寫入；Feast 套件只被一份定義檔與它的測試引用。

## 2. Decision

不使用特徵庫。特徵不預先計算，也不另外保存；訓練、推論與研究都在讀取資料時，由同一份程式依特徵配方計算。

- **一致性的來源**：訓練與推論的特徵一致，靠的是共用計算程式與模型自帶的配方（ADR-0019），不靠共用的儲存。
- **移除的範圍**：Feast 的匯出、定義與相依，以及只作為 Feast 線上儲存的 Redis 服務。現況以 [`docs/reference/`](../reference/) 為準。
- **重新評估的條件**：出現下列任一情況時，以新的 ADR 重新決定，不在現有程式上逐步堆出一個自製的特徵庫：
  - 需要把算好的特徵保存起來供推論查詢，而請求當下算不出來或來不及算。
  - 預測對象多到需要管理特徵的版本與回填。
  - 有第二組人或倉庫外的系統要取用同一批特徵值。

### Rationale & Alternatives Considered

- **候選方案 A：維持凍結的匯出**。曾採用（ADR-0009）。放棄的原因是它持續產生成本卻沒有讀取者：多一套與任務設定不同的特徵配方，看起來像權威來源而可能被誤用；Feast 與 Redis 的相依讓映像變大、升級多一項負擔；文件描述的特徵庫與實際用途不符。
- **候選方案 B：讓訓練與推論都改經 Feast 取特徵**。未採納。遞迴預報的特徵仍須在推論當下計算，知悉時間也要另外繞路，等於同時維護 Feast 與現有的計算程式，卻沒有解決任何現存的問題。
- **候選方案 C：移除 Feast 但保留 Redis 作為一般用途的快取**。未採納。目前沒有任何程式需要快取；需要時再依當時的用途引入。

## 3. Consequences

- **正面效益**：
  - 特徵的計算只剩任務設定與宣告這一條路，沒有第二套配方。
  - 相依與映像變小，本機 stack 少一個要啟動與監看的服務。
- **代價與風險**：
  - 每次訓練都從資料庫重算特徵。以目前的資料量這不是負擔；資料量或預測對象大幅增加時，依 §2 的條件重新評估。
  - 遞迴回歸的 lag 與 rolling 在訓練與推論各有一份實作，兩者的一致性由測試守住（§4），不是由共用的儲存守住。
  - 專案不再示範特徵庫的用法。

## 4. Compliance

- **宣告只能引用已登記的特徵種類**：可服務檢查的 `servability-declaration-schema` 與 `servability-feature-kind-unsupported` 拒絕參數不合或任務類型不能解譯的特徵（[ML 任務設定 §7.2](../reference/ml-tasks.md#72-規則代碼)）。
- **訓練與推論的特徵相等**：`tests/unit/test_recursive_regression.py` 的 parity 測試比對遞迴回歸在訓練與推論算出的 lag 與 rolling。
