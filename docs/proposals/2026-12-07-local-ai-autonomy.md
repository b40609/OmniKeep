# OmniKeep 雲地三維智慧路由與零維護本機 AI 自治執行期（v3.2 放行定案規格）

- 日期：2026-12-07（v3.2：Stage 2 第 3/3 輪跨家覆審裁決 `PASS_WITH_CONDITIONS` 放行，已完整寫入必要條件 K1–K3、實作驗收條件 K4–K8 與次要補強）
- 狀態：**已核准放行並完成 Phase 1–3 實作與三輪跨家程式碼審查放行（`PASS_WITH_CONDITIONS` → K1–K8 落地；程式碼審查 `PASS_WITH_MINOR`）**
- 前置實證報告：[2026-12-07-local-vs-cloud-l2-saturation-research.md](../reports/2026-12-07-local-vs-cloud-l2-saturation-research.md)
- Stage 1 零錨定設計：見本機跨家盲審暫存檔（`blind-stage1-omnikeep-local-ai.md`）
- Stage 2 審查紀錄：第 1 輪 [Stage 2 第 1 輪](t3-thread://v2/0847f0dd-f941-4d6a-8b23-fda04fe00a52/mcp:launch:1431a36a8660a24fd21e8dda427a485604d6dfa47395360aaccac7b636ed0e8c)、第 2 輪 [Stage 2 第 2 輪](t3-thread://v2/0847f0dd-f941-4d6a-8b23-fda04fe00a52/mcp:launch:1566c4ebb4d28668c249ae49250528e6e4d0c7b11b2a6c9ac9613a141e0c0e04)、第 3 輪 [Stage 2 第 3 輪最終 diff 核驗：OmniKeep v3.1 放行確認](t3-thread://v2/0847f0dd-f941-4d6a-8b23-fda04fe00a52/mcp:launch:88d9e9b22e544a0f7a2fdffccc1a7f9aca6cd7f8c6f58cb73c369b7a316f8b37)

---

## 答案卡

- **結論**：在不修改任何既有 SQLite 資料表 schema 的前提下，於既有業務層與 HTTP/SDK 呼叫之間插入薄自治執行期 **`app/local_ai/`**（R3 升級版），達成：
  1. **預設私密（Default-Private）之雲地三維車道路由**：一切內容預設 `PRIVATE` 硬鎖本機；僅完整通過 7 項嚴格公開證明（含每跳 peer IP `is_global` 排除 Tailscale `100.64.0.0/10`、PSL ICANN 規則、fragment/path token 檢查、完整 query key 資料表、Ask Brain 多輪歷史污染防護）與酬載白名單剝離之公開高難度內容，才可進入精銳免費雲端（`tier=frontier`）；遇 429／20% 水位立即退回本機並重規劃為可切分單元，絕不誤落入慢速次級免費模型（`tier=standard`）。
  2. **跨進程安全之單槽閘門與防活鎖排程（R3、R4）**：核查全 repo 確認存在多進程入口（`run.py` 主服 ＋ `mcp_server.py` STDIO ＋ `run_bot.py` ＋ `run_gateway.py`），故 `SlotGate` 租約列（`slot_leases`）、`fg_active` 租約與 `quota_ledger` 全數置於 `runtime_cache.sqlite` 以 `BEGIN IMMEDIATE`（心跳 5s、TTL 15s）跨進程同步；P1 與 P2 皆受 15 秒單元預算約束，超支時以已收串流更新 EWMA，同一單元超支 2 次自動升標 `heavy` 改走「10 分鐘無 P0 且無前景意圖」閒置窗（硬上限 180 秒，仍失敗才扣 `attempts`），徹底消除活鎖。
  3. **租客優先雙資源仲裁（VRAM ＋ CPU／RAM 頻寬）與零污染向後相容**：持久決定寫入既有 `ai_meta` 表（全 repo 0 處整表清除 `ai_meta`），每個墓碑獨立鍵 `local_ai.tomb.<hash>` 杜絕併發與 rowid 重用；舊路徑保留於 `OMNIKEEP_LOCAL_AI=off`（與 `OMNIKEEP_LOCAL_AI=shadow` 影子模式）後方至 Phase 3 驗收通過。
- **2026-12-07 實機驗證更新與邊界（C1、C4）**：
  1. **H1 休眠計時（綁定 `b13007`，`build_info` 變更自動重驗）**：單端點隔離實測證實 `/health`、`/props`、`/v1/models` 不重設休眠也不喚醒；唯獨 `/slots` 會重設休眠計時。鎖定呼叫順序：**拿權杖 → 領任務 → 讀 1s 內 `/props` 確認未休眠 → 查一次 `/slots` → 送出**；`EXTERNAL_BUSY` 僅在下一次欲送工作前檢查（退避 30s→5m 禁輪詢）；`/slots` 回 501 時改用首字時間異常推定；Ollama `/api/ps` 是否刷新 `keep_alive` 標【待驗證】。
  2. **Ollama `num_gpu=0`（C1 誠實口徑）**：本機短查詢實測已驗證 **穩態 `size_vram=0`、顯存增量 `0 MiB`、熱查詢 `0.265 秒`**；**主模型喚醒狀態下 1,000 筆峰值增量 <= 256 MiB 與連續 100 次呼叫重載 <= 1 次，列為 Phase 3 強制驗收紅線**，未過即切換自有 CPU-only 子程序。

---

## 一、現行程式碼一手核對證據（R4 進程拓撲 ＋ C3 `ai_meta` 完整性）

1. **R4 全部會呼叫 LLM / Embedding / STT 的進程入口（`file:line` 實查）**：
   - 主 Web/Worker 服務：[run.py:20](../../run.py#L20)（`uvicorn.run("app.main:app")`），涵蓋 [app/main.py:92-109](../../app/main.py#L92-L109)（`task_worker`、`radar_scheduler`、`refetch_loop`、`backfill_loop`、Telegram polling、`/mcp`）、[app/brain.py:195](../../app/brain.py#L195)、[app/pipeline.py:1342](../../app/pipeline.py#L1342)、[app/parsers/reel.py:156](../../app/parsers/reel.py#L156)、[app/radar/digest.py:10](../../app/radar/digest.py#L10)、[app/radar/dreampass.py:29](../../app/radar/dreampass.py#L29)、[app/radar/relevance.py:33](../../app/radar/relevance.py#L33)、[app/radar/scanner.py:57](../../app/radar/scanner.py#L57)。
   - 獨立 STDIO MCP 伺服器：[mcp_server.py:11](../../mcp_server.py#L11) → [app/mcp_server.py:695](../../app/mcp_server.py#L695)（直接呼叫 `get_provider("brain")` 與 `run_pipeline`）。
   - 獨立 Telegram Bot 入口：[run_bot.py:10](../../run_bot.py#L10) → [app/bot/telegram_bot.py:1647](../../app/bot/telegram_bot.py#L1647)。
   - 獨立 LLM Gateway 入口：[run_gateway.py:51](../../run_gateway.py#L51)。
   - **結論（R4 拍板）**：存在多進程併發呼叫可能，因此 `SlotGate` 權杖列（`slot_leases`）、`fg_active` 租約表與 `quota_ledger` **全部實作於 `runtime_cache.sqlite` 以 `BEGIN IMMEDIATE`、心跳 5 秒、TTL 15 秒跨進程同步**；判定 `EXTERNAL_BUSY` 前必先扣除兄弟進程（同資料庫活躍租約）之在途請求數。
2. **C3 `ai_meta` 零整表清除證據**：全 repo grep `ai_meta` 僅於 [app/database.py:471](../../app/database.py#L471) 建表、[app/ai_connections.py:509](../../app/ai_connections.py#L509) 與 [app/ai_connections.py:519](../../app/ai_connections.py#L519) 精準刪除 `model_switch:<id>`，**0 處整表清除 `ai_meta`**。
3. **`ai_connections` / `ingest_tasks` / `pipeline.py` 實查**：`ai_connections` 無 `CHECK` 約束且主鍵含 `AUTOINCREMENT`；手動收藏走持久化 `ingest_tasks` + `FileLock`（[app/queue/worker.py:111](../../app/queue/worker.py#L111)）；[app/pipeline.py:632-637](../../app/pipeline.py#L632-L637)、[971-996](../../app/pipeline.py#L971-L996) 證實原本會送入 `<user_note>` 與 `interest_profile_block()`。

---

## 二、五大子系統精確契約（R1–R4、C1–C4 與 §4 全補齊）

### 子系統 1：零副作用發現、受管子程序過濾與模型層級本機性（B2、B3）
- 候選來源僅為：既有連線、環境變數、固定常見埠、使用者自訂埠（程序表不作候選來源，僅作 PID-to-Port 對應與排除 `managed_runner`）。
- 執行檔路徑含 `Ollama\lib\ollama\*`、`ollama\runners\*`、`.lmstudio\*`、`llama-swap\*` 或父鏈含 `ollama`、`llama-swap`、`LM Studio` 者一律判 `managed_runner`（非候選、非租客、不寫墓碑，顯存歸管理者 `/api/ps` `size_vram`）。租客定義為 `brain`/`analysis`/`radar` 槽綁定之本機 `(endpoint, model_fp)`。
- **B2 / K1 模型層級 `locality(endpoint, model)` 完整補齊（依實際執行推論處判定，不只看端點位址）**：
  - `remote`（`cloud`）：端點非 loopback；Ollama 模型名含 `cloud`（`:cloud` / `-cloud` / `cloud` 標記，對應 Ollama 官方本地 API 代跑雲端模型行為 `docs.ollama.com/cloud`）；`/api/show` 帶遠端欄位（`remote_host` / `remote_model` 等，確切欄位名稱以實機為準並標註待持續核對）；或 `llama-swap` 該模型上游不是 loopback 或 RFC1918 私網位址（`llama-swap` 必逐模型判斷）。
  - `unknown`（視同 `cloud`，嚴禁進入私密車道）：無法取得模型本機性元數據（欄位缺漏）、判斷不出來、或代理拓撲不明（`generic` / `remote_proxy`）。
  - `local`：loopback 已知本機引擎且明確通過全部非遠端檢查。私密車道僅收 `local` 且高信心。

### 子系統 2：能力帳本、先分類再 400 因果自癒與舊路徑隔離（B6、B7）
- 400/422 必先分類：`CONTEXT_OVERFLOW` 走裁切（0 負面事實）；`AUTH_REQUIRED`（含 Gemini `API_KEY_INVALID` / `api key not valid`）暫停車道（0 負面事實）；`CAPABILITY_MISSING` 只記模態；僅明確 `PARAM_REJECTED` 且錯誤點名本次實送選填參數名時自癒（`MAX_HEAL=2`），且必於修改／剝離後重送**成功**才寫入帳本（TTL 14 天，最精簡請求仍敗寫 0 筆）。
- **影子模式與總開關（B6 / R2）**：支援 `OMNIKEEP_LOCAL_AI=off`（100% 退回舊路徑）與 `OMNIKEEP_LOCAL_AI=shadow`（計算 LAR 路由／閘門決策並寫入事件日誌，實際仍走舊執行路徑供回歸比對）；舊 `app/brain.py` Ollama 路徑保留於旗標後直到 Phase 3 驗收通過。

### 子系統 3：預設私密分類器（R1＋K4–K6）、隱私地板×模式矩陣（R2＋K2）、精銳門檻（K3）與配額帳本（§2.1–2.3）
1. **R2 / K2（隱私地板 × 模式 × 有無本機模型對照表）**：
   - 隱私地板覆蓋：Ask Brain 全部請求、所有上傳檔／截圖／`snippet` 隨手筆記、以及所有帶非空 `user_note` 之收藏分析，一律硬鎖 `locality == "local"` 且不送出 `user_note`／`interest_profile_block()`。
   - **地板 × 模式對照（K2）**：

| `OMNIKEEP_LOCAL_AI` 模式 | 有可用本機模型（`locality == "local"`） | 無可用本機模型 | 備註 |
|---|---|---|---|
| `on`（預設） | 強制套用隱私地板；私密走本機，公開高難度走精銳雲端 | 私密與 Ask Brain **回明確「需要本機模型」訊息，絕不靜默退回雲端**；公開項目可走雲端 | 預設安全態 |
| `shadow`（影子對比） | **強制套用隱私地板**（鎖本機防外洩）；公開路徑記錄 LAR 決策並走舊路徑 | **強制套用隱私地板**（回明確「需要本機模型」訊息，不送雲端）；公開路徑走舊路徑 | 評估期零洩漏 |
| `off`（緊急回退） | 完全走舊路徑（**不受隱私地板保護**） | 完全走舊路徑（**不受隱私地板保護**） | 僅供緊急回退，**嚴禁作預設** |

2. **R1 / K4 / K5 / K6（完整公開證明 `classify_privacy() -> PrivacyDecision(PRIVATE | PUBLIC_ELIGIBLE, reason_code)`）**：
   - **判定時機（K5）**：公開判定必於任何第三方抓取、轉錄或 reader 服務拿到網址**之前**完成；舊資料沒有公開／私密標籤時一律視為 `PRIVATE`（K6）；每次判 `PRIVATE` 皆記錄具體 `reason_code` 供後續調參。
   - 例外、缺欄位、解析失敗一律 `PRIVATE`。必須**全部**滿足：
     1. 網址無 `userinfo`（`user:pass@`），且套用於**每一跳轉址網址與最終網址（K4）**。
     2. **嚴格公網網域與每跳 peer IP / DNS `is_global`（R1＋K4＋K5）**：
        - **每一跳**網域皆須命中 PSL **ICANN 段**明列規則（禁止 `*` 預設萬用接受未知 TLD），明確禁止單段主機名與 `.local`、`.lan`、`.internal`、`.home.arpa`、`.corp`、`.localhost`、`.ts.net` 等內網／私網後綴。
        - **每一跳（含 301/302 轉址）**實際連線之 peer IP 先解包 IPv4-mapped IPv6（`::ffff:0:0/96`）、**NAT64（`64:ff9b::/96`）與 6to4（`2002::/16`）**，再驗證 `ipaddress.ip_address(ip).is_global is True`（明確攔截 RFC1918、loopback、link-local、CGNAT/Tailscale `100.64.0.0/10`、ULA `fc00::/7`）。
        - 走 proxy 或使用 yt-dlp／瀏覽器等無法取得 peer IP 的抓取工具時（K5），先於本機執行 DNS 解析，要求**所有 A/AAAA 紀錄皆為 `is_global`**（解析不到即判 `PRIVATE`）。
     3. **Query（鍵＋值）、Fragment 與 Path 存取權杖攔截（R1＋K4）**：
        - **每一跳**皆檢查 Query 鍵（資料檔清單不分大小寫子字串比對：`token`、`key`、`sig`、`signature`、`auth`、`session`、`sid`、`code`、`secret`、`pass`、`pwd`、`passcode`、`password`、`jwt`、`access_token`、`id_token`、`otp`、`state`、`x-amz-`、`x-goog-`）與 **Query 的值**高熵掃描（如 `?t=<high_entropy>`）；命中任一即判 `PRIVATE`。
        - 正規化移除 `#fragment` 前，先掃描**每一跳**之 fragment、path 區段與 query 值：凡含長度 >= 32 之連續十六進位字串，或長度 >= 22 且同時包含大寫、小寫與數字之 base64url 區段，整條判 `PRIVATE`。
     4. **每一跳**主機皆不在分享連結型資料表內（`docs.google.com`、`drive.google.com`、`dropbox.com`、`*.sharepoint.com`、`1drv.ms`、`box.com`、`figma.com`、`notion.so`、`onedrive.live.com` 等）。
     5. 內容係匿名 2xx 抓取（不帶 cookie、不帶 Authorization）；YouTube 嚴格以 yt-dlp `availability == "public"` 為準（`unlisted`、`members_only`、`private` 或缺失皆判 `PRIVATE`，K5）。
     6. 非上傳檔、截圖、或 `snippet` / 個人文字。
     7. `PRIVATE` 不可逆（僅使用者明示操作可改）。
   - **Ask Brain 多輪歷史污染防護與跨進程持久化（R1＋K6）**：整段對話只要**任一先前輪次**（或任一當前 RAG 片段）屬於 `PRIVATE` 或含 `user_note`，該 `session_id` 寫入共用 `runtime_cache.sqlite` 之 `session_taints` 表標記 `tainted = 1`（跨進程且重啟不清空），永久鎖定本機；Telegram 依 `chat_id` 與「顯式 `/new` 重置或逾 30 分鐘新對話界線」切分 `session_id`；且 Ask Brain 上雲預設關閉（`brain_cloud_allowed = False`）。
   - **酬載白名單**：上雲僅送正規化公開網址（去追蹤參數與 fragment）、匿名內容、公開標題／作者／日期；永不送 `user_note`、Telegram 說明、`chat_id`、其他項目、`interest_profile_block()`。
3. **決定性精銳門檻表（K3＋§2.1–2.2）與雲端分級**：
   - **精銳車道決定性門檻表**（每列皆必同時滿足 **`R1 = PUBLIC_ELIGIBLE` 且無 `user_note`**；未達門檻或非公開皆走日常吞吐車道／本機）：

| 類別 | 必備前置條件（K3） | 精銳門檻條件 | 備註 |
|---|---|---|---|
| 公開 YouTube 影片 | `R1 = PUBLIC_ELIGIBLE` 且無 `user_note` | `kind == "youtube"` 且 `availability == "public"` | 非 public 一律 `PRIVATE` |
| 公開網址 PDF | `R1 = PUBLIC_ELIGIBLE` 且無 `user_note` | **僅限公開網址來源**（非上傳檔），頁數 >= 5 且含圖頁數 >= 2 | 使用者上傳 PDF 依 R2 硬鎖本機 |
| 公開長技術文 | `R1 = PUBLIC_ELIGIBLE` 且無 `user_note` | 正文 >= 8,000 字元且含圖表／圖片 >= 2 張 | — |
| 跨篇複雜 Ask Brain | `R1 = PUBLIC_ELIGIBLE` 且無 `user_note` | 已顯式開啟 `brain_cloud_allowed`、`session_tainted == False`、且引用 >= 3 篇公開文獻 | 預設關閉 |

   - **雲端分級**：未列入版本化靜態 tier 表之模型**預設一律 `standard`**（如 `gemma-*`）；實測效能不達標時**僅能暫時降級 1 小時**（連續 5 次首字 EWMA > 本機估計 2 倍 → 暫降 `standard` 1 小時，到期恢復原分級；實測永不將 `standard` 升級為 `frontier`）。
   - 精銳車道固定候選：`[配額可用之 frontier] -> [本機 @auto]`；`standard` 雲端永不進精銳車道，僅在本機 `UNREACHABLE`/`BREAKER_OPEN` 且 P0/P1 且使用者允許時方啟用（套 `local_bias=1.5`）。
4. **配額帳本（§2.3 遺漏補齊）**：
   - 存 `runtime_cache.sqlite` `quota_ledger`（`BEGIN IMMEDIATE` 跨進程原子寫入），分組鍵 `(provider, project_tag, model)`；「當日」依供應商重置時區（Gemini 採 `America/Los_Angeles` 午夜，未知重置時區採滾動 24 小時）。
   - **送前預扣不退還**（僅在送出任何位元組前 TCP 連線拒接時退還），SDK 自動重試設 0。
   - **429 處理**：`PerDay` → 標當日用盡至供應商重置時點；`PerMinute` → 依 `retryDelay`（缺省 60s）冷卻；**本文無法解析 → 冷卻 60s，10 分鐘內連撞 3 次且無成功則視為當日用盡**。
   - 上限未知禁 P2 上雲；P2 須 `remaining > ceil(limit * 0.20)` 且觸發當日不恢復。

### 子系統 4：跨進程單槽閘門與防活鎖排程（R3、R4、C4、K6–K8）
- **R4 / K8 跨進程租約與過期防護**：
  - `runtime_cache.sqlite`（必須位於本機檔案系統；跨容器 bind mount 標【待驗證】）強制啟用 `PRAGMA journal_mode=WAL` 與 `PRAGMA busy_timeout=5000`。
  - 內建 `slot_leases(lane_key, lease_id, generation, pid, priority, acquired_at, heartbeat_at, expires_at)`、`fg_leases` 與 `p0_activity(lane_key, last_p0_at)`（持久化 `last_p0_at` 跨進程與重啟不清空，K6）。
  - 租約心跳執行於**獨立背景執行緒（`LeaseHeartbeater`）**，絕不與 asyncio event loop 或同步推論執行緒共用（K8）；每次送出推論前檢驗租約世代號（`generation` / `lease_id`）仍有效且未過期，過期即放棄當次送出。
  - 判斷 `EXTERNAL_BUSY` 前先扣除本庫所有未過期兄弟進程租約數。
- **R3 / K7 防活鎖與統一非 P0 單元預算**：
  1. 單元預算（硬上限 **15 秒**）同時約束 **所有非 P0 單元（P1 與 P2）**；被中止的單元若已輸出 token 則更新 decode EWMA，若 0 output token 則僅單獨更新 prefill EWMA 避免除零或拉低 decode 速率。
  2. 同一單元（以 `(task_id, unit_key)` 識別）累計超支 **2 次**即在 `runtime_cache.sqlite` 標記 `heavy=1`，並綁定當前 `model_fp` / `build_info`（任一變更自動清除 `heavy` 旗標，K7）。
  3. Phase 1 起內建輕量閒置窗執行器：`heavy` 單元僅於「**最近 10 分鐘無 P0 請求（查持久化 `last_p0_at`）、且無活躍前景意圖（`fg_leases` 空）**」時執行。
  4. `heavy` 單元遭 P0 搶占時**不扣 `attempts`**，改累計 `preempt_count`；達上限（預設 **3 次**）轉為需使用者處理狀態（`needs_user_action`），防止在閒置窗反覆跑 180 秒空轉（K7）；非搶占情況於閒置窗逾 **180 秒**仍失敗才扣 `attempts`。
- **C4 `/slots` 嚴格呼叫順序與休眠保護**：拿權杖 → 領任務 → 讀 1 秒內 `/props` 確認 `is_sleeping == False`（若為休眠則 **OmniKeep 不主動喚醒**，直接改走與 `EXTERNAL_BUSY` 相同的退避 30s→5m，避免動到 GPU 與 C1 衝突）→ 查一次 `/slots` → 送出；`/slots` 回 501 退用首字時間異常推定。

### 子系統 5：雙資源仲裁（VRAM＋CPU＋RAM 閘）、子程序 STT 與 Canary 校驗（B4、B10、B11、C1、C2）
- **C1 雙資源與 RAM 閘補齊**：
  1. 所有 Ollama 嵌入呼叫統一經由同一函式傳送固定 `options: {"num_gpu": 0, "num_thread": guest_threads}`，杜絕參數變動引發重載抖動。
  2. 批次嵌入僅於 `fg_active == False` 時送出，每批上限 2 秒。
  3. **RAM 閘**：可用系統 RAM >= 嵌入模型大小 + 2 GB 才送出（避免把 `mmap` 載入的主模型 MoE 專家擠出實體記憶體導致解碼崩跌）。
  4. `tenant_cpu_threads` 取不到時保守視為主模型吃滿全部實體核心（`guest_threads = 1`）。
  5. Phase 3 實機量測若在主模型喚醒態 1,000 筆嵌入峰值顯存增量 > 256 MiB 或 100 次呼叫重載 > 1 次，直接退回自有 CPU-only 嵌入子程序。
- **B11 Whisper 獨立子程序（`app/local_ai/stt_worker.py`）**：管線 JSON-line IPC 不開埠、隱藏 `CUDA_VISIBLE_DEVICES=""`、Windows `BELOW_NORMAL_PRIORITY_CLASS`、閒置 120s 自動結束、每 30s 音訊塊檢查跨進程 `fg_active` 讓路；後端介面抽象化，待同步進行中的 L1 STT 調研結果出爐後直接支援 `sherpa-onnx` / `Breeze-ASR-26` / `Qwen3-ASR` 熱插拔。
- **C2 Canary 既有 340+ 筆向量錨點判準**：
  1. 直接呼叫 [app/vector.py:179](../../app/vector.py#L179) `item_embedding_text()`、`clean_embedding_text()` 與 `_normalized()`，確保與既有索引完全同管線，並記錄 Ollama `digest` 與維度（1024）。
  2. 抽樣 8 筆既有 `item_embeddings` 重嵌比對：**8 筆中至少 7 筆 `cos >= 0.98`，且未達 `0.98` 之項目於全庫自我檢索必排第 1 名**；通過始立錨並寫入 3 句雙語 Canary 基準向量（`canaries.json`），否則凍結向量寫入並降級關鍵字搜尋。

---

## 三、`@auto` 具名寫表、C3 墓碑併發安全與 §3 升級遷移規則

1. 具名寫表：`card="custom"`, `kind="openai"`, 實際 loopback URL 與實際模型 ID, `origin=""`（絕不寫 `@auto`）。
2. **C3 墓碑防併發與防 rowid 重用**：
   - 每個墓碑以獨立鍵 `local_ai.tomb.<sha256前16碼>` 存於 `ai_meta`，讀改寫包在 `BEGIN IMMEDIATE` 交易中。
   - 受管列只要被刪除、停用，或被編輯至不再指向原端點，均寫入端點墓碑；移出槽位時同步寫綁定墓碑與 `local_ai.slot_owner.<slot> = "user"`；單純槽內改順序僅寫 `slot_owner.<slot> = "user"` 不寫墓碑。
   - 從備份還原資料庫後，應主動觸發一次受管連線重掃，以同步舊狀態墓碑。
3. **§3 舊版升級遷移規則**：首次升級若 `brain` 槽為空且本機 Ollama 確實存在 `qwen3:8b`（`locality == "local"`），建立鏡像舊行為之受管連線；永遠不自動把雲端連線排至 Ask Brain 前方。

---

## 四、各 Phase 實作與驗收紅線（含 R1–R4、C1–C4）

- **Phase 1**：基底（`OFF` + `shadow` + `OMNIKEEP_TESTING=1`）、R2 隱私地板、B2 模型層級本機性、B3 `managed_runner` 過濾、B7 先分類再 400 因果自癒、R3 防活鎖 15s 預算＋`heavy` 閒置窗（180s）、R4 跨進程 `slot_leases`/`fg_leases`、B9/C3 獨立鍵墓碑與升級遷移、B10/C2 既有向量 7/8 + Rank-1 Canary 錨點、舊 `brain.py` 保留於旗標後。
- **Phase 2**：R1 完整 7 條件公開分類器（`is_global` 擋 Tailscale `100.x`、PSL ICANN、fragment/path token、完整 query key 表、Ask Brain 多輪歷史污染防護）＋酬載白名單、精銳門檻與 `tier` 暫降 1 小時、§2.3 跨進程 `quota_ledger`、C4 `/slots` 呼叫順序與 501 退路、精銳退機 DAG。
- **Phase 3**：B4/C1 顯存分帳黏著＋固定 Ollama `{num_gpu:0, num_thread}`＋RAM 閘＋主模型喚醒態 1,000 筆峰值增量 <= 256 MiB / 100 次重載 <= 1 次實機驗收、B11 獨立 `BELOW_NORMAL` CPU-only `stt_worker`＋Ask Brain 解碼 >= 85% 實機驗收、Canary 停寫守門、`screen.py` 多模態關鍵影格。
- **Phase 4（零架構債）**：藍綠向量背景重建、新世代 CPU STT 熱插拔（依同步 L1 調研落地）、Whisper GPU S1/S2、完整前端診斷頁。

---

## 五、本機 `:8090` 解封實機 A/B 驗證結果（2026-12-07 已落地冠軍 `C4`）

- 10 組實機對照完整數據見上節摘要；冠軍 **`C4`**（`--load-mode mmap --lazy-mode on -t 8 -C 0x5555 --cpu-strict 1 -tb 16 -Crb 0-15 --cpu-strict-batch 1 --spec-draft-n-max 2`）已於 2026-12-07 正式寫入 `C:\tools\llama.cpp-b13007\start-qwen4-heretic.ps1`（並修正第 4 行誤殺 Ollama 之 bug）且驗證上線成功（`PID=43004`, `n_threads=8`, `PrivGB=15.01`, `VRAM=14,495 MiB`, `/health=ok`）。
