# Coding Standards

> - Created: 2026-10-25
> - Last Updated: 2027-01-01

本檔列出本 repo 特有、需由審查者判斷的規則。可機械判定的規則由 CI 執行（ruff、markdownlint、`scripts/check_conventions.py`），不在此重述。

## 文件

- **Diátaxis 歸位**：How-To 只寫操作步驟與預期結果。CI job 的組成與檢查清單以連結指向 `.github/workflows/ci.yml` 或對應腳本，文件內不重述，避免與 CI 漂移。
- **能改正文就不寫修訂註記**：內容變了就直接改寫受影響的正文，變更經過留在 commit message。只有 ADR 在不能改寫原決策時（例如決策的一部分被後續 ADR 取代，或需要保留原決策的脈絡）才在 `Notes` 寫修訂註記；檔頭格式見 [Markdown 文件 metadata](docs/reference/markdown-metadata.md)。
- **修訂註記的寫法**：一條註記一個清單項目，依日期追加在 `Notes` 末尾，以 `YYYY-MM-DD：` 開頭，寫出受影響的段落（例如 `§2.3`）與改了什麼。不寫票號或 PR 號，追蹤資訊留在 commit 與 PR。本規則適用於新增的註記，既有註記不回溯改寫。

## 設定與基礎設施

