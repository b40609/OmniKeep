# OmniKeep 同事試用說明

給第一次試 OmniKeep 的同事。用約 15 分鐘在自己電腦裝起來玩看看，把卡住或看不懂的地方告訴邀你試用的人。OmniKeep 本身不用註冊任何帳號，也不用準備 AI 金鑰。

開始前確認你的電腦環境（Windows）：

- **有裝 T3（或 Claude Code／Antigravity）且已登入 agent**：走下面「路線 A」，貼一句話讓 agent 帶你裝（Codex 等 agent 要用你自己的帳號登入，那是 agent 的帳號，不是 OmniKeep 的）。
- **沒有 T3，或沒有任何登入好的 agent**：走下面「路線 B」，直接在 Windows PowerShell 貼一行安裝指令即可，全程不需要任何帳號；裝好後直接跳到第 2 步開網頁，所有設定都在網頁右上角頭像選單的「設定」裡。

OmniKeep 做的事：你丟一個連結，它幫你把內容讀完、寫好摘要，之後用口語描述也找得到。

## 1. 安裝（二選一）

### 路線 A：有 T3（已登入 Codex）或 Claude Code／Antigravity

在 T3 開一條 Codex 對話（用 Claude Code 或 Antigravity 也可以），貼上：

> 幫我安裝 OmniKeep：https://github.com/b40609/OmniKeep

接下來會這樣：

- agent 先檢查 git、Python、Node.js，缺什麼會跟你說要裝哪幾個，再幫你裝。它要執行指令時可能會請你核准。
- 安裝要等幾分鐘，大部分時間花在下載套件和建置網頁（之前實測約 4 分鐘）。
- 它會用編號清單問你幾題，直接回編號就好，例如 `1` 或 `1,3`。
- 裝好後它會請你開一條**新的**對話，說「繼續設定 OmniKeep」。照做就好：新對話才載得到 OmniKeep 的工具。

### 路線 B：沒有 T3 或任何 agent（PowerShell 一行安裝）

打開 **Windows PowerShell**（Windows 11 內建的終端機或 PowerShell 5.1／7 皆可），貼上這行後按 Enter：

```powershell
& ([scriptblock]::Create((irm https://raw.githubusercontent.com/b40609/OmniKeep/main/scripts/install.ps1).TrimStart([char]0xFEFF)))
```

接下來會這樣：

- 腳本需要 git、Python 3.12 以上、Node.js 20.19 以上（或 22.12 以上）。如果電腦還沒裝齊，腳本會列出缺哪幾個與安裝方式；也可以在 clone 下來後執行 `powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\OmniKeep\scripts\install.ps1" -InstallPrereqs` 讓腳本用 winget 自動補齊。
- 接著會把程式碼裝到家目錄的 `OmniKeep` 資料夾、建置網頁並設定開機自動啟動，約需 4–6 分鐘。
- 看到結尾印出「這台電腦沒有 Claude Code、Codex 或 Antigravity…網頁照常可以用」與「安裝完成」，代表已經裝好，直接往下看第 2 步（細節另見 [README 的安裝說明](../README.md#1-安裝)）。

## 2. 打開來看

用瀏覽器打開 `http://127.0.0.1:5000`。在自己這台電腦上開不用登入。

還沒有任何收藏時，第一次打開會跳出「歡迎使用 OmniKeep」，一共三步（若路線 A 的 agent 在安裝時已經幫你存了第一個連結，就不會跳出來、直接看到收件匣，這是正常的）：

1. **AI 已接好**：裝好就已經接上不用註冊的免費 AI 服務。下面列出「目前能用的功能」，每一項標「能用」「基本」或「沒開」。沒有自己的金鑰時，大多是「基本」或「沒開」，這是正常的。
2. **接上 Telegram**：可以略過。想接就照畫面做：在 Telegram 找 `@BotFather` 建一個機器人，把它給你的權杖貼進這個畫面。
3. **丟第一個連結**：按右上角的「新增」，貼一個網址。

想讓哪一項變好，到右上角頭像選單 ›「設定」› AI 看「目前能用的功能」，每一項下面都有寫怎麼升級。例如申請一把免費的 Google AI Studio 金鑰，分析會比較完整。要不要升級你自己決定。

## 3. 試這幾件事（約 15 分鐘）

1. **丟 5 到 10 個你平常真的會收的連結**：技術文章、GitHub 專案、YouTube、Threads 或 X 貼文都試一下。Telegram 收到連結會先回「已排入」，分析完才出現在收件匣。作者自己的正式站近 30 天實測（2026-10-28 到 11-27，320 筆，用的是付費的 AI）：一半在 1 分鐘內（中位數約 55 秒），四分之三在 2 分半內，很長的影片或短影音可能要十分鐘以上。免註冊的服務沒有實測過，可能更慢。
2. **打開幾筆看摘要**：有沒有寫錯、有沒有原文沒提到的東西、有沒有混到簡體字。
3. **用口語找收藏**：不要打標題裡的字，像「上次那個比 grep 快的工具」這樣講。看第一筆是不是你要找的。
4. **提問**：在搜尋框問一個要好幾篇收藏一起看才答得出來的問題，看回答和它引用了哪幾篇。

## 這些是已知限制，不用回報

- 用口語找收藏，免費服務每分鐘只能查 2 次。同一分鐘查第 3 次起只比對關鍵字，結果會差一點；隔一分鐘就恢復。
- 要登入才看得到的貼文（部分 Instagram、Facebook）抓不到內容，畫面上會說明怎麼補。
- 短影音與影片的畫面、聲音要先裝 ffmpeg（`winget install --id Gyan.FFmpeg -e --source winget`）；沒裝時「目前能用的功能」會標「沒開」，網頁連結不受影響。
- 沒有字幕的 YouTube，要另外裝語音轉文字才讀得到內容。「目前能用的功能」那一列有寫怎麼裝；有裝 agent 的話也可以直接請它幫你裝。

## 卡住或覺得怪的時候，回報這些

1. 卡在哪一步：走路線 A 還是 B、說了什麼、按了什麼。
2. 看到什麼：畫面截圖，或 agent／PowerShell 視窗最後幾行訊息的原文，直接複製，不用自己整理。
3. 你以為會看到什麼。
4. 服務還活著嗎：用瀏覽器打開 `http://127.0.0.1:5000/health`，把畫面上的文字複製過來。
5. 有錯誤時，附上 `%LOCALAPPDATA%\OmniKeep\logs` 裡最新的 `service-*.stderr.log` 最後 30 行。
6. 第 4 步打不開，而且上面那個 `logs` 資料夾是空的或不存在：在 PowerShell 執行下面這行，把輸出複製過來。`LastTaskResult` 是 0 表示自動啟動的排程正常，不是 0 就是排程本身沒跑起來。

   ```powershell
   Get-ScheduledTaskInfo -TaskName 'OmniKeep Watchdog' | Select-Object LastRunTime, LastTaskResult
   ```

不要傳 OmniKeep 資料夾裡的 `.env`，那裡面有你這套的存取金鑰。

除了出錯的地方，也想聽這些：哪個用詞看不懂、哪一步不知道下一步要做什麼、哪一筆摘要讓你覺得「這不太對」。

## 不想用了

裝在家目錄的 `OmniKeep` 資料夾。移除自動啟動、停掉服務的步驟寫在 [README 的「移除自動啟動，或停止服務」](../README.md#移除自動啟動或停止服務)；做完再刪掉那個資料夾就移除乾淨了。有裝 agent 的話也可以直接請它幫你移除。
