# GitHub Rulesets

> - Created: 2026-11-22
> - Last Updated: 2027-01-01

---

本文件記錄儲存庫在 GitHub 上設定的 Rulesets：保護哪些分支與標籤、合併前要通過哪些檢查，以及哪些角色可以繞過規則。各 ruleset 的完整設定以 GitHub 匯出的 JSON 存放在 `.github/rulesets/`，JSON 是實際設定的副本，GitHub 上的設定才是生效的版本。範圍與完成標準見 [GitHub #145](https://github.com/shiroki9979/shiro-mlops/issues/145)。

GitHub Free 方案只在 public 儲存庫強制執行 rulesets；儲存庫依 [ADR-0016](../adr/0016-make-repository-public.md) 改為 public 後，這些規則才真正生效。rulesets 以外的儲存庫設定見 [GitHub 儲存庫設定](github-repository-settings.md)。

## 1. 總覽

| Ruleset | 對象 | 保護的 ref | JSON |
| :--- | :--- | :--- | :--- |
| `protect-dev` | 分支 | `dev` | [`.github/rulesets/protect-dev.json`](../../.github/rulesets/protect-dev.json) |
| `protect-main` | 分支 | `main` | [`.github/rulesets/protect-main.json`](../../.github/rulesets/protect-main.json) |
| `protect-release-tags` | 標籤 | `v*` | [`.github/rulesets/protect-release-tags.json`](../../.github/rulesets/protect-release-tags.json) |

沒有 Push Ruleset：private 改為 public 時，GitHub 會停用所有 push ruleset。限制檔案大小與副檔名改由 `lint-and-test` 中的 `scripts/check_conventions.py blob-limits` 在 PR 上檢查：PR 範圍內任何一個 commit 加入超過上限的檔案或受限副檔名，檢查就失敗。上限與副檔名清單見 `uv run python scripts/check_conventions.py --help`（[GitHub #261](https://github.com/shiroki9979/shiro-mlops/issues/261)）。

## 2. `protect-dev` 與 `protect-main`：整合分支與發布分支

`dev` 是預設分支與整合分支，`main` 只接收 `dev` 的 release PR 與止損 PR（分支流程見 [issue-tracker.md](../agents/issue-tracker.md#branches)）。兩份 ruleset 的規則、必要檢查與 bypass 角色相同，只有允許的合併方式與 strict 選項不同：

| 規則 | 設定 | 效果 |
| :--- | :--- | :--- |
| `deletion` | — | 不能刪除分支 |
| `non_fast_forward` | — | 不能強制推送 |
| `pull_request` | 核准數 `0` | 必須透過 PR 合併；不要求審查者核准，因為單人儲存庫無法核准自己的 PR |
| `pull_request` | `required_review_thread_resolution: true` | 所有審查對話都標為已解決後才能合併 |
| `pull_request` | `allowed_merge_methods` | `dev` 允許 merge、squash、rebase；`main` 只允許 merge，讓 release PR 以 merge commit 合併，`main` 與 `dev` 的歷史才不會分岔 |
| `required_status_checks` | 必要檢查 | 合併前必須通過 §2.1 的檢查 |
| `required_status_checks` | `strict_required_status_checks_policy` | `dev` 為 `false`：不要求 PR 分支先與 `dev` 同步。`main` 為 `true`：PR 分支必須包含 `main` 的最新 commit 才能合併，見 §2.2 |

### 2.1 必要檢查

必要檢查以 GitHub Actions（`integration_id: 15368`）回報的 job 名稱比對。重新命名下列 job 時，必須在同一個 PR 中更新 ruleset，否則 PR 會一直等待一個不會出現的檢查。

| 檢查 | Workflow | 內容 |
| :--- | :--- | :--- |
| `lint-and-test` | `.github/workflows/ci.yml` | Ruff lint 與 format、`src/`、`lab/`、`scripts/` 的 mypy 型別檢查、儲存庫慣例檢查（PR 上另檢查每個 commit 的檔案大小與副檔名）、`tests/` 與 `lab/tests` 的 pytest；只改 Markdown 的 PR 不跑 pytest（見下） |
| `frontend` | `.github/workflows/ci.yml` | 前端 lint、測試、建置，以及預報檢視 bundle 檢查；進入 `main` 的 PR 另以 `main` 上的 `tests/fixtures/published/` 驗證預報檢視的 schema（[資料契約 §6.3](data-contracts.md#63-跨版相容)） |
| `nginx` | `.github/workflows/ci.yml` | 建置 nginx 映像檔，smoke test 兩個前端應用與 API gateway |
| `backend` | `.github/workflows/ci.yml` | 建置後端映像檔，smoke test API 資料狀態、API readiness 與 MLflow health |
| `infra` | `.github/workflows/ci.yml` | 測試 CloudFront Functions，檢查 Terraform 格式與有效性，執行 Terraform tests |
| `docs` | `.github/workflows/ci.yml` | Markdown lint、離線檢查相對連結與錨點、用詞檢查；進入 `dev` 的 PR 另檢查變更範圍內的文件日期與註解種類（進入 `main` 的 PR 不檢查：發布的內容已在各自的 PR 檢查過，止損 PR 不含文件與 Python 檔） |
| `pr-base-branch` | `.github/workflows/branch-flow.yml` | 進入 `main` 的 PR 的 head 必須是 `dev`，止損 PR 例外（§2.2） |

`lint-and-test` 在只改 Markdown 的 PR 上跳過兩個 pytest 步驟，其餘步驟照跑，job 仍回報結果：

- **判定**：PR 自離開 base 分支以來變更的每個路徑都是 `.md`，而且不含根目錄的 `README.md`（`pyproject.toml` 把它打包進專案）。沒有任何測試讀取其他 Markdown 檔，所以這種 PR 改變不了 pytest 的結果。
- **照跑的步驟**：ruff（`ruff format` 會檢查 Markdown 裡的 Python 程式碼區塊）、mypy、儲存庫慣例檢查與檔案大小檢查。
- **規則的版本**：`scripts/ci_docs_only.sh` 從 PR 的 base commit 取出 `scripts/check_docs_only.py` 來跑。改到這條規則的 PR 由舊規則判定，舊規則看到的是程式碼變更，測試照跑；base 還沒有這條規則時也照跑。
- **合併之後**：推送到 `dev` 與 `main` 的 run 一律跑完整的測試，`deploy` 等的是那一次。
- **`timescaledb`**：以同一條規則跳過安裝與測試兩個步驟。

`ci.yml` 中不在必要檢查內的 job：

| Job | 執行時機 | 不通過時 |
| :--- | :--- | :--- |
| `timescaledb` | 每個 PR，以及推送到 `dev` 與 `main` | 不阻擋合併，`deploy` 也不等它。它以 `make timescaledb-test` 在真實的 TimescaleDB 上執行 `lint-and-test` 略過的測試，不通過時應在合併前查明 |
| `terraform-plan` | 只在進入 `main` 的 PR | 不阻擋合併；只供審查雲端變更 |
| `deploy` | 只在推送到 `main` | 合併後才執行，不屬於合併門禁 |

`.github/workflows/tracker-links.yml` 的 `tracker-links` 也不在必要檢查內。它每週一與手動觸發時執行，另在改到 `scripts/tracker_links.py` 或這個 workflow 的 PR 上執行，列出 issue tracker 上失效或彼此對不上的內容：失效的連結、本文與原生相依不一致的 `Blocked by`、漏列營運驗收的 milestone 說明（[issue tracker 慣例](../agents/issue-tracker.md#conventions)）。不通過時修正 GitHub 上的那則內容，不靠 commit 修；檢查項目與各自的修法見 `scripts/tracker_links.py --help`。

### 2.2 止損的短路與合回 `dev`

主機追蹤 `main`（[ADR-0020 §2.8](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#28-主機的部署分支與更新)）。止損（解除釘選、退回、下架）不等 `dev` → `main` 的發布，由兩條規則一起成立：

- **`pr-base-branch` 的例外**：head 不是本儲存庫 `dev` 的 PR，變更全部位於 `serving/` 底下、或只下架任務（每個刪除的 `tasks/<task_id>.toml` 都連同刪除 `serving/<task_id>.toml`，此外沒有其他變更）時可以進 `main`。每個已部署的任務都有期望狀態檔，所以只刪 `tasks/<task_id>.toml` 而不刪它的 `serving/` 檔會擋下；下架夾帶其他任務的 `serving/` 變更、新增或修改 `tasks/` 的檔案、夾帶其他任何檔案（包括 `tasks/` 底下更深一層的檔案）也都擋下。fork 上名為 `dev` 的分支不算 release：workflow 以 `head.repo.full_name` 比對本儲存庫，並把 head 以 `owner:branch` 標籤交給判斷腳本。判斷寫在 `scripts/check_branch_flow.py`，以 `git diff --name-status --no-renames` 的結果判斷，改名算一刪一增。
- **strict 強制合回**：止損 PR 合併後，`main` 有一個 `dev` 沒有的 commit。`protect-main` 開啟 strict 後，下一個 release PR 要等 `dev` 包含這個 commit 才能合併，因此止損必須合回 `dev`。止損 PR 本身同樣受 strict 限制，從 `origin/main` 開分支即滿足。
- **release 之後也要合回**：release PR 以 merge commit 合併，這個 commit 也只在 `main` 上，所以每次 release 後同樣要開一個 head 為 `main`、base 為 `dev` 的 PR 合回。`dev` 受 `protect-dev` 保護，release PR 上的「Update branch」推不進 `dev`，只能走這個 PR。

`branch-flow.yml` 會對 fork PR 執行（[ADR-0016](../adr/0016-make-repository-public.md)），因此：

- token 只有 `contents: read`，不使用任何 secret；checkout 不保留憑證。
- 判斷由 `scripts/ci_branch_flow.sh` 執行（本機以 `make branch-flow-check` 重現）：它從 PR 的 base commit 取出 `scripts/check_branch_flow.py` 來跑，不執行 PR 裡的版本，所以改到判斷腳本的 PR 不會意外放寬評斷自己的規則。base 還沒有這支腳本時，head 不是 `dev` 的 PR 一律擋下。這只防意外：`pull_request` 事件下 workflow 檔與包裝腳本都取自 PR 的 merge commit，存心改寫其中之一的 PR 可以讓檢查通過。必要檢查只擋得住沒動它們的 PR，其餘靠維護者在合併前審查；fork PR 另須維護者核准才會執行 workflow（[ADR-0016](../adr/0016-make-repository-public.md)）。
- PR 的分支名稱與檔案路徑只經環境變數與檔案傳遞，不嵌入指令；輸出到 log 前跳脫換行，不會被當成 workflow command。

## 3. `protect-release-tags`：發布標籤

發布標籤（`v0.4.0` 等）由人在 release PR 合併後手動建立。規則只禁止改動已存在的標籤，不限制建立新標籤：

| 規則 | 效果 |
| :--- | :--- |
| `deletion` | 不能刪除標籤 |
| `non_fast_forward` | 不能強制推送標籤 |
| `update` | 已存在的標籤不能改指向其他 commit |

這個 ruleset 沒有 bypass 角色：儲存庫只有一位管理員，若讓管理員繞過，規則就形同虛設。標籤打錯時，先在 GitHub 把這個 ruleset 的 enforcement 暫時改為 `disabled`，修正標籤後立即改回 `active`。

## 4. Bypass 例外清單

| Ruleset | 角色 | `actor_id` | 模式 | 可以做什麼 |
| :--- | :--- | :--- | :--- | :--- |
| `protect-dev`、`protect-main` | Repository role：Admin | `5` | `pull_request` | 在 PR 上繞過規則（例如檢查未通過仍合併）；直接推送仍受規則限制 |
| `protect-release-tags` | 無 | — | — | — |

## 5. 維護方式

1. 在 GitHub 的 **Settings → Rules → Rulesets** 修改設定。
2. 從同一頁的 ruleset 選單匯出 JSON，覆蓋 `.github/rulesets/` 中對應的檔案。
3. 在同一個 PR 中更新本文件。

新建 ruleset 時，可在 **New ruleset → Import a ruleset** 匯入 `.github/rulesets/` 中的 JSON。尚未建立的 ruleset，其 JSON 沒有 `id` 與 `source` 欄位；建立後重新匯出即會補上。