- **設定字面值單一來源**：連接埠、upstream 主機名稱、映像名稱等設定值，在可行範圍內只在一處定義（Makefile 變數、腳本預設值、Compose 檔），其他位置引用它。無法共用時，在重複處註明須同步的來源檔。
- **非直觀設定附 Why 註解**：行為取決於執行期機制的基礎設施設定，須在設定旁說明原因與所防範的失敗情境。例如 Nginx 以 `resolver` 加變數 upstream 延後 DNS 解析，API 容器重建後才不必重啟 Nginx。
- **本機與 CI 共用的檢查放在腳本**：需要在本機重現的 CI 檢查（Docker smoke、慣例檢查）寫在 `scripts/`，由 Makefile target 與 CI 共同呼叫；workflow YAML 只負責準備環境與呼叫腳本，不內嵌多步驟 shell 流程。
- **回歸檢查以負向對照驗證**：新增防回歸檢查時，確認拿掉修正後該檢查會失敗。例如 upstream 重建檢查先啟動替代容器再移除原容器，避免 Docker 重用同一 IP 使檢查恆過。
- **影響還原的變更要說明需要演練**：PR 改動備份、匯入或重建的流程，或升級 PostgreSQL、TimescaleDB 時，正文要寫明合併並更新主機後需要做一次合併演練，並連到[還原指南 §11](docs/how-to/restore-on-prem-backup.md#11-合併演練)。CI 的測試不涵蓋以正式資料還原與重建。

## 重構

- **行為不變也包含讀取範圍**：宣稱行為不變的變更，逐一比對每個行程多讀了哪些紀錄、目錄或檔案；多讀一項，就多一種失敗。例如 API 改讀整份快照後，閘門判定讀不到也會讓它無法服務模型。既有測試的替身要改失敗點才會通過時，視為行為變更：說明理由，並補上原失敗情境的測試。
- **閘門行為不變以報告比對為證**：PR 改到評估閘門會執行的程式（評分、配對、`ServingAnchor`、輸入讀取）並宣稱行為不變時，正文要附 `make compare-reports` 對動工前 commit 的輸出，結果為 identical，或逐項說明差異。它不涵蓋滾動起點回測；改到回測也會用的負載起點或輸入讀取時，另附回測報告的比對。

## 前端

- **查詢畫面狀態經共用 module**：讀取遠端資料的元件經 `@shiro-mlops/shared/query-view` 的 `toQueryView` 取得畫面狀態，只宣告資料優先或錯誤優先與空判定；不自行讀 `isLoading`、`isError`、`fetchStatus` 等查詢旗標決定畫面，也不把載入中旗標當 props 傳給子元件。操作控制項不屬畫面狀態，可直接讀旗標，例如 Refresh 按鈕依 `isFetching` 停用與轉圈。hook 若設 `notifyOnChangeProps`，清單須含 `...QUERY_VIEW_FIELDS`，否則畫面狀態漏掉它依賴的變化。

## ML 任務類型

- **三層與 import 規則**：契約在 `src/shiro_mlops/contracts/`（宣告、輸入目錄、輸出契約、`TaskType` 介面與資料型別、特徵詞彙），任務類型在 `src/shiro_mlops/task_types/`，其餘 ML 任務流程在 `src/shiro_mlops/ml_tasks/`。`contracts` 不 import `task_types` 或 `ml_tasks`；`task_types` 只 import `contracts`、特徵轉換、評估函式，以及 `core` 的常數與時間工具；除了 registry，`src/` 沒有模組 import 特定任務類型。例外只有 registry 與輸入目錄讀取氣象代表點目錄。規則由 `tests/unit/test_task_type_import_boundary.py` 強制，細節見 [ML 任務設定](docs/reference/ml-tasks.md)。
- **任務類型不留會隨研究改變的常數**：預警機率門檻、判定分位數這類模型的操作點放進宣告的 `task_type_params`，特徵配方放進宣告的 `features`，時程範圍與標籤定義屬於輸出契約；任務類型的程式只保留定義演算法本身的設定（objective、激活函數、seed）。審查時看到一個研究者可能想試別的值的常數，就要求移出程式。
- **已被引用的名稱不改語意**：特徵詞彙（`src/shiro_mlops/contracts/vocabulary.py`）、輸入目錄（`src/shiro_mlops/contracts/input_catalog.py`）與輸出契約（`src/shiro_mlops/contracts/output_contracts.py`）的名稱，一旦被平台存放的成品引用，計算方式就不再改；修正計算時新增名稱（如 `load_rolling_v2`），舊名稱繼續服務引用它的成品。

## 技術債

- **刻意妥協須登記**：變更若明知採取捷徑（暫時繞過、已知限制、延後的清理），合併前須有 `tech-debt` issue，並於 PR 說明連結；ADR 的延後範圍或後果若會持續產生成本，同樣在該項旁連結 issue。登記格式與償還方式見 [docs/agents/tech-debt.md](docs/agents/tech-debt.md)。
- **順手償還**：變更觸及的區域若有觸發條件已成立的 `tech-debt` issue，於同一 PR 償還或說明延後原因。執行 `uv run python scripts/tech_debt_for_changes.py` 列出提到變更檔案的 issue 與其觸發條件，是否成立由作者與審查者判斷。

## 程式碼註解

註解種類、`WHY-NOT` 錨點、`SYNC` 路徑與引用路徑等可機械判定的規則，以及檢查失敗時的修法，見 `scripts/check_conventions.py` 的模組 docstring（`uv run python scripts/check_conventions.py --help` 的 `comment-refs` 與 `comment-kinds`）。以下是審查者要判斷的部分。

- **註解不重述程式碼**：註解只記錄程式碼本身說不出的事：為何刻意這樣做、哪些檔案必須一起改、還欠著什麼。換句話說程式碼的註解、分隔線與分節標籤一律刪除，改用命名或函式、模組切分表達；註解寫的理由是否屬實也由審查者確認。
- **何時寫 `WHY-NOT`**：做法看起來像疏失或可以「簡化」、而改掉會造成實際失敗時才寫，理由要說出它防範的失敗；只想指向 ADR 時也用這個形式。名稱選真正受保護的識別字，讓那段程式碼被刪除或改名時檢查跟著失敗。
- **何時寫 `SYNC`**：重複是刻意的、無法改為引用同一來源時才寫（例如 smoke check 重述部署契約，才能檢出漂移），列出每個必須一起修改的檔案。能共用來源就引用，不寫 `SYNC`。
- **引用從 repo 根目錄寫起**：註解提到檔案時寫完整路徑，例如 `src/shiro_mlops/pipelines/issued_forecast.py`，不寫 `pipelines/issued_forecast.py`；`SYNC` 以外的套件內相對路徑不以 tracked 頂層目錄開頭，檢查看不到，由審查者要求改寫。「第 6 節」這類章節編號是否仍對得上也由審查者判斷。
- **標頭不變條件與程式碼同步**：模組或類別 docstring 裡寫下的不變條件（例如「task types 不碰資料層」），描述的程式碼在 PR 中被修改時，同一個 PR 要更新或刪除那條不變條件。
- **會被工具讀取的 docstring 是介面文字，不是註解**：FastAPI 路由與 Pydantic schema 的 docstring 會成為 OpenAPI 說明，不可依註解規則刪減；Dagster asset 一律以 `description=` 明示說明，不依賴函式 docstring。
