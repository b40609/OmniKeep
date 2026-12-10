# 技術架構審視提案（2026-12-09）

只寫，不改。每一項是：現況、問題、選項、代價、推薦。要你決定的列在最前面；推薦的做法都能用 `scripts/perf_gate.py` 或測試量出做了有沒有用。

## 要你決定的

| # | 題目 | 推薦 | 不做會怎樣 |
|---|---|---|---|
| 1 | 首屏程式碼拆小（慢速手機開頁還要約 2.7 秒） | 做：不在首屏的面板改成用到才載入 | 慢速手機開頁停在現在的速度 |
| 2 | 清單先顯示上次看到的，再更新 | 1 做完再決定；要先定「登出時清掉」「多久以前的不顯示」兩條規則 | 重新整理仍要等一次來回 |
| 3 | 46 個 `async def` 路由直接跑同步的 SQLite | 做：加一條測試擋新的，舊的分批改 | 任何一個慢查詢會讓所有請求一起等 |
| 4 | 20 條 API 在這個 repo 裡找不到呼叫者 | 先不刪；請你逐組說哪些還有人用 | 維護面積不變，對帳測試會一直列著它們 |
| 5 | 資料庫連線：向量搜尋也重用連線 | 先量再說；寫入維持各開各的 | 語意搜尋、問答、相關收藏每次多開連線（佔多少還沒量） |

## 現況（數字都可重查）

- 程式碼：產品碼約 56,200 行（`cloc`，量法在夜間衝刺作者報告「基線」）。
- API：PR #6 合併後 122 個 `/api` 路由（方法加路徑）。網頁版呼叫 96 個；6 個由安裝工具、LINE 或 agent 呼叫；20 個在 repo 內找不到呼叫者（`tests/test_api_contract.py` 的 `CALLED_FROM_ELSEWHERE` 與 `NO_CALLER_FOUND`）。
- 路由函式：PR #6 合併後 117 個，其中 107 個是 `async def`，46 個在函式內直接呼叫 `app/database.py` 定義的同步函式（AST 掃 `app/routers/*.py` 裡掛 `@router.get/post/put/patch/delete` 的函式；改前是 116、112、50）。首屏用到的已在 PR #6 改成一般函式或丟到工作執行緒。
- 資料庫：單一 SQLite（WAL）。PR #6 之後，畫面等的 8 個讀取函式（`app/database.py` 7 個、`app/eval/store.py` 1 個）走最多 3 條常開的唯讀連線；其他讀取、所有寫入、向量搜尋仍每次新開（每次約 30 ms 的 PRAGMA 與 schema 讀取，`docs/reports/2026-12-09-perceived-speed.md` 第 77 行）。
- 前端：Vue 3＋Pinia＋Vite。首屏 JS 7 個檔共 520.6 KiB（未壓縮；本文的大小都以 1024 位元組為 1 KiB，和 `scripts/perf_gate.py` 一致），其中主 bundle 325.2 KiB；`static/dist/assets/` 共 113 個 JS 檔。
- 速度（`docs/reports/2026-12-09-perceived-speed.md` 第 9、21、52 行）：第一次開頁到看到第一張卡，桌機 350–461 ms（三輪）、手機 WebKit 425 ms、慢速手機 2713 ms。慢速手機的時間主要在下載與執行首屏 JS（傳輸 261 KiB 在 1.6 Mbit/s 上約 1.3 秒，主執行緒長任務約 1.07 秒）。

## 1. 首屏程式碼

**問題**：慢速手機開頁只比改前快 1.1–1.3 倍，PR #6 改的都是等待，沒有動程式碼量。首頁一開就下載的 JS（PR #6 的建置，`static/dist/index.html` 列的 7 個檔）：主 bundle `index-*.js` 325.2 KiB、`x-*.js` 125.8 KiB、另外 5 個小檔共 69.6 KiB。設定頁、雷達對話框、閱讀器已經各自拆出，打開才載入；圖示已經只帶用到的（首屏的 lucide 圖示合計約 15 KiB）。主 bundle 與 `x-*.js` 各含哪些模組、哪些首屏用不到，還沒逐項分析。

**選項**：
- A. 其餘不在首屏的面板改成 `defineAsyncComponent`，打開時才載入（設定頁、雷達對話框、閱讀器已經這樣做）。
- B. 用建置的模組大小報告看主 bundle 與 `x-*.js` 各含哪些依賴，首屏用不到的改成用到才載入。
- C. 伺服器端渲染：要換整個前端架構，不值得。

**代價**：A、B 是逐個面板改，每個面板第一次打開會多一次下載（桌機約 20–50 ms，慢速手機約 200–400 ms）。風險是元件之間有隱性的共用狀態，拆開後初始化順序變了。

**推薦**：A 加 B。先用建置報告找出主 bundle 前 10 大的模組，逐個拆，每拆一個跑一次 `perf_gate`。目標：首屏 JS 從 520.6 KiB 降到 350 KiB 以下，然後把 `frontend/perf-budget.json` 的 `cold_js_decoded_kb` 跟著調低鎖住。

## 2. 清單先顯示上次的

**問題**：重新整理時，畫面要等 JS 載完、再等清單請求回來才有卡片（重新整理到第一張卡：桌機 177 ms、慢速手機 1165 ms，`docs/reports/2026-12-09-perceived-speed.md` 第 10 行）。

**選項**：
- A. 清單第一頁存在瀏覽器（IndexedDB），開頁先顯示，背景更新後替換。
- B. 在 `index.html` 裡直接發清單請求，省掉等 JS 載完的時間。
- C. 不做。

**代價**：A 會在裝置上留一份收藏清單（要在登出時清掉）；背景更新完，封存或刪掉的卡會「閃一下才消失」；兩份資料要對帳。B 要在 HTML 裡複製一段登入與請求邏輯，金鑰要在 JS 之前讀得到。

