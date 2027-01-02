# 如何在全地端運行完整 MLOps 容器化環境

> - Created: 2026-08-23
> - Last Updated: 2027-01-02

具備 Docker 與 MLOps 基本概念的工程師可依本指南，在全地端執行拓撲中透過 Docker Compose 一鍵啟動並驗證完整的 MLOps Stack：Nginx 前端預覽、FastAPI、TimescaleDB、Redis (Feast Online Store)、MLflow Tracking Server 與 Dagster。首次擷取仍需連線至台電與 CWA 外部資料來源。Nginx 提供 Docker 建置後的靜態前端，不提供熱重載；雲端前端部署不在此流程內。本指南不從零教 Python，也不推導時序演算法的數學細節。

---

## 1. 前置需求

- 已安裝 Docker 與 Docker Compose (v2.0+)
- 本機可用記憶體建議 $\ge 4 \text{ GB}$
- 主機需持續運行，不休眠、不關機。全台逐時實際負載只能由每 10 分鐘保存的區域供需快照推算，主機或 Docker 停機期間錯過的快照永久缺失，對應小時不計入訓練所需的有效逐時觀測。主機恢復後，各服務因 `restart: unless-stopped` 自動重啟，Dagster 排程的啟用狀態保存在 `dagster_home` volume，不需手動重新開啟。

---

## 2. 啟動所有服務

先在專案根目錄準備本機環境變數，並填入 `CWA_API_KEY`；`.env` 已被 Git 忽略。啟動時必須讓 Compose 讀到這個檔案，否則 CWA 入庫會因空授權碼回 401：

```bash
cp .env.example .env
# 編輯 .env，將 CWA_API_KEY= 設為實際授權碼
```

在專案根目錄執行：

```bash
make compose-up
```

`make compose-up` 與 `make compose-down` 只在主要 checkout（`data/` 所在處）執行，在 git worktree 的連結工作樹裡拒絕執行。主機轉為部署專用之後，程式的更新改以 `make host-update` 進行，步驟見 [如何更新地端主機的部署](update-host-deployment.md)；轉換之前，拉取新程式碼後重新執行 `make compose-up` 即可重建映像並套用。

API 與 Dagster 容器都以唯讀方式掛載整個 repo，Dagster 只能寫入另外掛載的 `data/`（容器內的 `DATA_DIR`，即 `/workspace/data`）：模型、Parquet 與預報檢視匯出都寫在這裡。容器內的程式因此改不到主機的原始碼、`.git/hooks` 或 `.env`。`make compose-up` 會先以目前的主機使用者建立 `data/published/`；不經 `make`、直接執行 `docker compose ... up` 時，請先執行 `mkdir -p data/published`，否則 Docker 會在主機上以 root 建立這個目錄。

---

## 3. 服務連接埠與健康驗證

服務啟動後，各元件端點如下：

| 元件名稱 | 容器名稱 | 監聽連接埠 | 驗證方式 |
| :--- | :--- | :--- | :--- |
| **預報檢視與工程主控台** | `shiro_frontend` (Nginx) | `http://127.0.0.1:8080` | `/`、`/history` 載入預報檢視；`/console/` 載入工程主控台，重新整理 `/console/data/power/load` 仍顯示工程主控台；`/api/health` 轉送至 FastAPI 的 `/health` |
| **Dagster Webserver** | `shiro_dagster_webserver` | `http://127.0.0.1:3000` | 瀏覽器開啟檢視資產依賴圖與排程 |
| **MLflow Server** | `shiro_mlflow` | `http://127.0.0.1:5001` | 瀏覽器開啟檢視實驗指標與 Model Registry |
| **FastAPI 推論服務** | `shiro_api` | `http://127.0.0.1:8000/docs` | 直接入口的 `/health` 驗證存活、`/tasks/{task_id}/ready` 驗證預測就緒；互動文件僅從直接入口存取，Nginx 不提供 `/api/docs` |
| **Feast Online Redis** | `shiro_redis` | `127.0.0.1:6379` | `docker exec -it shiro_redis redis-cli ping` |
| **TimescaleDB (時序與 MLflow)** | `shiro_postgres` | `127.0.0.1:5432` | 內部容器通訊與時序 Hypertables 存取 |

所有 Compose 對主機發布的連接埠只綁定 `127.0.0.1`；容器之間仍以 Compose 服務名稱連線。前端預設 API base 為同源 `/api`，不需額外設定跨來源請求。啟動後可執行：

```bash
make frontend-smoke ARGS='--check-compose-bindings --direct-api-url http://127.0.0.1:8000'
```

輸出最後一行為 `Nginx smoke check passed` 即通過，檢查項目（兩個應用 `/` 與 `/console/`、`/published/` 匯出與 `/api`）見 [`scripts/smoke_nginx.py`](../../scripts/smoke_nginx.py)。其中 `/published/` 的兩份 JSON 要在第一次匯出後才存在；全新環境請先依第 4 節開啟 `forecast_view_export_schedule` 並待第 35 分鐘的匯出完成，或在 Dagster UI 手動 materialize `forecast_view_export`，再執行此檢查，否則會停在 `/published/latest_issued_forecast.json returned HTTP 404`。前端程式變更後，重新執行 `make compose-up` 再重新整理瀏覽器。

需要 Vite 熱重載時可使用 `make frontend`，同時啟動預報檢視（`http://127.0.0.1:5173`）與工程主控台（`http://127.0.0.1:5174/console/`）兩個開發伺服器；本機對應的前端指令見 [frontend README](../../frontend/README.md)。

修改 `frontend/nginx.conf` 或前端映像後，可在本機重現 CI 的 Nginx 檢查。此指令以獨立映像與暫時容器執行，結束後自動移除容器與網路；完整 Compose 環境已占用 8080 時，以 `FRONTEND_SMOKE_PORT` 指定其他空閒連接埠：

