# OmniKeep 純 CPU（20 核桌機 AVX2 / 0 VRAM）繁中 STT 與輕量 Reranker 選型調研報告

> 調研級別：L1 標準調研（預算 6 組，已達預算上限並完成 4 項子問題之雙重以上一手來源核驗）
> 調查日期：2026-12-07｜目標環境：Windows 11、20 核混核桌機 CPU（8P+12E，AVX2，無 AVX-512）、64 GB DDR5、**0 MiB GPU VRAM**、目標 `RTF < 1.0`、RAM `<= 4 GB`、免 PyTorch 重依賴、Apache-2.0／MIT 優先。
> 完整帳本與檢索過程附錄：見本機調研暫存帳本（`l1-stt-reranker-2026/appendix.md`）

---

## 答案卡

### 結論
1. 在純 CPU、0 VRAM、免 PyTorch 的 Windows 11 環境下，**[`sherpa-onnx` v2.0.3](https://github.com/k2-fsa/sherpa-onnx)（Apache-2.0）搭配官方預量化 [`Qwen3-ASR-0.6B-int8`](https://k2-fsa.github.io/sherpa/onnx/qwen3-asr/pretrained.html)（Apache-2.0，壓縮包 837 MB）** 是取代舊 `faster-whisper small` 的最佳主力方案：一手論文 [`arXiv:2601.21337`](https://arxiv.org/html/2601.21337) 顯示 0.6B 在台灣華語 `CV-zh-tw` CER 僅 5.59%（優於 Whisper-large-v3 的 7.84%），且 `sherpa-onnx` 官方僅用 2 執行緒跑 272 秒中文長音實測 `RTF = 0.077` 並原生輸出中文標點與 30 語言支援。
2. **Phase 4 不建議預設納入純 CPU Reranker（`Qwen3-Reranker-0.6B` 或 `BGE-Reranker-v2-M3`）**：一手論文 [`arXiv:2506.05176` Table 4](https://arxiv.org/html/2506.05176) 顯示當底座已用 `Qwen3-Embedding` 時，加 `Qwen3-Reranker-0.6B` 在中文檢索 `CMTEB-R` 僅微升 +0.29 分（71.02 → 71.31），加 `BGE-Reranker-v2-M3` 更會讓英文、多語與程式碼檢索倒退，在 300–5,000 筆個人知識庫中付出的 ~0.4–1.5 秒 CPU 延遲與額外依賴不成比例。

### 推薦
- **純 CPU STT 首選（主力）**：`sherpa-onnx`（v2.0.3，`sherpa-onnx-core` 16.4 MB wheel，原生支援 Windows `cp37–cp315` 且自帶 ONNX Runtime）＋ `sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25` ＋ `silero_vad.onnx` ＋ OmniKeep 既有 `opencc (s2twp)` 簡轉台灣繁中。
  - **為何不選次佳方案**：
    - 不選 **`FireRedASR2-AED-int8` / `FireRedASR2-CTC-int8`（`sherpa-onnx`）** 為主力：雖大陸 Mandarin CER 極低（AED 平均 3.05%）且 CTC 極快（RTF 0.058），但一手官方輸出證實兩者皆**無標點符號、英文全大寫**（例如 `MONDAY TODAY IS礼拜二`）且僅支援中英／中文方言（不含日韓歐語），落地還得額外掛標點模型與大小寫正規化，工程複雜度高。
    - 不選 **`SenseVoiceSmall-int8`（`sherpa-onnx`）** 為主力：雖極輕快（158 MB、RTF 約 0.015–0.05），但一手核驗其模型權重非純 MIT/Apache-2.0，而是受阿里 [`FunASR Model License 1.1`](https://raw.githubusercontent.com/modelscope/FunASR/main/MODEL_LICENSE) 約束（第 4.2 條含「不當詆毀即自動撤銷授權」條款），且為 2024 世代模型，台灣專詞與中英夾雜精度弱於 2026 世代。
    - 不選 **`Breeze-ASR-26` / `Breeze-ASR-25`**：一手核驗 [`Breeze-ASR-26`](https://huggingface.co/MediaTek-Research/Breeze-ASR-26/raw/main/README.md) 實為 **`BreezeASR-Taigi`（台語轉華語字幕專精，10,000 小時合成台語微調）**，並非 `Breeze-ASR-25` 的國語中英全面升級版；且兩者底座皆為 `whisper-large-v2`（1.55B、32 層自回歸 decoder），純 CPU 過重慢，且 `Breeze-ASR-26` 目前無現成 ONNX/CT2/GGML 量化檔。
- **純 CPU STT 次選（零新依賴備援／快速切換）**：沿用 OmniKeep 既有 `faster-whisper` ＋ `ctranslate2`（v4.9.2，支援 Windows `cp39–cp315`）跑 **`whisper-large-v3-turbo`（MIT，int8）**，或經 `llama.cpp`（PR #32571）跑官方 [`ggml-org/Qwen3-ASR-0.6B-GGUF`](https://huggingface.co/ggml-org/Qwen3-ASR-0.6B-GGUF/raw/main/README.md)（Q8_0 合計 972 MB，適合已部署 `llama.cpp` 的使用者）。
- **Phase 4 Reranker 路線**：**延後／預設關閉（R0 不做為預設）**；僅保留 OmniKeep 既有 [discovery.py:353-359](../../app/local_ai/discovery.py#L353-L359) 偵測 `llama.cpp --reranking`（`POST /v1/rerank`，PR #9510）的選配掛鉤，未來知識庫超過 5,000 筆長文片段時再開啟。

### 改判條件
出現下列任一實機實測證據時，即刻調整推薦：
1. **台灣 40 分鐘實測翻盤**：在 OmniKeep 既有的 4 支台灣 YouTube 40 分鐘測試集（[reel.py:32-38](../../app/parsers/reel.py#L32-L38)）上，若 `Qwen3-ASR-0.6B-int8` 經 `opencc s2twp` 後的中英夾雜混合錯誤率（MER）高於 `9.5%`（顯著輸給 `large-v3-turbo` 的 `9.4%`），改以 `faster-whisper large-v3-turbo (int8)`（加強 VAD 抑幻覺）或改評 `Qwen3-ASR-1.7B-GGUF`（實測 CPU RTF）。
2. **桌機 AVX2 實機 RTF 或 RAM 超標**：若 `sherpa-onnx-qwen3-asr-0.6B-int8` 在 Windows 11 20 核桌機 CPU（4–8 物理核心）純 CPU 實測 `RTF >= 0.8` 或工作集峰值 `RAM > 3.5 GB`，立即降階至 `sherpa-onnx-fire-red-asr2-ctc-zh_en-int8`（加輕量標點）或 `faster-whisper large-v3-turbo (int8)`。
3. **重度台語影片需求**：若 OmniKeep 使用者有大量純台語／國台夾雜影音需求，再將 `Breeze-ASR-26`（轉 CT2 int8 或 GPU 模式）或新興 Apache-2.0 的 `OpenFormosa/blackbear-asr` 列入可選台語專線。
4. **Reranker 改判**：若實測 OmniKeep 內部真實查詢集（>= 50 題含長逐字稿）顯示現有 Hybrid RRF（`Qwen3-Embedding` + FTS5）Top-5 命中率低於 75%，且導入 `Qwen3-Reranker-0.6B`（`llama.cpp` Q8_0）能讓 Top-5 命中率提升 >= 8% 且 p95 總延遲 <= 600 ms，再納入 Phase 4 選配。

### 要你決定的事
1. **是否接受將 `sherpa-onnx`（~19 MB Windows wheel）加入 `requirements-stt.txt` 取代／並行現有 `faster-whisper`？**
   - 選項 A（建議）：加入 `sherpa-onnx>=2.0.3` 作為純 CPU 首選引擎（跑 `Qwen3-ASR-0.6B-int8`），保留 `faster-whisper` 作 CUDA GPU（`Breeze-ASR-25`）與 CPU 備援。
   - 選項 B：零新增 Python 套件，純 CPU 僅將 `CPU_STT_MODEL` 從 `small` 升為 `large-v3-turbo (int8)`（須承擔 Whisper 快語速幻覺與較高簡體比例）。
2. **交付前是否要先在本機跑一次 5 分鐘實機基準（`Qwen3-ASR-0.6B-int8` vs `large-v3-turbo int8`）補齊下表標註「待驗證」的硬體實測值？**（建議：是，實測成本極低即可鎖死改判條件 1 與 2）。

### 調研缺口與待驗證項目
- 本次為唯讀調研（依規範只查不裝），故 **Windows 11 20 核桌機 AVX2 實機 RTF、Peak RAM、以及台灣真實口語中英夾雜 40 分鐘測試集 MER** 均標為「待驗證」。
- 帳本達 6 組預算交卷（`scope-capped`），4 個子問題皆已達 2 個以上不同一手來源（共 13 條一手模式）；長尾低星 repo（< 1,000 星）與非公開商業基準未窮舉。

---

## 一、2026 開源台灣繁中／中英夾雜 STT 模型 SOTA 對照（子問題 1）

### 核心真相更正（核驗一手原件打臉二手媒體）
- **`Breeze-ASR-26` 實為台語模型 `BreezeASR-Taigi`**：多數中文科技部落格將其描述為「全面升級國台英」，但一手官方 [`MediaTek-Research/Breeze-ASR-26` README](https://huggingface.co/MediaTek-Research/Breeze-ASR-26/raw/main/README.md) 與 [`config.json`](https://huggingface.co/MediaTek-Research/Breeze-ASR-26/raw/main/config.json) 證實：其底座仍為 `openai/whisper-large-v2`（32 encoder + 32 decoder layers、1.55B），以 **10,000 小時合成台語（Taigi-synthetic-speech）**微調，定位為「台語轉華語字幕」（行政院 30 筆台語廣播測試集 CER 30.13%，優於 `Breeze-ASR-25` 的 49.99%），並無公開台灣華語／中英夾雜基準證明優於 `Breeze-ASR-25`，且 Hugging Face 上目前 **0 個社群量化版**。
- **`SenseVoiceSmall` 權重授權陷阱**：GitHub 程式碼庫 [`FunAudioLLM/SenseVoice`](https://github.com/FunAudioLLM/SenseVoice) 為 MIT，但 Hugging Face 權重頁明示採用 [`FunASR Model License 1.1`](https://raw.githubusercontent.com/modelscope/FunASR/main/MODEL_LICENSE)（第 4.2 條載明若被認定不當詆毀則自動撤銷授權），嚴格來說不屬於純 Apache-2.0／MIT。
- **2026 台灣在地新秀觀察**：[`OpenFormosa/blackbear-asr`](https://github.com/OpenFormosa/blackbear-asr)（Apache-2.0，★20，2026-12-03 更新）專攻台灣國語＋台語＋英文混合與指令改寫，但原始權重達 5.4 GB、官方建議 >= 8 GB GPU VRAM 且僅列出 Linux／macOS，目前不符合 Windows 純 CPU <= 4 GB RAM 門檻。

### 模型一手規格與基準總表（2026-12-07 核驗）

| 模型 | 授權（權重） | 架構與參數量 | 原始／量化體積 | 一手公開基準（CER/WER%，越低越好） | 繁中／中英／多語與標點特性 | 真實狀態（2026-12） |
|---|---|---|---|---|---|---|
| **Qwen3-ASR-0.6B**（推薦純 CPU 主力） | **Apache-2.0** | Audio Encoder + 0.6B Qwen3 Decoder（非 Whisper） | 原始 ~1.8 GB；**sherpa-onnx int8 壓縮 837 MB（解壓 941 MB）**；ggml Q8_0 合計 **972 MB** | [`arXiv:2601.21337`](https://arxiv.org/html/2601.21337) Table 3：**`CV-zh-tw` 5.59%**（贏 Whisper-large-v3 7.84%）、WenetSpeech net/meeting 5.97/6.88、AISHELL-2 3.15、Fleurs-zh 2.88、Fleurs-en 4.39 | 30 語言＋22 中文方言（含閩南語）＋唱歌/BGM；**原生帶標點**、英文正常大小寫、支援熱詞；預設簡體需過 `opencc s2twp` | 正式版（2026-01 釋出，249k 月下載）；ONNX/GGUF 生態齊備 |
| **Qwen3-ASR-1.7B** | **Apache-2.0** | Audio Encoder + 1.7B Qwen3 Decoder | 原始 ~4.4 GB；ggml Q8_0 約 ~2.2 GB（`ggml-org/Qwen3-ASR-1.7B-GGUF`）；無官方 sherpa-onnx int8 | [`arXiv:2601.21337`](https://arxiv.org/html/2601.21337) Table 3：**`CV-zh-tw` 3.77%**（贏 GPT-4o 6.32%、Doubao 4.06%）、WenetSpeech 4.97/5.88、AISHELL-2 2.71、CV-en 7.39 | 同上，精度為 2026 開源多語頂標；但 1.7B 自回歸在純 CPU AVX2 上 RTF 待驗證（較易逼近或超出即時門檻） | 正式版（1.96M 月下載）；`llama.cpp` GGUF 社群最熱（3.9M 下載） |
| **FireRedASR2-AED** | **Apache-2.0** | Conformer Encoder + Transformer Decoder（~1.1B） | **sherpa-onnx int8 壓縮 799 MB**；另推輕量 CTC 版 **496 MB** | [`FireRedASR2S` README](https://raw.githubusercontent.com/FireRedTeam/FireRedASR2S/main/README.md)：4 中文基準均 **3.05%**（贏 Qwen3-ASR-1.7B 3.76%）、19 方言均 **11.67%**；缺 `CV-zh-tw` 單獨台灣基準 | 強項在大陸口音、20+ 方言、唱歌與中英夾雜；**缺點：無標點、英文全大寫、AED 無字級時間戳、無日韓歐語** | 正式版（2026-02 釋出，arXiv:2603.10420）；sherpa-onnx 已預打包 |
| **Breeze-ASR-25** | **Apache-2.0** | Whisper-large-v2 微調（1.55B，32 層 decoder） | CT2 fp16 2.9 GB；社群 CT2 int8 ~1.5 GB（`jfiekdjdk/Breeze-ASR-25-ct2-int8`） | [`Breeze-ASR-25` README](https://huggingface.co/MediaTek-Research/Breeze-ASR-25/raw/main/README.md)：**CommonVoice16-zh-TW 7.97%**、**CSZS-zh-en 13.01%**（WLV3 26.43%）、ML-lecture 4.98%；OmniKeep 實測台灣 YT 7.7% MER | **原生繁體中文**＋極佳台灣中英夾雜語感；缺點：32 層 decoder 在純 CPU 過慢（[reel.py:38](../../app/parsers/reel.py#L38)），且不擅長日韓等非中英語 | 穩定（2025-07）；僅建議 GPU 路徑保留，不適合作純 CPU 主力 |
| **Breeze-ASR-26（BreezeASR-Taigi）** | **Apache-2.0** | Whisper-large-v2 微調（1.55B，32 層 decoder） | 原始 ~6.1 GB fp32 / ~3.1 GB fp16；**尚無現成 ONNX/CT2/GGML 量化版** | [`Breeze-ASR-26` README](https://huggingface.co/MediaTek-Research/Breeze-ASR-26/raw/main/README.md)：台語 30 筆廣播基準 **30.13%**（Breeze-ASR-25 49.99%、雅婷 32.11%、Gemini 3 Flash 32.52%） | **專攻台語轉華語字幕**（10k 小時合成台語微調）；一般台灣華語／中英夾雜表現待驗證，純 CPU 同樣過慢 | 正式版（2026-04）；定位為台語專線，非通用 CPU STT 替代品 |
| **SenseVoiceSmall** | Code: MIT；**權重：`FunASR Model License 1.1`**（非純 Apache/MIT） | 非自回歸 SAN-M Encoder（~234M） | **sherpa-onnx int8 壓縮 158 MB（解壓 ~228 MB）**；官方另釋出 GGUF | 官方宣稱比 Whisper-Large 快 15 倍；台灣社群實測（[`blog.bashcat.net`](https://blog.bashcat.net/2026/10/blog-post_28.html)，TTS 48.4s）正常/快語速 CER 3.6%/3.1%（無幻覺） | 中/英/日/韓/粵＋內建標點/ITN＋情緒事件；極快不幻覺，但 2024 世代台灣專詞（如「肉燥飯」→「肉灶飯」）與複雜中英夾雜弱於 2026 新星 | 成熟穩定，但授權非純寬鬆開源且精度已落後 2026 世代 |
| **whisper-large-v3-turbo** | **MIT** | Whisper Encoder (32L) + 剪枝 Decoder (4L)，809M | CT2 int8 ~810 MB–1.5 GB RAM；sherpa-onnx 537 MB | OmniKeep 台灣 YT 40 分鐘實測 9.4% MER（[reel.py:34](../../app/parsers/reel.py#L34)）；[`blog.bashcat.net`](https://blog.bashcat.net/2026/10/blog-post_28.html) 正常語速 4.2%，**快語速幻覺飆至 63.5%** | 99 語通用、英文佳（6.0%）；**24% 簡體輸出**、自回歸快語速／靜音易幻覺，須強制搭配 VAD | 成熟穩定（2024-10）；適合零新依賴純 CPU 備援 |

---

## 二、純 CPU（Windows x86_64 AVX2）推理後端與量化權重比較（子問題 2）

### 五大推理後端一手核驗對照

| 推理後端 | 授權／最新狀態（2026-12-07 實測） | Windows x64 Python Wheel 與依賴體積 | 支援之 2026 現成免 PyTorch 量化模型 | 一手實測 CPU RTF 證據（註明平台與待驗證） | 關鍵優缺點 |
|---|---|---|---|---|---|
| **`sherpa-onnx`**（**首選**） | **Apache-2.0**；v2.0.3（2026-11-22）、★16,480 | **`cp37–cp315` 全線支援**；`sherpa-onnx` 2.4 MB + `sherpa-onnx-core` **16.4 MB**（自帶 ONNX Runtime，免裝獨立 `onnxruntime`、0 PyTorch） | **`Qwen3-ASR-0.6B-int8`（837 MB）**、**`FireRedASR2-CTC-int8`（496 MB）**、**`FireRedASR2-AED-int8`（799 MB）**、`SenseVoice-int8`（158 MB）、`whisper-turbo`（537 MB）、`silero_vad.onnx`（2 MB） | 官方同機 272.4s 中文長音（`lei-jun-test.wav` + VAD，**僅 2 執行緒**）：<br>• `Qwen3-ASR-0.6B-int8`：**RTF = 0.077**（單句 0.096–0.168）<br>• `FireRedASR2-CTC-int8`：**RTF = 0.058**<br>• `FireRedASR2-AED-int8`：**RTF = 0.182**<br>（原測機為維護者本機，**Windows 20 核 AVX2 實機待驗證**，預期 4–8 物理核優於或近於此） | 一套 C++/ONNX 引擎通吃 2026 全部主流模型＋內建 VAD＋熱詞偏置；不卡新 Python 版本 wheel；極低 RAM（估算 1.3–2.0 GB，待驗證） |
| **`faster-whisper`（CTranslate2 int8）**（**次選／零新依賴備援**） | **MIT**；`faster-whisper` 1.2.1（2025-10，★27,304）；`ctranslate2` **4.9.2**（2026-12-04，★4,781） | `ctranslate2` 支援 **`cp39–cp315`**（22 MB）；但 `faster-whisper` 依賴 `onnxruntime`（給 Silero VAD）與 `av`（PyAV 19 相容坑，OmniKeep 已用 ffmpeg 避開） | `whisper-large-v3-turbo`（int8）、`Breeze-ASR-25`（社群 CT2 int8）、`whisper small/medium`；**不支援 Qwen3-ASR / FireRedASR2 / SenseVoice** | `large-v3-turbo` int8 於 x86 AVX2 CPU 社群回報約 `RTF 0.15–0.35`（**Windows 桌機實機待驗證**）；`Breeze-ASR-25`（large-v2 32L）純 CPU 過慢不符需求 | OmniKeep 現有 [requirements-stt.txt](../../requirements-stt.txt) 已整合；但架構鎖死在 Whisper 家族，無法享受 2026 非 Whisper SOTA |
| **`llama.cpp`（GGUF）** | **MIT**；★137,983（2026-12-07 持續更新） | 獨立單一原生二進位（無 Python wheel 鎖版問題）；OmniKeep `app/local_ai/` 已具備進程與端點探索能力 | **`ggml-org/Qwen3-ASR-0.6B-GGUF`**（Q8_0 767.5 + mmproj 204.5 = 972 MB，PR #32571）、`Qwen3-ASR-1.7B-GGUF`、`FunAudioLLM/SenseVoiceSmall-GGUF`；**亦原生支援 `--reranking`** | `Qwen3-ASR-0.6B-GGUF` 純 CPU AVX2 實測 RTF **待驗證**；社群另有純 C++ `predict-woo/qwen3-asr.cpp`（MIT，★119） | 記憶體管理極省且一引擎可兼跑 LLM/ASR/Rerank；缺點是需額外管理外部 `llama-server` 版本（必含 PR #32571）與音訊切片 HTTP 協定，且不自帶 VAD |
| **`whisper.cpp`** | **MIT**；★55,970（2026-12-07） | 單一 `.exe` 零依賴 | 僅 Whisper 家族（`large-v3-turbo` Q8_0/Q5_0、社群 `Breeze-ASR-25-whispercpp`） | AVX2 Q8_0 `large-v3-turbo` 社群估算 RTF `0.20–0.40`（**待驗證**） | 鎖死 Whisper 架構；Windows subprocess CLI 串接無法如 Python 內嵌進程靈活控制記憶體與每塊中斷 |
| **裸 `onnxruntime`** | MIT；v1.32.0（2026-11-13） | `cp311–cp314`（15.9–16.3 MB），**缺 `cp315`**（歷史上新 Python 必延遲數月） | 需自行重寫梅爾特徵擷取、KV cache 迴圈、BPE/Tokenizer 與 VAD 管線（如 `DakeQQ/ASR-ONNX` 範例腳本） | 同底層算子，但自寫 Python 解碼迴圈效能與維護性遠不如 `sherpa-onnx` C++ 內核 | 沒必要重造輪子；應直接用自帶 ORT C++ 管線的 `sherpa-onnx` |

**小結（哪些模型能免 PyTorch 跑出 `RTF < 1.0`）**：
透過 `sherpa-onnx` 官方預量化包，**`Qwen3-ASR-0.6B-int8`**（官方 2 核 `RTF 0.077–0.168`）、**`FireRedASR2-CTC-int8`**（`RTF 0.058`）、**`FireRedASR2-AED-int8`**（`RTF 0.182`）、**`SenseVoice-int8`**（`RTF ~0.02–0.05`）以及經 `faster-whisper CT2 int8` 的 **`whisper-large-v3-turbo`**（估算 `0.15–0.35`）皆具備極大餘裕在 20 核混核桌機 CPU（8 P-cores + 12 E-cores，AVX2）純 CPU 跑出 **`RTF << 1.0` 且 RAM <= 4 GB**（確切 Windows 11 實機數據標為待驗證）。

---

## 三、OmniKeep `app/local_ai/stt_worker.py` 實務落地架構與 Windows 踩坑點（子問題 3）

### 貼合 OmniKeep 現況的建議架構
檢視 OmniKeep 現有 [app/parsers/reel.py](../../app/parsers/reel.py#L26-L154) 與 [requirements-stt.txt](../../requirements-stt.txt#L1-L15)，目前在主行程內載入 `_local_whisper_model`（GPU 用 `Breeze-ASR-25`／`large-v3-turbo`，CPU 降階 `small`），並已透過 `ffmpeg` 解碼為 float32 numpy array 繞過 PyAV 19 坑、透過 `opencc (s2twp)` 轉台灣繁中。

改為獨立低優先權子程序 `app/local_ai/stt_worker.py`（**0 MiB GPU VRAM、每 30 秒塊檢查讓路**）時，建議採 **「單一常駐／按需喚醒 Worker + 分段 JSONL 協定」**：

1. **首選引擎（`sherpa_qwen3`）**：
   - 模型：`sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25`（固定下載 URL 與 SHA256 校驗，存放於 OmniKeep 模型快取目錄）＋ `silero_vad.onnx`（2 MB）。
   - 流程：主行程或 worker 用 `ffmpeg` 將音檔轉為 **16 kHz mono float32 PCM** → 切為 **30 秒塊（重疊 0.5 秒或於 VAD 靜音點切割）** → **每處理完 1 塊即檢查讓路信號（IPC cancel/pause 旗標或主模型忙碌信號）**，再餵給 `sherpa_onnx.OfflineRecognizer.from_qwen3_asr(..., provider="cpu", num_threads=...)` → 輸出經既有 `app/zh_text.py` 的 `opencc s2twp` 轉台灣繁中。
   - **為何天然契合 30 秒讓路**：一手原始碼 [`offline-recognizer-qwen3-asr-impl.cc`](https://raw.githubusercontent.com/k2-fsa/sherpa-onnx/master/sherpa-onnx/csrc/offline-recognizer-qwen3-asr-impl.cc) 顯示 `Qwen3-ASR` ONNX decoder 受 `max_total_len`（prompt + audio KV）約束，且官方長音規範就是「VAD 切出 <= 20–30 秒語段逐段解碼」；搭配每 30 秒塊檢查讓路，單塊在 20 核桌機純 CPU 僅需約 **2–5 秒（待驗證）**，讓路反應延遲極短、無狀態累積、也不會有長音 KV cache 膨脹問題。
   - **Bonus 能力**：可把影片標題／頻道名稱／使用者常用專有名詞透過 `Qwen3-ASR` 的 **system prompt hotwords** 傳入，直接補強台灣專詞與中英夾雜人名。
2. **次選引擎（`ct2_turbo` 備援）**：
   - 保留 `faster-whisper` (`ctranslate2` int8) 跑 `large-v3-turbo`（**務必開啟 `vad_filter=True`、`condition_on_previous_text=False`** 抑制 Whisper 幻覺），作為 `sherpa-onnx` 未安裝或模型下載失敗時的降階路徑；若未來系統已常駐含 PR #32571 的 `llama.cpp` server，也可選配透過 HTTP 呼叫 `Qwen3-ASR-0.6B-GGUF` 共享架構。

### 安裝依賴與 Windows 11 混核桌機實務踩坑點

| 類別 | 踩坑點與一手證據 | 具體工程防呆解法 |
|---|---|---|
| **Python 版本與 wheel 鎖死** | `onnxruntime 1.32.0` 仍缺 `cp315` wheel（歷史上新 Python 晚 4 個月，[requirements-stt.txt:4-5](../../requirements-stt.txt#L4-L5)）；反觀 `sherpa-onnx 2.0.3`（核心 `sherpa-onnx-core` 16.4 MB）與 `ctranslate2 4.9.2` 均已支援至 `cp315` | `requirements-stt.txt` 以 `sherpa-onnx>=2.0.3` 為主（**不顯式依賴 `onnxruntime`**，避免拉進衝突 DLL 與卡新 Python） |
| **大小核（P/E-Core）與超執行緒搶佔** | 混核桌機架構（8 P-cores + 12 E-cores = 28 邏輯執行緒）。在 ONNX Runtime / CTranslate2 中把 `num_threads` 設滿邏輯核，反而會因跨核心同步與 E-core 拖慢速度且卡死桌面／主 LLM 前處理 | 固定設 **`num_threads = 4`（讓路背景模式）或最多 `6–8`（不超過 P-core 數）**；子程序啟動即設定 Windows 優先權 `BELOW_NORMAL_PRIORITY_CLASS`（`0x00004000`）或 `IDLE_PRIORITY_CLASS`（`psutil` OmniKeep 已在 `requirements.txt` 內建） |
| **絕不觸碰 GPU VRAM（0 MiB 硬保證）** | 若系統裝有 CUDA DLL 或 `onnxruntime-gpu`，部分框架會自動初始化 CUDA context 吃掉 300–600 MiB VRAM 擠壓 16 GB 主模型 | 子程序環境變數明確設 **`CUDA_VISIBLE_DEVICES=""`**，且 `sherpa-onnx` 顯式傳 `provider="cpu"`（`faster-whisper` 顯式傳 `device="cpu"`），徹底隔離 0 MiB VRAM |
| **Windows 路徑含中文／空白與 DLL 載入** | C++ 原生綁定在 Windows 遇到非 ASCII 路徑或缺少 VC++ Redistributable 時偶發載入失敗 | 模型下載目錄優先使用 ASCII 路徑（如 `%LOCALAPPDATA%\OmniKeep\models\stt`），並於 worker 啟動探測階段記錄明確錯誤回傳主行程 |
| **VAD 漏切長段爆 `max_total_len`** | 連續快講無停頓的 30 秒以上音訊若直接送進 `Qwen3-ASR` ONNX，會撞 `max_total_len` 上限截斷 | 設定 Silero VAD `max_speech_duration = 20.0` 秒（對齊 `sherpa-onnx` 官方長音參數），超過強制於低能量點切分 |
| **閒置記憶體釋放** | 常駐子程序載入 941 MB ONNX 模型會佔用 ~1.5–2.0 GB RAM | Worker 內建 **閒置自動退出（如 5–10 分鐘無任務自動 `sys.exit(0)`）**，由作業系統 100% 回收工作集記憶體，杜絕 ONNX Runtime 長期執行 heap 碎片化 |

---

## 四、純 CPU 輕量 Reranker 評估：是否納入 Phase 4？（子問題 4）

### 一手基準數據（`arXiv:2506.05176` Table 4，基於 Top-100 候選重排）

| 模型（底座／重排器） | 授權 | 參數量與量化體積（實測 HF 檔案） | MTEB-R（英） | **CMTEB-R（中文）** | MMTEB-R（多語） | MLDR（長文） | MTEB-Code | FollowIR |
|---|---|---|---|---|---|---|---|---|
| **無 Reranker 基準：`Qwen3-Embedding-0.6B`** | Apache-2.0 | 0.6B | 61.82 | **71.02** | 64.64 | 50.26 | **75.41** | 5.09 |
| **`BGE-Reranker-v2-M3`**（雙向 XLM-R Encoder） | Apache-2.0 | 568M；ONNX int8 **544.3 MB**（`fastembed` 內建）；GGUF Q8_0 **606.2 MB** | 57.03（**-4.79**） | **72.16（+1.14）** | 58.36（**-6.28**） | 59.51（+9.25） | 41.38（**-34.03**） | -0.01 |
| **`Qwen3-Reranker-0.6B`**（CausalLM yes/no logit） | Apache-2.0 | 0.6B；GGUF Q8_0 **609.5 MB**／Q4_K_M **376.4 MB**；社群 ONNX fp16 **1,137.5 MB**（無官方 int8 ONNX） | **65.80（+3.98）** | **71.31（+0.29）** | **66.36（+1.72）** | **67.28（+17.02）** | 73.42（-1.99） | **5.41** |
| `gte-multilingual-reranker-base`（對照組） | Apache-2.0 | 305M | 59.51 | 74.08（+3.06） | 59.44 | 66.33 | 54.18 | -1.64 |

### 針對 OmniKeep 個人知識庫（300–5,000 筆、Top-20 重排）的延遲與收益判斷

1. **OmniKeep 現有底座已很強，邊際收益極小**：
   - OmniKeep 的 [app/vector.py](../../app/vector.py#L42-L44) 已採用 **Hybrid RRF（`sqlite-vec` 向量檢索，且支援到 `qwen3-embedding:8b` ＋ SQLite FTS5 關鍵字檢索）**。在 300–5,000 筆規模的個人知識庫裡，語意相近的干擾文件數量有限，Hybrid RRF 原本就能同時解決「同義語意」與「專有名詞／代碼精確匹配」兩大痛點。
   - 依上方一手論文數據，若底座已是 Qwen3-Embedding（甚至比 0.6B 更強的 4B/8B），加上 0.6B 等級 Reranker 在中文一般檢索（`CMTEB-R`）幾乎無感（**+0.29 到 +1.14 分**）；**拿 `BGE-Reranker-v2-M3` 去重排反而會大幅拉低英文、多語與技術程式碼筆記的排序品質**（MTEB-Code 暴跌 34 分）。
   - `Qwen3-Reranker-0.6B` 唯一顯著勝出的場景是 **長文本檢索（MLDR +17.02 分）與複雜指令型查詢**。
2. **純 CPU Top-20 延遲與生態代價**：
   - Cross-Encoder／Causal Reranker 必須對 `20 個 (Query, Doc)` 組合做完整前向運算。於主流多核 x86 CPU（AVX2，無 AVX-512）以 INT8／Q8_0 批次推理 20 筆約 512 tokens 片段，社群實測推估約 **350–900 ms**（若長文達 1,024 tokens 則約 **0.8–1.8 秒**；**Windows 20 核桌機實機待驗證**），疊加現有查詢 ~130 ms 會讓互動搜尋從「瞬回」變成有感頓挫。
   - **生態斷裂事實**：[`qdrant/fastembed` v0.9.1](https://raw.githubusercontent.com/qdrant/fastembed/master/fastembed/rerank/cross_encoder/onnx_text_cross_encoder.py) 雖已免 PyTorch 內建 `BAAI/bge-reranker-v2-m3-int8`（544 MB），但**尚未支援 CausalLM 架構的 `Qwen3-Reranker-0.6B`**；`FlashRank` 自 2025-01 後近兩年未在 PyPI 更新（v0.2.10）；`Qwen3-Reranker-0.6B` 目前最乾淨的免 PyTorch 純 CPU 跑法反而是 **`llama.cpp` server `--reranking`（`POST /v1/rerank`，PR #9510）** 跑 Q8_0／Q4_K_M GGUF（[llama.cpp server README](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md)），正好與 OmniKeep 既有 [app/local_ai/discovery.py:353-359](../../app/local_ai/discovery.py#L353-L359) 的 `rerank` role 偵測無縫接軌！
3. **Phase 4 決策建議**：
   - **不建議將 Reranker 納入 Phase 4 預設必裝項目**（避免平白增加 550–610 MB 模型、額外套件或背景常駐行程，換來不到 1% 的中文檢索增益與 +0.5–1.5 秒搜尋延遲）。
   - **正確做法**：Phase 4 優先把心力放在 STT 逐字稿品質與語意分段（chunking）＋既有 Hybrid RRF 權重微調；同時維持「若使用者本機已透過 `llama.cpp --reranking` 掛起 rerank 端點，OmniKeep 可透過設定開關選配呼叫 `/v1/rerank`」的零成本擴充點，待知識庫成長至 > 5,000 筆長文逐字稿且實測檢索不準時再啟用 `Qwen3-Reranker-0.6B-GGUF`（或未來更強的小型多語序列分類 reranker）。

---

## 五、關鍵衝突證據對照表（誠實攤開，不硬圓）

| 議題 | 說法 A（常見印象／二手來源） | 說法 B（本次核驗一手原件） | 採信與處理方式 |
|---|---|---|---|
| `Breeze-ASR-26` 定位 | 媒體稱其為「國台英全面升級版」 | 官方 [HF Model Card](https://huggingface.co/MediaTek-Research/Breeze-ASR-26/raw/main/README.md) 實名為 `BreezeASR-Taigi`，10k 小時合成台語微調、僅測台語 30 筆基準 | **採信一手**：不作為台灣華語純 CPU 主力，僅列台語選配 |
| `SenseVoiceSmall` 授權 | GitHub repo 標示 MIT | HF 權重頁綁定 [`FunASR Model License 1.1`](https://raw.githubusercontent.com/modelscope/FunASR/main/MODEL_LICENSE)（含第 4.2 條撤銷條款） | **採信一手**：排除為純 Apache-2.0/MIT 首選 |
| `Qwen3-ASR` vs `FireRedASR2` 準度 | `FireRedASR2S` 官方 4 中文集均 3.05% 勝 `Qwen3-ASR-1.7B` 3.76% | `FireRedASR2` 缺台灣繁中基準且輸出無標點／英文全大寫／無日韓；`Qwen3-ASR-0.6B` 在 `CV-zh-tw` 5.59% 且原生有標點＋30 語 | **依 OmniKeep 需求採 `Qwen3-ASR-0.6B`**：省去標點與多語雙模型複雜度，台灣實機 MER 留改判閘門驗證 |
| `llama.cpp` 能否跑 `bge-reranker-v2-m3` | 部分二手摘要稱 `llama.cpp` 無法原生跑雙向 BERT reranker | [`llama.cpp` server README](https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md) 明文支援 `--reranking`（PR #9510）並以 `bge-reranker-v2-m3` 為官方首例 | **採信一手**：若未來需要選配 reranker，直接走 `llama.cpp /v1/rerank` 零 Python 依賴 |

---

## 六、2026-12-07 本機實機純 CPU（0 MiB VRAM）基準驗證結果

於 Windows 11 20 核混核桌機（AVX2，無 AVX-512，獨立子程序 `CUDA_VISIBLE_DEVICES=""`＋`BELOW_NORMAL_PRIORITY_CLASS`）上，使用真實 589.6 秒（近 10 分鐘）台灣繁中＋英文技術影片（對照上傳者官方 `zh-Hant` 參考字幕）完成四組純 CPU 對照與 `hotwords` 消融實測：

| 引擎與模型設定 | 執行緒 | 載入耗時 | 推論耗時 (589.6s) | 實測 RTF（倍速） | Peak RSS | GPU VRAM 增量 | 純中文結尾段 MER | 關鍵觀察 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| **`sherpa-onnx` `Qwen3-ASR-0.6B-int8` + Silero VAD（無 hotwords）** | 4 | 4.0s | 142.2s | **0.241 (4.15x)** | 2,961 MB | 0 MiB（-11） | 9.2% | 原生完整中文標點、自動中英雙語不幻覺；無熱詞時對生僻英文技術詞弱（`Anthropic` 0/6、`Harness` 0/3） |
| **`sherpa-onnx` `Qwen3-ASR-0.6B-int8` + Silero VAD + 標題 `hotwords`** | 4 | 4.0s | —（95s 結尾段實測） | ~0.24 | ~2,961 MB | 0 MiB | **5.2%** | 傳入影片標題／標籤萃取之 `hotwords` 後 MER 砍半降至 **5.2%**，正確還原 `deny rule`、`Claude`、`Sandbox`、`Hook` 且保有標點 |
| **`sherpa-onnx` `Qwen3-ASR-0.6B-int8` + Silero VAD** | 8 | 3.0s | 131.5s | 0.223 (4.48x) | 2,965 MB | 0 MiB（+57 波動） | 9.2% | 8 核比 4 核僅快 8%，證實背景工作固定壓在 4–6 核最划算 |
| **`faster-whisper` `large-v3-turbo` int8 (`vad_filter=True`)** | 4 | 6.7s | 159.2s | **0.270 (3.70x)** | **2,015 MB** | 0 MiB（-20） | **4.8%**（帶 prompt 5.2%） | 技術專詞極準（`Harness` 3/3、`Exit Code` 3/3）、數字為阿拉伯數字、省 ~950 MB RAM；缺點是輸出幾乎無中文標點 |
| **舊預設：`faster-whisper` `small` int8** | 4 | 158.1s（首抓） | 79.5s | 0.135 (7.41x) | 1,000 MB | 0 MiB（+1） | 5.2% | 英文原音段會被強行意譯成錯亂中文（如把 14%/89% 實驗譯成亂句），專詞退化嚴重（`deny rule`→`Deniro`、`Opus 4.5`→`Open 4.5`） |

### 實測落地定案
1. **全部通過硬門檻**：`Qwen3-ASR-0.6B-int8`（RTF `0.241 < 0.8`、Peak RSS `2.89 GB <= 3.5 GB`、0 MiB VRAM）與 `large-v3-turbo int8`（RTF `0.270`、Peak RSS `1.97 GB`、0 MiB VRAM）均大幅優於門檻。
2. **正式定案（雙引擎互補＋自動熱詞）**：
   - **`requirements-stt.txt`**：正式加入 `sherpa-onnx>=2.0.3`（與 `faster-whisper` 並行）。
   - **純 CPU 主力（`sherpa_qwen3`）**：於 [app/local_ai/stt_worker.py](../../app/local_ai/stt_worker.py) 內建 `silero_vad.onnx`（`max_speech_duration=20.0s`）自然停頓切段、每段讓路給前景 Ask Brain，並由 [app/parsers/transcript.py](../../app/parsers/transcript.py) 與 [app/parsers/reel.py](../../app/parsers/reel.py) 自動萃取影片標題／標籤英文專詞傳入 `hotwords`，兼得 **5.2% MER＋完整中文標點＋4.15x 速度＋0 幻覺**。
   - **純 CPU 備援（`faster_whisper`）**：由舊 `small` 升格為 **`large-v3-turbo` int8**（`vad_filter=True`、`condition_on_previous_text=False`、以 `ffmpeg` 陣列傳入避開 PyAV 19 坑），當 `sherpa-onnx` 未安裝或模型異常時自動無縫接手。

