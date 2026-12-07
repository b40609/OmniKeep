# L2 雙家族完整飽和調研總報告：16GB VRAM + 64GB DDR5 超顯存極限、開源大模型天花板與雲地分級智慧路由

- 調研日期：2026-12-07
- 級別：**L2 完整飽和調研**（雙家族獨立研究者：Claude Opus 5.5 × Gemini 4 Hydrogen `xhigh`，共 12 組檢索預算跑滿 + 主控本機 GGUF／CLI／CPU 拓撲一手實測）
- 原始帳本與分報告：本機調研暫存目錄（`l2-research-a/` 6/6 組、`l2-research-b/` 6/6 組）
- 硬體實測基準：`20 核混核桌機 CPU`（Core 0–7 P-core 邏輯處理器 `0–15`、Core 8–19 E-core `16–27`；支援 AVX2 / AVX-VNNI，無 AVX-512 / 無 AMX）＋ `64 GB DDR5-5600`（雙通道，可用乾淨 RAM 約 50–54 GB）＋ `16 GB VRAM 工作站 GPU`（15,356 MiB GDDR6）＋ `PCIe 4.0 1TB NVMe`（循序讀取 7.3 GB/s）

---

## 答案卡

- **結論**：
  1. 在你這台 PC 的物理邊界（`16 GB VRAM + 50–54 GB 可用 DDR5 RAM`、無 AVX-512/AMX）內，沒有任何裝得下的 100B–748B 開源模型能擊敗現行的 `Qwen4-35B-A3B`（[DeepSeek-V4.1-Flash](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash) 748B 連 1-bit 都要 233 GB 裝不下、[AirLLM](https://github.com/lyogavin/airllm) SSD 逐層串流僅 0.07–0.18 tok/s），**但你這台 PC 目前只發揮了約 7 成實力**——本機啟動腳本 `start-qwen4-heretic.ps1` 設了 `--load-mode none`，意外鎖死了 [llama.cpp b13007](https://github.com/ggml-org/llama.cpp) 專為 `21.76 GB` Engram 設計的 `--lazy-mode` 按需 SSD 映射，且尚未開啟內建的 `--moe-cache-mib` 熱專家 GPU 快取與 P-core 綁核。
  2. 你直覺完全正確：**真正的雲端高階模型（[Gemini 4 Hydrogen](https://deepmind.google/models/evals-methodology/gemini-4-hydrogen/) 與 [Claude Sonnet 5.5](https://www.anthropic.com/news/claude-sonnet-5-5)）在複雜推理與圖表視覺上確實領先本機極限 2.2 到 3.0 倍**，但你目前 OmniKeep 實際吃到 95% 流量的免費閘道（Requesty `gemma-4-31b-it` 等）並不是它們；最佳解不是「全走地端」也不是「全靠免費雲端」，而是**「高頻日常與機密走本機解封後的 Qwen4 ＋ 公開高難度／多圖表／長片精準路由至 AI Studio 免費層 `gemini-4-hydrogen`（配額水位保護）或 `deepseek-v4.1-flash` 溢出層」**。
- **推薦**：
  1. **本機引擎零換模解封（立即可做）**：維持主線 `llama.cpp b13007` + `Qwen4-35B-A3B`，不換 `AirLLM` / `PowerInfer` / `KTransformers` / `120B`；改將 `start-qwen4-heretic.ps1` 的 `--load-mode none` 換成 `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`（釋放佔檔案 52.7% 的 `21.76 GB` PLE 查表常駐記憶體）、啟用 `--moe-cache-mib` 熱專家快取、將 `--spec-draft-n-max` 由 `3` 調為 `2`，並用 `--cpu-range 0-15 --cpu-strict 1`（或 `-C 0x5555 -t 8`）把 CPU MoE 鎖在 8 顆 P-core，避開 E-core（LP `16–27`）拖尾。
  2. **OmniKeep 架構升級為「雲地三維智慧路由 ＋ 本機自治執行期（LAR）」**（詳見 [2026-12-07-local-ai-autonomy.md](../../docs/proposals/2026-12-07-local-ai-autonomy.md)）：依「隱私邊界 × 任務難度／模態 × 剩餘配額水位」動態分流，讓高階免費雲端（AI Studio `gemini-4-hydrogen`、Token Harbor / cheapllm `deepseek-v4.1-flash`）只用在刀口上，日常雷達與一般收藏全由本機 `@auto` 零成本消化，並內建顯存租客保留與單槽前景禮讓。
- **改判條件**：
  1. 若本機 A/B 實測發現 `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU` 在 Windows NTFS 下引發異常 page fault 抖動，則退回 RAM 常駐或改測支援 Windows 原生 AVX2 planar swizzle 與 overlapped `ReadFile` 的 [ExLlamaV3](https://github.com/turboderp-org/exllamav3)。
  2. 若開源界推出總體積 <= 50 GB（Q3/Q4）且綜合代理與圖表基準超越 `Qwen4-35B-A3B` 的新一代稀疏 MoE（如 Qwen4 80B–122B 級），因 OmniKeep 已綁定 `@auto` 協定內省，用戶直接換檔即可無縫升檔，零程式碼修改。
  3. 若 Google AI Studio 取消 `gemini-4-hydrogen` 免費層或大幅壓低 RPD，高難度車道直接平滑切往廉價溢出層（如 OpenRouter `deepseek/deepseek-v4.1-flash-1017`，實價 USD 0.02 / 0.20 per 1M tokens）或本機 `Qwen4` `high/xhigh` 推理檔。
- **要你決定的事**：
  1. **雲地分工與免費層隱私邊界**：是否採用**「公開高難度內容（YouTube 長片、多圖表 PDF、跨篇複雜綜合）優先走 Google AI Studio 免費層 `gemini-4-hydrogen`（保留 20% 每日配額水位）＋ 私人筆記與高頻雷達／一般摘要全走本機 `:8090`」**？（建議：**採用**；AI Studio 免費層條款明載輸入會用於產品改進，故僅限公開連結上雲，私密內容硬鎖本機）。
  2. **本機 `start-qwen4-heretic.ps1` 三項解封 A/B 實測**：是否同意我們先在不影響正式資料的前提下，對 `:8090` 跑一輪 5–10 分鐘實機 `llama-bench` / 啟動參數 A/B 實測（驗證 PLE lazy-mode 釋放顯存／RAM、`--moe-cache-mib` 與 P-core 綁核的實際 tok/s 提升）？（建議：**同意**）。
  3. **架構落地推進**：上述方向確認後，是否直接將升級版 [2026-12-07-local-ai-autonomy.md](../../docs/proposals/2026-12-07-local-ai-autonomy.md) 送入 Stage 2 跨家盲審對決並開始實作？（建議：**同意**）。

---

## 一、維度一：超顯存推理黑科技全盤點——你的 PC 已經用了什麼、漏掉了什麼？

### 1. 本機 GGUF 檔頭與啟動參數一手解剖（抓出 3 個被封印的加速開關）

我們直接解析了本機 `C:\models\qwen4\Qwen4-35B-A3B-Heretic-SMX4_L.gguf`（41.28 GB）的二進位張量表與 `C:\tools\llama.cpp-b13007\start-qwen4-heretic.ps1`：

- **驚人事實**：這顆 41.28 GB 模型並非 41 GB 都是每步要算的權重！
  - `per_layer_token_embd.weight`（20.48B 參數的 3-gram PLE / Engram 稀疏查表）：單獨佔了 **`21.76 GB`**（8.50 bpw，佔整顆檔案 **52.7%**）！每個 token 只查極少數列，根本不需要常駐 VRAM，甚至不需要常駐 RAM。
  - `blk.ffn_{down,up,gate}_exps.weight`（256 選 8 專家權重）：三組合計僅 **`16.65 GB`**（4.02–4.31 bpw）。
  - 其餘非專家主幹（Attention / Gated DeltaNet SSM / Output / Embedding）：合計僅約 **`2.87 GB`**。
- **本機尚未解封的 3 個原生能力（全數已在 `b13007` 內建，不必換引擎）**：
  1. **`--load-mode none` 意外關閉了 `--lazy-mode`**：`llama-server.exe --help` 明載 `--lazy-mode auto` 預設會對大於 4 GiB 的 `per-layer embeddings` 啟用磁碟按需讀取（不佔常駐記憶體），但括號註明 **`(requires mmap)`**。現有腳本寫了 `--load-mode none` 禁用了 `mmap`，迫使 `21.76 GB` 查表整塊常駐記憶體；若改為 `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`，即可將顯存徹底留給主幹與熱專家（Unsloth 官方文件於 16 GB 卡實測開啟後大幅提速，本機 16 GB 工作站 GPU 實際增幅**待驗證**）。
  2. **`--moe-cache-mib` 預設為 `0`（未開）**：`b13007` 已內建 GPU 熱專家快取（`--moe-cache-mib N` 與 `--moe-cache-cpu-share F`），可把 CPU 端常被命中的熱門專家動態釘選／快取在空出的 VRAM 中。
  3. **CPU 執行緒跨越 E-core ＆ MTP 深度過深**：Windows `GetLogicalProcessorInformationEx` 實測本機 `LP 0–15` 為 8 顆 P-core（HT）、`LP 16–27` 為 12 顆 E-core；`qwen4-server.log` 顯示目前預設開 `n_threads = 20` 且無 `--cpu-strict 1`，導致慢速 E-core 拖累同步屏障。同時 `--spec-draft-n-max 3` 在散文接受率約 38%–49%，每多驗一個未命中草稿就會讓 DDR5 多串流一批專家，Unsloth 實測建議調為 `2`（並可實測疊加零成本 `--spec-type ngram-mod,draft-mtp`）。
- **本機其實已經自動用上的技術（不需再折騰）**：
  - `--cache-ram 8192` 與 `--ctx-checkpoints 32` 在 `b13007` 已預設開啟（log 實測 `selected slot by LCP similarity, f_sim_best = 0.999` 命中極佳）。
  - KV Cache 壓縮空間已到頂：`Qwen4` 40 層中僅 10 層為 Full Attention（2 KV heads x 256 dim），64K 上下文的 `q8_0` KV 僅約 **0.70 GB**，壓到 `q4_0` 只省約 0.33 GB，無需承擔品質風險。

### 2. 外部超顯存引擎橫向評測（還有沒有比 `llama.cpp` 更猛的黑科技？）

| 引擎／技術 | 2026-12-07 狀態與授權 | 對目標機（Win11 + 20 核混核 AVX2 + 16GB VRAM + 64GB DDR5）的判定 |
|---|---|---|
| **llama.cpp 主線 (`b13007`)** | ★137,968｜MIT | **主力首選**。原生支援 Qwen4、MTP、`mmproj`、`--sleep-idle-seconds`、`--lazy-mode` 與 `--moe-cache-mib`，生態最穩。 |
| **ExLlamaV3 (`EXL3`)** | ★1,937｜MIT | **最強極限備選**。一手原始碼 `doc/env_vars.md` 證實針對 Windows + AVX2 提供三大絕活：`EXL3_MOE_CPU_SWIZZLE=1`（AVX2 `vpermd` 位元平面重排）、`EXL3_MOE_CPU_PROMOTE=4`（DMA 動態升遷熱專家至 GPU）、`EXL3_NGRAM_STREAM=1`（Windows 高佇列深度 overlapped `ReadFile` 從 NVMe 每次只讀 ~30 列 PLE 表）。缺點是需另抓 EXL3 量化權重。 |
| **ik_llama.cpp** | ★3,479｜MIT | **僅適合實驗 A/B**。雖有 `IQK` 量化與 CPU 端 MoE combine（PR 2901 減少 9 倍 CPU-GPU 複製），但 `HAVE_FANCY_SIMD` 快路徑要求 AVX-512（目標桌機 CPU 無），且同級 Windows AVX2 實測（issue #1699）TG 略快但長文 Prefill 掉約一半，且尚未完整對齊 Qwen4 新架構。 |
| **KTransformers** | ★19,736｜Apache-2.0 | **不適用本機**。官方 AVX2 教學硬性要求 Linux（Windows 僅能進 WSL2）與 24 GB+ VRAM，不吃 Unsloth UD/IQ4_NL GGUF，且跑 DeepSeek-V4-Flash 要求 >= 200 GB RAM。 |
| **AirLLM** | ★44,006｜Apache-2.0 | **完全不可行（證偽）**。原始碼證實開啟壓縮時關閉預取，且 packed MoE 每 token 重讀整層；在 7.3 GB/s NVMe 上物理極限僅 **0.07–0.18 tok/s**（每字等 6–14 秒）。 |
| **PowerInfer** | ★9,905｜MIT | **無效（證偽）**。官方 README 明載僅對 ReLU / ProSparse 特製稀疏權重有加速，載入一般 SwiGLU / Qwen4 權重「無任何效能增益」。 |

---

## 二、維度二：開源大模型天花板——有沒有比 `Qwen4-35B-A3B` 更強且這台 PC 跑得動的模型？

直接查核 HuggingFace 官方 `config.json`、檔案實際位元組大小與官方基準（本機扣除 Windows 與 65K KV 後，安全不觸發 SSD 換頁的模型總體積上限為 **48–55 GB**）：

| 模型 | 總參數 ／ 每步激活 | 最小實用 GGUF 體積 | 本機裝載判定 | 關鍵基準對比（對照 `Qwen4-35B-A3B`） |
|---|---|---|---|---|
| **Qwen4-35B-A3B**（現用） | 35B 主幹 + 20B PLE + 2B MTP ／ **3B** | `UD-IQ4_XS` 32.0 GB、`SMX4_L` **41.3 GB** | **完美甜區**（32–38 tok/s，解封後更高） | AA Index **25**｜DeepSWE v1.1 **61.8%**｜Terminal-Bench 4.1 **21.2%**｜GPQA **86.9%**｜Chartography **27.8%** |
| **DeepSeek-V4.1-Flash-1017** | 552B 主幹 + 196B Engram（**748B**） ／ 8B–16B | 1-bit `UD-IQ1_S` **232.98 GB**、`UD-IQ3_XXS` **394.74 GB** | **物理完全裝不下**（超出 3.5 倍以上） | DeepSWE v1.1 **77.0%**｜Chartography **83.0%**（**只能走雲端 API**） |
| **DeepSeek-V4-Flash** | 284B ／ 13B | 最小 GGUF **82.5 GB**（社群裁剪版 REAP-150B Q2_K 62.4 GB 且砍掉 MTP） | **原版裝不下**；REAP Q2_K 貼換頁紅線且綜合能力退化風險高 | — |
| **Qwen3.8-Flash-Next** | 125B MoE + 51B PLE ／ ~5B | `UD-IQ3_XXS` **83.6 GB**（剝離 PLE 後骨幹 54.8 GB） | **貼滿上限、慢約 3 倍且更弱** | DeepSWE v1.1 **58.7%**（輸 Qwen4）｜NL2Repo **48.1%**（輸 Qwen4） |
| **gpt-oss-120b** | 117B ／ 5.1B | 原生 MXFP4 **62.6–63.0 GB** | **高風險換頁且明顯較弱** | AA Index 僅 **4**（僅 Qwen4 的 1/6，換過去是嚴重降級） |
| **Llama-4-Scout-17B-16E** | 109B ／ **17B** | `UD-IQ3_XXS` **45.7 GB** | **慢 5.6 倍且能力落後** | GPQA 57.2%、LiveCodeBench 32.8%（遠低於 Qwen4，待驗證原始榜單） |
| **Qwen3.5-122B-A10B** | 122B ／ 10B | `UD-IQ3_XXS` **44.7 GB**、`Q3_K_M` **56.4 GB** | 可裝入，推估約 15–22 tok/s | 無同版 AA 分數證明勝過 Qwen4，僅適合日後按需測試長知識題 |

> **註（動態量化低位元紅線）**：Unsloth Dynamic V3.1 官方實測證實，使用低於 3-bit 的極端量化（如 `IQ1_S`、`IQ2_S`）硬塞大模型時，多步貪婪對齊（Divergence-300 @32）會崩跌並造成嚴重重複迴圈，Tool Calling 顯著掉分 **-5.2 點**。因此「硬把 200B 模型壓成 1–2 bit 塞進 64 GB RAM」在工程上得不償失。

---

## 三、維度三：雲端高階免費層 vs 本機極限——真實能力代差與三維智慧路由

### 1. 為什麼你之前覺得 OmniKeep 的雲端很爛，但「真正的雲端高階模型」其實強得多？

| 指標 ／ 特性 | 你過去 7 天實際在跑的免費雲端（Requesty `gemma-4-31b-it` 等） | 本機極限 `Qwen4-35B-A3B`（`:8090`） | 雲端 `Gemini 4 Hydrogen`（AI Studio 免費層可用） | 雲端 `DeepSeek-V4.1-Flash`（免費閘道／超低價 API） | 雲端 `Claude Sonnet 5.5` |
|---|---|---|---|---|---|
| **OmniKeep 現況** | 吃下 95% 流量，中位延遲 **144.6 秒**，YouTube 評測涵蓋率僅 72.2% | 已啟動但 **OmniKeep 完全沒接上** | Vertex 卡 `c14/c16` 因額度停用；**AI Studio 免費卡尚未建立** | Token Harbor `c6` 停用；cheapllm 未建；OpenRouter 僅 USD 0.02/0.20 per 1M | **無任何正規永久免費 API**（USD 2 / 10 per 1M） |
| **AA 綜合指數** | 低於本機 | **25** | **54**（本機 **2.16 倍**） | 前沿級 | **55**（Max 檔，本機 **2.20 倍**） |
| **Terminal-Bench 4.1** | — | **21.2%** | **57.0%**（本機 **2.69 倍**） | 42.3%（4.0 版） | **63.9%**（本機 **3.01 倍**） |
| **Chartography（複雜圖表視覺）** | 無或不穩 | **27.8%** | **66.6%**（本機 **2.40 倍**） | **83.0%**（含工具，**2.99 倍**） | **61.6%**（本機 **2.22 倍**） |
| **AutomationBench-AA** | — | **57.9%** | **76.1%**（+18.2 分） | 60.5% | **71.8%**（+13.9 分） |
| **YouTube 原生影片直讀** | 否 | 否（靠字幕/STT + 關鍵影格 `mmproj`） | **是（原生看片 + 1M context）** | 否 | 否 |
| **隱私與配額限制** | 第三方閘道、限流嚴格 | **100% 本機私密、無限額、0 元** | 免費層明載 `Used to improve our products = Yes`；受每日 RPD 限制 | 免費閘道有滾動額度限制 | 付費不訓練 |

### 2. 從高星競品抽離的五大混合路由底層模式（一勞永逸的最高維度解法）

綜合 `cheaper-inference/OmniRoute`（★92,657）、`BerriAI/litellm`（★64,631）、`lm-sys/RouteLLM`（★5,752）、`slb350/octoroute` 與 `huifer/local-router` 一手原始碼：

1. **隱私預先準入閘門（Privacy Pre-Admission Gate）**：私密筆記、個人內部文件問答強制鎖定 `locality == local`（本機 `:8090`），在架構層杜絕送往會留存訓練的雲端免費層。
2. **任務難度與模態車道分流（Complexity & Modality Lanes，耗時 < 1 ms 零外部呼叫）**：
   - **高頻吞吐車道（Local Workhorse）**：每日雷達評分、一般網頁摘要與標籤、重抓更新 → 直走本機 `@auto`（`reasoning_effort: low`），零配額消耗、不碰慢速免費 API。
   - **高智商／跨模態精銳車道（Frontier Free）**：YouTube 影片直讀、多圖表論文／長技術文深度剖析、跨多篇複雜 Ask Brain 推理 → 優先走雲端高階免費層（如 AI Studio `gemini-4-hydrogen` 或 `deepseek-v4.1-flash`），發揮 2.4x–3.0x 代差。
3. **配額磁滯與水位保護（Quota Hysteresis & Headroom Protection）**：追蹤免費層當日請求／冷卻狀態，保留尾段水位（如 20%）專供前景互動使用；背景任務絕不把免費層高階配額燒乾。
4. **單金鑰 `Retry-After` 冷卻與逆向保底鏈**：雲端高階免費層一旦撞 `429` 或配額水位，**直接退回本機 `Qwen4-35B-A3B`（`high` 思考檔，35 tok/s）**，只有本機也關機時才落到次級免費雲端——徹底消滅過去「一張卡 403 就全員退去等 144 秒爛模型」的慘況。
5. **本機零維護能力帳本（Capability Ledger）**：無論地端或雲端換什麼新模型，透過協定內省與 400 錯誤自癒動態學習能力與參數值域，不再寫死模型名單。

---

## 附錄：L2 雙帳本檢索紀錄與一手驗證專案清單

### A. 檢索組數與飽和狀態摘要
- **研究者 A（Claude Opus 5.5，`l2-research-a/ledger.json`）**：跑滿 6/6 組（`ik_llama.cpp cpu moe offload avx2`、`ktransformers avx2 windows consumer gpu offload`、`llama.cpp override-tensor moe p-core windows large pages`、`gguf kv cache quantization hadamard turboquant`、`qwen4 35b deepseek v4 flash reap 64gb benchmark`、`llm complexity router local cloud fallback open source`），收錄 37 個不重複實體、29 個底層模式、26 個一手來源，預算封頂交卷。
- **研究者 B（Gemini 4 Hydrogen `xhigh`，`l2-research-b/ledger.json`）**：跑滿 6/6 組（`sparse llm inference offloading cpu gpu activation`、`speculative decoding prompt lookup ngram mtp llama.cpp`、`gguf quant iq4_xs iq3_xs unsloth dynamic 2.0 perplexity`、`deepseek v4 qwen4 llama 4 scout maverick gpt-oss 120b parameters`、`gemini vertex free tier claude sonnet benchmark comparison`、`hybrid cloud local llm router quota rate limit fallback`），收錄 22 個底層模式，預算封頂交卷。
- **未飽和缺口與待驗證標記**：
  1. 本機 16 GB 工作站 GPU 套用 `--load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU`、`--moe-cache-mib` 與 P-core 綁核後的實際 tok/s 提升幅度（**待驗證**，需本機 5 分鐘實測）。
  2. Google AI Studio 免費層對 `gemini-4-hydrogen` 的個人帳號動態 RPM / RPD 具體數字（官方靜態頁未寫死，須登入 AI Studio Rate Limit 頁或實測回應標頭確認，標**待驗證**）。
  3. GGUF 檔名中 `SMX4_L` 第三方混合量化配方的公開定義文件未見於官方主倉（已由本機二進位檔頭直接實測出主幹專家為 4.02–4.31 bpw、PLE 為 8.50 bpw）。

### B. 引用開源專案星數與授權表（`2026-12-07 gh api` 實測）

| 專案 (`owner/repo`) | 星數 | 授權（SPDX） | 封存 | 最後 Push | 採用／淘汰結論 |
|---|---:|---|---|---|---|
| `open-webui/open-webui` | ★160,392 | NOASSERTION | 否 | 2026-12-07 | 借鏡多引擎探索與降級鏈 |
| `ggml-org/llama.cpp` | ★137,968 | MIT | 否 | 2026-12-07 | **本機現行主力引擎** |
| `deepseek-ai/DeepSeek-V3` | ★104,977 | MIT | 否 | 2025-08-28 | DeepSeek 架構對照 |
| `cheaper-inference/OmniRoute` | ★92,657 | MIT | 否 | 2026-12-07 | 借鏡免費池配額水位與快取黏著策略 |
| `unslothai/unsloth` | ★81,740 | Apache-2.0 | 否 | 2026-12-07 | Dynamic V3.1 KLD 量化斷崖與 Qwen4 調優依據 |
| `Mintplex-Labs/anything-llm` | ★68,974 | MIT | 否 | 2026-12-06 | 借鏡 LM Studio / Ollama 能力快取 |
| `BerriAI/litellm` | ★64,631 | NOASSERTION | 否 | 2026-12-07 | 借鏡 `< 1 ms` 規則複雜度路由與單 key 429 冷卻 |
| `lyogavin/airllm` | ★44,006 | Apache-2.0 | 否 | 2026-12-06 | 淘汰（SSD 整層串流僅 0.07–0.18 tok/s） |
| `sgl-project/sglang` | ★39,477 | Apache-2.0 | 否 | 2026-12-07 | 伺服器端引擎簽章支援 |
| `karakeep-app/karakeep` | ★31,075 | AGPL-3.0 | 否 | 2026-12-06 | 僅借鏡文字／影像分離 `reasoningEffort` 觀念（不抄碼） |
| `openai/gpt-oss` | ★20,591 | Apache-2.0 | 否 | 2026-10-29 | 淘汰 `120b` 地端部署（62.6 GB 貼邊且 AA 僅 4 分） |
| `kvcache-ai/ktransformers` | ★19,736 | Apache-2.0 | 否 | 2026-11-26 | 淘汰（限 Linux + 24GB VRAM + 大 RAM） |
| `LMCache/LMCache` | ★12,580 | Apache-2.0 | 否 | 2026-12-07 | 不適用單機 GGUF |
| `maximhq/bifrost` | ★10,241 | Apache-2.0 | 否 | 2026-12-07 | 借鏡閘道故障轉移模式 |
| `Tiiny-AI/PowerInfer` | ★9,905 | MIT | 否 | 2026-05-11 | 淘汰（對 SwiGLU / Qwen4 無加速） |
| `anomalyco/models.dev` | ★7,855 | MIT | 否 | 2026-12-07 | 模型規格結構參考 |
| `mostlygeek/llama-swap` | ★6,411 | MIT | 否 | 2026-12-07 | 支援作為上游熱切換代理拓撲 |
| `lm-sys/RouteLLM` | ★5,752 | Apache-2.0 | 否 | 2024-08-10 | 已停更，僅借門檻分流概念 |
| `speaches-ai/speaches` | ★3,803 | MIT | 否 | 2026-12-06 | 借鏡 Whisper 閒置卸載與 CPU/GPU 彈性 |
| `ikawrakow/ik_llama.cpp` | ★3,479 | MIT | 否 | 2026-12-06 | 次選實驗分支 |
| `TheTom/llama-cpp-turboquant` | ★2,457 | MIT | 否 | 2026-11-23 | 未進主線，Qwen4 KV 極小無需使用 |
| `turboderp-org/exllamav3` | ★1,937 | MIT | 否 | 2026-12-07 | **Windows AVX2 超顯存最強次選引擎** |
| `slb350/octoroute` | ★8 | MIT | 否 | 2026-12-06 | 借鏡 `local-only` 隱私前置閘與 `admit_cap_pct` 配額磁滯 |
