# 如何執行一次 lab 研究

> - Created: 2026-11-09
> - Last Updated: 2027-01-01

在 `lab/` 研究工作區探索特徵配方、天氣與超參數的工程師與研究者，可依本指南對指定 ML 任務走完從凍結資料、執行滾動起點回測、比較候選參數，到撰寫符合團隊重現規範的研究報告（`README.md`）並回寫 TOML，或交付研究訓練的模型的完整流程。凍結資料與知悉時間的取捨理由見 [ADR-0018](../adr/0018-access-research-data-through-data-freezes-and-knowledge-time.md)，同庫單向相依見 [ADR-0011](../adr/0011-co-locate-lab-workspace-with-unidirectional-dependency.md)，領域名詞定義見 [GLOSSARY.md](../../GLOSSARY.md)，介面與欄位的完整規則見[研究空間介面與報告契約](../reference/lab.md)，本指南不重複說明。

---

## 1. 前置需求與環境安裝

- 主機上的 TimescaleDB 已在運行（例如透過 [如何在全地端運行完整 MLOps 容器化環境](run-full-local-stack.md)），且目標 ML 任務已累積達最低訓練門檻（`min_training_hours`）。
- 在專案根目錄安裝開發依賴，包含 `lab` workspace 成員的套件（與根目錄共用同一份 `uv.lock`）：

```bash
uv sync --all-packages --all-extras
```

執行 `lab` 共用工具的離線單元測試：

```bash
uv run --package lab pytest lab/tests -v
```

---

## 2. 凍結資料

研究只讀凍結資料，不連正式資料庫。在與主機部署版本一致的工作樹執行：

```bash
uv run python -m shiro_mlops.freeze
```

- 凍結時刻一律是執行當下；凍結檔寫進主 checkout 的 `DATA_DIR/lab/freezes/<凍結時刻>.sqlite`，旁附同名的 `.json` 清單。
- 指令印出凍結檔路徑與 SHA-256，記入研究報告；之後隨時可用清單的 `sha256` 核對。
- 資料庫記錄的 schema 遷移與程式不同時，指令拋出 `FreezeSchemaError` 且不寫檔：先把工作樹更新到主機部署的版本。
- 主機啟用原始回應匯入時（`.env` 設定了 `RAW_RESPONSES_S3_BUCKET`），指令會先匯入再凍結。在連結工作樹執行前，先把主 checkout 的 `.env` 連結過來：`ln -s <主 checkout>/.env .env`。沒有它時指令不匯入，也不檢查是否已驗證，只印出 `importing is not enabled here` 開頭的警告；看到時以 `uv run python -m shiro_mlops.handoff delete-freeze <凍結檔>` 刪除那份凍結，補上設定再凍一次。

### 指令以 `Not frozen` 拒絕時

有來源的匯入未驗證，凍結可能缺資料。訊息逐一列出來源、狀態與原因。

