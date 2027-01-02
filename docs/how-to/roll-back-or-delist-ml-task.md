# 如何退回、解除釘選與下架 ML 任務

> - Created: 2026-12-02
> - Last Updated: 2027-01-01

平台維護者可依本指南在現役模型出問題時止損，三條路都不經過評估閘門：退回到一份生效過的模型版本、解除釘選回到平台模型，或下架只能靠釘選上線的 ML 任務。決策與理由見 [ADR-0020 §2.5](../adr/0020-hand-off-trained-models-and-pin-the-serving-model.md#25-退回解除釘選與下架)；核對規則與拒絕理由的代碼見 [ML 任務設定 §9](../reference/ml-tasks.md#9-期望狀態與核對ml_tasksserving_statepyml_tasksreconcilerpy)。

---

## 1. 前置需求

- 主機的主要 checkout 已轉為部署專用，以 `make host-update` 更新（[如何更新地端主機的部署](update-host-deployment.md)）。
- 修改期望狀態檔 `serving/<task_id>.toml` 與任務設定 `tasks/<task_id>.toml` 的 PR 在連結工作樹裡準備。止損的 PR 可以不等 `dev` → `main` 的發布直接進 `main`，開 PR、更新主機與合回 `dev` 的步驟見[如何更新地端主機的部署 §7](update-host-deployment.md#7-止損直接進-main-的-pr)；本指南說明每種止損要改什麼，以及怎麼確認它生效。

---

## 2. 選擇做法

| 情況 | 做法 |
| :--- | :--- |
| 釘選的模型版本出問題，任務有 `[training]` | 解除釘選（第 4 節）回到平台模型，或退回（第 3 節）到更早的一份 |
| 平台訓練換上的平台模型出問題 | 退回（第 3 節）到先前生效過的平台模型或交付包 |
| 只能靠釘選上線的任務（沒有 `[training]`）出問題 | 退回（第 3 節）；沒有可以退回的版本時下架（第 5 節） |

---

## 3. 退回到生效過的模型版本

1. 查出這個 ML 任務生效過的 SHA，最新的在最上面：

   ```bash
   docker exec shiro_postgres psql -U postgres -d shiro_timeseries -c \
     "SELECT id, model_sha256, provenance, basis, activated_at FROM activation
      WHERE task_id = '<task_id>' ORDER BY id DESC;"
   ```

   列出的每一個 SHA 都可以退回，不分出處種類，也不限於緊鄰的上一份。`provenance = 'platform'` 的版本不再服務滿 30 天後會被每日的清理刪除，已被刪除的退回會被拒絕。

2. 在 `serving/<task_id>.toml` 把 `pinned_model` 改成要退回的 SHA，或 revert 原本釘選的 PR：

   ```toml
   pinned_model = "<64 字元 SHA-256>"
   auto_train = true
   ```

   只能靠釘選上線的任務維持 `auto_train = false`。

3. 合併 PR 之後在主機執行 `make host-update`。只改 `serving/` 時更新不停服務，除非上一次完整更新失敗而還沒解決（[如何更新地端主機的部署 §4](update-host-deployment.md#4-完整更新失敗時)）。
4. 等下一次 reconciler tick（30 秒內），確認退回生效：

   ```bash
   make smoke-check
   ```

   `<task_id> desired state` 為 `PASS` 即已生效。新的生效紀錄 `basis` 為 `rollback`，`basis_record_id` 指向該 SHA 先前的生效紀錄。退回的是平台模型時，它同時重新成為平台模型，之後的平台訓練和它比。

5. `desired state` 為 `FAIL` 時，依訊息裡的代碼處理；舊的現役模型在此期間繼續服務：

   | 代碼 | 處理 |
   | :--- | :--- |
   | `reconcile-model-not-stored` | 目標不在存放區：平台模型已被清理，或它是從未服務過的平台模型（不能釘選，解除釘選才讓它服務）；改選另一個 SHA |
   | `reconcile-sha256-mismatch` | 存放的檔案被改動過，改選另一個 SHA |
   | `reconcile-not-servable` | 目標不再通過可服務檢查（例如平台升級後），改選另一個 SHA |
   | `reconcile-no-passing-verdict`、`reconcile-stale-verdict` | 這個 SHA 從未生效過，不是退回：交付包要先通過閘門 |

---

## 4. 解除釘選

只適用於有 `[training]` 的任務。

1. 刪除 `serving/<task_id>.toml` 的 `pinned_model` 這一行，保留 `auto_train`。
2. 合併 PR、在主機執行 `make host-update`，等下一次 reconciler tick 後執行 `make smoke-check`。
3. `<task_id> desired state` 為 `PASS` 即由目前的平台模型服務，不重新比較。釘選期間勝出、待命的平台模型此時生效；還沒有平台模型時為 `WAIT`，現役模型照舊。

---

## 5. 下架只能靠釘選上線的 ML 任務

1. 在同一個 PR 刪除 `tasks/<task_id>.toml` 與 `serving/<task_id>.toml`。
2. 合併後在主機執行 `make host-update`。這是完整更新：重啟 API、重新載入 Dagster，之後不再提供這個任務；必須立刻生效時見[如何更新地端主機的部署](update-host-deployment.md)的 `--force`。
3. 生效紀錄、判定與報告都保留，存放的交付包與平台模型也不刪。

以同一個 `task_id` 重新上架時，加回兩份檔案，`serving/<task_id>.toml` 釘選要上線的版本；生效過的 SHA 以退回的規則生效（第 3 節），新的交付包仍要通過閘門。重新上架後、新的期望狀態生效之前，現役模型仍是下架前最後生效的那一份。
