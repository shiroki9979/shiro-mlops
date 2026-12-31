# 地端 LLM 推論執行環境與繁體中文寫作開放權重模型調查

> - Created: 2026-11-22
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #249](https://github.com/shiroki9979/shiro-mlops/issues/249)、[GitHub #247](https://github.com/shiroki9979/shiro-mlops/issues/247)

本調查對應 [#249](https://github.com/shiroki9979/shiro-mlops/issues/249) 調查地端 LLM 推論執行環境與適合繁體中文寫作的開放權重模型（地圖 [#247](https://github.com/shiroki9979/shiro-mlops/issues/247) M10 預報實績回顧（地端 LLM 與 RAG））。

結論先講：**本文只整理事實與取捨，不做最終選擇**（最終選擇在另一張 grilling 票）。三個執行環境（Ollama、llama.cpp server、vLLM）都有 OpenAI 相容 API 與 JSON schema 受限輸出；差別在硬體覆蓋與資源管理：Ollama 與 llama.cpp 以 GGUF 為主，能純 CPU 或 CPU/GPU 混合執行，也能同時常駐多個模型；vLLM 以 GPU 為主場，一個 server 只服務一個模型，預設把剩餘 GPU 記憶體都分給 KV cache。2026 年可取得的主流開放權重生成模型（Qwen3.5／3.6／3.8、Gemma 4、gpt-oss）多為 Apache 2.0；台灣在地模型（TAIDE、Breeze 2、Llama-3-Taiwan、FoxBrain）的最新版本仍建立在 Gemma 3 或 Llama 3.x 上，受上游授權約束，2026 年沒有查到新的通用文字模型。**沒有查到任何 2026 年新模型的繁中公開評測分數**。Embedding 的主要候選是 bge-m3／bge-reranker-v2-m3（約 568M 參數）與 Qwen3-Embedding／Qwen3-Reranker（0.6B–8B），但沒有公認的繁中檢索評測。已知風險有四類：簡繁與兩岸用語混用、數字與單位遭改寫、實際有效 context 遠小於宣稱值，以及量化對非拉丁文字語言的傷害較大。

## 範圍與查證方式

- 問題範圍依 #249：推論執行環境、依 VRAM 級距的生成模型（含台灣在地模型）、繁中檢索用 embedding 與 reranker 模型、已知風險。工作站硬體規格未知，因此第 2.4 節依 VRAM 級距列出候選。
- 一手來源的取得方式：在 2026-11-22 以 `git clone` 讀取官方 GitHub repo 的文件與模型說明，連結固定到當時的 commit（見文末[來源](#來源)）。
- 本次工作環境的網路**無法連到** `huggingface.co`、`ollama.com`、`ai.google.dev`、`arxiv.org` 等網站，因此 Hugging Face 模型卡、Ollama library 頁面、Gemma 官方模型卡、arXiv 論文的內容**只取得搜尋引擎摘錄**。這些事實都標為【摘錄】，grilling 前應開啟原文複核。
- 標記說明：
  - 【一手】：讀過官方原文（GitHub repo 指定 commit 的檔案，或本 repo 的檔案）。
  - 【摘錄】：只取得搜尋摘錄，未讀原文。
  - 【推論】：本文依上列事實推算或推論，來源原文沒有這樣寫。
  - 【實測】：本次在工作環境中實際執行得到的結果。

## 1. 推論執行環境

### 1.1 Ollama、llama.cpp server、vLLM 對照

| 面向 | Ollama | llama.cpp `llama-server` | vLLM |
| --- | --- | --- | --- |
| 授權 | MIT【一手】（[LICENSE][o-license]） | MIT【一手】（[LICENSE][l-license]） | Apache 2.0【一手】（[LICENSE][v-license]） |
| GPU | NVIDIA compute capability 5.0 以上（驅動 550 以上）、AMD ROCm v7、Vulkan、Apple Metal【一手】（[gpu.mdx][o-gpu]） | Docker 映像涵蓋 CUDA 12／13、ROCm、MUSA、SYCL、Vulkan、OpenVINO【一手】（[docker.md][l-docker]） | CUDA 需 compute capability 7.5 以上；另有 ROCm、XPU 映像【一手】（[gpu.cuda.inc.md][v-cuda]、[docker.md][v-docker]） |
| 純 CPU | 支援，`ollama/ollama` 映像不加 `--gpus` 即為 CPU 執行【一手】（[docker.mdx][o-docker]） | 支援，`ghcr.io/ggml-org/llama.cpp:server` 為 CPU 版【一手】（[docker.md][l-docker]） | x86 CPU 支援 FP32、FP16、BF16，建議 AVX512，AVX2 功能受限【一手】（[cpu.x86.inc.md][v-cpu]）；GGUF 在 x86／Arm CPU 上不支援【一手】（[quantization][v-quant]） |
| CPU／GPU 混合 | 自動分配，以 `ollama ps` 的 `PROCESSOR` 欄查看；官方建議避免卸載到 CPU 以保效能【一手】（[context-length.mdx][o-ctx]） | `-ngl` 預設 `auto`；`--fit` 預設開啟，自動調整未設定的參數以放進裝置記憶體，預設保留 1024 MiB；`--cpu-moe`／`--n-cpu-moe` 可把 MoE 專家權重留在 CPU【一手】（[server README][l-server]） | Sleep mode 可把權重卸到 CPU RAM、釋放 GPU 記憶體【一手】（[sleep_mode.md][v-sleep]）；一般推論時的 CPU offload 未查證 |
| 量化格式 | 匯入 GGUF 或 Safetensors；匯入 GGUF 時不再量化，須先用 `llama-quantize` 量化【一手】（[import.mdx][o-import]）；KV cache 可設 `f16`、`q8_0`、`q4_0`，為全域設定【一手】（[faq.mdx][o-faq]） | GGUF 全系列（`Q2_K` 至 `Q8_0`、`IQ*` 等），附 bits/weight 與大小對照表【一手】（[quantize README][l-quant]）；KV cache 可設 `q8_0`、`q4_0` 等【一手】（[server README][l-server]） | AWQ、GPTQ、Marlin、bitsandbytes、FP8（Ada／Hopper）等；GGUF「高度實驗、未最佳化」，且已移到外掛 `vllm-gguf-plugin`【一手】（[quantization][v-quant]、[gguf.md][v-gguf]） |
| 結構化輸出 | `format` 可設 `"json"` 或 JSON schema；官方建議同時把 schema 以字串放進 prompt；雲端模型不支援【一手】（[structured-outputs.mdx][o-so]） | GBNF grammar、`json_schema`、`response_format`；只支援 JSON Schema 子集，不支援的關鍵字**靜默略過**；schema 只用來限制輸出、不會注入 prompt【一手】（[grammars README][l-grammar]） | xgrammar 或 guidance 後端，支援 `json`、`regex`、`choice`、`grammar`、`structural_tag`；舊的 `guided_*` 參數已於 v0.12.0 移除【一手】（[structured_outputs.md][v-so]） |
| OpenAI 相容 API | `/v1/chat/completions`（支援 `response_format`）、`/v1/responses`、`/v1/embeddings`、`/v1/models`【一手】（[openai-compatibility.mdx][o-openai]） | chat completions、responses、embeddings 路由，另有 Anthropic Messages 相容路由【一手】（[server README][l-server]） | `/v1/completions`、`/v1/chat/completions`、`/v1/responses`、`/v1/embeddings`【一手】（[openai_compatible_server.md][v-oai]） |
| Python 呼叫 | `ollama` 套件，官方範例以 Pydantic `model_json_schema()` 傳入 `format` 再驗證【一手】（[structured-outputs.mdx][o-so]）；或 OpenAI SDK 設 `base_url='http://localhost:11434/v1/'`【一手】（[openai-compatibility.mdx][o-openai]） | OpenAI 相容路由，可用 OpenAI SDK【推論】 | 官方範例使用 OpenAI Python client【一手】（[openai_compatible_server.md][v-oai]） |
| Docker | `ollama/ollama`、`ollama/ollama:rocm`；NVIDIA 需安裝 NVIDIA Container Toolkit 並加 `--gpus=all`【一手】（[docker.mdx][o-docker]） | `server`、`server-cuda`、`server-cuda13`、`server-rocm`、`server-vulkan`、`server-intel` 等；GPU 映像在 CI 中只驗證能建置【一手】（[docker.md][l-docker]） | `vllm/vllm-openai`、`vllm/vllm-openai-rocm`、`vllm/vllm-openai-cpu`、`vllm/vllm-openai-xpu`【一手】（[docker.md][v-docker]） |
| 多模型同時載入 | `OLLAMA_MAX_LOADED_MODELS` 預設為 GPU 數 × 3（CPU 為 3）；GPU 推論時新模型須能完整放進 VRAM 才能並存，否則排隊並卸載閒置模型；模型預設閒置 5 分鐘後卸載（`keep_alive`）【一手】（[faq.mdx][o-faq]） | router mode：`--models-max` 預設 4；`--models-memory-margin` 依裝置記憶體以 LRU 卸載；`--sleep-idle-seconds` 閒置休眠【一手】（[server README][l-server]） | OpenAI 相容 server 不支援一個 server 服務多個模型，須跑多個實例並自行加路由層【一手】（[faq.md][v-faq]）；CUDA／ROCm 上 `gpu_memory_utilization` 預設 1.0，KV cache 佔用暖機後剩下的全部記憶體，同一張 GPU 有其他程序時須調低【一手】（[optimization.md][v-opt]） |
| 並行請求 | `OLLAMA_NUM_PARALLEL` 在非 MLX 後端預設 1；並行數會等比放大 context 與記憶體（2K context × 4 並行 = 8K）【一手】（[faq.mdx][o-faq]） | `-np` slots 預設 auto，支援 continuous batching【一手】（[server README][l-server]） | continuous batching、chunked prefill、prefix caching【一手】（[vLLM docs README][v-readme]） |
| Embedding／Rerank | `/api/embed` 回傳 L2 正規化向量【一手】（[embeddings.mdx][o-emb]）；`truncate` 預設 `true`，超長輸入會截斷尾端【一手】（[api.md][o-api]）；文件中查無 rerank 端點【一手】（以關鍵字搜尋 docs 目錄） | `--embedding`；`--rerank` 開啟 `/rerank`、`/v1/rerank`【一手】（[server README][l-server]） | `/v1/embeddings`；`/score`、`/rerank`、`/v1/rerank`、`/v2/rerank`【一手】（[scoring.md][v-score]） |
| 預設 context | 依 VRAM：小於 24 GiB 為 4k、24–48 GiB 為 32k、48 GiB 以上為 256k；可用 `OLLAMA_CONTEXT_LENGTH` 調整【一手】（[context-length.mdx][o-ctx]）；OpenAI 相容 API 無法設定 context，須以 Modelfile 的 `num_ctx` 另建模型【一手】（[openai-compatibility.mdx][o-openai]） | `-c` 預設 0，代表取模型宣告的值；`--fit` 可為放進記憶體而下調，下限預設 4096【一手】（[server README][l-server]） | 以 `--max-model-len` 指定，Qwen 官方範例設 262144【一手】（[Qwen3.5 README][qwen35]） |
| 其他 | 內建 Ollama 雲端模型與網路搜尋，可用 `OLLAMA_NO_CLOUD=1` 或 `~/.ollama/server.json` 的 `disable_ollama_cloud` 關閉，關閉後 log 顯示 `Ollama cloud disabled: true`【一手】（[faq.mdx][o-faq]）；Ollama library 的標籤命名可能與上游不同，例如 `qwen3:30b-a3b` 在 2025-08 指向 thinking-2507 版【一手】（[Qwen3 README][qwen3]） | 內建 web UI、function calling、speculative decoding【一手】（[server README][l-server]） | `lm-format-enforcer` 後端自 v0.33.0 起棄用【一手】（[structured_outputs.md][v-so]） |

### 1.2 Embedding 與 reranker 專用服務

- Hugging Face Text Embeddings Inference（TEI）為 Apache 2.0【一手】（[TEI LICENSE][tei-license]）。支援 XLM-RoBERTa、Qwen3、Gemma3 等架構，範例模型包括 Qwen3-Embedding-0.6B／4B／8B、multilingual-e5-large-instruct、embeddinggemma-300m、snowflake-arctic-embed-l-v2.0；reranker 範例包括 bge-reranker-large／base 與 gte-multilingual-reranker-base【一手】（[TEI README][tei]）。
- TEI 提供 CPU（x86_64、aarch64）映像，以及依 GPU 世代區分的映像：Turing（實驗性，且 Flash Attention 預設關閉）、Ampere、Ada、Hopper、Blackwell【一手】（[TEI README][tei]）。
- bge-reranker-v2-m3 在 vLLM 文件中歸類為 `XLMRobertaForSequenceClassification`【一手】（[scoring.md][v-score]），TEI 支援 XLM-RoBERTa sequence classification【一手】（[TEI README][tei]），因此 TEI 應可服務 bge-reranker-v2-m3【推論】；TEI README 的範例清單沒有直接列出它。

### 1.3 執行環境的取捨

- **硬體未知時的覆蓋面**：Ollama 與 llama.cpp 同時涵蓋純 CPU、CPU／GPU 混合，以及 NVIDIA、AMD、Intel、Vulkan 後端；vLLM 的主場是 compute capability 7.5 以上的 GPU，CPU 版只支援未量化的 FP32／FP16／BF16，GGUF 在 CPU 上不支援（見 1.1 表）。Ollama repo 根目錄有 `LLAMA_CPP_VERSION` 檔案，顯示它內含固定版本的 llama.cpp【一手】（[ollama repo][o-repo]），兩者的 GGUF 能力相近【推論】。
- **負載型態**：每週一份回顧、單一使用者，吞吐量不是瓶頸【推論】；vLLM 的 continuous batching 與依剩餘記憶體配置 KV cache 主要換來高並行吞吐，代價是 GPU 記憶體被長期佔用，可能與同機其他 GPU 工作衝突【推論，依 1.1 表的 `gpu_memory_utilization` 事實】。
- **生成、embedding、reranker 三個模型同時常駐**：Ollama 可多模型並存，但文件中沒有 rerank 端點；llama.cpp router mode 可在一個入口下以 LRU 管理多個 GGUF 模型，並提供 rerank；vLLM 須每個模型各一個實例；TEI 可專職 embedding 與 rerank（見 1.1、1.2）。
- **結構化輸出的可靠度**：三者都能以 JSON schema 限制輸出；llama.cpp 只支援 JSON Schema 子集，不支援的關鍵字靜默略過，數值範圍限制目前只對 `integer` 有效，`pattern` 必須以 `^` 開頭、`$` 結尾【一手】（[grammars README][l-grammar]）。Ollama 與 llama.cpp 都提醒要在 prompt 中描述 schema，因為模型看不到限制本身【一手】（[structured-outputs.mdx][o-so]、[grammars README][l-grammar]）。
- **預設值陷阱**：Ollama 在 VRAM 小於 24 GiB 時預設只有 4k context，而且 OpenAI 相容 API 不能調整；llama.cpp 則預設採用模型宣告的 context，再由 `--fit` 依記憶體下調（見 1.1 表）。同一份 prompt 在兩個環境可能拿到不同的 context 上限【推論】。
- **可重現性**：Ollama library 標籤可能與上游命名不一致，同一標籤也可能改指向新版（見 1.1 表「其他」）；以明確的 GGUF 檔案或完整標籤固定模型版本較能重現【推論】。
- **雲端隔離**：本專案已決定不呼叫雲端 LLM API；Ollama 內建雲端模型，需明確關閉雲端功能才能確保只在本機推論（見 1.1 表「其他」）。llama.cpp 的 `--embd-gemma-default` 等預設模型參數會從網路下載權重【一手】（[server README][l-server]），屬下載而非雲端推論【推論】。

## 2. 生成模型

### 2.1 量化後大小的估算方式

llama.cpp 以 Llama-3.1-8B 量測各量化格式的 bits/weight 與檔案大小【一手】（[quantize README][l-quant]）：

| 格式 | bits/weight | 8B 檔案大小 |
| --- | --- | --- |
| Q4_K_M | 4.8944 | 4.58 GiB |
| Q5_K_M | 5.7036 | 5.33 GiB |
| Q6_K | 6.5633 | 6.14 GiB |
| Q8_0 | 8.5008 | 7.95 GiB |
| F16 | 16.0005 | 14.96 GiB |

同一份文件列出 Llama 3.1 的 Q4_K_M 大小為 8B 4.9 GB、70B 43.1 GB【一手】（[quantize README][l-quant]）。下文「Q4 約略大小」若無其他來源，以「參數量（B）× 4.8944 ÷ 8」估算成 GB【推論】；實際檔案會因詞嵌入層、視覺編碼器等張量另行保留較高精度而不同。權重之外還要加上 KV cache 與執行環境開銷，且 Ollama 的並行數會等比放大 context 記憶體（見 1.1 表）。MoE 模型的「活躍參數」影響運算量，但全部權重仍須載入記憶體；二手來源指出 Gemma 4 26B A4B 每個 token 只活躍約 3.8B 參數，仍須載入全部 25.2B 參數【摘錄，摘錄未標明出處，搜尋結果包含 [Kaitchup][s-kaitchup] 等二手文章】。

### 2.2 國際開放權重模型

| 模型 | 發布 | 參數（總／活躍） | 原生 context | 授權 | Q4 約略大小 | 繁中、指令遵循相關的已知資訊 |
| --- | --- | --- | --- | --- | --- | --- |
| Qwen3.5-0.8B／2B／4B／9B | 2026-03-02【一手】（[Qwen3.5 README][qwen35]） | dense | 262,144【摘錄】（[Qwen3.5-9B][s-qwen35-9b]、[Qwen3.5-2B][s-qwen35-2b]） | Apache 2.0【摘錄】（[Qwen3.5-9B][s-qwen35-9b]） | 0.5／1.2／2.4／5.5 GB【推論】 | 支援 201 種語言與方言，視覺與語言統一架構【一手】（[Qwen3.5 README][qwen35]）；2B 預設非思考模式【摘錄】（[Qwen3.5-2B][s-qwen35-2b]）；9B 預設思考模式，模型卡建議保留至少 128K context 以維持思考能力；9B 的 IFEval 91.5、MMMLU 81.2（摘錄的表格欄位對應未驗證）【摘錄】（[Qwen3.5-9B][s-qwen35-9b]） |
| Qwen3.5-27B／35B-A3B／122B-A10B | 2026-02-24【一手】（[Qwen3.5 README][qwen35]） | 27B dense／35B（3B 活躍）／122B（10B 活躍） | 未查證（同系列小模型為 262,144【摘錄】） | Apache 2.0【摘錄】（[VentureBeat][s-qwen35-medium]） | 16.5／21.4／74.6 GB【推論】 | Gated DeltaNet 與稀疏 MoE 混合架構【一手】（[Qwen3.5 README][qwen35]） |
| Qwen3.6-35B-A3B／27B | 2026-04-16／2026-04-22【一手】（[Qwen3.5 README][qwen35]） | 35B（3B 活躍）／27B dense | 35B-A3B 為 262,144，27B 未查證【摘錄】（[Qwen3.6-35B-A3B GGUF][s-qwen36]） | 35B-A3B 為 Apache 2.0，27B 未查證【摘錄】（[Qwen3.6-35B-A3B GGUF][s-qwen36]） | Ollama 標籤 `qwen3.6:35b` 24 GB、`qwen3.6:27b` 17 GB【摘錄】（[qwen3.6:35b][s-ollama-qwen36-35b]、[qwen3.6:27b][s-ollama-qwen36-27b]） | 官方說明的改進重點是 agentic coding 與思考內容保留【一手】（[Qwen3.5 README][qwen35]）；繁中分數未查到 |
| Qwen3.8-27B | 2026-08-14【一手】（[Qwen3.5 README][qwen35]） | 27B dense；64 層中 16 層為完整注意力，其餘為 Gated DeltaNet【摘錄】（[MindStudio][s-qwen38-arch]） | 262,144【摘錄】（[Qwen3.8-27B][s-qwen38]） | 官方授權檔未驗證；Qwen README 只說授權檔隨權重發布【一手】（[Qwen3.5 README][qwen35]）；二手來源稱 Apache 2.0【摘錄】（[NYU Shanghai RITS][s-qwen38-rits]） | 16.5 GB【推論】 | 繁中分數未查到 |
| Qwen3-4B-Instruct-2507／Qwen3-30B-A3B-Instruct-2507 | 2025-08-06／2025-07-30【一手】（[Qwen3 README][qwen3]） | 4B dense／30B（3B 活躍） | 256K，可延伸至 1M【一手】（[Qwen3 README][qwen3]） | Apache 2.0，Qwen 所有開放權重模型皆同【一手】（[Qwen3 README][qwen3]） | 2.4／18.7 GB【推論】 | Instruct-2507 只有非思考模式，不輸出 `<think>` 區塊【一手】（[Qwen3 README][qwen3]）；RULER 上 Qwen3-4B、Qwen3-8B、Qwen3-30B-A3B（原版，非 2507）的有效長度為 64K，宣稱 128K【一手】（[RULER README][ruler]） |
| Gemma 4 E2B／E4B／12B／26B A4B／31B | 2026-04-02【摘錄】（[Google Open Source Blog][s-gemma4-blog]） | E2B、E4B 為「有效參數」；26B A4B 為 MoE（總參數 25.2B，約 4B 活躍）；31B dense【摘錄】（[Gemma 4 模型卡][s-gemma4-card]） | E2B／E4B 128K；12B／26B A4B／31B 256K【摘錄】（[Gemma 4 模型卡][s-gemma4-card]） | Apache 2.0，是第一個採 Apache 2.0 的 Gemma 版本（先前為 Gemma 自訂條款）【摘錄】（[Google Open Source Blog][s-gemma4-blog]） | Q4_0 載入記憶體：E4B 4.5 GB、12B 6.7 GB、31B 17.5 GB（含 20% 開銷、不含 context）【摘錄】（[Gemma 4 模型卡][s-gemma4-card]）；E2B 2.9 GB、26B A4B 14.4 GB 只取得二手轉載，出處未能確認【摘錄】 | 預訓練涵蓋 140 種以上語言、開箱支援 35 種以上語言；開箱語言是否含中文未查到【摘錄】（[Gemma 4 模型卡][s-gemma4-card]）；發布當時 Google 部落格列出四種尺寸，模型卡列出五種（多 12B）【摘錄】（[Google Blog][s-gemma4-gblog]） |
| gpt-oss-20b／gpt-oss-120b | 2025-08【推論，依 [gpt-oss README][gptoss] 連結的模型卡 arXiv 編號 2508.10925】 | 21B（3.6B 活躍）／117B（5.1B 活躍）【一手】 | 128K【摘錄】（[NVIDIA gpt-oss-20b 模型卡][s-gptoss-nv]） | Apache 2.0，另附使用政策【一手】（[gpt-oss README][gptoss]、[USAGE_POLICY][gptoss-policy]） | 官方以 MXFP4 後訓練 MoE 權重：20b 可在 16 GB 記憶體內執行，120b 可放進單張 80 GB GPU；官方評測都在 MXFP4 下進行【一手】（[gpt-oss README][gptoss]） | 必須使用 harmony 回應格式，否則無法正確運作；reasoning effort 可設 low／medium／high；完整思考鏈不應呈現給終端使用者【一手】（[gpt-oss README][gptoss]）；繁中表現未查到 |
| Llama 3.1 8B／3.3 70B／Llama 4 | 2024-07／2024-12／2025-04【一手】（[llama-models README][llama-readme]） | 8B、70B；Llama 4 Scout-17B-16E、Maverick-17B-128E | 128K；Llama 4 為 10M／1M【一手】 | Llama Community License【一手】（見 4.6） | 8B 4.9 GB、70B 43.1 GB（Q4_K_M）【一手】（[quantize README][l-quant]） | 官方支援語言不含中文：Llama 3.1／3.2 為 8 種、Llama 4 為 12 種語言【一手】（[Llama 3.1 模型卡][llama31-card]、[Llama 3.2 模型卡][llama32-card]、[Llama 4 模型卡][llama4-card]）；列入此表是因為多個台灣在地模型以它為基礎 |

### 2.3 台灣在地模型

| 模型 | 發布 | 基礎模型與參數 | context | 授權 | Q4 約略大小 | 已知資訊 |
| --- | --- | --- | --- | --- | --- | --- |
| Gemma-3-TAIDE-12B-Chat | 2025-08 上架 Hugging Face【摘錄】（[TechNews][s-taide-gemma]） | Gemma 3 12B pt，以繁中資料持續預訓練，再針對摘要、翻譯等辦公任務做指令微調【摘錄】（[TechNews][s-taide-gemma]） | Gemma 3 12B 為 128K；TAIDE 版未確認【摘錄】（[Gemma 3 模型卡][s-gemma3-card]） | 未查到；Gemma 4 之前的 Gemma 採 Google 自訂條款【摘錄】（[Engadget][s-engadget]） | 7.3 GB【推論】 | 繁中評測分數未查到 |
| Llama-3.1-TAIDE-LX-8B-Chat | 2025-02【摘錄】（[TechNews][s-taide-gemma]） | Llama 3.1 8B，約 45B tokens 繁中持續預訓練，再做辦公任務與多輪對話指令微調【摘錄】（[Hugging Face][s-taide31]） | 131,584【摘錄】（[Hugging Face][s-taide31]） | 須在 Hugging Face 同意條款才能下載，條款全文未讀【摘錄】；另受 Llama 3.1 授權約束【推論，見 4.6】 | 4.9 GB【推論，與 Llama 3.1 8B 同架構】 | 繁中評測分數未查到 |
| Llama3-TAIDE-LX-8B-Chat-Alpha1 | 2024-04【摘錄】（[中央社][s-taide-cna]） | Llama 3 8B | 8k【一手】（[Taiwan-LLM README][twllm] 評測表） | Llama3 TAIDE 模型社群授權【摘錄】（[Hugging Face][s-taide-alpha1]） | 4.9 GB【推論】 | TMLU 47.30%、TMMLU+ 39.03%（0-shot）【一手】（[Taiwan-LLM README][twllm]） |
| Llama-Breeze2-3B／8B-Instruct | 2025-01-24【一手】（[MR-Models README][mr-models]） | 3B 以 Llama 3.2 為基礎【一手】；論文指出 8B 以 Llama 3.1 8B 為基礎【摘錄】（[Breeze 2 論文][s-breeze2-paper]） | 未查到 | Llama 3.2 Community License【摘錄】（[Breeze 2 論文][s-breeze2-paper]、[Hugging Face][s-breeze2-hf]） | 2.0／4.9 GB【推論】 | 加入視覺編碼器並支援 function calling【一手】（[MR-Models README][mr-models]）；8B 的 TMMLU+ 46.6、MT-Bench-tw 5.79（GPT-4o 評審），同表 Llama-3.1-8B 為 39.2、5.54【摘錄】（[Breeze 2 論文][s-breeze2-paper]） |
| Breeze-7B-Instruct-v1_0 | Breeze-7B 首版於 2024-01-12 開源，v1_0 日期未查到【一手】（[MR-Models README][mr-models]） | Mistral-7B，詞表新增 3 萬個繁中 token，繁中推論速度約為 Mistral-7B 的兩倍【一手】（[MR-Models README][mr-models]） | 32k【一手】（[Taiwan-LLM README][twllm] 評測表） | 未在一手來源讀到 | 約 4.5 GB【推論】 | TMLU 55.57%、TMMLU+ 41.77%、TW MT-Bench 6.0【一手】（[Taiwan-LLM README][twllm]） |
| Llama-3-Taiwan-8B／70B-Instruct | 2024【推論，Llama 3 於 2024-04-18 發布，README 未載明日期】 | Llama 3，以繁體華語與英文語料微調 | 8K，另有 128k 版本【一手】 | Llama 3 License【一手】（[Taiwan-LLM README][twllm]） | 4.9／43.1 GB【推論，與 Llama 3.1 同尺寸】 | 70B：TMLU 74.76%、TMMLU+ 67.53%、TW MT-Bench 7.54；8B：59.50%、52.28%、7.21【一手】（[Taiwan-LLM README][twllm]） |
| FoxBrain | 2025-03 發表；報導稱 7 月 31 日在 Hugging Face 開源、供學研單位申請使用【摘錄】（[TechNews][s-foxbrain-tn]、[iThome][s-foxbrain-ithome]） | Llama 3.1 70B【摘錄】 | 未查到 | 未查到 | 約 43 GB【推論】 | 繁中評測分數未查到 |
| Breeze Guard 26（MR Breeze 3 系列） | 2026-03【摘錄】（[MediaTek 部落格][s-breeze3]、[T 客邦][s-breeze3-techbang]） | 以 Breeze 2 8B 為基礎的台灣在地內容安全模型【摘錄】 | — | 官方表示將開源，授權未查到【摘錄】 | — | 用於辨識詐騙、不實資訊等內容，不是寫作模型；MR Breeze 3 的另兩個模型是台語語音辨識 Breeze ASR 26 與語音合成 BreezyVoice 26【摘錄】（[T 客邦][s-breeze3-techbang]） |

- 2026 年沒有查到 TAIDE 或聯發創新基地發布新的通用文字生成模型【摘錄】（搜尋 TAIDE 2026 與 Breeze 3 的結果，見 [MR-Models README][mr-models] 的 2026-02-26 里程碑與 [T 客邦][s-breeze3-techbang]）。
- Taiwan-LLM README 的評測表由 Llama-3-Taiwan 作者整理，比較對象多為 2024 年模型，指標是知識題（TMLU、TMMLU+）與多輪對話（TW MT-Bench），不直接衡量長文寫作或格式遵循【一手】（[Taiwan-LLM README][twllm]）。

### 2.4 依 VRAM 級距的候選

本節整節為【推論】：以 2.1 的大小估算為準，權重之外保留至少 1 GiB 餘裕（llama.cpp `--fit` 的預設保留量）與 KV cache 空間。各模型的實際速度與品質都沒有實測。

- **無 GPU（只有 CPU 與系統記憶體）**：小型 dense 模型（Qwen3.5-2B／4B、Qwen3-4B-Instruct-2507、Gemma 4 E2B／E4B、Llama-Breeze2-3B），或活躍參數小的 MoE 模型（gpt-oss-20b、Gemma 4 26B A4B、Qwen3.6-35B-A3B），後者需要 16–32 GB 以上的系統記憶體放全部權重。CPU 上可用 Ollama 或 llama.cpp；vLLM CPU 版不支援 GGUF。
- **8 GB**：Qwen3.5-9B（Q4 約 5.5 GB）、Gemma 4 E4B（4.5 GB）、Gemma 4 12B（6.7 GB，餘裕很少）、8B 級台灣模型（Llama-3.1-TAIDE-LX-8B-Chat、Llama-Breeze2-8B、Llama-3-Taiwan-8B，約 4.9 GB）。MoE 模型可用 llama.cpp `--n-cpu-moe` 把部分專家權重留在 CPU。
- **12 GB**：Gemma 4 12B 或 Gemma-3-TAIDE-12B-Chat（約 7.3 GB）並保留較長 context；Qwen3.5-9B 的 Q8_0（約 9.6 GB）。
- **16 GB**：gpt-oss-20b（官方稱 16 GB 記憶體內可執行）；Gemma 4 26B A4B Q4_0（14.4 GB，餘裕很少）；27B dense 模型需 3-bit 級量化（第三方標示約 11 GB）。
- **24 GB 以上**：Qwen3.5／3.6／3.8-27B 的 Q4（約 16.5–17 GB）、Gemma 4 31B Q4_0（17.5 GB）、Qwen3.6-35B-A3B Q4（約 21–24 GB，24 GB 卡上餘裕很少）。Ollama 在 24–48 GiB VRAM 時預設 context 升為 32k。
- **48 GB 以上**：70B 級台灣模型（Llama-3-Taiwan-70B、FoxBrain，Q4 約 43 GB）；Qwen3.5-122B-A10B（Q4 約 75 GB）需要更多記憶體或 CPU／GPU 混合。

## 3. Embedding 與 reranker 模型

| 模型 | 參數 | 最大輸入 | 授權 | 執行環境支援 | 中文相關評測與備註 |
| --- | --- | --- | --- | --- | --- |
| BAAI/bge-m3 | 568M【摘錄】（[mGTE 論文][s-mgte]） | 8192 tokens【一手】（[FlagEmbedding README][flagemb]） | MIT【摘錄】（[NVIDIA bge-m3 模型卡][s-bgem3-nv]）；FlagEmbedding 程式碼為 MIT【一手】（[FlagEmbedding README][flagemb]） | vLLM（dense、sparse、ColBERT 皆支援）【一手】（[embed.md][v-embed]）；llama.cpp 文件列有 `ggml-org/bge-m3-Q8_0-GGUF`【一手】（[OPENVINO.md][l-ov]）；TEI 支援 XLM-RoBERTa 架構【一手】（[TEI README][tei]） | 一個模型同時提供 dense、lexical、multi-vector 檢索，支援 100 種以上語言【一手】（[FlagEmbedding README][flagemb]）；不支援 Matryoshka 降維【一手】（[embed.md][v-embed]） |
| BAAI/bge-reranker-v2-m3 | 568M【摘錄】（[PromptLayer][s-bge-rr]） | 雙向編碼器 reranker 在 llama.cpp 中，整段 query 加文件須放進 `--ubatch-size`【一手】（[server README][l-server]） | Apache 2.0【摘錄】（[PromptLayer][s-bge-rr]，只有單一第三方來源） | llama.cpp `--rerank`【一手】（[server README][l-server]）；vLLM score／rerank【一手】（[scoring.md][v-score]） | CMTEB-R 72.16（Qwen 團隊以 Qwen3-Embedding-0.6B 取回的前 100 筆重排）【一手】（[Qwen3-Embedding README][qwen3emb]） |
| Qwen3-Embedding-0.6B／4B／8B | 0.6B／4B／8B【一手】 | 32K【一手】（[Qwen3-Embedding README][qwen3emb]） | Apache 2.0【摘錄】（[Furiosa 轉載][s-qwen3emb-lic]） | vLLM【一手】（[embed.md][v-embed]）；TEI【一手】（[TEI README][tei]）；llama.cpp 文件列有官方 `Qwen/Qwen3-Embedding-0.6B-GGUF`【一手】（[OPENVINO.md][l-ov]）；Ollama 只查到第三方上傳【摘錄】 | 維度 1024／2560／4096，支援 Matryoshka 自訂維度與指令；官方建議多語情境用英文寫指令【一手】；C-MTEB 平均（task）66.33／72.27／73.84；8B 於 2025-06-05 為 MTEB 多語排行第一（70.58）【一手】（[Qwen3-Embedding README][qwen3emb]） |
| Qwen3-Reranker-0.6B／4B／8B | 0.6B／4B／8B【一手】 | 32K【一手】 | Apache 2.0【摘錄】（推定與 Qwen3-Embedding 相同，未驗證） | vLLM（需 `--hf-overrides`）【一手】（[scoring.md][v-score]） | CMTEB-R 71.31／75.94／77.45【一手】（[Qwen3-Embedding README][qwen3emb]） |
| Alibaba-NLP/gte-multilingual-reranker-base | 0.3B【一手】（[Qwen3-Embedding README][qwen3emb]） | 未查證 | 未查證 | TEI、vLLM【一手】（[TEI README][tei]、[scoring.md][v-score]） | CMTEB-R 74.08【一手】（[Qwen3-Embedding README][qwen3emb]） |
| intfloat/multilingual-e5-large-instruct | 560M【一手】（[TEI README][tei]） | mE5-large 的位置上限為 514【摘錄】（[mGTE 論文][s-mgte]） | 未查證 | TEI【一手】 | C-MTEB 平均（task）58.08【一手】（[Qwen3-Embedding README][qwen3emb]） |
| google/embeddinggemma-300m（EmbeddingGemma 1） | 308M【一手】（[TEI README][tei]） | 2048 tokens【摘錄】（[EmbeddingGemma 文件][s-embgemma]） | 須同意 Google 使用條款才能下載【摘錄】（[EmbeddingGemma 文件][s-embgemma]）；TEI README 也標示為 gated【一手】（[TEI README][tei]） | Ollama 官方範例模型【一手】（[embeddings.mdx][o-emb]）；vLLM、TEI、llama.cpp【一手】 | 訓練涵蓋 100 種以上語言【摘錄】（[EmbeddingGemma 文件][s-embgemma]） |
| EmbeddingGemma 2 | 270M【摘錄】 | 8192 tokens【摘錄】 | Apache 2.0【摘錄】（[EmbeddingGemma 文件][s-embgemma]） | 未查證 | 只取得摘錄 |
| Snowflake/snowflake-arctic-embed-l-v2.0 | 568M【一手】（[TEI README][tei]） | 未查證 | Apache 2.0【摘錄】（[Hugging Face][s-arctic]） | TEI【一手】 | 列出 74 種語言【摘錄】（[Hugging Face][s-arctic]） |

- **資源需求**：FP16 權重約為參數量 × 2 bytes，因此 0.3B 約 0.6 GB、0.6B 約 1.2 GB、4B 約 8 GB、8B 約 16 GB【推論】。本專案的 RAG 語料（過去的回顧、GLOSSARY、ADR、颱風警報、停班停課公告）規模小，0.6B 級模型在 CPU 上做離線索引應可行【推論，未實測】。
- **繁中檢索評測的空缺**：C-MTEB 即 MTEB（cmn），Qwen 團隊以它評估中文檢索【一手】（[Qwen3-Embedding README][qwen3emb]）；它以簡體中文語料為主，搜尋沒有找到公認的台灣繁中檢索評測【摘錄】。一篇台灣技術部落格以 14 題繁中語料的小型測試觀察到模型對簡繁差異的敏感度不同，樣本太小、不足以下結論【摘錄】（[iThome 鐵人賽文章][s-zhtw-emb]）。
- **使用注意**：Qwen3-Embedding 的查詢須加上一句描述任務的指令，官方表示多數下游任務因此提升 1%–5%【一手】（[Qwen3-Embedding README][qwen3emb]）；它採 last-token pooling，執行環境須正確設定【摘錄】。索引與查詢必須使用同一個 embedding 模型【一手】（[embeddings.mdx][o-emb]）。

## 4. 已知風險

### 4.1 簡繁混用與兩岸用語

- 日經亞洲報導指出，全球主流模型訓練所用的中文資料，大量來自網路上的簡體中文內容【摘錄】（[TechNews 轉載日經亞洲][s-nikkei]）。
- TMMLU+ 論文發現繁中模型仍落後簡中模型，並以簡繁轉換測試兩者差異【摘錄】（[TMMLU+][s-tmmlu]）。SC-TC-Bench 對 11 個模型以簡體與繁體分別提問，發現偏誤依任務與提問文字而不同，作者歸因於訓練資料、用字偏好與 tokenizer【摘錄】（[arXiv 2505.22645][s-sctc]）。
- Llama 3.x 與 Llama 4 的官方支援語言都不含中文【一手】（見 2.2），以它們為基礎的台灣模型靠繁中持續預訓練補強。Breeze-7B 擴充 3 萬個繁中 token 後，繁中推論速度約為原模型的兩倍【一手】（[MR-Models README][mr-models]），顯示 tokenizer 對繁中的涵蓋會影響速度與可用 context【推論】。
- 可用的後處理工具：OpenCC 提供 `s2tw`（簡體轉台灣正體）、`s2twp`（另含台灣常用詞彙，如「鼠標」轉「滑鼠」）、`t2tw` 等設定，Python 以 `pip install opencc` 安裝，Apache 2.0【一手】（[OpenCC README][opencc]）。OpenCC 嚴格審校一簡對多繁的詞條，詞庫以官話為基準，不做語言間翻譯【一手】（[OpenCC README][opencc]）。把已是繁體的文字再做簡轉繁，會改到原本正確的用字：以 OpenCC 1.4.2（PyPI `opencc`）的 `s2tw` 與 `s2twp` 轉換本文的繁體句子，「只偵測」變成「隻偵測」，「台電」變成「臺電」，「散布」變成「散佈」【實測】。另一種做法是只偵測並標記簡體字或中國用語，再交人工或重試【推論】。

### 4.2 中文數字與單位格式

- 本專案的功率單位以 MW 為主，台電供需快照另用「萬瓩」，一萬瓩等於 10 MW【一手】（[GLOSSARY.md][repo-glossary]）。前端的數字依語系以 `Intl.NumberFormat` 分組，MW、MAPE 等單位與縮寫在兩語系皆保留【一手】（[frontend-locale.md][repo-locale]）。
- 風險【推論】：模型可能把程式算好的數字改寫成中文數字、改變千分位或小數位數、四捨五入，或自行在 MW 與萬瓩之間換算而出錯。
- 量化研究指出，數學推理等困難任務在量化後退化得又快又嚴重【摘錄】（[Marchisio et al. 2024][s-quant]）。
- 受限解碼只能限制結構：llama.cpp 的 JSON schema 數值範圍限制只對 `integer` 有效【一手】（[grammars README][l-grammar]）；敘述文字中的數字無法以 schema 保證正確【推論】。可行的取捨是讓模型以事實 ID 引用程式產生的數字，或在輸出後比對文中每個數字是否出現在事實表中【推論】。

### 4.3 長 context 下的品質衰退

- RULER 的結果顯示，多數模型在宣稱長度之前就跌破門檻（以 Llama-2-7B 在 4K 的 85.6% 為準）：Qwen3-4B、Qwen3-8B、Qwen3-30B-A3B 宣稱 128K，有效長度 64K；Llama 3.1 8B 宣稱 128K，有效長度 32K；Qwen3-14B、Qwen3-32B 超過 128K【一手】（[RULER README][ruler]）。RULER 是英文合成任務，Qwen3 的數字由 Qwen3 技術報告作者提供【一手】（[RULER README][ruler]）；中文長文的表現未查到。
- 「Lost in the Middle」發現模型在相關段落位於 context 開頭或結尾時表現最好，位於中間時明顯下降，專為長輸入設計的模型也一樣【摘錄】（[TACL 2024][s-litm]）。
- 執行環境的靜默限制：Ollama 在 VRAM 小於 24 GiB 時預設 4k context（見 1.1）；`/api/embed` 的 `truncate` 預設為 `true`，超長輸入的尾端會被截斷而不報錯【一手】（[api.md][o-api]）。
- KV cache 量化：Ollama 文件指出 `q4_0` 在較長 context 下的精度損失可能更明顯，GQA 比例高的模型（例如 Qwen2）受影響較大【一手】（[faq.mdx][o-faq]）。
- 架構差異：Qwen3.8-27B 只有 16 層用完整注意力，其餘用 Gated DeltaNet，二手來源稱可減少長 context 的 KV cache 成長【摘錄】（[MindStudio][s-qwen38-arch]）。

### 4.4 量化對中文的影響

- Marchisio 等人（Findings of EMNLP 2024）研究 8B 至 103B 的多語模型、20 種以上語言，發現量化對非拉丁文字語言的傷害較大：103B 模型在拉丁文字語言相對 FP16 下降約 0.7%，非拉丁文字語言下降約 1.9%；人工評估察覺的退化比自動指標更大【摘錄】（[Marchisio et al. 2024][s-quant]）。
- llama.cpp 指出以 importance matrix（imatrix）量化可降低精度損失【一手】（[quantize README][l-quant]）。gpt-oss 的官方評測本身就在 MXFP4 量化下進行【一手】（[gpt-oss README][gptoss]），其他模型卡的分數通常是未量化權重的結果【推論】。

### 4.5 思考模式與輸出格式

- Qwen3 可用 `enable_thinking=False` 或 `/no_think` 關閉思考；Qwen3-Instruct-2507 只有非思考模式【一手】（[Qwen3 README][qwen3]）。Qwen3.5-9B 預設思考模式，且模型卡建議保留至少 128K context 以維持思考能力【摘錄】（[Qwen3.5-9B][s-qwen35-9b]），會增加記憶體需求【推論】。
- Ollama 的 `think: false` 對無法關閉思考的模型，會改用最低的思考等級【一手】（[thinking.mdx][o-think]）。
- gpt-oss 必須使用 harmony 格式，思考鏈不應呈現給終端使用者【一手】（[gpt-oss README][gptoss]）；寫入回顧前須確定只取最終答案【推論】。
- llama.cpp 的 JSON schema 不會注入 prompt，不支援的關鍵字靜默略過；`additionalProperties` 預設為不允許【一手】（[grammars README][l-grammar]）。

### 4.6 授權、來源與營運

- Llama 3.1 授權要求：散布模型或含模型的產品時須附上授權並顯著標示「Built with Llama」；以 Llama 產出訓練並散布的模型，名稱須以「Llama」開頭；月活躍使用者超過 7 億者須另向 Meta 申請授權【一手】（[Llama 3.1 LICENSE][llama31-license]）。TAIDE（Llama 版）、Breeze 2、Llama-3-Taiwan、FoxBrain 都是 Llama 衍生模型，應一併受到約束【推論】。
- TAIDE 模型須在 Hugging Face 同意條款才能下載，條款全文本次未讀到【摘錄】（[Hugging Face][s-taide31]）。EmbeddingGemma 1 為 gated 模型【一手】（[TEI README][tei]），須同意 Google 使用條款才能下載【摘錄】（[EmbeddingGemma 文件][s-embgemma]）。
- 行政院於 2025-02-03 宣布公務機關全面禁用 DeepSeek AI 服務，數發部認定其屬危害國家資通安全產品【摘錄】（[中央社][s-deepseek]）。報導針對的是 DeepSeek 服務，是否涵蓋地端開放權重，以及是否適用於本專案的部署者身分，都未查證【推論】。
- 日經亞洲報導提到，以簡體中文為主的訓練資料可能使模型在歷史或社會議題上帶有特定觀點【摘錄】（[TechNews 轉載日經亞洲][s-nikkei]）；預報實績回顧的內容以電力與天氣為主，受影響程度未評估【推論】。
- Ollama 雲端功能須明確關閉，才能與「不呼叫雲端 LLM API」的決定一致；Ollama 標籤可能改指向新版（見 1.1 表「其他」）。

## 5. 查不到或尚待複核的事項

- 本次無法連線的網站：`huggingface.co`、`ollama.com`、`ai.google.dev`、`arxiv.org`。所有 Hugging Face 模型卡、Ollama library、Gemma 4 模型卡、arXiv 論文的數字都只來自搜尋摘錄，grilling 前應逐一開原文複核。若要在後續 session 直接讀取，須在 session 的網路設定中允許這些網站。
- 沒有查到 Qwen3.5、Qwen3.6、Qwen3.8、Gemma 4、gpt-oss 的任何繁中評測分數（TMLU、TMMLU+、TW MT-Bench）。Open TW LLM Leaderboard 位於 Hugging Face Space，無法開啟。
- 沒有查到：Gemma-3-TAIDE-12B-Chat 的授權與 context、TAIDE 條款全文、FoxBrain 的授權與下載方式、Breeze 2 的 context 長度、Breeze Guard 26 的授權、Gemma 4 開箱支援的 35 種語言是否含中文、Qwen3.8 的官方授權檔、bge-reranker-v2-m3 與 multilingual-e5-large-instruct 的授權原文、snowflake-arctic-embed-l-v2.0 的最大輸入長度。
- 未涵蓋：Mistral、GLM、DeepSeek、Kimi、Phi 等其他模型家族；SGLang、TGI、LM Studio 等其他執行環境；任何硬體上的實測速度（tokens/s）與實際繁中寫作品質。這些需要在硬體規格確定後，以本專案的回顧樣本自行評測。

## 來源

一手來源（2026-11-22 以 `git clone` 讀取，連結固定到當時的 commit）：

- Ollama：[repo][o-repo]、[LICENSE][o-license]、[faq.mdx][o-faq]、[context-length.mdx][o-ctx]、[gpu.mdx][o-gpu]、[docker.mdx][o-docker]、[import.mdx][o-import]、[structured-outputs.mdx][o-so]、[embeddings.mdx][o-emb]、[thinking.mdx][o-think]、[openai-compatibility.mdx][o-openai]、[api.md][o-api]
- llama.cpp：[LICENSE][l-license]、[server README][l-server]、[docker.md][l-docker]、[grammars README][l-grammar]、[quantize README][l-quant]、[OPENVINO.md][l-ov]
- vLLM：[LICENSE][v-license]、[docs README][v-readme]、[structured_outputs.md][v-so]、[quantization][v-quant]、[gguf.md][v-gguf]、[faq.md][v-faq]、[optimization.md][v-opt]、[gpu.cuda.inc.md][v-cuda]、[cpu.x86.inc.md][v-cpu]、[docker.md][v-docker]、[openai_compatible_server.md][v-oai]、[scoring.md][v-score]、[embed.md][v-embed]、[sleep_mode.md][v-sleep]
- Text Embeddings Inference：[README][tei]、[LICENSE][tei-license]
- 模型：[Qwen3 README][qwen3]、[Qwen3.5 README][qwen35]、[Qwen3-Embedding README][qwen3emb]、[gpt-oss README][gptoss]、[gpt-oss USAGE_POLICY][gptoss-policy]、[llama-models README][llama-readme]、[Llama 3.1 模型卡][llama31-card]、[Llama 3.1 LICENSE][llama31-license]、[Llama 3.2 模型卡][llama32-card]、[Llama 4 模型卡][llama4-card]、[MR-Models README][mr-models]、[Taiwan-LLM README][twllm]、[FlagEmbedding README][flagemb]
- 其他：[RULER README][ruler]、[OpenCC README][opencc]
- 本 repo：[GLOSSARY.md][repo-glossary]、[frontend-locale.md][repo-locale]

只取得搜尋摘錄的來源：[Qwen3.5-9B][s-qwen35-9b]、[Qwen3.5-2B][s-qwen35-2b]、[Qwen3.6-35B-A3B GGUF][s-qwen36]、[qwen3.6:35b][s-ollama-qwen36-35b]、[qwen3.6:27b][s-ollama-qwen36-27b]、[Qwen3.8-27B][s-qwen38]、[NYU Shanghai RITS][s-qwen38-rits]、[MindStudio][s-qwen38-arch]、[Gemma 4 模型卡][s-gemma4-card]、[Google Open Source Blog][s-gemma4-blog]、[Google Blog][s-gemma4-gblog]、[Gemma 3 模型卡][s-gemma3-card]、[Engadget][s-engadget]、[Kaitchup][s-kaitchup]、[VentureBeat][s-qwen35-medium]、[NVIDIA gpt-oss-20b 模型卡][s-gptoss-nv]、[Llama-3.1-TAIDE-LX-8B-Chat][s-taide31]、[Llama3-TAIDE-LX-8B-Chat-Alpha1-4bit][s-taide-alpha1]、[TechNews：Gemma 3 TAIDE][s-taide-gemma]、[中央社：TAIDE 8B][s-taide-cna]、[Breeze 2 論文][s-breeze2-paper]、[Llama-Breeze2-8B-Instruct][s-breeze2-hf]、[MediaTek Breeze 3][s-breeze3]、[T 客邦：Breeze 3][s-breeze3-techbang]、[TechNews：FoxBrain][s-foxbrain-tn]、[iThome：FoxBrain][s-foxbrain-ithome]、[TMMLU+][s-tmmlu]、[SC-TC-Bench][s-sctc]、[TechNews 轉載日經亞洲][s-nikkei]、[Marchisio et al. 2024][s-quant]、[Lost in the Middle][s-litm]、[中央社：禁用 DeepSeek][s-deepseek]、[NVIDIA bge-m3 模型卡][s-bgem3-nv]、[mGTE 論文][s-mgte]、[PromptLayer：bge-reranker-v2-m3][s-bge-rr]、[Furiosa：Qwen3-Embedding-0.6B][s-qwen3emb-lic]、[EmbeddingGemma 文件][s-embgemma]、[snowflake-arctic-embed-l-v2.0][s-arctic]、[iThome 鐵人賽文章][s-zhtw-emb]

[o-repo]: https://github.com/ollama/ollama/tree/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406
[o-license]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/LICENSE
[o-faq]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/faq.mdx
[o-ctx]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/context-length.mdx
[o-gpu]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/gpu.mdx
[o-docker]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/docker.mdx
[o-import]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/import.mdx
[o-so]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/capabilities/structured-outputs.mdx
[o-emb]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/capabilities/embeddings.mdx
[o-think]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/capabilities/thinking.mdx
[o-openai]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/api/openai-compatibility.mdx
[o-api]: https://github.com/ollama/ollama/blob/2bd4d6aabdf4caa39e7095e201dcda4cc1a3a406/docs/api.md
[l-license]: https://github.com/ggml-org/llama.cpp/blob/8a97fa98ab1a454709bbf5ac979661feaeadec40/LICENSE
[l-server]: https://github.com/ggml-org/llama.cpp/blob/8a97fa98ab1a454709bbf5ac979661feaeadec40/tools/server/README.md
[l-docker]: https://github.com/ggml-org/llama.cpp/blob/8a97fa98ab1a454709bbf5ac979661feaeadec40/docs/docker.md
[l-grammar]: https://github.com/ggml-org/llama.cpp/blob/8a97fa98ab1a454709bbf5ac979661feaeadec40/grammars/README.md
[l-quant]: https://github.com/ggml-org/llama.cpp/blob/8a97fa98ab1a454709bbf5ac979661feaeadec40/tools/quantize/README.md
[l-ov]: https://github.com/ggml-org/llama.cpp/blob/8a97fa98ab1a454709bbf5ac979661feaeadec40/docs/backend/OPENVINO.md
[v-license]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/LICENSE
[v-readme]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/README.md
[v-so]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/features/structured_outputs.md
[v-quant]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/features/quantization/README.md
[v-gguf]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/features/quantization/gguf.md
[v-faq]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/usage/faq.md
[v-opt]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/configuration/optimization.md
[v-cuda]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/getting_started/installation/gpu.cuda.inc.md
[v-cpu]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/getting_started/installation/cpu.x86.inc.md
[v-docker]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/deployment/docker.md
[v-oai]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/serving/online_serving/openai_compatible_server.md
[v-score]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/models/pooling_models/scoring.md
[v-embed]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/models/pooling_models/embed.md
[v-sleep]: https://github.com/vllm-project/vllm/blob/e72fc9ae50c221180c4b8f4a94c5009714a4b199/docs/features/sleep_mode.md
[tei]: https://github.com/huggingface/text-embeddings-inference/blob/ea547d36dc71a03a60f9cb456c3e3eff653655c5/README.md
[tei-license]: https://github.com/huggingface/text-embeddings-inference/blob/ea547d36dc71a03a60f9cb456c3e3eff653655c5/LICENSE
[qwen3]: https://github.com/QwenLM/Qwen3/blob/7a2f61ffc7a20d47efcd2bf97f6f2bf52729042e/README.md
[qwen35]: https://github.com/QwenLM/Qwen3.5/blob/2ea10dc725823bf7c3e21ce8557cbe15245132ae/README.md
[qwen3emb]: https://github.com/QwenLM/Qwen3-Embedding/blob/44548aa5f0a0aed1c76d64e19afe47727a325b8f/README.md
[gptoss]: https://github.com/openai/gpt-oss/blob/277020131d524f06bed5f66b694a92ed7f6e5224/README.md
[gptoss-policy]: https://github.com/openai/gpt-oss/blob/277020131d524f06bed5f66b694a92ed7f6e5224/USAGE_POLICY
[llama-readme]: https://github.com/meta-llama/llama-models/blob/0e0b8c519242d5833d8c11bffc1232b77ad7f301/README.md
[llama31-card]: https://github.com/meta-llama/llama-models/blob/0e0b8c519242d5833d8c11bffc1232b77ad7f301/models/llama3_1/MODEL_CARD.md
[llama31-license]: https://github.com/meta-llama/llama-models/blob/0e0b8c519242d5833d8c11bffc1232b77ad7f301/models/llama3_1/LICENSE
[llama32-card]: https://github.com/meta-llama/llama-models/blob/0e0b8c519242d5833d8c11bffc1232b77ad7f301/models/llama3_2/MODEL_CARD.md
[llama4-card]: https://github.com/meta-llama/llama-models/blob/0e0b8c519242d5833d8c11bffc1232b77ad7f301/models/llama4/MODEL_CARD.md
[mr-models]: https://github.com/mtkresearch/MR-Models/blob/77b9d5e7d8c7908ee349fd3fca1b07149bc2795e/README.md
[twllm]: https://github.com/MiuLab/Taiwan-LLM/blob/d7a5b43713f5d818285b886e07f7f0a30a721104/README.md
[flagemb]: https://github.com/FlagOpen/FlagEmbedding/blob/897baa67c0ffddbfccf4e6776ff55310d67809d4/README.md
[ruler]: https://github.com/NVIDIA/RULER/blob/db43f92ff634bbce1c33d1fb15858aec4bba509a/README.md
[opencc]: https://github.com/BYVoid/OpenCC/blob/fae2a0a911c30764e669a7d8b0591cd8e852934a/README.md
[repo-glossary]: ../../GLOSSARY.md
[repo-locale]: ../reference/frontend-locale.md
[s-qwen35-9b]: https://huggingface.co/Qwen/Qwen3.5-9B
[s-qwen35-2b]: https://huggingface.co/Qwen/Qwen3.5-2B
[s-qwen36]: https://huggingface.co/unsloth/Qwen3.6-35B-A3B-GGUF
[s-ollama-qwen36-35b]: https://ollama.com/library/qwen3.6:35b
[s-ollama-qwen36-27b]: https://registry.ollama.ai/library/qwen3.6:27b
[s-qwen38]: https://huggingface.co/Qwen/Qwen3.8-27B
[s-qwen38-rits]: https://rits.shanghai.nyu.edu/ai/qwen3-8-27b-one-gpu/
[s-qwen38-arch]: https://www.mindstudio.ai/blog/qwen3-8-27b-architecture-benchmarks
[s-gemma4-card]: https://ai.google.dev/gemma/docs/core/model_card_4
[s-gemma4-blog]: https://opensource.googleblog.com/2026/03/gemma-4-expanding-the-gemmaverse-with-apache-20.html
[s-gemma4-gblog]: https://blog.google/innovation-and-ai/technology/developers-tools/gemma-4/
[s-gptoss-nv]: https://build.nvidia.com/openai/gpt-oss-20b/modelcard
[s-gemma3-card]: https://ai.google.dev/gemma/docs/core/model_card_3?hl=zh-tw
[s-engadget]: https://engadget.com/ai/google-releases-gemma-4-a-family-of-open-models-built-off-of-gemini-3-160000332.html
[s-kaitchup]: https://kaitchup.substack.com/p/gemma-4-31b-and-26b-a4b-architecture
[s-qwen35-medium]: https://venturebeat.com/technology/alibabas-new-open-source-qwen3-5-medium-models-offer-sonnet-4-5-performance
[s-taide31]: https://huggingface.co/taide/Llama-3.1-TAIDE-LX-8B-Chat
[s-taide-gemma]: https://technews.tw/2025/08/27/gemma-3-taide-series-launched/
[s-taide-alpha1]: https://huggingface.co/taide/Llama3-TAIDE-LX-8B-Chat-Alpha1-4bit
[s-taide-cna]: https://www.cna.com.tw/news/ait/202404290314.aspx
[s-breeze2-paper]: https://arxiv.org/abs/2501.13921
[s-breeze2-hf]: https://huggingface.co/MediaTek-Research/Llama-Breeze2-8B-Instruct
[s-breeze3]: https://www.mediatek.com/zh-tw/tek-talk-blogs/mediatek-research-breeze-3
[s-breeze3-techbang]: https://www.techbang.com/posts/128092-mediatek-mr-breeze-3-ai-taiwanese-fraud
[s-foxbrain-tn]: https://technews.tw/2025/03/10/hon-hai-research-institute-foxbrain/
[s-foxbrain-ithome]: https://ithome.com.tw/news/168922
[s-tmmlu]: https://arxiv.org/abs/2403.01858
[s-sctc]: https://arxiv.org/abs/2505.22645
[s-nikkei]: https://technews.tw/?p=1588953
[s-quant]: https://arxiv.org/abs/2407.03211
[s-litm]: https://aclanthology.org/2024.tacl-1.9/
[s-deepseek]: https://cna.com.tw/news/aipl/202502030237.aspx
[s-bgem3-nv]: https://build.nvidia.com/baai/bge-m3/modelcard
[s-mgte]: https://arxiv.org/abs/2407.19669
[s-bge-rr]: https://www.promptlayer.com/models/bge-reranker-v2-m3
[s-qwen3emb-lic]: https://huggingface.co/furiosa-ai/Qwen3-Embedding-0.6B
[s-embgemma]: https://ai.google.dev/gemma/docs/embeddinggemma
[s-arctic]: https://huggingface.co/Snowflake/snowflake-arctic-embed-l-v2.0
[s-zhtw-emb]: https://ithelp.ithome.com.tw/articles/10403356
