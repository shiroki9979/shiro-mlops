# LLM 生成報告的評估方法調查：數字核對、引用正確率與回歸測試

> - Created: 2026-11-22
> - Last Updated: 2026-12-31
> - Status: Closed
> - Related: [GitHub #251](https://github.com/shiroki9979/shiro-mlops/issues/251)、[GitHub #247](https://github.com/shiroki9979/shiro-mlops/issues/247)

本調查對應 [#251](https://github.com/shiroki9979/shiro-mlops/issues/251)（地圖 [#247](https://github.com/shiroki9979/shiro-mlops/issues/247)：M10 預報實績回顧）。

結論先講：**沒有單一指標能同時涵蓋「數字對」與「說法有據」。** 數字可以用程式做確定性核對，做法分「LLM 只輸出事實 ID、由程式填數字」與「事後解析文字中的數字再比對」兩種；說法是否有據，現行框架都靠「拆成主張再逐條判斷蘊含」，判斷者是 NLI 模型或 LLM 評審。現成的開源評審與事實核查模型大多只以英文訓練，偏誤（位置、長度、偏好自己）都有文獻記錄，需要少量人工標註校準。RAGAS、DeepEval、promptfoo、Inspect AI 都能接 Ollama、vLLM 等地端模型，但前三者預設開啟遙測、會對外連線。本文只整理事實與取捨，指標與門檻由另一張 grilling 票決定。

## 範圍、來源與標記

本文回答 #251 的五個子題：評估面向、數字核對、LLM-as-judge、回歸案例集、可在地端執行的工具。背景約束來自地圖 #247：每週由地端開放權重 LLM 撰寫繁體中文的[預報實績回顧](../../GLOSSARY.md)，數字一律由程式計算，評估也必須能在地端執行。

本次 session 的網路只能連到 GitHub 原始檔（`raw.githubusercontent.com`）、PyPI 與 npm registry；`arxiv.org`、`aclanthology.org`、`huggingface.co`，以及 docs.ragas.io、deepeval.com、promptfoo.dev、inspect.aisi.org.uk 等官方文件站都無法連線。因此：

| 標記 | 意義 |
| :--- | :--- |
| 〔一手〕 | 直接讀到 GitHub 上的 repo 原始檔（README、docs 原始 Markdown、程式碼），或 PyPI 套件內的原始碼 |
| 〔實測〕 | 在本 session 以 Python 3.13.18 標準函式庫實際執行 |
| 〔摘錄〕 | 只取得搜尋引擎對該來源的摘錄，沒有讀到原文；數字與措辭以原文為準 |

版本快照（2026-11-22 查 PyPI／npm）〔一手〕：

| 套件 | 版本 | 發布時間 | 授權 |
| :--- | :--- | :--- | :--- |
| [ragas](https://pypi.org/project/ragas/0.4.4/) | 0.4.4 | 2026-11-14 | Apache-2.0；repo 已移到 [vibrantlabsai/ragas](https://github.com/vibrantlabsai/ragas) |
| [deepeval](https://pypi.org/project/deepeval/4.3.4/) | 4.3.4 | 2026-11-11 | Apache-2.0 |
| [promptfoo](https://www.npmjs.com/package/promptfoo) | 0.126.0 | 2026-11-18 | MIT（Node.js 套件） |
| [inspect-ai](https://pypi.org/project/inspect-ai/0.3.291/) | 0.3.291 | 2026-11-17 | MIT |
| [prometheus-eval](https://pypi.org/project/prometheus-eval/) | 0.1.20 | 2024-09-02 | 見 repo |
| [ares-ai](https://pypi.org/project/ares-ai/) | 0.6.6 | 2024-07-11 | Apache-2.0 |
| [cn2an](https://pypi.org/project/cn2an/0.5.24/) | 0.5.24 | 2026-04-22 | MIT |
| [vllm](https://pypi.org/project/vllm/0.34.0/) | 0.34.0 | 2026-11-16 | Apache-2.0 |

## 1. 評估面向與量測方式

### 1.1 常見定義

| 面向 | 定義與算法 | 來源 |
| :--- | :--- | :--- |
| Faithfulness（RAGAS） | 把回應拆成主張（claim），逐條判斷能否由檢索到的內容推得；分數為「被支持的主張數 ÷ 主張總數」，範圍 0–1 | 〔一手〕[RAGAS faithfulness 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/concepts/metrics/available_metrics/faithfulness.md) |
| Faithfulness（DeepEval） | 同樣先抽主張，但評審對每條主張給 `yes`／`no`／`borderline`。提示詞規定只有「檢索內容**直接矛盾**」才給 `no`，「沒有證據支持」給 `borderline`；預設 `penalize_ambiguous_claims=False`，`borderline` 也算通過 | 〔一手〕deepeval 4.3.4 原始碼 `deepeval/metrics/faithfulness/faithfulness.py`、`deepeval/templates/metrics/fragments/faithfulness_verdicts_guidelines_text_only.txt` |
| context-faithfulness（promptfoo） | 抽出回應中的事實主張逐條對照 context，分數為「被支持主張 ÷ 總主張」，預設門檻 0.5；文件自列限制：依賴評審模型品質、可能漏掉隱含主張、context 很長時表現下降 | 〔一手〕[promptfoo context-faithfulness 文件](https://github.com/promptfoo/promptfoo/blob/main/site/docs/configuration/expected-outputs/model-graded/context-faithfulness.md) |
| Factual Correctness（RAGAS） | 把回應與參考答案都拆成主張，以 NLI 判斷重疊，算 precision、recall、F1；`atomicity`、`coverage` 參數控制拆解粒度 | 〔一手〕[RAGAS factual correctness 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/concepts/metrics/available_metrics/factual_correctness.md) |
| Answer Relevancy（RAGAS） | 由回應反推 N 個問題（預設 3），計算與原始 `user_input` 的 embedding 餘弦相似度平均；文件註明不評估事實正確性，且因餘弦範圍為 −1 到 1，分數不保證落在 0–1 | 〔一手〕[RAGAS answer relevancy 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/concepts/metrics/available_metrics/answer_relevance.md) |
| Context Precision（RAGAS） | 評估檢索器是否把相關片段排在前面：各名次 precision@k 乘上相關指標 v_k 加總，再除以前 K 筆中的相關數 | 〔一手〕[RAGAS context precision 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/concepts/metrics/available_metrics/context_precision.md) |
| 引用 recall／precision（ALCE） | 見 §1.2 | 〔一手〕[ALCE `eval.py`](https://github.com/princeton-nlp/ALCE/blob/main/eval.py) |
| 錯誤標註法（Thomson & Reiter） | 人工在生成文字上標出錯誤片段並分類（錯誤數字、錯誤名稱、錯誤用詞、脈絡錯誤），多位標註者以多數決合併為 gold standard；自動指標以「對 gold 錯誤的 recall、precision」評分 | 〔一手〕[accuracySharedTask README](https://github.com/ehudreiter/accuracySharedTask/blob/main/README.md)；〔摘錄〕[Thomson & Reiter, INLG 2020](https://aclanthology.org/2020.inlg-1.22) |
| FActScore | 把長文拆成原子事實（atomic facts），以知識來源檢索後判斷各事實是否被支持，算 factual precision | 〔一手〕[FActScore README](https://github.com/shmsw25/FActScore/blob/main/README.md) |

RAGAS 論文把無參考答案的 RAG 評估分成 faithfulness、answer relevance、context relevance 三個面向，並以自建的 WikiEval 資料集與人工標註比對；摘錄指出兩位標註者在 faithfulness 與 context relevance 約有 95% 的案例意見一致〔摘錄〕[Es et al., EACL 2024 demo](https://arxiv.org/abs/2309.15217)。

### 1.2 ALCE 的引用 recall 與 precision 怎麼算

ALCE 的 `eval.py` 以句為單位計算〔一手〕[ALCE `eval.py`](https://github.com/princeton-nlp/ALCE/blob/main/eval.py)：

1. 以 NLTK 斷句，用正規表示式抽出每句的 `[n]` 引用編號，判斷時先把引用標記移除。
2. **Citation recall**：一句沒有引用，或引用編號超出提供的文件範圍，直接記 0；否則把被引用的段落串接，用 NLI 模型（`google/t5_xxl_true_nli_mixture`）判斷是否蘊含該句，蘊含記 1。每份輸出取「蘊含句數 ÷ 總句數」，再對所有輸出取平均。
3. **Citation precision**：只對「被支持、且有兩個以上引用」的句子逐一檢查每個引用：該段落單獨就能蘊含，算精確；單獨不能蘊含，而且移除它之後其餘引用仍能蘊含，算多餘引用（不計分）；其他情況算精確。單一引用或不被支持的句子，則加上該句的蘊含結果。分數為「精確引用數 ÷ 引用總數」。

ALCE 論文附錄以人工標註為準，報告自動 citation recall 的準確率 85.1%、citation precision 77.6%；並指出 NLI 模型無法偵測「部分支持」，使得判定「不相關引用」時偽陽性偏高〔摘錄〕[Gao et al., EMNLP 2023](https://arxiv.org/abs/2305.14627)。

### 1.3 限制與已知問題

- **「被支持」與「不矛盾」是不同定義。** RAGAS 與 promptfoo 把沒有證據的主張算失敗；DeepEval 預設只懲罰直接矛盾。同名「faithfulness」的分數因此不能跨框架比較（§1.1）。
- **主張拆解本身由 LLM 做。** RAGAS 的 `atomicity`／`coverage` 會改變主張數量，也就改變分母〔一手〕[RAGAS factual correctness 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/concepts/metrics/available_metrics/factual_correctness.md)；promptfoo 文件也承認可能漏掉隱含主張〔一手〕。
- **蘊含判斷比字面重疊更貼近忠實度。** Maynez 等人在摘要任務的人工評估中發現所有模型都有大量幻覺，且文字蘊含分數與忠實度的相關性高於 ROUGE 等標準指標；他們用的蘊含分類器以 MNLI 微調，作者自承不完全適合文章－摘要配對〔摘錄〕[Maynez et al., ACL 2020](https://aclanthology.org/2020.acl-main.173)。
- **自動指標與人工錯誤標註仍有落差。** 在 Thomson & Reiter 的數據轉文字準確度共享任務中，純自動指標的最佳成績為 recall 0.691／precision 0.756，人工加指標的混合方法為 0.841／0.879；資料集只有 60 篇訓練與 30 篇測試文字〔一手〕[accuracySharedTask README](https://github.com/ehudreiter/accuracySharedTask/blob/main/README.md)。
- **Answer relevancy 預設有一個使用者問題。** 預報實績回顧是排程產出、沒有使用者提問；這項指標要套用，得自行定義「問題」是什麼（推論，非來源陳述）。

## 2. 數字核對：兩種做法的取捨

### 2.1 做法 A：LLM 以結構化輸出引用事實 ID

LLM 不寫數字，只輸出主張與所依據的事實 ID（或在文字中留佔位符），由程式查表填入數值。

- **地端推論引擎都有受限解碼（constrained decoding）**〔一手〕：
  - llama.cpp 支援 GBNF 文法，並能把 JSON Schema 的子集轉成 GBNF；文件特別註明 schema 只用來限制輸出、**不會注入 prompt**，模型看不到 schema，需另在 prompt 描述結構〔一手〕[llama.cpp grammars README](https://github.com/ggml-org/llama.cpp/blob/master/grammars/README.md)。
  - vLLM 的 `structured_outputs` 支援 `json`、`regex`、`choice`、`grammar`，後端為 xgrammar 或 guidance；文件提醒不同後端的 regex 語法不同（Python 風格與 Rust 風格），換後端可能改變輸出〔一手〕[vLLM structured outputs 文件](https://github.com/vllm-project/vllm/blob/main/docs/features/structured_outputs.md)。
  - Ollama 的 `format` 參數可傳 JSON Schema；文件註明 Ollama 雲端目前不支援結構化輸出（地端可以）〔一手〕[Ollama structured outputs 文件](https://github.com/ollama/ollama/blob/main/docs/capabilities/structured-outputs.mdx)。
- **ID 引用讓「引用格式」可確定性檢查。** ALCE 對編號超出範圍的引用直接記 0（§1.2），等於先做一層不需模型的格式核對。
- **佔位符做法在數據轉文字領域早已存在。** E2E NLG challenge 常用的 slot error rate 以樣式比對，計算「新增、缺漏、值錯誤」的槽位數除以總槽位數，新增的槽位視為幻覺〔摘錄〕[Dušek et al., 2020](https://arxiv.org/abs/1901.07931)。
- **代價**：
  - 程式填數只保證「數字字串等於事實值」，不保證句子對該事實的說法正確。例如 ID 對、卻寫成「誤差上升」而實際下降，或把正確的颱風公告 ID 掛在無關的時段。這類錯誤仍需 §1 的蘊含判斷或人工抽查（推論）。
  - ID 存在不等於 ID 相關；ALCE 的 citation precision 就是為了抓「引用了但不必要」的情況（§1.2）。
  - 格式限制可能傷害推理。Tam 等人報告在格式限制下 LLM 推理能力顯著下降，限制愈嚴（受限解碼的 JSON mode 最嚴）下降愈多，但分類任務準確率反而提升〔摘錄〕[Tam et al., EMNLP 2024 Industry](https://aclanthology.org/2024.emnlp-industry.91)。
  - 「差值」「倍數」「排名」等衍生數字若不在事實表中，LLM 不能引用 ID 就只能自己算；這與「數字一律由程式計算」的原則衝突，事實表需要預先涵蓋（推論）。

### 2.2 做法 B：事後從文字解析數字再比對

LLM 自由撰寫含數字的文字，程式事後抽出數字（與其指涉對象）再對照事實表。

- **前例：RotoWire 的抽取式評估。** Wiseman 等人主張 BLEU 主要獎勵流暢度而非是否抓到資料庫中的重要資訊，改以資訊抽取模型評估生成文字，理由是「事後抽取遠比生成容易」〔摘錄〕[Wiseman et al., EMNLP 2017](https://arxiv.org/abs/1707.08052)。對應程式以抽取器輸出 **RG**（relation generation，抽出的關係中正確的比例與數量）、**CS**（content selection，與人寫文字抽出關係的 precision／recall）、**CO**（content ordering）〔一手〕[harvardnlp/data2text README](https://github.com/harvardnlp/data2text/blob/master/README.md)。
- **NLI 也可用在數據與文字之間。** 摘錄指出 Dušek 與 Kasner 以 NLI 評估數據轉文字的語意正確性，在 E2E 資料上準確率超過 90%〔摘錄〕[Dušek & Kasner, 2020](https://arxiv.org/abs/2011.10819)。
- **數字錯誤最容易直接更正。** Thomson & Reiter 的標註說明指出，NAME 與 NUMBER 錯誤多半可直接替換更正，WORD 與 CONTEXT 錯誤多半需要文字說明〔一手〕[accuracySharedTask README](https://github.com/ehudreiter/accuracySharedTask/blob/main/README.md)。
- **代價**：文字較自然、不受格式限制，但多了一個會出錯的解析器；同一數字可能對應多個事實（例如兩個時段的 MAPE 恰好相同），解析器得判斷指涉對象，否則會誤判（推論）。

### 2.3 中文數字、單位與四捨五入造成的誤判

| 誤判來源 | 事實 | 來源 |
| :--- | :--- | :--- |
| 單位倍率 | 台電區域別用電以「萬瓩」發布，加總後乘以 10 轉為 MW；同一數值可寫成「2,945.7 萬瓩」或「29,457 MW」 | 〔一手〕[台電逐時實際負載來源調查](2026-09-16-taipower-hourly-actual-load-source.md) |
| 千分位與語系 | 前端以 `Intl.NumberFormat` 依語系分組，MW、MAPE 等單位與縮寫在兩語系皆保留 | 〔一手〕[前端語系與格式](../reference/frontend-locale.md) |
| 全形數字 | Python 的 `re` 預設 `\d` 會匹配全形數字（`'２９４５'`），加 `re.ASCII` 則不匹配；`int('２９４５')` 回傳 2945；`unicodedata.normalize('NFKC', '２，９４５．７')` 得到 `'2,945.7'`，但 NFKC 不會把「萬」轉成「万」 | 〔實測〕 |
| `round()` 的捨入規則 | `round(2.675, 2)` 為 2.67、`round(0.125, 2)` 為 0.12、`round(2.5)` 為 2、`f'{0.35:.1f}'` 為 `'0.3'`；原因是二進位浮點表示（`Decimal(2.675)` 實為 2.67499…）與預設的「四捨六入五成雙」。`Decimal('2.675')` 以 `ROUND_HALF_UP` 量化得 2.68；`decimal` 模組預設 context 為 `ROUND_HALF_EVEN` | 〔實測〕；〔一手〕[CPython `decimal` 文件](https://github.com/python/cpython/blob/main/Doc/library/decimal.rst)、[CPython 浮點數教學](https://github.com/python/cpython/blob/main/Doc/tutorial/floatingpoint.rst) |
| 中文數字轉換工具 | cn2an 支援 `strict`（預設）、`normal`、`smart`（如「1百23」）模式，以及百分比、小數、負數，`transform` 可轉換整句中的數字 | 〔一手〕[cn2an README](https://github.com/Ailln/cn2an/blob/master/README.md) |
| 繁體字支援未驗證 | cn2an 0.5.24 的對照表 `conf.py` 單位只有簡體「万」「亿」，數字有「两」無「兩」；`transform.py` 的比對樣式另外加入「萬億兩貳參陸」；小數點只認「点」，原始碼中沒有「點」；測試檔有「兩千六」→ 2600 一例。本 session 無法安裝執行，繁體輸入的實際轉換結果未驗證 | 〔一手〕cn2an 0.5.24 原始碼 `cn2an/conf.py`、`cn2an/transform.py`、`cn2an/cn2an.py` |

另有幾類來源沒有直接討論、但在預報實績回顧中可預見的情況（推論，供 grilling 票參考）：百分比與百分點混用（MAPE 從 3% 升到 4% 是「上升 1 個百分點」而非「上升 1%」）、概數詞（「約」「近」「逾」「三成」）、範圍（「3–5%」）、日期與時刻本身也是數字（「18 時」「第 3 天」）但不是需要核對的事實。

## 3. 地端 LLM-as-judge 的可靠度與校準

### 3.1 已知偏誤

| 偏誤 | 證據 | 來源 |
| :--- | :--- | :--- |
| 位置偏誤 | 交換兩個回應的順序就可能翻轉判決；以 ChatGPT 為評審時，Vicuna-13B 在 80 題中有 66 題勝過 ChatGPT（順序造成）。緩解法：Multiple Evidence Calibration（先寫理由再給分並多次抽樣）、Balanced Position Calibration（兩種順序都評再彙總）、以熵值挑出難例交人工 | 〔摘錄〕[Wang et al., ACL 2024](https://arxiv.org/abs/2305.17926)；工具 [FairEval](https://github.com/i-Eval/FairEval) |
| 位置、冗長、偏好自己 | MT-Bench 論文列出這三種偏誤與有限的推理能力，並稱部分偏誤輕微或可緩解；具體數字本次未能讀到原文核對 | 〔摘錄〕[Zheng et al., NeurIPS 2023](https://arxiv.org/abs/2306.05685) |
| 長度偏誤 | AlpacaEval 的評審比較表中，人類偏好較長回應的機率為 0.64，Llama-3-70B 評審為 0.79；「永遠選較長者」這個基線與人類多數決的一致率達 62.2%，人類彼此為 65.7%。改用長度控制勝率後，與 Chatbot Arena 的 Spearman 相關從 0.93（README 另一處寫 0.94）升到 0.98 | 〔一手〕[AlpacaEval README](https://github.com/tatsu-lab/alpaca_eval/blob/main/README.md) |
| 偏好自己 | GPT-4 從兩個其他 LLM 與人類的文字中認出自己輸出的準確率約 73.5%；微調後自我辨識能力與自我偏好強度呈線性相關 | 〔摘錄〕[Panickssery et al., NeurIPS 2024](https://arxiv.org/abs/2404.13076) |
| 偏好低困惑度文字 | LLM 對低困惑度（perplexity）輸出的評分顯著高於人類，不論是否為自己所生成；作者認為這是自我偏好的本質。後續研究對此解釋有異議 | 〔摘錄〕[Wataoka et al., 2024](https://arxiv.org/abs/2410.21819) |
| 偏好 LLM 生成文字 | G-Eval 的初步分析指出 LLM 評審可能偏好 LLM 生成文字勝過人寫文字；G-Eval 以評分 token 的機率加權得到連續分數 | 〔摘錄〕[Liu et al., EMNLP 2023](https://arxiv.org/abs/2303.16634) |
| 寬鬆與對提示詞敏感 | 錯誤分析發現評審對提示詞複雜度與長度敏感，且傾向寬鬆 | 〔摘錄〕[Thakur et al., GEM 2025](https://arxiv.org/abs/2406.12624) |

### 3.2 地端開放權重模型當評審

- **只有最大的模型接近人類。** Thakur 等人在人類彼此一致率高達 96% 的乾淨設定中比較 13 個評審，只有 GPT-4 Turbo 與 Llama-3 70B 達到「極佳」的一致度，但分數仍可能與人類差達 5 分；他們也指出百分比一致率高時，分數仍可能差 10–20 分〔摘錄〕[Thakur et al.](https://arxiv.org/abs/2406.12624)。
- **專門訓練的評審模型。** Prometheus 2（8x7B）在 5 點量表直接評分上與 GPT-4-1106 的 Pearson 相關為 0.6–0.7，成對排序與人類一致 72%–85%；7B 版本達 8x7B 至少 80% 的表現，需要 16 GB VRAM；可用 vLLM 地端推論〔一手〕[prometheus-eval README](https://github.com/prometheus-eval/prometheus-eval/blob/main/README.md)。2025-04 發布的 M-Prometheus（3B、7B、14B）以多語言評審為目標〔一手〕同 README；摘錄指出其訓練語言含中文，模型卡語言標記含 `zho`〔摘錄〕[M-Prometheus 論文](https://arxiv.org/abs/2504.04953)。
- **事實核查與 groundedness 專用模型（多半只有英文）：**

| 模型 | 用途 | 語言 | 授權與取得 | 來源 |
| :--- | :--- | :--- | :--- | :--- |
| HHEM-2.1-Open | 判斷生成文字是否有原文未支持的內容；T5 分類器，RAGAS 的 `FaithfulnesswithHHEM` 與 DeepEval 的 hallucination 模型都用它 | 僅英文（商用版另支援其他語言） | 開源 | 〔一手〕[RAGAS faithfulness 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/concepts/metrics/available_metrics/faithfulness.md)、deepeval 原始碼 `deepeval/models/hallucination_model.py`；語言〔摘錄〕[Vectara 模型卡](https://huggingface.co/vectara/hallucination_evaluation_model) |
| Bespoke-MiniCheck-7B | 給定文件與一句主張，判斷是否被支持；可用 Ollama 在地端執行 | 模型卡只標英文 | CC BY-NC 4.0（商用需另洽） | 〔一手〕[MiniCheck README](https://github.com/Liyan06/MiniCheck/blob/main/README.md)；授權與語言〔摘錄〕[模型卡](https://huggingface.co/bespokelabs/Bespoke-MiniCheck-7B) |
| Granite Guardian 4.1 8B | 內建 RAG groundedness、相關性等判準，可自訂判準（BYOC）；LLM-AggreFact 平均 balanced accuracy 0.76 | 只以英文資料訓練與測試 | Apache-2.0 | 〔一手〕[granite-guardian README](https://github.com/ibm-granite/granite-guardian/blob/main/README.md) |

MiniCheck 作者同時發布 LLM-AggreFact 基準，彙整 11 個事實一致性資料集，可用來比較上述模型〔一手〕[MiniCheck README](https://github.com/Liyan06/MiniCheck/blob/main/README.md)。

- **中文評審的實務。** AlignBench（中文對齊評測）以 GPT-4 為評審，搭配人工修正的參考答案、分數區間規則、思維鏈與依題型設定的多維度評分〔一手〕[AlignBench README](https://github.com/THUDM/AlignBench/blob/master/README.md)；摘錄指出這種「規則校準、多維度」的方法與人工的相關性最高，配套的中文評審模型 CritiqueLLM 自稱達到 GPT-4 評估能力的 95%〔摘錄〕[Liu et al., ACL 2024](https://arxiv.org/abs/2311.18743)。
- **查不到**：開放權重評審模型在「繁體中文、數據報告忠實度」任務上的準確度，本次沒有找到任何來源。

### 3.3 用少量人工標註校準

- **一致度要用校正機率的統計量。** Thakur 等人建議以 Cohen's kappa（後續版本改用 Scott's π）取代百分比一致率〔摘錄〕[Thakur et al.](https://arxiv.org/abs/2406.12624)；Inspect AI 內建 Krippendorff's α 指標，可計算多位評審之間的一致度〔一手〕inspect-ai 0.3.291 原始碼 `inspect_ai/scorer/_metrics/krippendorff.py`。
- **評估準則要看過輸出才定得下來。** EvalGen 研究發現使用者需要準則才能評分，卻要透過評分才能確定準則（criteria drift），結論是不可能在人工評閱輸出之前完全確定評估準則〔摘錄〕[Shankar et al., UIST 2024](https://arxiv.org/abs/2404.12272)。
- **Prediction-powered inference（PPI）。** 以少量人工標註加上大量模型預測，估計母體參數並給出信賴區間〔一手〕[ppi_py README](https://github.com/aangelopoulos/ppi_py/blob/main/README.md)。ARES 把 PPI 用在 RAG 評估（context relevance、answer faithfulness、answer relevance），人工驗證集「至少 50 筆，數百筆為佳」，支援以 vLLM 離線執行〔一手〕[ARES README](https://github.com/stanford-futuredata/ARES/blob/main/README.md)。
- **先校準、再決定信不信評審。** Trust or Escalate 在小型校準集上做 fixed sequence testing，保證評審「選擇評的那些案例」與人類一致率不低於 1 − 風險水準；評估從小模型（如 Mistral-7B）開始，信心不足才升級到大模型；並指出以預測機率當信心會高估與人類的一致率〔摘錄〕[Jung et al., ICLR 2025](https://arxiv.org/abs/2407.18370)。
- **供應商指南的同一提醒。** OpenAI 的評估最佳實務把「沒有用人工評估校準自動指標」列為常見錯誤〔摘錄〕[OpenAI evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)；Anthropic 文件依速度與可靠度排序評分方式：程式評分最快，人工最彈性但慢且貴，LLM 評分居中，擴大使用前應先測試其可靠度〔摘錄〕[Anthropic：Define success criteria and build evaluations](https://platform.claude.com/docs/en/test-and-evaluate/develop-tests)。

## 4. 回歸案例集

### 4.1 案例從哪來、怎麼維護

- **從實際紀錄挖案例，並持續擴充。** OpenAI 指南建議開發時就記錄日誌以便挖掘評估案例、每次變更都跑評估，並持續擴充評估集；資料來源包括合成資料、領域資料、人工整理資料、正式環境與歷史資料；評估集若不反映實際流量分布是常見錯誤〔摘錄〕[OpenAI evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)。同一頁也宣布 OpenAI 正在停用其 Evals 平台〔摘錄〕。
- **量多優先、涵蓋邊界情況。** Anthropic 文件主張「量重於質」：較多、訊號稍弱但可自動評分的題目，勝過少量人工精評的題目；並要求考慮罕見或困難輸入等邊界情況〔摘錄〕[Anthropic 文件](https://platform.claude.com/docs/en/test-and-evaluate/develop-tests)。
- **行為測試的三種型態。** CheckList 把測試分為 MFT（Minimum Functionality Test，如軟體單元測試的簡單已知答案案例）、INV（施加不應改變結果的擾動）、DIR（施加擾動後結果應往特定方向變化）；INV 與 DIR 可用在沒有標籤的自然資料上〔摘錄〕[Ribeiro et al., ACL 2020](https://aclanthology.org/2020.acl-main.442)；程式庫提供 `MFT`、`INV`、`DIR` 類別與資料擾動工具〔一手〕[CheckList README](https://github.com/marcotcr/checklist/blob/master/README.md)。套到數字核對的可能例子（推論）：改變事實表的排版或數字格式不應改變核對結果（INV）；在輸出中注入一個錯誤數字，核對器必須報錯（DIR）。

### 4.2 需要多少案例

本次**沒有找到**通用的案例數建議；找到的是統計方法與既有資料集的規模：

- **用標準誤與檢定力推案例數。** Miller 建議以中央極限定理計算平均值的標準誤；題目成群相關時用 clustered standard error（某些常用評測的 clustered SE 可達一般 SE 的三倍以上）；以重複抽樣降低變異；比較兩個模型時對逐題成對差值做推論；並以檢定力分析估計所需題數〔摘錄〕[Miller, 2024](https://arxiv.org/abs/2411.00640)、[Anthropic 研究摘要](https://www.anthropic.com/research/statistical-approach-to-model-evals)。Inspect AI 的 `stderr()` 指標接受 `cluster` 參數計算 clustered SE〔一手〕inspect-ai 原始碼 `inspect_ai/scorer/_metrics/std.py`。
- **既有資料集規模（僅供對照）**：ARES 人工驗證集至少 50 筆、數百筆為佳〔一手〕；Thomson & Reiter 共享任務 60 篇訓練、30 篇測試〔一手〕；MT-Bench 80 題、6 個模型、3.3K 筆人工標註〔一手〕[FastChat llm_judge README](https://github.com/lm-sys/FastChat/blob/main/fastchat/llm_judge/README.md)；AlignBench 683 題〔摘錄〕；RAGAS 的 WikiEval 以 50 個維基頁面出題〔摘錄〕。

### 4.3 模型或 prompt 變更時怎麼比較新舊版本

- **成對比較。** 兩版跑同一組案例，對逐案差值做推論；兩版逐題分數相關性愈高，差值的標準誤愈小〔摘錄〕[Miller, 2024](https://arxiv.org/abs/2411.00640)。
- **工具支援**〔一手〕：
  - promptfoo：`--repeat <n>` 重複執行每個測試；`--filter-failing` 只重跑上次失敗的案例；CI 文件示範以通過率門檻讓建置失敗（範例值 95%）〔一手〕[promptfoo CLI 文件](https://github.com/promptfoo/promptfoo/blob/main/site/docs/usage/command-line.md)、[promptfoo CI/CD 文件](https://github.com/promptfoo/promptfoo/blob/main/site/docs/integrations/ci-cd.md)。
  - DeepEval：類 pytest 的 `deepeval test run`、`assert_test`，以 `EvaluationDataset`／`Golden` 管理案例集〔一手〕deepeval 原始碼 `deepeval/cli/test/command.py`、`deepeval/evaluate/evaluate.py`、`deepeval/dataset/`。
  - Inspect AI：`epochs` 讓每個樣本重複執行，再以 reducer（`mode_score`、`mean_score`、`median_score`、`at_least`、`pass_at` 等）彙總〔一手〕inspect-ai 原始碼 `inspect_ai/_eval/eval.py`、`inspect_ai/scorer/_reducer/reducer.py`。
- **地端推論預設不可重現。** vLLM 文件明言預設不保證結果可重現；離線模式可設 `VLLM_ENABLE_V1_MULTIPROCESSING=0` 讓排程確定，或啟用 batch invariance（`VLLM_BATCH_INVARIANT=1`，目前為 beta，需 NVIDIA compute capability 8.0 以上等硬體）；線上模式只能用 batch invariance；即使如此也只在相同硬體與相同 vLLM 版本下可重現；V1 的 `seed` 預設為 0〔一手〕[vLLM reproducibility 文件](https://github.com/vllm-project/vllm/blob/main/docs/usage/reproducibility.md)、[vLLM batch invariance 文件](https://github.com/vllm-project/vllm/blob/main/docs/features/batch_invariance.md)。Thinking Machines 指出 temperature 0 仍不確定的主因是推論 kernel 缺乏 batch invariance，伺服器動態批次會改變結果〔摘錄〕[Defeating Nondeterminism in LLM Inference](https://thinkingmachines.ai/blog/defeating-nondeterminism-in-llm-inference/)。

### 4.4 與本 repo 既有評估紀律的對應

[lab 契約](../reference/lab.md)以凍結快照（記錄 `task_id`、`as_of`、檔案 SHA-256）、Git revision、完整參數重現回測，並以「同起點、同視界下 `overall_mape` 嚴格較低」判定候選贏過基線。對照上面的來源，LLM 報告的回歸比較有兩點不同（事實整理，不是建議）：

- 輸出不是單一連續誤差，而是多個指標（數字核對、引用、評審分數），「贏」需要另行定義。
- 同一輸入的輸出本身有變異（§4.3），單次執行的差異可能只是雜訊；來源建議以重複抽樣與成對差值處理（§4.2、§4.3）。

## 5. 可在地端執行的工具

| 工具 | 地端模型支援 | 相關內建指標 | 遙測與外連 | 備註 |
| :--- | :--- | :--- | :--- | :--- |
| RAGAS 0.4.4 | 透過 LiteLLM adapter 支援 Ollama、vLLM；Ollama 也可用 OpenAI client 指向 `http://localhost:11434/v1` | Faithfulness、FactualCorrectness、AnswerRelevancy（需 embedding 模型）、ContextPrecision／Recall、FaithfulnesswithHHEM | 預設送出使用統計到 `https://t.explodinggradients.com`，設 `RAGAS_DO_NOT_TRACK=true` 關閉 | `adapt()` 只翻譯 few-shot 範例、指示仍為英文，需 `adapt_instruction=True` 才一併翻譯；舊版 metrics API 將於 1.0 移除 |
| DeepEval 4.3.4 | `deepeval set-ollama`、`set-local-model`（OpenAI 相容 base URL）；Ollama 後端把 JSON Schema 傳入 `format` | Faithfulness（`borderline` 預設算通過）、Hallucination（HHEM）、G-Eval、DAG、Summarization 等 | 預設以 PostHog（`us.i.posthog.com`）送遙測，`DEEPEVAL_TELEMETRY_OPT_OUT=1` 關閉；import 時自動載入工作目錄的 `.env.local`、`.env` | 可選擇登入 Confident AI 雲端記錄測試案例 |
| promptfoo 0.126.0 | Ollama、vLLM、llama.cpp provider；自架 OpenAI 相容評審 | 確定性斷言：`equals`、`contains`、`regex`、`is-json`（可驗 schema）、`javascript`、`python`；模型評分：`context-faithfulness`、`factuality`、`llm-rubric`、`g-eval`、`answer-relevance` | 預設開啟使用遙測（不含 prompt、輸出、測試案例），`PROMPTFOO_DISABLE_TELEMETRY=1` 關閉；啟動時查 npm 更新，`PROMPTFOO_DISABLE_UPDATE=1` 關閉 | 預設評審由環境中的雲端憑證決定，需以 `--grader` 或 `defaultTest.options.provider` 指定地端評審；OpenAI 於 2026-03-09 宣布收購 promptfoo 並表示會繼續發展開源版〔摘錄〕 |
| Inspect AI 0.3.291 | `ollama`、`vllm`、`llama-cpp-python`、`hf`、`sglang`、`openai-api` 等 provider | `match`、`includes`、`pattern`、`model_graded_fact`、`model_graded_qa`；`stderr(cluster=...)`、`krippendorff_alpha` | 遙測僅在設定 `INSPECT_TELEMETRY` 指向自訂函式時啟用 | 英國 AI Security Institute 維護 |
| prometheus-eval 0.1.20 | 以 vLLM 地端推論 | 絕對評分與成對排序 | 未調查 | 最後發布 2024-09 |
| ARES 0.6.6 | 支援 vLLM 離線執行 | context relevance、answer faithfulness、answer relevance，PPI 信賴區間 | 未調查 | 最後發布 2024-07 |
| ALCE `eval.py` | NLI 模型 `google/t5_xxl_true_nli_mixture`（T5-11B，英文）可地端載入 | citation recall／precision | — | 研究程式碼，非套件 |

工具欄的出處：RAGAS〔一手〕[LLM adapters 文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/howtos/llm-adapters.md)、[語言調整文件](https://github.com/vibrantlabsai/ragas/blob/main/docs/howtos/customizations/metrics/metrics_language_adaptation.md)、[`_analytics.py`](https://github.com/vibrantlabsai/ragas/blob/main/src/ragas/_analytics.py)；DeepEval〔一手〕[README](https://github.com/confident-ai/deepeval/blob/main/README.md)與 4.3.4 原始碼 `deepeval/telemetry/`、`deepeval/cli/providers/llms/`、`deepeval/models/llms/ollama_model.py`；promptfoo〔一手〕[斷言總覽](https://github.com/promptfoo/promptfoo/blob/main/site/docs/configuration/expected-outputs/index.md)、[模型評分與評審覆寫](https://github.com/promptfoo/promptfoo/blob/main/site/docs/configuration/expected-outputs/model-graded/index.md)、[遙測](https://github.com/promptfoo/promptfoo/blob/main/site/docs/configuration/telemetry.md)、[Ollama provider](https://github.com/promptfoo/promptfoo/blob/main/site/docs/providers/ollama.md)；收購〔摘錄〕[OpenAI 公告](https://openai.com/index/openai-to-acquire-promptfoo/)；Inspect AI〔一手〕0.3.291 原始碼 `inspect_ai/model/_providers/providers.py`、`inspect_ai/hooks/_legacy.py`、`inspect_ai/scorer/`；prometheus-eval、ARES、ALCE 見 §3.2、§3.3、§1.2。TruLens（PyPI 2.16.0）本次未調查。

## 6. 取捨整理（不含決定）

以下是來源呈現的取捨，留給 grilling 票決定指標與門檻：

1. **確定性核對 vs. 模型判斷。** 數字與引用格式可用程式核對，結果可重現、沒有評審偏誤；「說法是否有據」目前只能靠 NLI 模型或 LLM 評審，兩者都有誤判率（§1.2、§1.3、§3）。
2. **做法 A vs. 做法 B。** A 保證數字來自程式，但需要事實表預先涵蓋所有衍生數字，且格式限制可能傷害推理；B 文字較自然，但多一個會出錯的解析器，並受中文數字、單位、捨入影響（§2）。
3. **「被支持」vs.「不矛盾」。** 兩種 faithfulness 定義對「沒寫證據但沒說錯」的主張給出相反結果（§1.1、§1.3）。
4. **評審與作者同模型 vs. 不同模型。** 同模型有自我偏好與低困惑度偏好的風險；換模型則多一份地端算力與記憶體需求（§3.1、§3.2）。
5. **英文專用核查模型 vs. 中文能力。** HHEM-2.1-Open、MiniCheck、Granite Guardian 都以英文為主；多語言評審（M-Prometheus）存在，但沒有找到繁體中文數據報告上的準確度資料（§3.2）。
6. **人工標註量 vs. 信賴區間寬度。** PPI、ARES、Trust or Escalate 都能以少量人工標註換取有統計保證的估計，但標註量愈少區間愈寬，且準則會在標註過程中漂移（§3.3）。
7. **可重現性 vs. 推論效能。** vLLM 的 batch invariance 讓結果可重現，但目前為 beta 且有硬體限制；不啟用時需以重複抽樣估計變異（§4.3）。
8. **工具的外連預設。** RAGAS、DeepEval、promptfoo 預設開啟遙測，promptfoo 預設評審依雲端憑證而定；「評估不呼叫雲端」需要明確關閉或覆寫（§5）。

## 7. 查不到或未驗證的事項

- `arxiv.org`、`aclanthology.org`、`huggingface.co` 與各框架官方文件站無法連線，所有論文內容只取得搜尋摘錄（標 〔摘錄〕）。框架行為改以 GitHub 上的 docs 原始檔與 PyPI 套件原始碼確認。
- MT-Bench 論文中位置、冗長、自我偏好的具體數字未能核對原文。
- Thomson & Reiter 錯誤類別只確認 NUMBER、NAME、WORD、CONTEXT 四類，其他類別名稱未核對。
- cn2an 對繁體中文輸入（萬、億、兩、點）的實際轉換結果未實測（本 session 不允許安裝套件執行）。
- 開放權重評審模型在繁體中文數據報告忠實度上的準確度：沒有找到來源。
- 回歸案例集的通用案例數建議：沒有找到；只有統計方法（§4.2）。
- RAGAS 論文在 WikiEval 上各指標與人工的一致率數字：只有他篇論文轉述的摘錄，未納入。
