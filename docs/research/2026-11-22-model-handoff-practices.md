# 業界從研究到平台的模型交付做法調查

> - Created: 2026-11-22
> - Last Updated: 2027-01-01
> - Status: Closed
> - Related: [GitHub #272](https://github.com/shiroki9979/shiro-mlops/issues/272)、[GitHub #270](https://github.com/shiroki9979/shiro-mlops/issues/270)

本調查對應 [#272 調查業界從研究到平台的模型交付做法](https://github.com/shiroki9979/shiro-mlops/issues/272)，屬於地圖 [#270](https://github.com/shiroki9979/shiro-mlops/issues/270)。

- 性質：只陳述事實與取捨，不做決定。決定留給 [#274 平台是否保留排程重訓](https://github.com/shiroki9979/shiro-mlops/issues/274)、[#275 推論程式碼歸誰](https://github.com/shiroki9979/shiro-mlops/issues/275)、[#277 模型交付包的內容與驗收關卡](https://github.com/shiroki9979/shiro-mlops/issues/277)。
- 用語：「研究者」「平台維護者」「模型交付包」「釘選」沿用地圖 #270 的用法（GLOSSARY 新詞尚在分支 `claude/wonderful-brown-kxt7yb`，未合併）。

## 摘要

1. **交付物的共同骨架是「一個目錄 + 一份宣告檔」**：MLflow 的 `MLmodel`、MLServer 的 `model-settings.json`、Triton 的 `config.pbtxt`、KServe 與 Seldon 的格式或能力標籤。宣告檔至少說明「由哪個 runtime 載入」；輸入輸出 schema 多半是選填，只有 Triton 的最小設定與 Databricks Unity Catalog 的 MLflow registry 強制要求。
2. **評估證據與資料血緣通常不放在模型目錄，而是放在 registry 或 metadata store**：MLflow 的 run 與 dataset digest、SageMaker 的 `ModelMetrics`（每份報告附 `ContentDigest`）與 `MetadataProperties.CommitId`、Vertex 的 `ModelEvaluation` 與 ML Metadata artifact、TFX 的 ML Metadata。純 serving 系統（KServe、MLServer、Seldon、Triton、TF Serving）的模型規格不承載這兩項。
3. **非執行格式的支援集中在樹模型與張量**：LightGBM 的原生模型檔（`Booster.save_model` 的輸出）在 MLflow、KServe、MLServer、Seldon 與 Triton FIL 都以原生方式載入；sklearn 物件在 KServe、MLServer、Seldon 與 Vertex 預建容器仍以 joblib／pickle 載入。MLflow 自 v3.14.0 起把 sklearn flavor 的預設格式改為 skops（v3.18.0 起 Databricks 環境例外），v3.18.0 新增 `MLFLOW_ALLOW_MODEL_CODE_EXECUTION=false`，可一併拒絕 pyfunc、pickle、附帶程式碼目錄與 models-from-code 的模型。所有「自訂 Python 推論」途徑都等於在平台端執行交付者提供的程式碼。
4. **釘選與回退分三型**：可變的具名指標（MLflow alias、Vertex `default` alias、TF Serving version label）、顯式的版本清單或位置（TF Serving 與 Triton 的 `specific`、KServe 的 `storageUri` 加 canary 分流），以及狀態或比較閘門（SageMaker `ModelApprovalStatus`、TFX blessing）。預設「取最新版本」的系統會讓重訓產物自動上線；要與釘選並存，業界的做法是讓重訓產物落在指標之外，或讓它先通過閘門。
5. **新模型家族的接入分三型**：格式到 runtime 的對照表（KServe `supportedModelFormats`、Seldon `requirements` 標籤、Triton backend），新增家族等於新增並註冊一個 runtime；交付物自帶 runtime 類別路徑（MLflow `loader_module`、MLServer `implementation`），平台不必改，但會執行交付者的程式碼；自帶容器（SageMaker、Vertex、KServe custom predictor、BentoML），平台只認 HTTP 契約。

## 範圍與方法

- 題目範圍：MLflow Models 與 Model Registry、KServe、MLServer、Seldon Core 2、BentoML、Vertex AI Model Registry、SageMaker Model Registry；另補 TFX、TF Serving、Triton（含 FIL backend）、skops、safetensors 與 Databricks 的部署模式。
- 來源分級：讀到原文者標〔一手〕（官方文件、規格、API 參考或原始碼）；只取得搜尋摘錄者標〔摘錄〕。多個官方文件站連不到（見[限制](#限制)），改讀該專案 GitHub 上的文件原始檔與原始碼，這些仍屬一手。
- 版本基準（2026-11-22 讀取）：MLflow `v3.18.0`（2026-11-03 發布；本 repo `uv.lock` 鎖 `3.15.1`）、KServe `v0.21.0`（2026-09-25）與 `kserve/website` 的 `main`、MLServer `1.7.1`（2025-06-06，PyPI 上的最新版）、Seldon Core `v2` 分支、BentoML `v1.4.40`（2026-10-23）、`googleapis/googleapis` 與 `googleapis/python-aiplatform` 的預設分支、AWS 文件現行版、TFX `master`、TF Serving `master`、Triton `main`。MLflow 文件頁面讀的是 `master`，與版本相關的敘述另以 `v3.18.0` 標籤核對。

## 1. 各做法的事實

### 1.1 MLflow Models 與 Model Registry

#### MLflow 的交付物與宣告

- MLflow Model 是一個目錄，根目錄有 YAML 格式的 `MLmodel`，列出 `flavors`，另可有 `time_created`、`run_id`、`signature`、`input_example`、`mlflow_version` 等欄位；記錄模型時自動寫入 `conda.yaml`、`python_env.yaml`、`requirements.txt`，選填 `input_example.json`、`serving_input_example.json` 與只記名稱不記值的 `environment_variables.txt`〔一手：[MLflow Models](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/model/index.mdx)〕。
- flavor 是「部署工具理解模型的約定」；`python_function`（pyfunc）是 Python 模型的預設通用介面，任何 MLflow Python 模型都應可用 pyfunc 載入。範例 `MLmodel` 中 pyfunc 以 `loader_module: mlflow.sklearn` 指名載入它的 Python 模組〔一手：同上〕。
- signature 描述輸入、輸出與推論參數，有欄位型（`ColSpec`）與張量型兩種。以 pyfunc 載入、使用 MLflow 部署工具或 REST serving 時會強制檢查：必要欄位缺少即失敗、選填欄位可缺、多出的欄位被忽略、只做安全的型別轉換。Unity Catalog 的 registry 拒絕沒有 signature 的模型〔一手：[Model Signatures](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/model/signatures/index.mdx)〕。
- 相依：預設由 import 推導；在 uv 專案中會改以 `uv export` 從 `uv.lock` 匯出，並把 `uv.lock`、`pyproject.toml`、`.python-version` 複製進模型目錄。文件明列「uv workspaces are not supported」，workspace 成員須當作獨立的 uv 專案。文件建議記錄後以 `mlflow.models.predict` 在虛擬環境中驗證〔一手：[Managing Dependencies, v3.18.0](https://github.com/mlflow/mlflow/blob/v3.18.0/docs/docs/classic-ml/model/dependencies/index.mdx)〕。
- 評估證據：`mlflow.models.evaluate` 產生指標；2.18.0 起模型驗證移至 `mlflow.validate_evaluation_results`〔一手：[Evaluate](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/evaluation/index.mdx)〕。`MetricThreshold` 除絕對門檻 `threshold` 外，還有相對 baseline 模型的 `min_absolute_change` 與 `min_relative_change`〔一手：[validation.py, v3.18.0](https://github.com/mlflow/mlflow/blob/v3.18.0/mlflow/models/evaluation/validation.py)〕。
- 資料血緣：`mlflow.data` 的 Dataset 有自動計算的 digest 與指向原始位置的 source，以 `mlflow.log_input(dataset, context="training")` 綁到 run〔一手：[MLflow Datasets](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/dataset/index.mdx)〕；registry 的每個 model version 連到產生它的 run 或 logged model〔一手：[Model Registry](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/model-registry/index.mdx)〕。

#### MLflow 的非 pickle 格式支援與限制

- LightGBM flavor：`lightgbm.Booster` 一律以 Booster 自身的 `save_model()` 存成 `model.lgb`（原生格式）；sklearn 型的 `LGBMRegressor`、`LGBMClassifier` 才依 `serialization_format` 選 `skops`、`cloudpickle` 或 `pickle`〔一手：[mlflow/lightgbm, v3.18.0](https://github.com/mlflow/mlflow/blob/v3.18.0/mlflow/lightgbm/__init__.py)〕。
- sklearn flavor 的 `save_model` 預設 `serialization_format`：`v3.13.0` 為 `cloudpickle`，`v3.14.0`（2026-06-17 發布）起為 `skops`〔一手：[v3.13.0](https://github.com/mlflow/mlflow/blob/v3.13.0/mlflow/sklearn/__init__.py)、[v3.14.0](https://github.com/mlflow/mlflow/blob/v3.14.0/mlflow/sklearn/__init__.py)〕；`v3.18.0` 在 Databricks runtime 或 Databricks tracking URI 下改回 `cloudpickle`〔一手：[v3.18.0](https://github.com/mlflow/mlflow/blob/v3.18.0/mlflow/sklearn/__init__.py)〕。`mlflow 3.15.1` 的 `requires_dist` 含 `skops<1`〔一手：[PyPI mlflow 3.15.1](https://pypi.org/project/mlflow/3.15.1/)〕。
- `MLFLOW_ALLOW_MODEL_CODE_EXECUTION=false`（3.18.0 新增，取代 `MLFLOW_ALLOW_PICKLE_DESERIALIZATION`）會拒絕：任何經 `mlflow.pyfunc.load_model` 載入的模型（含 `mlflow models serve`，理由是 pyfunc 模型會指名載入它的 Python 模組）、pickle／cloudpickle 模型、帶 `code_paths` 的模型、models-from-code、位於 Python path 上目錄中的模型等；不執行程式碼的模型應改用該 flavor 自己的 `load_model`。預設值為 `true`。在 Databricks Runtime 與 Model Serving 中這些檢查被略過，理由是受管 artifact store 保護模型不被未授權修改〔一手：[Pickle-Free Model format, v3.18.0](https://github.com/mlflow/mlflow/blob/v3.18.0/docs/docs/classic-ml/tracking/pickle-free-models/index.mdx)〕。
- models-from-code 以獨立 Python 腳本定義模型，完全避開 pickle，但載入時會執行該腳本；只支援 LangChain、LlamaIndex 與 `PythonModel`〔一手：[MLflow Models](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/model/index.mdx)〕。

#### MLflow 的釘選、alias 與回退

- 概念：registered model（唯一名稱）→ model version（每次註冊遞增）→ alias（可變、具名指向某個 version，例如 `models:/MyModel@champion`）→ tag（例如 `validation_status:approved`）〔一手：[Model Registry](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/model-registry/index.mdx)〕。
- alias 經 UI 或 `set_registered_model_alias` 重新指派；以 alias 載入的程式下次執行即取到新版本，「讓模型部署與推論工作負載解耦」。一個 version 可同時有多個 alias。Model Stages 自 2.9.0 起 deprecated〔一手：[Registry workflow](https://github.com/mlflow/mlflow/blob/master/docs/docs/classic-ml/model-registry/workflow.mdx)〕。所讀文件沒有描述任何會自動移動 alias 的行為。
- 跨環境推進：文件把「成熟做法」寫成推進程式碼（訓練、推論與基礎設施程式碼經 CI 推進，正式環境自動重訓），「簡單情境」則以 `copy_model_version` 把 `models:/...-staging@candidate` 複製為正式 registered model 的新 version〔一手：同上〕。

#### MLflow 的新模型家族接入

內建 flavor 由 MLflow 維護；其餘以 pyfunc 的 `PythonModel` 或 models-from-code 包裝，載入時執行交付者的程式碼。

### 1.2 KServe

- **宣告**：InferenceService 的 predictor 以 `modelFormat`（`name`、`version`）與 `storageUri` 指定模型，可選 `runtime` 指定特定 ServingRuntime〔一手：[predictor_model.go](https://github.com/kserve/kserve/blob/v0.21.0/pkg/apis/serving/v1beta1/predictor_model.go)、[predictor.go](https://github.com/kserve/kserve/blob/v0.21.0/pkg/apis/serving/v1beta1/predictor.go)〕。
- **runtime 對照表**：ServingRuntime／ClusterServingRuntime 宣告 `supportedModelFormats`（`name`、`version`、`autoSelect`、`priority`），控制器依模型格式自動挑選 runtime；文件說明可新增或自訂 runtime 而「不必修改任何控制器程式碼」。內建 runtime 包括 `kserve-lgbserver`（LightGBM）、`kserve-sklearnserver`、`kserve-xgbserver`、`kserve-mlserver`、`kserve-tritonserver` 等〔一手：[Serving Runtime](https://github.com/kserve/website/blob/main/docs/concepts/resources/servingruntime.md)、[servingruntime_types.go](https://github.com/kserve/kserve/blob/v0.21.0/pkg/apis/serving/v1alpha1/servingruntime_types.go)〕。
- **格式**：lgbserver 在模型目錄中找唯一一個 `.bst` 檔，以 `lightgbm.Booster(model_file=...)` 載入；sklearnserver 只認 `.joblib`、`.pkl`、`.pickle`，以 `joblib.load` 載入〔一手：[lgbserver](https://github.com/kserve/kserve/blob/v0.21.0/python/lgbserver/lgbserver/model.py)、[sklearnserver](https://github.com/kserve/kserve/blob/v0.21.0/python/sklearnserver/sklearnserver/model.py)〕。
- **自訂**：繼承 `kserve.Model` 覆寫 `load()`、`predict()`（另有 `preprocess`、`postprocess`），自行建置映像檔〔一手：[Custom Predictor](https://github.com/kserve/website/blob/main/docs/model-serving/predictive-inference/frameworks/custom-predictor/custom-predictor.md)、[model.py](https://github.com/kserve/kserve/blob/v0.21.0/python/kserve/kserve/model.py)〕。
- **schema**：Open Inference Protocol 的 model metadata 端點回傳 `platform`、選填的 `versions`，以及 `inputs`、`outputs` 的張量描述（名稱、資料型別、形狀）〔一手：[V2 Protocol](https://github.com/kserve/website/blob/main/docs/concepts/architecture/data-plane/v2-protocol/v2-protocol.md)〕。模型規格沒有評估證據或血緣欄位。
- **釘選與回退**：`canaryTrafficPercent` 在新 revision 與最後一個 ready revision 間分流；KServe 自動追蹤最後一個以 100% 流量上線的 revision；把目前模型的 `canaryTrafficPercent` 設為 0 即「釘選前一個模型」，流量全數回到前一個 rolled-out revision；只在 serverless 部署模式支援〔一手：[Canary Rollout Strategy](https://github.com/kserve/website/blob/main/docs/model-serving/predictive-inference/rollout-strategies/canary.md)、[Canary 範例](https://github.com/kserve/website/blob/main/docs/model-serving/predictive-inference/rollout-strategies/canary-example.md)、[component.go](https://github.com/kserve/kserve/blob/v0.21.0/pkg/apis/serving/v1beta1/component.go)〕。

### 1.3 MLServer

- **宣告**：`model-settings.json` 含 `name`、`implementation`（推論 runtime 類別的 Python import path）、`platform`、`versions`（訓練所用相依的版本，例如 `sklearn/0.20.1`）、`inputs`／`outputs`（張量 metadata），以及每個模型實例的 `parameters`：`uri`、`version`、`environment_path`、`environment_tarball`、`format`、`content_type`、`extra`〔一手：[settings.py, 1.7.1](https://github.com/SeldonIO/MLServer/blob/1.7.1/mlserver/settings.py)〕。
- **內建 runtime**：各框架是獨立的選裝套件，例如 `mlserver-lightgbm`、`mlserver-sklearn`、`mlserver-xgboost`、`mlserver-mlflow`〔一手：[Inference Runtimes](https://github.com/SeldonIO/MLServer/blob/1.7.1/docs/runtimes/index.md)〕。LightGBM runtime 以 `lgb.Booster(model_file=...)` 載入 `model.bst`；sklearn runtime 以 `joblib.load` 載入 `model.joblib`、`model.pickle` 或 `model.pkl`〔一手：[lightgbm.py](https://github.com/SeldonIO/MLServer/blob/1.7.1/runtimes/lightgbm/mlserver_lightgbm/lightgbm.py)、[sklearn.py](https://github.com/SeldonIO/MLServer/blob/1.7.1/runtimes/sklearn/mlserver_sklearn/sklearn.py)〕。
- **自訂 runtime**：繼承 `MLModel` 覆寫 `load()`、`unload()`、`predict()`。可把 `models.py` 放在模型資料夾、讓 `implementation` 指向 `models.MyCustomRuntime`；載入時 MLServer 暫時把模型資料夾加入 `sys.path` 再 import，也就是交付物內的程式碼在 serving 端執行〔一手：[Custom Inference Runtimes](https://github.com/SeldonIO/MLServer/blob/1.7.1/docs/user-guide/custom.md)、[settings.py](https://github.com/SeldonIO/MLServer/blob/1.7.1/mlserver/settings.py)〕。
- **自訂相依**：以 `environment_tarball` 或 `environment_path` 提供另一個 Python 環境；必須開啟 parallel inference，且主程序與 worker 之間以 pickle 物件溝通，因此兩邊須同一 MLServer 版本與相容的 Python〔一手：同上〕。
- 沒有 registry 或版本釘選機制；版本只是 `parameters.version` 欄位。

### 1.4 Seldon Core 2

- **宣告**：`Model` 資源的兩個核心欄位是 `storageUri` 與 `requirements` 標籤清單（例如 `sklearn`、`lightgbm`、`mlflow`、`python, mlserver`）；排程器把 Model 放到能力相符的 Server（MLServer 或 Triton）〔一手：[Models](https://github.com/SeldonIO/seldon-core/blob/v2/docs-gb/models/README.md)、[Model Resource](https://github.com/SeldonIO/seldon-core/blob/v2/docs-gb/kubernetes/resources/model.md)〕。
- **格式規則**：LightGBM 存成 `.bst`；SKLearn 須以 joblib 存成 `.joblib` 或以 pickle 存成 `.pkl`／`.pickle`；自訂 MLServer Python 是含 `MLModel` 子類別的 Python 檔；可另附 `model-settings.json` 或 `config.pbtxt`〔一手：[Inference Artifacts](https://github.com/SeldonIO/seldon-core/blob/v2/docs-gb/models/inference-artifacts.md)〕。
- **分流**：Experiment 以 `candidates` 依權重分流，`default` 指定要改寫端點的既有模型，`mirror` 可鏡像流量〔一手：[Experiment](https://github.com/SeldonIO/seldon-core/blob/v2/docs-gb/kubernetes/resources/experiment.md)〕。
- **授權**：Seldon Core v2 採 Business Source License，生產或商業用途須另行授權（非營利教育機構另有例外），各版本發布四年後轉為 Apache 2.0〔一手：[LICENSE](https://github.com/SeldonIO/seldon-core/blob/v2/LICENSE)〕。

### 1.5 BentoML

- **交付物**：Bento 打包服務原始碼、Python 相依、模型 artifact 與設定；`bentoml build` 預設打包執行目錄下所有檔案，每個 Bento 自動取得唯一版本〔一手：[Packaging for deployment](https://github.com/bentoml/BentoML/blob/v1.4.40/docs/source/get-started/packaging-for-deployment.rst)〕。
- **模型**：Model Store 是本機檔案目錄，以 `bentoml.models.create()` 存任意檔案；Service 以 `BentoModel("iris_sklearn:latest")` 參照模型，且必須在 class scope 宣告才會被 Bento 參照並隨之搬運；實際載入由 Service 程式碼負責，文件範例以 `joblib.load` 讀 `model.pkl`〔一手：[Load and manage models](https://github.com/bentoml/BentoML/blob/v1.4.40/docs/source/build-with-bentoml/model-loading-and-management.rst)〕。
- **釘選**：模型以 `name:version` 標籤識別；建置設定的 `models` 可列 `name:latest` 或指定版本〔一手：[Bento build options](https://github.com/bentoml/BentoML/blob/v1.4.40/docs/source/reference/bentoml/bento-build-options.rst)〕。
- 新模型家族等於撰寫新的 Service 程式碼並重建 Bento；所讀文件沒有評估證據或血緣欄位。

### 1.6 Vertex AI Model Registry

- **宣告**：Model 資源有 `artifact_uri`（模型 artifact 與支援檔案的目錄）、`container_spec`（部署用容器）、`predict_schemata`（instance、parameters、prediction 各一份 OpenAPI 3.0.2 Schema 的 YAML URI）、`metadata_schema_uri` 與 `metadata`、`training_pipeline`、`model_source_info`，以及建立 Model 時在 MetadataStore 產生的 `metadata_artifact`〔一手：[model.proto](https://github.com/googleapis/googleapis/blob/master/google/cloud/aiplatform/v1/model.proto)〕。評估以 `ModelEvaluation`（`metrics` 與 `metrics_schema_uri`）掛在 Model 之下〔一手：[model_evaluation.proto](https://github.com/googleapis/googleapis/blob/master/google/cloud/aiplatform/v1/model_evaluation.proto)〕。
- **版本與 alias**：每個版本有 `version_id`；`version_aliases` 格式為 `[a-z][a-zA-Z0-9-]{0,126}[a-z0-9]`，第一個版本自動取得 `default` alias，且每個 Model 必須恰有一個 `default`〔一手：[model.proto](https://github.com/googleapis/googleapis/blob/master/google/cloud/aiplatform/v1/model.proto)〕；`MergeVersionAliases` 以 `-alias` 形式移除 alias〔一手：[model_service.proto](https://github.com/googleapis/googleapis/blob/master/google/cloud/aiplatform/v1/model_service.proto)〕。
- **上傳新版本與 default**：SDK 的 `is_default_version=True` 讓新版本帶上 `default`，之後未指定版本的使用都會用它；`False` 則不移動 `default`，新版本須以 ID 或 alias 明確指定〔一手：[models.py](https://github.com/googleapis/python-aiplatform/blob/main/google/cloud/aiplatform/models.py)〕。
- **分流**：Endpoint 的 `traffic_split` 是 DeployedModel ID 對百分比的對照，總和須為 100，未列出者不收流量〔一手：[endpoint.proto](https://github.com/googleapis/googleapis/blob/master/google/cloud/aiplatform/v1/endpoint.proto)〕。
- **預建 predictor 的格式**：sklearn 以 joblib 或 pickle 載入並發出「unsafe」警告；xgboost 優先載入 `model.bst`（Booster 原生），其次才是 joblib、pickle〔一手：[sklearn predictor](https://github.com/googleapis/python-aiplatform/blob/main/google/cloud/aiplatform/prediction/sklearn/predictor.py)、[xgboost predictor](https://github.com/googleapis/python-aiplatform/blob/main/google/cloud/aiplatform/prediction/xgboost/predictor.py)〕。

### 1.7 SageMaker Model Registry

- **結構**：Model Group 收容同一問題的所有模型版本〔一手：[Create a Model Group](https://docs.aws.amazon.com/sagemaker/latest/dg/model-registry-model-group.html)〕。
- **宣告**：versioned model package 可帶 `InferenceSpecification`（含推論程式碼與模型 artifact 的 ECR 映像路徑、支援的機型、輸入輸出 content type）、`ModelApprovalStatus`（`Approved | Rejected | PendingManualApproval`，versioned 模型須為 `Approved` 才能部署）、`ModelMetrics`（ModelQuality、ModelDataQuality、Bias、Explainability 報告，每份含 `S3Uri`、`ContentType`、`ContentDigest`）、`DriftCheckBaselines`（Model Monitor 用的基準）、`MetadataProperties`（`CommitId`、`Repository`、`GeneratedBy`、`ProjectId`）、`ModelCard`、`ModelLifeCycle`（`Stage`、`StageStatus`、`StageDescription`）、`CustomerMetadataProperties`、`ValidationSpecification`（以 transform job 測試模型）、`SamplePayloadUrl`、`SkipModelValidation`〔一手：[CreateModelPackage](https://docs.aws.amazon.com/sagemaker/latest/APIReference/API_CreateModelPackage.html)〕。
- **核准與回退**：在 SageMaker 專案範本中，`PendingManualApproval → Approved` 觸發 CI/CD 部署該版本；`Approved → Rejected` 觸發 CI/CD 部署「最新一個仍為 Approved 的版本」；核准也可放進 pipeline 的條件步驟自動判定〔一手：[Update the Approval Status](https://docs.aws.amazon.com/sagemaker/latest/dg/model-registry-approve.html)〕。
- **生命週期**：staging construct 讓組織自訂階段與狀態，以 IAM 限制誰能推進（例如禁止資料科學家把 Development 推到 Production），並提供 EventBridge 事件與稽核紀錄〔一手：[Staging Construct](https://docs.aws.amazon.com/sagemaker/latest/dg/model-registry-staging-construct.html)〕。
- **推論容器契約**：以 `docker run <image> serve` 啟動；模型 tar.gz 解壓到唯讀的 `/opt/ml/model`；容器須在 8080 埠提供 `/invocations` 與 `/ping`；文件建議 `/ping` 檢查模型已載入並做一次輕量測試預測，而不是固定回 200〔一手：[Custom Inference Code](https://docs.aws.amazon.com/sagemaker/latest/dg/your-algorithms-inference-code.html)〕。

### 1.8 其他代表性做法

- **TFX 的驗收閘門**：Evaluator 在 eval split 上比較新模型與 baseline（例如目前上線或最近 blessed 的模型），符合門檻即標為 blessed；InfraValidator 以與正式相同的 model server binary 在沙盒中載入模型（`LOAD_ONLY`），可再送樣本請求（`LOAD_AND_QUERY`），只看請求是否成功、不看預測是否正確；Pusher 只推送有 blessing 的模型〔一手：[Evaluator](https://github.com/tensorflow/tfx/blob/master/docs/guide/evaluator.md)、[InfraValidator](https://github.com/tensorflow/tfx/blob/master/docs/guide/infra_validator.md)、[Pusher](https://github.com/tensorflow/tfx/blob/master/docs/guide/pusher.md)〕。
- **TF Serving 的版本政策**：每個模型一個 `base_path`，底下是數字版本目錄，預設服務最大版本號；`model_version_policy { specific { versions: 42 } }` 釘選特定版本，文件明言用於「回退到已知良好版本」；`version_labels`（如 `stable`、`canary`）提供間接層，回退等於還原舊設定；標籤只能指向已載入的版本〔一手：[Serving Config](https://github.com/tensorflow/serving/blob/master/tensorflow_serving/g3doc/serving_config.md)〕。
- **Triton 的 model repository**：`<model>/<數字版本>/` 目錄；`config.pbtxt` 的最小設定必須有 platform 或 backend、`max_batch_size`，以及每個輸入輸出張量的名稱、資料型別與形狀；`version_policy` 有 `all`、`latest { num_versions }`、`specific`，未指定時為 latest 1，增刪版本子目錄會改變使用的版本；model control mode 有 `NONE`、`EXPLICIT`、`POLL`，文件說 `POLL` 不建議用於正式環境〔一手：[Model Repository](https://github.com/triton-inference-server/server/blob/main/docs/user_guide/model_repository.md)、[Model Configuration](https://github.com/triton-inference-server/server/blob/main/docs/user_guide/model_configuration.md)、[Model Management](https://github.com/triton-inference-server/server/blob/main/docs/user_guide/model_management.md)〕。
- **Triton FIL backend（通用樹模型 runtime）**：以 `model_type` 參數指定 `xgboost_ubj`、`xgboost_json`、`xgboost`、`lightgbm` 或 `treelite_checkpoint`，LightGBM 預設檔名為 `model.txt`〔一手：[FIL model config](https://github.com/triton-inference-server/fil_backend/blob/main/docs/model_config.md)〕。
- **skops**：scikit-learn 官方的持久化比較表把 skops 列為「比 pickle 安全、可在不載入的情況下部分驗證內容」，代價是較慢、支援型別較少、需與訓練相同的環境；ONNX 列為「最安全」，但不是所有模型都支援、無法重建原本的 Python 物件〔一手：[Model persistence](https://github.com/scikit-learn/scikit-learn/blob/main/doc/model_persistence.rst)〕。skops 載入時逐一檢查型別，只建構預設信任或使用者明列信任的型別；無法保存任意 Python 程式碼（例如自訂函式的 `FunctionTransformer`）；文件仍提醒只載入信任來源的檔案，並以 `get_untrusted_types` 先檢查〔一手：[Secure persistence with skops](https://github.com/skops-dev/skops/blob/main/docs/persistence.rst)〕。
- **safetensors 與 revision 釘選**：safetensors 檔案是 8 位元組的 header 長度、JSON header（每個張量的 dtype、shape、offset）加上原始張量資料〔一手：[safetensors README](https://github.com/huggingface/safetensors/blob/main/README.md)〕；Hugging Face Hub 以 `revision`（branch、tag 或 commit hash）釘選下載版本，未指定時取 `main` 的最新版本〔一手：[huggingface_hub download guide](https://github.com/huggingface/huggingface_hub/blob/main/docs/source/en/guides/download.md)〕。
- **Databricks 的 deploy models 與 deploy code**：Databricks 一般建議 deploy code（同一份訓練程式碼推進到 staging 與正式環境並在正式環境訓練）；deploy models 適用於訓練非常昂貴或難以重現、所有工作在單一 workspace、沒有外部 repo 或 CI/CD 的情況；代價是省下正式環境的訓練成本，但 staging 多一道操作〔摘錄：[Databricks deployment patterns](https://docs.databricks.com/machine-learning/mlops/deployment-patterns/)，原文站點連不到〕。同樣的區分在 MLflow registry 文件中有一手版本（見 1.1）。

## 2. 依焦點比較

### 2.1 交付物包含哪些宣告

| 做法 | 輸入輸出 schema | 相依 | 評估證據 | 資料血緣 |
| --- | --- | --- | --- | --- |
| MLflow | `signature`，選填（Unity Catalog 必填），pyfunc 載入時強制 | `requirements.txt` 等，自動推導或由 `uv.lock` 匯出 | run 指標；`validate_evaluation_results` 可對 baseline 比較 | dataset digest 與 source、`run_id` |
| KServe | runtime 經 Open Inference Protocol 回報的張量 metadata | runtime 映像檔 | 無 | 無 |
| MLServer | `inputs`／`outputs`，選填；`versions` 記訓練相依版本 | `environment_tarball`／`environment_path` | 無 | 無 |
| Seldon Core 2 | 沿用 MLServer 或 Triton | `requirements` 是能力標籤，不是套件清單 | 無 | 無 |
| BentoML | 所讀文件未涵蓋 | Bento 內的 Python 相依 | 無 | 無 |
| Vertex AI | `predict_schemata`（OpenAPI 3.0.2） | `container_spec` | `ModelEvaluation` | `metadata_artifact`、`training_pipeline` |
| SageMaker | `SupportedContentTypes`（只有 MIME 類型） | `InferenceSpecification` 的映像檔 | `ModelMetrics`，每份附 `ContentDigest` | `MetadataProperties`（`CommitId`、`Repository`）、`DriftCheckBaselines` |
| Triton | `config.pbtxt` 最小設定必填 | backend | 無 | 無 |
| TFX | 所讀文件未涵蓋 | 所讀文件未涵蓋 | Evaluator 結果寫入 ML Metadata | ML Metadata |

觀察：

- schema 的粒度普遍是「欄位或張量的名稱、型別、形狀」，沒有一個做法描述「需要多長的歷史」或「需要預報還是觀測」這類時間序列的輸入需求。
- 有評估證據欄位的都是 registry（MLflow、Vertex、SageMaker）或 pipeline（TFX）；SageMaker 以內容雜湊綁住證據檔，MLflow 以 dataset digest 綁住資料。
- 只有 SageMaker 在規格裡有 git revision 欄位（`MetadataProperties.CommitId`）。

### 2.2 非 pickle、非執行格式的支援程度與限制

| 做法 | LightGBM | sklearn | 自訂推論程式 |
| --- | --- | --- | --- |
| MLflow | Booster 以原生格式存 `model.lgb` | v3.14.0 起預設 skops（v3.18.0 起 Databricks 環境例外） | pyfunc 或 models-from-code，載入即執行程式碼；3.18.0 可全域拒絕 |
| KServe | `.bst`，`Booster(model_file=...)` | joblib／pickle | custom predictor 映像檔 |
| MLServer | `model.bst`，`Booster(model_file=...)` | joblib／pickle | `implementation` 可指向模型資料夾內的 `.py` |
| Seldon Core 2 | `.bst` | `.joblib`／`.pkl`／`.pickle` | MLServer 或 Triton 的 Python 模型 |
| Vertex AI 預建容器 | 所讀原始碼未涵蓋 | joblib／pickle，附 unsafe 警告 | 自訂容器 |
| SageMaker | 所讀文件未涵蓋 | 所讀文件未涵蓋 | 容器內的推論程式 |
| Triton | FIL backend 的 `model.txt` | 所讀文件未涵蓋 | Python backend |
| BentoML | 由 Service 程式碼決定 | 由 Service 程式碼決定 | Service 本身就是程式碼 |

觀察：

- 樹模型有跨工具一致的原生文字或 JSON 格式（LightGBM 文字、XGBoost JSON／UBJ、Treelite），因此有 Triton FIL 這種「不跑 Python、依格式清單載入」的通用 runtime。
- sklearn 的非 pickle 選項只有 skops 與 ONNX；skops 仍以型別白名單為信任模型，文件不宣稱可安全載入不信任來源。
- 「模型檔本身不執行程式碼」與「推論邏輯由交付者決定」在所讀的每個工具中都互斥：一旦需要自訂推論，交付者的程式碼就會在 serving 端執行。MLflow 3.18.0 的旗標把這條界線做成可設定的開關，並以「flavor 自己的 `load_model`」作為不執行程式碼的路徑。

### 2.3 釘選、alias、回退，以及與排程重訓的共存

| 型態 | 例子 | 釘選 | 回退 | 新版本出現時 |
| --- | --- | --- | --- | --- |
| 可變具名指標 | MLflow alias、Vertex alias、TF Serving `version_labels` | 把指標指向某版本 | 把指標指回舊版本 | 指標不動；Vertex 的 `is_default_version=True` 會移動 `default` |
| 顯式版本或位置 | TF Serving／Triton `specific`、KServe `storageUri`、BentoML 標籤 | 在設定中寫死版本 | 改回舊值；KServe 另可把 canary 設 0% | 不影響服務中的版本 |
| 預設取最新 | TF Serving 預設、Triton 預設 latest 1 | 無（除非改為 `specific`） | 移除新版本目錄或改政策 | 自動上線 |
| 狀態閘門 | SageMaker `ModelApprovalStatus`、`ModelLifeCycle` | 只有 `Approved` 可部署 | `Approved → Rejected` 觸發部署最新 Approved 版本 | 需經核准 |
| 比較閘門 | TFX Evaluator blessing、MLflow `MetricThreshold` 對 baseline | 只推送通過者 | 所讀文件未描述 | 重訓產物自動比較，通過才推送 |

觀察：

- 與排程重訓並存的兩條路：重訓產物「落在指標之外」（MLflow alias 只經明確指派才改變、Vertex `is_default_version=False`、TF Serving 只把 `canary` 標籤指向新版），或重訓產物「先過閘門」（TFX、SageMaker）。
- MLflow 文件與 Databricks〔摘錄〕都把「交付成品」（copy model version、deploy models）列為簡單或訓練昂貴情境的做法，把「交付程式碼、正式環境重訓」列為成熟做法；兩者在同一個 registry 結構下都可運作。
- 回退目標的來源有兩種：系統自動記得的「上一個良好版本」（KServe 的 previous rolled-out revision、SageMaker 的最新 Approved），或人工寫回的舊設定（TF Serving、MLflow alias）。

### 2.4 新模型家族如何接入

1. **格式到 runtime 的對照表**：KServe `supportedModelFormats`、Seldon `requirements` 對 Server 能力、Triton backend 與 FIL 的 `model_type`。新增家族＝撰寫並註冊一個新 runtime；控制器與既有 runtime 不變；交付物只帶格式名稱與檔案。
2. **交付物自帶 runtime 類別路徑**：MLflow `MLmodel` 的 `loader_module`、MLServer 的 `implementation`（可指向模型資料夾內的 Python 檔）。新增家族不必改平台，但平台載入時執行交付者的程式碼；MLflow 3.18.0 的嚴格模式正是以拒絕這條路徑來收緊信任邊界。
3. **自帶容器**：SageMaker 與 Vertex 的自訂容器、KServe custom predictor、BentoML。平台只認 HTTP 契約與健康檢查；新增家族＝建置並部署新映像檔。
4. **通用中間格式**：ONNX、Treelite 或 FIL 支援的樹模型格式。只要新家族能轉成既有格式，平台不必改；代價是轉換工具與格式覆蓋範圍（scikit-learn 文件：不是所有模型都支援 ONNX）。

## 3. 對本 repo 的對照

本節只列適用性與代價，不下結論。現況要點：

- 任務類型（[ADR-0009](../adr/0009-decouple-ml-tasks-via-task-config-and-task-types.md)）同時擁有訓練、評估、推論與保存；模型以原生非執行格式保存（[ADR-0010](../adr/0010-persist-models-in-native-non-executable-formats.md)）：LightGBM Booster 文字格式，AutoEncoder 為 `.npz`（`allow_pickle=False`）加 JSON，推論以本專案的 numpy 前向計算（[ML 任務 §4](https://github.com/shiroki9979/shiro-mlops/blob/d1f30bf072/docs/reference/ml-tasks.md#4-模型保存tasksmodel_storepy)）。
- 每次 `{task_id}__model` 排程訓練都以原子交換覆蓋 `DATA_DIR/models/<task_id>/`，版本識別是目錄的 SHA-256；同時以 artifact URI 建立 MLflow model version（不是 logged model），但 API 與已發布預報只讀檔案目錄、不讀 registry；API 程序啟動時載入每個任務一次（`src/shiro_mlops/service/served_tasks.py`、`src/shiro_mlops/pipelines/tracking.py`、[Dagster 排程](../reference/dagster-schedules.md)）。
- 本機 compose 已有 MLflow tracking server（Postgres backend），版本以 `uv.lock` 的 3.15.1 鎖住；`lab` 禁止建立或修改 registered model 與 model version（[ADR-0011](../adr/0011-co-locate-lab-workspace-with-unidirectional-dependency.md)）。
- `uv.lock` 已因 `mlflow 3.15.1` 而含 `skops 0.14.0`；ADR-0010 否決 skops 的理由之一是「需新增相依」。

### 3.1 以 MLflow registry alias 作為釘選紀錄

- 適用性：tracking server 與 registry 已在本機運作，每次排程訓練已建立 model version；alias 只經明確指派才改變（所讀文件未描述任何自動移動），可對應「排程重訓不覆蓋釘選」。回退＝把 alias 指回舊 version。地端、單機、無雲端都不受影響。
- 代價：serving 現在讀檔案目錄，若改以 alias 決定上線版本，API 與已發布預報要多一條「alias → 模型目錄」的解析路徑，並在 registry 不可用時有明確行為（現況 MLflow 不可用時 `run_id` 為 `local_run`）。OSS registry 的 alias 沒有存取控制，除非另啟 MLflow Authentication；ADR-0011 的「lab 不得寫 registry」需重新界定。alias 的修改是 registry 內的可變狀態，不在 git 中，與「契約在同一 repo 以 CI 與 review 強制」的地圖前提不同。相關：#274、#277，以及地圖 Not yet specified 的「MLflow 的角色」。

### 3.2 以 MLflow `MLmodel` 作為模型交付包的外殼

- 適用性：`MLmodel` 已有 signature、相依、`run_id`、input example 等欄位；LightGBM Booster 以原生格式存成 `model.lgb`，與 ADR-0010 的格式選擇一致；`validate_evaluation_results` 的 `MetricThreshold` 可表達「相對現役模型」的門檻。
- 代價：signature 的粒度是欄位與張量，無法表達本 repo 的 `InputRequirements`（天氣種類、`lookback_hours`、`history_coverage`），這些仍須另行宣告；`PredictionData` 也不是單一表格。MLflow 的 uv 整合不支援 uv workspace，而本 repo 以 workspace 收納 `lab`。AutoEncoder 家族沒有對應的內建 flavor，現行 `.npz` 加 numpy 前向計算要以自訂 flavor 或 pyfunc 包裝；後者會落入 3.3 的程式碼執行問題。相關：#277。

### 3.3 以 MLflow pyfunc 或 models-from-code 接入新家族

- 適用性：新家族不必改 `src/`，最接近「新增家族零平台變更」。
- 代價：pyfunc 由 `MLmodel` 指名載入模組，models-from-code 載入即執行腳本；MLflow 3.18.0 的嚴格模式正是拒絕這兩條路，與 ADR-0010「讀取模型檔不具執行任意程式碼的能力」直接衝突。採用時，信任邊界要從「位元組不可信」改為「程式碼經 review 後可信」，而這段程式碼位於交付包而非 `src/`，review 與 CI 要能覆蓋到它。相關：#275、地圖 Not yet specified 的「交付包的信任邊界」。

### 3.4 以 skops 保存 sklearn 家族

- 適用性：skops 已在 `uv.lock`（mlflow 的相依），「新增相依」的代價已不同於 ADR-0010 撰寫時；MLflow 自 v3.14.0 起以 skops 為 sklearn 預設，代表上游把它視為 pickle 的主要替代。
- 代價：若 `src/` 直接 import skops，它就從間接相依變成直接相依，版本由 mlflow 的 `skops<1` 範圍與 lock 共同決定；skops 的安全性來自型別白名單，自訂型別須逐一信任，文件仍要求只載入信任來源；LightGBM Booster 仍需另一套格式（ADR-0010 的另一個理由不變）。現行 AutoEncoder 已用 `.npz` 加 numpy 前向計算，換成 skops 會改變「推論不重建 sklearn 物件」的現況。相關：#275、#277。

### 3.5 移植「格式到 runtime 的對照表」為行程內 registry

- 適用性：本 repo 已有任務類型 registry（`TASK_TYPES`、`get_task_type`）；KServe 與 Seldon 的做法相當於把「模型家族的推論端」獨立成以格式名稱查表的 adapter，交付包只帶格式名稱、檔案與宣告。這個形狀直接對應 M11 的成本目標：沿用既有家族時 `src/` 不變；新增家族時新增一個 adapter 並註冊，屬於一次有邊界的平台端變更。
- 代價：新增家族仍需改 `src/` 並重新部署一次（KServe 能「不改控制器」，是因為 runtime 是 ServingRuntime `containers` 中的另一個映像檔；本 repo 的推論在同一個行程內）。現行任務類型同時包含訓練與推論，拆成「訓練端歸研究者、推論 adapter 歸平台」會牽動 ADR-0009 的介面與 [ML 任務 §2](../reference/ml-tasks.md#2-任務類型介面task_types)。特徵轉換放在 adapter 還是交付包宣告，KServe 與 Seldon 的模型規格都沒有回答（它們的輸入已是特徵張量）。相關：#275、地圖 Not yet specified 的「任務類型介面的切分」與「訓練與 serving 的特徵一致性」。

### 3.6 交付物自帶 runtime 類別路徑（MLServer `implementation`）

- 適用性：形狀上最貼近「研究者交付成品、平台不改」，而且資料夾布局簡單，可在單機檔案系統運作。
- 代價：MLServer 以 `sys.path` 注入後 import 交付資料夾內的 Python 檔，等同 3.3 的程式碼執行問題；自訂相依需另一個 Python 環境，且 MLServer 在主程序與 worker 間以 pickle 溝通。MLServer 的最新版 1.7.1 發布於 2025-06-06。

### 3.7 直接採用外部 serving 系統（KServe、Seldon Core 2、MLServer、Triton）

- 適用性：MLServer 與 Triton 可在單機以行程或容器執行；Triton FIL 可直接讀 LightGBM 文字格式。
- 代價：KServe 與 Seldon 以 Kubernetes CRD 為介面，KServe 的 canary 只支援 serverless 模式；Seldon Core 2 為 BSL 授權。所有這些系統都不處理本 repo 的天氣解析與降級、負載起點過舊、`history_coverage` 等預測輸入關卡（它們假設請求已是特徵），這些仍留在平台；等於在 FastAPI 之外多一個要部署與監控的服務。相關：#275。

### 3.8 數字版本目錄加版本政策（TF Serving、Triton）

- 適用性：純檔案系統的機制，與現行 `DATA_DIR/models/<task_id>/` 的布局相近；「`specific` 釘選、預設取最新」正好描述「釘選」與「排程重訓」兩種來源的並存；可放在 git 管理的設定中，符合同一 repo 以 review 強制的前提。
- 代價：現行 `save_model` 以原子交換覆蓋單一目錄，改成多版本目錄會改變模型保存契約、保留份數與清理規則（地圖 Not yet specified 的「交付包的搬運與存放」）；Triton 文件指出依檔案系統輪詢的模式不建議用於正式環境，而本 API 目前在啟動時載入一次，版本切換要定義重新載入或重新部署的時點。相關：#274。

### 3.9 通用樹模型 runtime 的格式清單（Triton FIL）

- 適用性：FIL 以單一 runtime 支援 LightGBM 文字、XGBoost JSON／UBJ 與 Treelite，說明「同一類模型家族」可以共用一個非執行格式的推論端；這與 ADR-0010 的格式選擇相容。
- 代價：本 repo 的推論不只是「樹模型 predict」，還包括遞迴展開（ADR-0003）與直接策略的特徵組裝，這些邏輯不在任何通用 runtime 中；共用 runtime 只解決「載入與單步預測」。

### 3.10 驗收閘門：TFX Evaluator 與 InfraValidator、SageMaker ValidationSpecification

- 適用性：兩者都能在單機執行的對應物：「與現役模型比較指標」與「在與正式相同的推論程式中載入並試推論」。本 repo 已有 runner 的預測輸入關卡與固定 fixture 的測試慣例，可作為 `LOAD_AND_QUERY` 的對應物；`lab` 已有滾動起點回測，可作為比較的評估協定。
- 代價：TFX 的比較在同一份 eval split 上進行，要在本 repo 重現，需凍結的評估資料與現役模型在同一份資料上的指標；研究以觀測天氣訓練與回測，serving 使用預報與降級天氣，比較的口徑要先定（地圖 Not yet specified 的「採用判定與現役模型的比較」）。相關：#277。

### 3.11 以雜湊綁住證據與血緣（SageMaker `ModelMetrics` 與 `MetadataProperties`、MLflow dataset digest）

- 適用性：本 repo 已有快照的 SHA-256 慣例（ADR-0011）與模型目錄 SHA-256，交付包可用同樣方式記錄凍結資料雜湊、git revision 與評估報告雜湊，不需 registry。
- 代價：需要決定哪些證據由平台重算、哪些只核對雜湊；已發布預報是否要記錄交付包身分（地圖 Not yet specified 的「已發布預報記錄模型來源」）。相關：#277。

### 3.12 核准狀態機（SageMaker `ModelApprovalStatus`、`ModelLifeCycle`）

- 適用性：`Approved → Rejected` 自動退回「最新一個仍為 Approved 的版本」，是把回退目標定義成「上一份已核准的交付包」的現成語意。
- 代價：SageMaker 以 IAM 限制誰能推進階段，地圖已把真實的多人權限隔離列為範圍外；在同一 repo 內只能以 PR review 與 CI 表達「核准」，狀態若存在 registry 而不在 git，就落在 review 之外。相關：#274、地圖 Not yet specified 的「回退」。

### 3.13 Vertex 的 `is_default_version=False`

- 適用性：明確把「上傳新版本」與「改變預設使用版本」分成兩件事；本 repo 的排程重訓若保留，可對應為「重訓產生新版本但不改變上線指標」。
- 代價：Vertex 的約束「每個 Model 恰有一個 `default`」由服務端強制；本 repo 若採相同語意，要自行保證指標唯一且指向存在的版本。相關：#274。

### 3.14 KServe 的 canary 與「上一個良好 revision」

- 適用性：分流與自動記住上一個良好版本，對多副本線上服務有意義。
- 代價：canary 分流的對象是請求流量；本 repo 是單機、單一 API 行程，已發布預報由排程產出、每份記下一個模型版本，分流只會作用在隨需請求的預報，而預報實績只計已發布預報。「上一個良好版本」的概念可以單獨借用，分流本身對預報實績沒有作用。

### 3.15 BentoML 的程式碼加模型打包

- 適用性：一份 Bento 同時鎖住推論程式碼、相依與模型版本，搬運時不會遺漏。
- 代價：Bento 本身就是要執行的程式碼與映像檔；放進本 repo 等於讓交付包帶程式碼，與 ADR-0010 衝突，且與「`src/` 是唯一推論程式碼來源」的現況不同；每份交付都要重建映像檔，與 M11 的重新部署次數指標方向相反。

### 3.16 deploy models 與 deploy code 的取捨

- 適用性：地圖已定案「交付已訓練的成品」，屬於 deploy models；Databricks〔摘錄〕列出的適用條件中，「所有工作在單一 workspace」「沒有外部 repo 或 CI/CD」只有前者與本 repo 相符（同一台機器、同一 repo，但有 CI）。「訓練昂貴」不相符（LightGBM 與淺層 MLP 的訓練以排程每日執行）；「難以重現」部分相符：全台逐時實際負載持續累積，ADR-0011 才以不可變快照保證研究可在相同資料上重跑。
- 代價：MLflow 與 Databricks 都把正式環境重訓列為成熟做法；只交付成品時，「誰讓模型跟上持續累積的資料」需另行回答。相關：#274。

### 3.17 safetensors 與以 commit hash 釘選

- 適用性：本 repo 不使用張量框架，safetensors 本身不直接適用；「以內容雜湊或 commit hash 釘選而非以可變名稱」的做法，與現行模型目錄 SHA-256 的版本識別相同。
- 代價：若釘選紀錄寫成雜湊，人工閱讀與回退時需要對照表；寫成可變名稱則需另外保證名稱不被重訓移動。

## 限制

- **連不到的主機**（本 session 的網路設定不允許，DNS 解析失敗或連線失敗）：`mlflow.org`、`kserve.github.io`、`mlserver.readthedocs.io`、`docs.bentoml.com`、`docs.seldon.ai`、`docs.cloud.google.com`（`cloud.google.com` 的文件頁會轉址到此）、`www.tensorflow.org`、`docs.nvidia.com`、`scikit-learn.org`、`lightgbm.readthedocs.io`、`huggingface.co`、`docs.databricks.com`、`learn.microsoft.com`。除 LightGBM（本文未引用其文件）與 Databricks 兩站外，其餘皆改讀各專案 GitHub 上的文件原始檔、protobuf 定義或原始碼；Databricks 的部署模式只取得搜尋摘錄。另外，外部 repo 的 GitHub REST API（`api.github.com`）被本 session 的存取政策拒絕，因此只能依已知路徑讀取 raw 檔，無法列出 repo 目錄。
- **文件措辭與原始碼的落差**：MLflow 的 `pickle-free-models` 文件在 `v3.18.0` 標籤的開頭警告仍寫「pickle-free 格式將在未來版本成為預設」，同頁 SHAP 段落則寫「standalone sklearn models still use skops by default」，與同一標籤的 sklearn 與 LightGBM flavor 原始碼一致；本文以原始碼為準，並註明版本。
- **未涵蓋**：Vertex 的 ML Metadata 血緣與 Model Registry 的控制台行為（只讀 API 定義與 SDK 原始碼）；SageMaker 的內建框架容器（sklearn、XGBoost）對模型格式的要求；BentoML 的 API 型別宣告與舊版框架 API；Triton FIL 對 sklearn 樹模型的轉換流程；TFX 與 SavedModel signature 的細節；ONNX 對 LightGBM 的轉換工具。
- 所有敘述皆為 2026-11-22 讀取時的狀態，未在本機執行任何上述工具。