**推薦**：1 做完再決定。做 A 之前要你先定兩條規則：登出時清掉；超過多久的快取不顯示（建議 24 小時）。B 省的時間在桌機上不明顯，暫不做。

## 3. `async def` 端點裡的同步資料庫呼叫

**問題**：FastAPI 在事件迴圈上直接跑 `async def` 的內容。裡面呼叫同步的 SQLite 時，整個服務在那段時間不回應任何請求。PR #6 找到的第一個瓶頸就是這種端點：主畫面在等 `/api/session/status`，它在事件迴圈上做阻塞的 socket 連線（`docs/reports/2026-12-09-perceived-speed.md` 第 76 行）。還有 46 個路由函式直接呼叫同步的資料庫函式。

**選項**：
- A. 加一條測試：`app/routers/` 裡的 `async def` 路由不准直接呼叫 `app.database` 的函式（要嘛改成一般 `def`，要嘛用 `asyncio.to_thread`）。現有的 46 個列成允許清單，只能變少。
- B. 一次全改。
- C. 不管。

**代價**：A 的測試是 AST 掃描，幾十行；改一個端點的風險是端點裡如果有 `await`（呼叫外部服務）就不能直接改成 `def`，要拆。B 一次動 46 個路由，審查面太大。

**推薦**：A，然後每次動到那個檔案時順手改掉幾個。這也是 AGENTS.md「async 函式內禁止阻塞」那條文字規則改成機器檢查的做法。

## 4. 沒有呼叫者的 API

**問題**：20 條路由在 repo 內找不到呼叫者（只有它們自己的測試）：

- 地端 AI：`/api/local-ai/status`、`/diagnostics/export`、`/intent`、`/overrides`、`/rediscover`
- 首次設定：`/api/setup/provider-options`、`/scan`、`/check-sources`、`/peek`
- 知識整理：`/api/brain/wiki/topics`、`/lint`、`/compile`
- 其他：`GET /api/ai/slots`、`GET /api/items/{id}/graph`、`POST /api/items/{id}/dismiss`、`POST /api/items/{id}/internalize`、`GET /api/radar/metrics`、`POST /api/radar/digest/generate`、`GET /api/rules/{id}`、`GET /api/watch/presets`

repo 外可能有人用：你自己的腳本、agent 依文件直接打 API、iOS 捷徑、OmniKit。

**2026-12-10 結果**：搜 OmniKit、`~/.claude`、`~/.codex`、skills、scripts、site 都沒有外部呼叫者（MCP 與 `scripts/setup_cli.py` 直接呼叫 `app/setup_flow.py`，不經 HTTP）。使用者拍板分批退役：上列除 `dismiss`、`internalize`、`radar/digest/generate` 以外的 17 條已移除，這 3 條會改資料的先保留在 `NO_CALLER_FOUND`。

**選項**：
- A. 逐組問你：還在用的移到 `CALLED_FROM_ELSEWHERE` 並寫上誰用；不用的退役。
- B. 全部保留，只列著。
- C. 依「沒呼叫者」直接刪：違反「不退役功能」，不做。

**推薦**：A。對帳測試已經讓清單只能變少：新的路由沒有呼叫者會擋 CI，列著的路由有了呼叫者也會提醒拿掉。

## 5. 資料庫連線

**問題**：向量搜尋（語意搜尋 `GET /api/items/search/semantic`、問答 `POST /api/brain/ask`、打開一篇時的 `GET /api/items/{id}/related`）、寫入、雷達與背景工作仍每次新開連線。新開一條約 30 ms（`docs/reports/2026-12-09-perceived-speed.md` 第 77 行）；這些請求裡開連線佔多少還沒量。注意 `perf_gate` 的 `api_search_ms` 量的是清單的關鍵字搜尋（`GET /api/items?q=…`），它不經過向量搜尋、PR #6 起已走常開連線，量不到這一項。

**選項**：
- A. 向量搜尋也走 `read_connection()`：要確認 `sqlite-vec` 擴充在每條連線上都載入，且向量表的讀取不會和寫入搶鎖。
- B. 寫入也重用一條連線：SQLite 同時只能有一個寫入者，共用一條寫入連線要加佇列，等於重寫資料層。
- C. 不動。

**代價**：A 的風險和 PR #6 相同（換檔、還原、關閉），測試可以照抄；B 的風險大、收益小（寫入不在使用者等待的路徑上）。

**推薦**：A，但先量：在 `scripts/perf_gate.py` 加量 `GET /api/items/{id}/related` 與 `GET /api/items/search/semantic`（現在都沒量），算出其中新開連線佔多少，超過 15 ms 再做。B 不做。

## 6. 部署形狀

**現況**：正式站是單一程序（Windows 排程啟動的 `run.py`）。常開連線、備份還原的檔案鎖、背景工作都假設同一時間只有一個程序開這個資料庫。

**推薦**：維持單一程序。若將來要多 worker，常開連線要改成每個 worker 各自一份（現在就是），還原要先停掉所有 worker（現在的檔案鎖已經擋住「服務在跑時還原」）。這一項不用決定，記下來避免日後誤改。

## 7. 文字規則改成機器檢查

AGENTS.md 第 2 節的 iOS／WebKit 規則多數已由 `frontend/.stylelintrc.json`、`frontend/tests/mobile-guardrails.test.mjs`、`scripts/verify_mobile_webkit.py` 擋住；第 3 節「async 函式內禁止阻塞」只有 Ruff 的 `ASYNC` 規則，抓不到 SQLite（見第 3 項）。建議逐條在 AGENTS.md 標「由哪個檢查強制」，沒有檢查的補上後再刪文字。這是工程品質的整理，不需要你決定。
