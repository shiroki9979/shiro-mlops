# 如何新增 ML 任務

> - Created: 2026-12-01
> - Last Updated: 2027-01-01

平台維護者可依本指南，沿用已註冊的任務類型新增一個 ML 任務：只新增一份任務設定與一份期望狀態檔，不改 `src/`，也不重建映像。任務設定的欄位與驗證規則見 [ML 任務 §1](../reference/ml-tasks.md#1-任務設定-schemataskstask_idtoml)，生成的資產與排程見 [Dagster 排程](../reference/dagster-schedules.md)，本指南不重複說明。需要新的任務類型時，要先以 PR 把任務類型加進 `src/shiro_mlops/task_types/`，不適用本指南。

---

## 1. 前置需求

- 地端 Docker Compose Stack 已依[如何啟動完整地端環境](run-full-local-stack.md)啟動，API 與 Dagster 執行的是掛載到 `/workspace` 的這份工作樹。
- 要沿用的任務類型已在 [ML 任務 §2](../reference/ml-tasks.md#2-任務類型介面task_types) 列出。

## 2. 新增任務設定

1. 複製一份同任務類型的既有設定，檔名就是新任務的 id：

   ```bash
   cp tasks/high_load_alert.toml tasks/evening_peak_alert.toml
   ```

2. 編輯新檔：`task_id` 改成與檔名相同的 `evening_peak_alert`，`[training].schedule` 改成和其他任務錯開的時間，再依研究結論調整 `[training.params]`、`[training.weather]`、`[health]` 與 `[gate]`（平台訓練結果的容忍幅度，見 [ML 任務設定 §8](../reference/ml-tasks.md#8-評估閘門ml_tasksgatepy)）。
3. 新增同名的期望狀態檔（[ML 任務設定 §9.1](../reference/ml-tasks.md#91-期望狀態檔servingtask_idtoml)），先不釘選、開啟排程訓練：

   ```bash
   cp serving/high_load_alert.toml serving/evening_peak_alert.toml
   ```

4. 以離線測試確認每份任務設定與期望狀態檔都通過驗證，而且兩邊的 ML 任務一對一：

   ```bash
   uv run pytest tests/unit/test_task_definition.py tests/unit/test_serving_state.py -v
   ```

   預期全部通過；失敗訊息會指出檔案與欄位路徑，例如 `training.params.rolling_windows`。

## 3. 重啟 API

```bash
docker compose -f docker/docker-compose.yml restart api
curl -s http://localhost:8000/health
```

預期 `tasks` 列出 `evening_peak_alert`，該任務的 `model_loaded` 為 `false`，`reason` 指出尚未訓練。

## 4. 重新載入 Dagster

在 Dagster UI（`http://localhost:3000`）的 **Deployment** 頁對 code location 按 **Reload**，或執行：

```bash
docker compose -f docker/docker-compose.yml restart dagster-webserver
```

預期出現 `evening_peak_alert__features`、`evening_peak_alert__model`、`evening_peak_alert__monitoring` 三個資產，以及 `evening_peak_alert__training_schedule` 與 `evening_peak_alert__monitoring_schedule`。新排程預設停用，在 UI 開啟兩者，再以 smoke check 確認：

```bash
make smoke-check ARGS="--task evening_peak_alert"
```

最低累積未達時會回報 `WAIT`，這是預期行為，見[如何在逐時負載冷啟動後恢復訓練與監控排程](recover-training-after-load-cold-start.md)。

## 5. 疑難排解

| 現象 | 原因 | 處理 |
| :--- | :--- | :--- |
| API 起不來，或 Dagster 的 code location 載入失敗，錯誤為 `Invalid task definition` | 任一份任務設定無效時，API 與 Dagster 都拒絕啟動，不會只略過那一份 | 依錯誤訊息的檔案與欄位路徑修正，重做第 3、4 節 |
| `make smoke-check` 的 `evening_peak_alert desired state` 回報 `WAIT`，原因為 `nothing to serve` | 還沒有訓練結果通過評估閘門成為平台模型 | 等訓練排程勝出一次；reconciler 在 30 秒內讓它生效 |
| 錯誤或 `make smoke-check` 的 `image dependencies` 回報 `Rebuild the image` | 工作樹的 `uv.lock` 鎖定的正式相依和映像裡裝的不同 | 執行 `make compose-up` 重建映像；只新增任務設定不會造成這個錯誤 |