1. 依狀態處理：
   - `inconsistent (write_failed: cannot keep <物件 key> in the mirror ...)`：物件存不進鏡像。訊息含 `Permission denied` 時，是因為鏡像裡有先前以 root 建立的目錄，主機使用者寫不進去。在主 checkout 把鏡像的擁有者改成與 `data/` 相同，再重新執行凍結指令：

     ```bash
     sudo chown -R --reference=data data/raw-responses
     ```

     其他原因（例如 `No space left on device`）先依訊息排除，再重新執行。
   - `inconsistent (write_failed: cannot write the rows of <物件 key>: ...)`：資料庫拒收這個物件的資料列，該來源停在這裡。`--full-comparison` 與重新執行都會停在同一個物件，要依 key 後面的錯誤處理：
     - `SQLSTATE 22` 開頭（例如 `22001`，值超過欄位長度）或 `ValueError`（例如含 NUL 字元）：問題在物件的內容。在主 checkout 找出與欄位不合的值，再修改解析或以遷移放寬欄位，部署後重新執行：

       ```bash
       gzip -dc "data/raw-responses/<物件 key>"
       ```

     - 其他 SQLSTATE（例如 `53100`，資料庫的磁碟已滿）：先排除資料庫的問題，再重新執行。

   - `import_failed` 而訊息提到 `DATA_AWS_ACCESS_KEY_ID` 或 `DATA_AWS_SECRET_ACCESS_KEY`：`.env` 缺資料層的 key，依[建立地端資料層的 access key](deploy-aws-infrastructure.md#建立資料層使用者的-access-key) 補上。
   - `unreachable`：連不到 S3。確認網路後重新執行。
   - 其他 `inconsistent`（`object_changed`、`full_comparison_not_passed`）：帳本與 S3 對不上，或全量比對沒有通過。在主 checkout 以容器執行全量比對，依輸出的原因處理：

     ```bash
     docker compose --env-file .env -f docker/docker-compose.yml exec dagster-webserver python -m shiro_mlops.raw_import --full-comparison
     ```

2. 重新執行凍結指令，成功後再訓練。
3. 只想先探索、不打算交付時，可以強制以現有資料凍結：

   ```bash
   uv run python -m shiro_mlops.freeze --allow-unverified
   ```

   清單的 `unverified_sources` 會記下未驗證的來源，研究報告要註明。以這份凍結訓練的交付包在提交時會被拒絕。

> [!IMPORTANT]
> 凍結檔不可覆寫。被研究報告引用的凍結檔不得刪除。

### 比較不同氣象代表點或權重時

代表點與權重是讀取時的研究變數：同一份凍結資料就能比較，不必另凍一份。

1. 以凍結資料的區域供需快照推算權重，期間採半開區間 `[start, end)`：

   ```bash
   uv run --package lab python -m lab.regional_weights --freeze <凍結檔> --start 2026-10-01T00:00:00 --end 2026-11-01T00:00:00
   ```

   輸出最後一行為 `weather arguments: --reference-points Taipei Taichung Kaohsiung --weights ...`，將期間、有效樣本數與權重記入研究報告。

2. 研究腳本以候選天氣替換任務的代表點與權重後讀取訓練資料：

   ```python
   from pathlib import Path

   from lab.origins import with_weather
   from shiro_mlops.freeze import open_freeze, read_freeze_manifest
   from shiro_mlops.ml_tasks.deployed import deployed_task
   from shiro_mlops.ml_tasks.runner import load_training_data

   freeze = Path("<凍結檔>")
   runtime = open_freeze(freeze)
   cutoff = read_freeze_manifest(freeze).frozen_at
   task = deployed_task("dynamic_horizon_forecast")
   weighted = with_weather(task, ["Taipei", "Taichung", "Kaohsiung"], [0.5, 0.3, 0.2])
   weighted_data = load_training_data(weighted, runtime, as_of=cutoff)
   ```

三點加權只在各點同一整點皆有觀測時才有值，候選的訓練列數可能少於基線；比較候選時以 `training_row_count` 一併記錄各候選的列數。

### 需要比訓練窗更長的歷史時

任務設定 `training.policies.max_training_hours`（例如高負載預警的 393 日）時，`load_training_data` 只讀訓練窗內的歷史。研究需要更長的歷史時，移除上限後再讀：

```python
from shiro_mlops.ml_tasks.definition import replace_training, require_training

task = deployed_task("high_load_alert")
policies = require_training(task).policies.model_copy(update={"max_training_hours": None})
unbounded = replace_training(task, policies=policies)
data = load_training_data(unbounded, runtime, as_of=cutoff)
```

研究報告須註明移除了訓練窗上限：以這份資料評估的候選，訓練時看到的歷史比正式訓練長。

---

## 3. 確認凍結資料提供的起點

選擇起點前，先列出凍結資料中每個能通過起點有效性檢查的發布時刻，並確認評估起點能否涵蓋 7 個日曆日：

```bash
uv run --package lab python -m lab.origins dynamic_horizon_forecast --freeze <凍結檔>
```

- 起點是模擬的發布時刻，每小時第 15 分，與已發布預報的排程相同；標準模式的起點從氣象署預報開始入庫之後才有。
- `run:` 各行為合格起點的連續區間；區間之間的空缺來自負載缺口，或負載起點落後發布時刻太久。
- 加上 `--explain` 另列被拒絕的起點：`rejected:` 各行為連續且失敗於同一項檢查的區間，下一行 `latest reason:` 為區間最後一個起點的拒絕原因。最後一段 `lookback load completeness` 的 `first missing:` 即擋住最新起點的負載缺口，缺口移出 lookback 後起點才會恢復合格。
- `search origins:`／`eval origins:` 為建議切分；`sufficient: no` 表示評估起點不足，只能產出探索報告。
- 天氣候選加上 `--reference-points` 與 `--weights`；三點加權的合格起點可能比基線少，研究應使用各候選合格起點的交集。
- 需要診斷時加上 `--mode weather_known` 列出「氣象已知」模式的起點；它不需要預報，起點較多，但數字只作診斷。

## 4. 執行滾動起點回測 (Rolling-Origin Backtest)

在研究腳本或 Jupytext `.py` 中，以 `open_freeze` 取得 runtime、以 `load_training_data` 取得訓練資料，再以 `rolling_origin_backtest` 評估基線與候選參數：

```python
from pathlib import Path

import pandas as pd

from lab.backtest import rolling_origin_backtest, verify_non_overlapping_target_windows
from shiro_mlops.freeze import open_freeze, read_freeze_manifest
from shiro_mlops.ml_tasks.definition import replace_training, require_training
from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task
from shiro_mlops.ml_tasks.runner import load_training_data

freeze = Path("<凍結檔>")
runtime = open_freeze(freeze)
cutoff = read_freeze_manifest(freeze).frozen_at
task = deployed_task(DYNAMIC_HORIZON_FORECAST)
data = load_training_data(task, runtime, as_of=cutoff)

search_origins = [
    pd.Timestamp("2026-10-26 18:15:00"),
    pd.Timestamp("2026-10-27 18:15:00"),
    pd.Timestamp("2026-10-28 18:15:00"),
]
eval_origins = [
    pd.Timestamp("2026-10-29 18:15:00"),
]
# 評估起點須晚於搜尋起點且目標時段不重疊，否則拋出 ValueError
verify_non_overlapping_target_windows(search_origins, eval_origins, horizon_hours=24)

# 1. 基線回測（使用現行 TOML 參數，標準模式）
baseline_search = rolling_origin_backtest(task, data, search_origins, 24, runtime=runtime)

# 2. 以 replace_training 覆寫候選參數（不修改正式 TOML）
params = require_training(task).params
candidate_task = replace_training(
    task,
    params=params.model_copy(
        update={
            "lags": [1, 2, 3, 24, 48, 168],
            "rolling_windows": [6, 24, 48],
            "model": params.model.model_copy(
                update={"n_estimators": 150, "learning_rate": 0.03, "num_leaves": 31}
            ),
        }
    ),
)
candidate_search = rolling_origin_backtest(
    candidate_task, data, search_origins, 24, runtime=runtime
)

# 3. 在不重疊的評估起點上比較是否贏過基線（整體 MAPE 較低即為贏）
baseline_eval = rolling_origin_backtest(task, data, eval_origins, 24, runtime=runtime)
candidate_eval = rolling_origin_backtest(candidate_task, data, eval_origins, 24, runtime=runtime)
is_adopted = candidate_eval.beats(baseline_eval)
```

操作時的檢查步驟：

1. 先以基線參數對兩組起點各跑一次回測；若拋出 `ValueError`，訊息會指出不合格的起點與條件，改選第 3 節列出的合格起點。
2. 記下 `forecast_modes` 中降級的起點數；降級起點的天氣含前一日觀測或氣候值等替代值，誤差通常較大。
3. 研究過程若記錄 MLflow run，experiment 名稱使用 `lab/<topic>`，不寫入 model registry。

---

## 5. 建立研究主題目錄與撰寫報告 (`README.md`)

每個研究主題存放於 `lab/<YYYY-MM-DD>-<topic>/`：

1. 建立 `lab/<YYYY-MM-DD>-<topic>/`，研究腳本以 Jupytext `percent` 格式撰寫，標頭宣告 `formats: ipynb,py:percent`。
2. 需要互動探索時產生配對 notebook（`*.ipynb` 由 `.gitignore` 排除，只有 `.py` 與 `README.md` 進版控）：

   ```bash
   uv run --package lab jupytext --sync lab/<YYYY-MM-DD>-<topic>/<script>.py
   ```

3. 程式變更全部 commit 後，在該 commit 上執行研究腳本，報告中的數字必須來自這次執行。
4. 依 [研究空間 §5](../reference/lab.md#5-研究報告labyyyy-mm-dd-topicreadmemd) 的固定段落與重現紀錄欄位撰寫 `README.md`，Git revision 填第 3 步的 commit SHA，凍結資料填凍結檔路徑、`frozen_at` 與 `sha256`。
5. 引用凍結檔或 `*.ipynb` 等不進版控的路徑時使用 code span，不用 Markdown 連結，否則 CI 死連結檢查會失敗。
6. 若結論為採用，在同一個 PR 更新任務設定 TOML 的 `[training.params]`（或 `[training.weather]`），並在參數旁加註解連回報告。

---

## 6. 交付一份模型交付包

研究的結論是「以研究訓練的模型取代現役模型」時，把模型寫成交付包交給主機，通過平台的可服務檢查與評估閘門後，再以 PR 釘選。介面與規則見[研究空間 §2.1](../reference/lab.md#21-交付包labhandoffpy)，主機端的指令見 [ML 任務設定 §10](../reference/ml-tasks.md#10-交付handoffpyml_taskshandoff_evaluationpy)。

1. **凍結**：依第 2 節凍結資料，記下凍結檔路徑與 SHA-256。主機要以同一份凍結檔核對交付包，被交付包引用的凍結檔不得刪除。
2. **訓練**：研究腳本與研究主題目錄全部 commit 後，在該 commit 上訓練並寫出交付包。交付包目錄放在版控之外（例如工作樹的 `data/lab/outbox/<topic>/`，`data/` 不進版控）：

   ```python
   from pathlib import Path

   from lab.handoff import precheck, preview_gate, stored_contender, train_handoff
   from shiro_mlops.ml_tasks.deployed import DYNAMIC_HORIZON_FORECAST, deployed_task

   freeze = Path("<凍結檔>")
   package = Path("data/lab/outbox/2026-12-02-recipe-study")
   task = deployed_task(DYNAMIC_HORIZON_FORECAST)  # 研究的配方以 replace_training／with_weather 換上
   train_handoff(task, freeze, package, study_directory="lab/2026-12-02-recipe-study")
   ```

   - 工作樹有未提交變更時拋 `UncommittedChangesError`，不寫任何檔案：先 commit。
   - 預設保留凍結資料最後 14 天不擬合，交付後閘門當下就能判定。要用到凍結時刻為止的全部資料，傳 `hold_out_gate_window=False`，閘門要等交付後累積 14 天的新負載才判得出來。把所選寫進研究報告。

3. **預檢**：`print(precheck(package, task).to_text())`。不可服務時依規則代碼修正後重新訓練；預檢不判 `servability-source-revision-not-on-dev`，那一條要等研究主題合併進 `dev` 後由主機判。
4. **預覽閘門**：在凍結資料上以平台的評分器和對手比，預覽不算判定：

   ```python
   serving = stored_contender(task, "<現役模型的 SHA-256>")
   preview = preview_gate(task, package, freeze, opponent=serving)
   print(preview.verdict, preview.reason)
   print(preview.candidate.score.core_metric, preview.opponent.score.core_metric)
   ```

   - 現役模型的 SHA-256 在主機上查：`uv run python -m shiro_mlops.handoff serving dynamic_horizon_forecast`。和 naive 基準比時省略 `opponent`；和另一份已提交的交付包比時傳它的 SHA-256（`handoff status` 查得），還沒提交的傳 `package_contender(<目錄>)`。
   - `stored_contender` 從主 checkout 的 `DATA_DIR` 唯讀載入，須在主機的工作樹執行。

5. **合併研究主題的 PR**：研究報告寫明交付包、預檢與預覽的結果，PR 進 `dev`，以 merge commit 合併（不用 squash 或 rebase），訓練用的 commit 才會是 `dev` 的祖先。
6. **提交**：合併後在主機執行：

   ```bash
   uv run python -m shiro_mlops.handoff submit data/lab/outbox/2026-12-02-recipe-study
   ```

   指令印出存放位置與交付包的 SHA-256。印出 `source revision is not on origin/dev` 時，正式的可服務檢查會拒絕它：確認第 5 步的合併方式後重新訓練與提交。

   印出凍結檔 `is unverified` 時，交付包以未驗證的凍結訓練，不會被複製或記錄：等匯入已驗證後依[第 2 節](#2-凍結資料)重新凍結，再從第 2 步重新訓練。清單讀不出來時也會拒絕，因為無法確認是否已驗證；凍結檔與同名的 `.json` 清單要放在一起。
7. **查看判定**：`uv run python -m shiro_mlops.handoff status <sha256>`。可服務檢查與閘門在 Dagster 的評估 run 執行，判定出來前 `awaiting_verdict` 為 `true`；`inconclusive` 每天重評一次。
8. **開釘選的 PR**：判定為 `passed` 後，開 PR 進 `dev`，在 `serving/<task_id>.toml` 加上 `pinned_model = "<sha256>"`，PR 內文貼上 `status` 的報告。發布到 `main` 並更新主機後，reconciler 核對通過才生效。