```bash
make frontend-smoke-ci FRONTEND_SMOKE_PORT=18080
```

輸出最後一行為 `Nginx CI smoke passed` 即與 CI 結果一致。CI 執行同一個 target，檢查內容見 [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) 與 [`scripts/ci_nginx_smoke.sh`](../../scripts/ci_nginx_smoke.sh)。

修改 `src/`、`docker/` 的 Dockerfile 或 `uv.lock` 後，可在本機重現 CI 的後端映像檢查。此指令使用獨立的 Compose 專案與 volume，結束後一併移除，不影響本機資料；但容器名稱與主機連接埠與完整環境相同，請先執行 `make compose-down`：

```bash
make backend-smoke-ci
```

輸出最後一行為 `Backend CI smoke passed` 即與 CI 結果一致；失敗時會印出所有容器的狀態與日誌。CI 執行同一個 target，檢查內容見 [`scripts/ci_backend_smoke.sh`](../../scripts/ci_backend_smoke.sh) 與 [`scripts/smoke_backend.py`](../../scripts/smoke_backend.py)。CI 環境沒有訓練好的模型，任務未就緒不算失敗；要驗證已有現役模型的環境時，直接執行 `smoke_backend.py` 並加上 `--require-ready`，任何任務未就緒即回報失敗與原因。

---

## 4. 準備資料並訓練模型

`dynamic_horizon_forecast__training_job` 需要 TimescaleDB 中已有至少任務設定 `tasks/dynamic_horizon_forecast.toml` 的 `training.policies.min_training_hours`（預設 `672`，約 28 日）個有效的全台逐時實際負載，以及時間重疊的 canonical CWA 測站觀測歷史。逐時負載只能由區域快照往後累積，無法回補；累積期間任務的訓練排程會略過並揭露原因，監控排程照常產生不評估任何模型的報告，`/tasks/dynamic_horizon_forecast/ready` 應維持 HTTP 503，不應以測試 fixture 建立正式模型。開啟排程、追蹤累積進度與預期失敗邊界見 [如何在逐時負載冷啟動後恢復訓練與監控排程](recover-training-after-load-cold-start.md)。預報實績排程 `dynamic_horizon_forecast__forecast_track_record_schedule` 與匯出排程 `forecast_view_export_schedule` 與擷取排程一起開啟；首次發布前每次彙整的累積天數皆為 0，匯出的最新已發布預報為空狀態，屬預期結果。匯出結果寫在 `data/published/`，由 Nginx 以 `http://127.0.0.1:8080/published/` 提供；要同時上傳到 S3，於 `.env` 設定 [預報檢視託管 §1](../reference/forecast-view-hosting.md#1-s3-配置與寫入權限) 的上傳設定，再以 `docker compose --env-file .env -f docker/docker-compose.yml up -d --force-recreate dagster-webserver` 重建容器（`restart` 不會重新讀取 `.env`）。發布排程 `dynamic_horizon_forecast__issued_forecast_schedule` 則待有現役模型後才開啟。

1. 開啟瀏覽器進入 `http://localhost:3000`。
2. 先 materialize `raw_cwa_station_observation`，確認三個預設測站觀測已寫入 TimescaleDB。
3. materialize `raw_cwa_township_forecast`，確認三日與一週預報版本已寫入 TimescaleDB。
4. 執行 `make smoke-check ARGS="--require-ready --task dynamic_horizon_forecast"`，確認 `dynamic_horizon_forecast load accumulation` 為 `PASS` 後啟動 `dynamic_horizon_forecast__training_job`；訓練與推論只讀已入庫的 canonical tables，不會自行呼叫外部台電或 CWA API。累積不足時 `dynamic_horizon_forecast__features` 會明確失敗且不產出模型。
5. 訓練完成後不必重啟 API：結果通過評估閘門時，reconciler 在 30 秒內寫入生效紀錄，API 在下一次輪詢（每 30 秒）做可服務檢查後換上 `data/models/dynamic_horizon_forecast/<sha256>/`。執行 `curl -s http://localhost:8000/tasks/dynamic_horizon_forecast/ready`，確認 `serving_sha` 與 `desired_sha` 相同；或執行 `make smoke-check ARGS="--task dynamic_horizon_forecast"`，確認 `dynamic_horizon_forecast serving model` 為 `PASS`。為 `FAIL` 時訊息附上載入失敗的原因（[資料契約 §3.9](../reference/data-contracts.md#39-載入紀錄-model_load)），舊的模型繼續服務。既有的 `data/model.joblib` 已失效且不再載入，有現役模型之前 `/tasks/dynamic_horizon_forecast/ready` 維持 `not_ready`。
6. 執行 `curl -i http://localhost:8000/tasks/dynamic_horizon_forecast/ready`，確認回傳 HTTP 200 及 `normal` 或 `degraded` mode。
7. 至 `http://localhost:5001` 的 experiment `dynamic_horizon_forecast` 檢視最新模型參數與評估指標；Model Registry 的 `dynamic_horizon_forecast` 每次訓練新增一個 version。該次 run 的 Artifacts 分頁應列出 `model/` 下的模型檔；模型檔經 MLflow server 寫入 `mlflow_artifacts` volume。以舊版映像建立的 experiment 仍記著容器內的本機路徑，其後續 run 的模型檔不會出現在這裡，需要時在 MLflow UI 刪除該 experiment 後重新訓練。

在上述資料與模型尚未備妥前，`/health` 仍回傳 HTTP 200，但 `/tasks/dynamic_horizon_forecast/ready` 與 `/tasks/dynamic_horizon_forecast/predict` 會明確回報尚未就緒。

---

## 5. 停止並清理容器

```bash
make compose-down
```
