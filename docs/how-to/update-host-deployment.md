# 如何更新地端主機的部署

> - Created: 2026-12-01
> - Last Updated: 2027-01-02

平台維護者可依本指南把主機的主要 checkout 轉為部署專用，之後以 `make host-update` 把它移到發布分支 `main` 的最新 commit，或退回較早的發布。決策與理由見 [ADR-0020 §2.8](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#28-主機的部署分支與更新)；每次執行寫入的紀錄見 [資料契約 §3.5](../reference/data-contracts.md#35-工作樹更新紀錄-worktree_update)。啟動整個 Stack 的步驟見 [如何在全地端運行完整 MLOps 容器化環境](run-full-local-stack.md)。

---

## 1. 前置需求

- 主機已依 [完整地端 Stack 指南](run-full-local-stack.md) 啟動過 Stack，TimescaleDB 在 `127.0.0.1:5432` 可連線。
- 主機上有 `git`、`make`、`uv` 與 Docker Compose；更新指令與 smoke check 的主機端檢查在主機上以 `uv run` 執行，容器內沒有 `git`。
- `main` 已經有一次 `dev` → `main` 的發布。發布之前 `main` 落後 `dev`，主機改追 `main` 會退回舊程式。

---

## 2. 把主要 checkout 轉為部署專用（一次性）

資料目錄 `data/` 所在的主要 checkout 從此只停在 `main`，只由 `make host-update` 移動。開發改在 git worktree 的連結工作樹進行：`make compose-up`、`make compose-down` 與 `make host-update` 在連結工作樹裡會拒絕執行。

1. 在主要 checkout 確認沒有未提交的變更與要保留的本機分支：

   ```bash
   git status --short
   git branch --list
   ```

   有未提交的變更時，先提交到開發用的分支，或在下一步的連結工作樹裡重做。

2. 為開發建立連結工作樹，例如：

   ```bash
   git worktree add ../shiro-mlops-dev dev
   ```

   之後的開發、測試與 lab 研究都在 `../shiro-mlops-dev`（或另外以 `git worktree add` 建立的工作樹）進行。

3. 把主要 checkout 切到 `main`：

   ```bash
   git fetch origin main
   git checkout main
   git merge --ff-only origin/main
   ```

4. 依程式變更的範圍重建並啟動 Stack，讓 API 與 Dagster 執行 `main` 的程式：

   ```bash
   make compose-up
   ```

5. 執行一次更新指令，寫下第一筆工作樹更新紀錄：

   ```bash
   make host-update
   ```

   預期輸出第一行為 `up_to_date: <sha> -> <sha> (no move)`。

6. 執行 smoke check，確認主機端的四項檢查：

   ```bash
   make smoke-check
   ```

   `host release branch`、`host uncommitted changes`、`host recorded commit` 與 `host behind release` 都應為 `PASS`。

---

## 3. 更新到最新的發布

發布新增了排程，或替排程改了名稱時，改依[第 3.1 節](#31-發布新增排程或替排程改名時)更新。其他情況在主要 checkout 執行：

```bash
make host-update
```

指令先 fetch `origin/main`，再比對目前 commit 與 `origin/main` 之間變更的檔案：

- **只改了 `serving/`**：直接 fast-forward，不停任何服務。輸出為 `succeeded: <舊 sha> -> <新 sha> (serving_only)`。
- **其他變更**：等執行中的 Dagster run 結束，並等到停機不會跨過一次台電快照擷取（每 10 分鐘一次）的時段，再停 API 與 Dagster、fast-forward、以 `docker compose up -d --build` 重建並啟動，最後在 Dagster 容器內執行 smoke check。輸出為 `succeeded: <舊 sha> -> <新 sha> (full)`。
- **已在最新的發布**：什麼都不動，輸出 `up_to_date`。指令可以重複執行。

上一次完整更新失敗、之後還沒有一次完整更新成功時，不論變更範圍都走完整更新；已在最新的發布時也會重啟服務並執行 smoke check（見第 4 節）。

同一時間只能有一次更新。另一次還在執行時，指令立刻拒絕並印出 `Refused: another host update is running`，什麼都不動、也不寫紀錄；等那一次結束再執行。模組本身的結束碼為 `3`，經 `make` 執行時一律顯示為 `2`，以訊息區分。

等待的上限預設 30 分鐘（`ARGS="--run-wait-timeout <秒>"`），停機的預估預設 5 分鐘（`ARGS="--downtime-budget <秒>"`）。超過上限時指令中止、工作樹不動，輸出 `aborted` 與原因；稍後重新執行即可。查不到執行中的 run 時（例如 Dagster 停著或沒有回應）也會中止，確認沒有要保留的 run 後加上 `--force`；上一次完整更新失敗而還沒解決時的例外見第 4 節。停機預估超過兩次擷取的間隔時直接中止。

必須立刻更新時（例如止損），加上強制選項，不等 run 結束也不避開擷取：

```bash
make host-update ARGS="--force"
```

強制更新可能中斷執行中的 run，也可能錯過一次快照擷取；錯過的快照永久缺失。

更新後執行 `make smoke-check`，主機端檢查應全部為 `PASS`。

### 3.1 發布新增排程或替排程改名時

新名稱的排程在更新後一律停用，改名前開著也一樣（[Dagster 排程](../reference/dagster-schedules.md#資產job-與排程)第 6、7 項），要手動開啟。發布排程停用時，每過一個第 15 分就少一份已發布預報，事後無法回補。

以下用這組改名當例子：`issued_forecast_schedule` 改為 `dynamic_horizon_forecast__issued_forecast_schedule`，`forecast_track_record_schedule` 改為 `dynamic_horizon_forecast__forecast_track_record_schedule`。

1. 更新前，在 `http://localhost:3000` 的 **Automation** 頁面記下開著的排程。
2. 等這個小時第 15 分的發布 run 結束，立刻執行 `make host-update`，讓更新與下一步都在下一個第 15 分之前完成。
3. 更新指令結束後，從它印出的 smoke check 結果找出訊息含 `is registered but not running` 的排程，在 **Automation** 頁面開啟：
   - **改名的排程**：舊名稱在第 1 步是開著的，就開啟新名稱。
   - **新增的排程**：判 `FAIL` 的都開啟；新增的發布排程等該 ML 任務有現役模型後才開啟。

   發布排程停用只判 `WAIT`，不會讓更新失敗，要逐行找。上面的例子要開啟的是這兩行：

   ```text
   [WAIT] schedule dynamic_horizon_forecast__issued_forecast_schedule: ... is registered but not running; turn it on in the Dagster UI after a model serves
   [FAIL] schedule dynamic_horizon_forecast__forecast_track_record_schedule: ... is registered but not running; turn it on in the Dagster UI
   ```

4. 依更新指令的輸出處理：
   - **`failed`，而且 `FAIL` 都是上一步已開啟的排程**：這是預期結果，不要依第二行的提示退回。重新執行 `make host-update`，它會再重啟一次服務並執行 smoke check，預期輸出 `succeeded: <sha> -> <sha> (full)`。只開啟排程或只執行 `make smoke-check`，不會解除失敗的紀錄。
   - **其他原因的 `failed`**：依[第 4 節](#4-完整更新失敗時)處理。
   - **`succeeded`**：不必重新執行。
5. 執行 `make smoke-check`，主機端檢查與第 3 步開啟的排程都應為 `PASS`。
6. 第 3 步開啟了發布排程時，在下一個第 15 分之後到 **Runs** 頁面，確認它的 job（例子中是 `dynamic_horizon_forecast__issued_forecast_job`）有成功的 run。

---

## 4. 完整更新失敗時

完整更新的重建、啟動或 smoke check 失敗時，指令輸出 `failed`，工作樹留在新的 commit，不自動退回。輸出的第二行印出更新前的 commit：

```text
failed: <舊 sha> -> <新 sha> (full)
smoke check failed; to move back, run the update with --to <舊 sha>
```

依失敗的原因處理：

- **原因是新名稱的排程還沒開啟**：依[第 3.1 節](#31-發布新增排程或替排程改名時)第 3 步開啟，再重新執行 `make host-update`，不要退回。
- **原因在程式**：先修正並發布新的 commit，再執行 `make host-update` 往前更新。必須先退回時，見第 5 節。
- **原因在主機或外部服務，且已排除**：重新執行 `make host-update`。工作樹已在最新的發布時不移動，只等待適合停機的時段、重建並啟動服務、執行 smoke check；成功時輸出 `succeeded: <sha> -> <sha> (full)`。失敗的那次帶有 `--to <sha>` 時，重新執行要帶同一個 `--to <sha>`；不帶時目標是 `origin/main` 的最新 commit，也就是剛退離的發布。

重建或啟動失敗後 Dagster 可能還停著。此時 Dagster 拒絕連線視為沒有執行中的 run，重新執行只避開快照擷取，不必加 `--force`。Dagster 逾時、中斷連線或回傳錯誤時仍會中止，因為可能還有 run 在執行；確認可以中斷它們後加上 `--force`。

連續失敗時，第二行不含退回用的 sha，因為更新前的 commit 本身也沒有通過。退回用的 sha 是最新一筆 `succeeded` 紀錄的 `to_commit`：

```bash
docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
  "SELECT to_commit FROM worktree_update WHERE outcome = 'succeeded' ORDER BY id DESC LIMIT 1;"
```

沒有任何 `succeeded` 紀錄時，改用最早一筆 `failed` 紀錄的 `from_commit`。

在一次完整更新成功之前，每次更新都會停機，只改 `serving/` 的發布也一樣。

---

## 5. 退回較早的發布

把工作樹退回 `origin/main` 上較早的 commit：

```bash
make host-update ARGS="--to <sha>"
```

- `<sha>` 必須是 `origin/main` 的祖先，否則中止。主要 checkout 上有不在 `origin/main` 的 commit 時，不論有沒有 `--to` 都中止，不丟掉那些 commit。
- 退回會丟掉 schema 遷移時中止：資料庫已經記下新版的遷移，舊版程式會拒絕啟動（[ADR-0017](../adr/0017-freeze-baseline-ddl-and-record-schema-migrations.md)）。含 schema 遷移的發布只能往前修。
- 退回同樣依變更的範圍選擇做法：只差在 `serving/` 時不停服務，其他情況走完整更新；上一次完整更新失敗而還沒解決時，一律走完整更新（見第 4 節）。
- 退回後主要 checkout 仍在 `main`，只是落後 `origin/main`；`make smoke-check` 的 `host behind release` 判 `WARNING`，直到下一次往前更新。

---

## 6. 主機端檢查的 FAIL

`make smoke-check` 的主機端檢查只回報，不修正。

| 檢查 | FAIL 的情形 | 處理 |
| :--- | :--- | :--- |
| `host release branch` | 主要 checkout 不在 `main` | `git checkout main`，再執行 `make host-update` |
| `host uncommitted changes` | 主要 checkout 有未提交或未追蹤的檔案 | 把變更移到連結工作樹後還原主要 checkout |
| `host recorded commit` | HEAD 不是最新一筆更新紀錄的 commit，或還沒有任何紀錄 | 工作樹在更新指令以外被移動過。HEAD 在 `origin/main` 上時執行 `make host-update` 重新記錄；主機上另有 commit 時更新指令會中止，先把那些 commit 移到連結工作樹的分支，再把 `main` 指回 `origin/main` 上的 commit |

---

## 7. 止損：直接進 `main` 的 PR

解除釘選、退回較早生效過的模型版本、下架一個 ML 任務，都可以不等 `dev` → `main` 的發布，直接開 PR 進 `main`（[GitHub rulesets §2.2](../reference/github-rulesets.md#22-止損的短路與合回-dev)）。期望狀態的欄位見 [ML 任務設定 §9](../reference/ml-tasks.md#9-期望狀態與核對ml_tasksserving_statepyml_tasksreconcilerpy)；如何選退回的 SHA、確認止損生效與處理拒絕，見[如何退回、解除釘選與下架 ML 任務](roll-back-or-delist-ml-task.md)。

1. 在連結工作樹從 `origin/main` 開分支：

   ```bash
   git fetch origin main
   git worktree add ../shiro-mlops-stop-loss -b stop-loss/<task_id> origin/main
   ```

2. 只做下列其中一種變更：
   - **解除釘選**：刪除 `serving/<task_id>.toml` 的 `pinned_model` 一行。
   - **退回**：把 `pinned_model` 改成較早生效過的模型版本 SHA-256。
   - **下架**：刪除 `tasks/<task_id>.toml` 與 `serving/<task_id>.toml`。

   同一個 PR 夾帶其他檔案，或新增、修改 `tasks/` 的檔案，`pr-base-branch` 會擋下；這類變更改走 `dev`。

3. 推送分支並開 PR 進 `main`，必要檢查通過後以 merge 合併：

   ```bash
   gh pr create --base main --title "<止損說明>" --body "<原因>"
   ```

4. 在主機的主要 checkout 更新。只改了 `serving/` 時不停服務，除非上一次完整更新失敗而還沒解決（見第 4 節）：

   ```bash
   make host-update
   ```

   下架會刪除任務設定，屬於完整更新；必須立刻生效時加上 `ARGS="--force"`（見第 3 節）。

5. 合回 `dev`：開一個 head 為 `main`、base 為 `dev` 的 PR 並合併。沒有合回之前，下一個 `dev` → `main` 的 release PR 無法合併。

   ```bash
   gh pr create --base dev --head main --title "chore: 合回 main 的止損變更"
   ```

6. 移除止損用的工作樹：`git worktree remove ../shiro-mlops-stop-loss`。
