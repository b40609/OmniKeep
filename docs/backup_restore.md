# 備份與還原

OmniKeep 每天自動備份一次，必要時用 `scripts/restore_backup.py` 還原。還原前一定要先停止 OmniKeep。

## 1. 備份了什麼

| 有備份 | 沒有備份，請自己另外保存 |
|---|---|
| SQLite 資料庫：收藏、分析結果、全文索引、向量、專案監看的建議、行為紀錄、推播訂閱 | 主金鑰檔 `omnikeep.secret.key`（資料庫旁邊） |
| 在 App「設定」輸入的值：AI 金鑰、機器人權杖、推播金鑰等，**加密後**存在資料庫裡 | `.env`：`API_KEY`，以及還留在 `.env` 的舊設定 |
| HTML 快照 `SNAPSHOT_DIR/<收藏 id>.html` 和架構圖 `SNAPSHOT_DIR/diagrams/<收藏 id>.html` | 社群平台登入的登入狀態：cookie 檔、CDP 瀏覽器設定檔 |

- 備份裡的金鑰只有加密後的內容，解密要靠主金鑰檔，而主金鑰檔刻意**不放進備份**。請把它和 `.env` 一起放在密碼管理器或另一個安全的地方。
- 只有備份、沒有主金鑰檔：收藏都還在，只是 App 內輸入的金鑰解不開。設定頁會列出哪些要重新輸入，推播金鑰則要重新產生（各裝置重新開啟推播）。
- 在新機器還原時要用**同一組** `API_KEY` 與主金鑰檔。VAPID 金鑰一換，資料庫裡所有裝置的推播訂閱都會失效。
- 備份 zip **沒有加密**（金鑰欄位除外），裡面是你的全部資料。放到雲端時，建議使用 rclone 的 [crypt](https://rclone.org/crypt/) 遠端。

### 主金鑰

- 位置：預設在資料庫旁的 `omnikeep.secret.key`，「設定 › 進階」的「金鑰加密」會顯示完整路徑。可以用環境變數 `OMNIKEEP_SECRET_KEY_FILE` 指到別處，或用 `OMNIKEEP_SECRET_KEY` 直接提供（這種方式不能用下面的輪替指令）。
- 第一次在 App 儲存金鑰時自動建立。Linux、macOS 上檔案權限只限擁有者；Windows 沿用所在資料夾的權限。
- **更換（輪替）**：在伺服器的專案目錄執行

  ```bash
  python scripts/rotate_secret_key.py
  ```

  它會先把舊金鑰檔另存成 `omnikeep.secret.key.<UTC 時間>.bak`，再用新的主金鑰重新加密所有金鑰，最後把舊金鑰從金鑰檔移除。執行中的伺服器會自己偵測金鑰檔變了，不必停止或重啟。指令只印路徑和數量，不會印出任何金鑰。中途當掉的話，金鑰檔仍然讀得到所有值，再執行一次即可。
- **還原輪替之前的備份**：那份備份是用舊主金鑰加密的。把對應的 `.bak` 檔內容貼到 `omnikeep.secret.key` 的**第二行**（第一行保持現在的金鑰），還原後再執行一次 `rotate_secret_key.py`，就會全部改用新金鑰。`.bak` 要保留到比它舊的備份都不需要為止。

## 2. 什麼時候、備份到哪裡

- 每天 `BACKUP_HOUR`（預設 4 點）之後的第一次檢查會自動備份。備份方式與每日備份時間在右上角頭像選單 ›「設定」› 資料與備份 ›「備份」設定。
- **1.6.1 不會自動刪除舊備份**，以前設定的 `BACKUP_KEEP` 不再生效。請定期確認磁碟剩餘空間，避免空間不足導致備份失敗。清理前先在另一個資料夾試還原，確認收藏、快照和架構圖都在，並保留一份可還原的獨立副本。
- 要馬上備份一次：目前「立即備份」按鈕在「專案監看」面板的「備份」分頁。專案監看是預設關閉的實驗功能，要先在 設定 › 實驗功能 開啟才看得到。
- 一律先在本機 `BACKUP_DIR` 產生 `omnikeep-backup-<時間>.zip`，再依 `BACKUP_SINK` 送出：

| `BACKUP_SINK` | 送去哪裡 | 舊備份怎麼處理 |
|---|---|---|
| `local`（預設） | 只留在 `BACKUP_DIR` | 全部保留，需手動清理 |
| `rclone` | `rclone copy` 到 `BACKUP_RCLONE_REMOTE` | 本機同上；**遠端只增不減**，要自己清，例如 `rclone delete --min-age 60d <remote>` |
| `git` | 複製到 `BACKUP_GIT_REPO_DIR` 這個 clone，commit 後 push | 本機同上；**repo 每天多一個 zip**，壓縮過的檔案 git 幾乎無法做差異壓縮，資料庫越大，repo 長得越快 |
| `off` | 不備份 | — |

git sink 的準備：先在 GitHub 等平台建一個**私人**的空 repo，clone 到本機，在那個 clone 裡設定 commit 身分，再把路徑填進 `BACKUP_GIT_REPO_DIR`。空 repo 的 clone 可以直接 push，不必先做一次 commit。

zip 內容（格式 3）：

```
omnikeep.db            用 SQLite 線上備份 API 取得的一致性快照，伺服器不必停
snapshots/<id>.html    HTML 快照
diagrams/<id>.html     OmniKeep 儲存的架構圖
backup.json            格式版本、OmniKeep 版本、建立時間、快照與架構圖的數量及檔名
```

`2026-11-04` 之前產生的 zip 只有 `omnikeep.db`（格式 1），也可以還原，只是不含快照。格式 2 含快照。這兩種舊格式都不含架構圖，還原時會保留現有的圖。

每次備份會先重新開啟暫存 ZIP，逐檔驗證、檢查 SQLite 和必要的資料表與欄位。驗證通過才會換成正式檔名。若資料庫記錄的快照或架構圖消失，或檔案變成零位元組，請確認原磁碟和目錄，保留上一份正常備份。透過 OmniKeep 主動刪除檔案會同步更新紀錄。

### 1.6.1 已知問題

- **格式誤判（下一版處理）**。新版 ZIP 若遺失清單和所有 HTML，或清單誤標為格式 2 且快照數為零，可能被當成舊格式接受，還原後留下與收藏不相符的快照或架構圖。若預期是新版備份，請先確認清單為格式 3，並核對檔名和數量。
- **系統時間倒退（下一版處理）**。檔名依系統時間產生，`--latest` 可能選到較早製作的備份。同類備份時間戳完全相同時，後一份仍可能覆寫同名檔案。校時後請核對內容並明確指定 ZIP 路徑。
- 從舊版升級後，首次備份可能還沒有快照和架構圖的檔案紀錄。若當時來源目錄離線，備份可能缺檔仍顯示成功。請先確認目錄可用，並保留升級前的完整備份。

## 手動更新與退回

適用 Windows 的 Git 安裝，從 de03aa2 更新到 GitHub main。舊版還沒有更新腳本，新版的更新腳本只接受正式標籤。請在**原安裝目錄、同一個 PowerShell 視窗**逐行執行。任一步失敗就停，不要在資料未確認時恢復收錄。

**更新前先確認隱私設定。** 已有收藏的舊庫會沿用 AI 連線和 MCP 存取，包含登入內容。若要避免外送，請在更新前停用外部連線，驗收時也要確認設定。

### 備份

先記下介面中的總數、各分類、含封存的搜尋結果與幾項設定。第一行應無輸出。若只有 `??` 未追蹤檔案，逐一確認知道用途、重要檔已另備份，且路徑不會與目標版本或建置產物衝突才繼續，有疑問就停下來。最後一行應成功，表示目標是目前提交的後繼。把兩個完整提交編號另存好，避免 main 後來移動。

```powershell
git status --porcelain
$old = git rev-parse HEAD
git fetch origin main
$target = git rev-parse FETCH_HEAD
$old
$target
git merge-base --is-ancestor $old $target
if ($LASTEXITCODE -ne 0) { throw '請先確認版本歷史' }
```

只暫停這份安裝的 watchdog 和收錄來源，停止這份服務。保留原本的 .env、主金鑰和消化爐去重帳本，這些不在 ZIP 內。若舊版只能建立格式 1 或 2，停機後另存整個 `SNAPSHOT_DIR/diagrams`，沒有圖也要記下。下列指令用舊版建立本機備份，驗證 ZIP、SQLite 完整性並列出收藏總數（含封存）。記下 ZIP 完整路徑和筆數。若看不到備份或數字不符，先檢查是否用到正確的資料庫。

```powershell
$py = '.\.venv\Scripts\python.exe'
$archive = & $py -c "from app.backup import snapshot_archive; print(snapshot_archive('preupgrade').resolve())"
if ($LASTEXITCODE -ne 0) { throw '備份失敗' }
$archive
@'
import sys, tempfile, zipfile
from pathlib import Path
from app.backup import _stage_database
archive = Path(sys.argv[1])
with zipfile.ZipFile(archive) as z:
    if z.testzip() is not None:
        sys.exit('Invalid ZIP')
with tempfile.TemporaryDirectory() as stage:
    print(_stage_database(archive, Path(stage)))
'@ | & $py - $archive
if ($LASTEXITCODE -ne 0) { throw '備份驗證失敗' }
```

### 更新

以下會停在指定提交，不會移動本機分支。重裝及建置需要套件來源可用。

```powershell
git switch --detach $target
& $py -m pip install -r requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
& $py run.py
```

### 檢查

在瀏覽器開啟 `http://127.0.0.1:5000/health`（請換成這份服務的埠），確認 `status` 為 `healthy`、`commit` 等於剛記下的目標編號。若回 HTTP 503、`ai_migration: failed`，檢查磁碟空間和服務日誌，排除問題後重啟以重試，仍失敗就退回。再核對 AI 首選和備援順序、架構圖、完整 JSON 的 `count`、分類、封存、搜尋、長文末段及設定。確認無誤才恢復收錄和原有排程。

### 退回

還原會回到備份當時。若更新後已有新收藏或修改，**先另外備份新版資料並核對差異**，避免新資料遺漏。按 Ctrl+C 停止服務，確認 watchdog 仍暫停。格式 3 的 ZIP 要在切回舊版前用支援格式 3 的工具先執行下方還原指令，成功後跳過切版後的還原那一行。格式 1 或 2 則按下列順序，啟動前另存現有圖目錄並換回升級前那份，原本沒有圖就留空。若重開過 PowerShell，先用記下的原提交和 ZIP 完整路徑重新指定 `$old` 和 `$archive`，再設定上面的 `$py`。

```powershell
git switch --detach $old
& $py -m pip install -r requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
& $py scripts/restore_backup.py $archive
& $py run.py
```

核對還原來源和目的地後輸入 `restore`，確認顯示的還原筆數正確再啟動。重做檢查，這次比對原提交。請指定該次升級的 ZIP，`--latest` 只選一般備份，舊版 `--list` 也不會列出升級前備份。新版清單標為 `unreadable` 的檔案無法讀取，請改選經驗證的備份。

## 3. 還原步驟

1. **停用 watchdog**：如果用工作排程器執行 `scripts/watchdog.ps1`，先停用那個工作，否則它一分鐘內就會把 OmniKeep 重新啟動。PowerShell 範例：

   ```powershell
   Get-ScheduledTask | Where-Object { $_.Actions.Arguments -match 'watchdog.ps1' } | Disable-ScheduledTask
   ```

2. **停止 OmniKeep**：關掉執行中的 `run.py`。如果還在跑，還原指令會拒絕執行，什麼都不會改動。

3. **取得備份檔**：
   - `local`：在 `BACKUP_DIR` 裡，可以直接用 `--latest`。
   - `rclone`：先下載到本機。

     ```bash
     rclone lsf <BACKUP_RCLONE_REMOTE>
     rclone copy <BACKUP_RCLONE_REMOTE>/omnikeep-backup-XXXX.zip backups/
     ```

   - `git`：`git -C <BACKUP_GIT_REPO_DIR> pull`，新機器則重新 clone。zip 就在 repo 根目錄。

4. **還原**（在專案目錄執行，使用和伺服器相同的 `.env`）：

   ```bash
   python scripts/restore_backup.py --list
   python scripts/restore_backup.py --latest
   python scripts/restore_backup.py backups/omnikeep-backup-20261104-040000-000000.zip
   ```

   指令會先顯示來源與目的地，要你輸入 `restore` 確認；加上 `--yes` 就不詢問。

5. **重新啟動 OmniKeep**，確認資料正確，再啟用 watchdog 工作：

   ```powershell
   Get-ScheduledTask | Where-Object { $_.Actions.Arguments -match 'watchdog.ps1' } | Enable-ScheduledTask
   ```

**撤銷已完成的還原**。使用還原成功時提供的 `BACKUP_DIR/omnikeep-prerestore-<時間>/` 路徑，例如

```bash
python scripts/restore_backup.py backups/omnikeep-prerestore-20261104-101500-000000
```

只有具備完成標記、原檔清單且驗證通過的資料夾才能撤銷。舊工具留下的無標記資料夾也不能直接還原。請保留它們，不要自行補標記。

### 若還原中途停止

- 啟動時發現資料庫旁的 `<資料庫檔名>.restore.json`，會先核對保留的原檔並退回還原前的狀態，再開啟資料庫。復原再次中斷也能重試。請使用相同的資料庫、備份、快照路徑和支援復原紀錄的版本。
- 顯示「已完整退回」時，請確認原收藏仍在，排除還原失敗原因後再試。
- 若目的地原本沒有資料庫，首次還原中斷後會禁止啟動，避免建立空收藏。請用完整備份重試，保留原復原紀錄和資料夾。即使重試選到壞檔或再次中斷，保護仍會持續到新資料庫驗證並安裝成功。
- 顯示「需要人工救援」時，請維持服務與 watchdog 停止，保留紀錄、原始資料庫、WAL 和整個復原資料夾。確認備份磁碟已掛載、空間和寫入權限正常。若檔案損壞或遺失，請先從獨立副本找回相同的原檔，再啟動讓程式重試。不要移除紀錄來強制開庫。
- 顯示「還原成功，僅暫存清理失敗」時，資料已換好。先核對收藏，不必重做還原。

備份及還原需要額外空間存放驗證副本、待安裝檔案和原檔。還原前請先確認磁碟空間。

**換到新機器**：先放好原本的 `.env`，把舊主機的 `omnikeep.secret.key` 複製到新主機資料庫所在的資料夾（還原指令放資料庫的位置，也就是 `DATABASE_PATH` 的資料夾），安裝依賴並建置前端（見 README 與 `docs/tailscale_pwa_deploy.md`），再照上面的步驟還原。啟動後到「設定 › 進階」確認沒有「無法解密」的提示。

**Docker**：資料在 `omnikeep_data` volume 的 `/data`。先 `docker compose stop`，再用 `docker compose run --rm omnikeep python scripts/restore_backup.py --latest --yes` 還原；服務名稱以你的 `docker-compose.yml` 為準。

## 4. 還原怎麼保護你的資料

- **伺服器在跑就拒絕**：還原期間持有佇列 worker 的檔案鎖。伺服器執行時一定持有這把鎖；還原期間就算有伺服器被啟動，也拿不到鎖，會直接失敗。
- **先檢查再動手**：zip 裡只接受 `omnikeep.db`、`backup.json`、`snapshots/<id>.html` 和格式 3 的 `diagrams/<id>.html`。其他檔名一律拒絕，包括 `../` 這類路徑穿越。資料庫會先解到暫存處，要通過 `PRAGMA integrity_check` 才繼續。檢查沒過，現有資料完全不動。
- **先保留並驗證原檔**。先複製 `db`、`-wal`、`-shm`、即將替換的快照和架構圖，核對雜湊值，寫好復原紀錄才開始替換。
- **不讓殘留的 WAL 弄壞資料**：資料庫檔不見、`-wal` 卻還在時，如果只把備份檔複製回去，SQLite 會把那份 WAL 重放到還原後的資料庫上。實測結果是讀到的資料被悄悄改掉，而且沒有任何錯誤。還原指令會在保存原檔後先移除舊 WAL。
- **損壞的資料庫也能換掉**：現有資料庫已經損壞時，仍會先保存原檔，再放入備份。
- **快照只寫回、不清空**：備份裡的快照依檔名寫回；資料夾裡備份沒有的快照保留不動。格式 3 的架構圖按整套還原，原有圖會另存到退回資料夾，即使備份裡是零張也一樣。

## 5. 演練紀錄（2026-11-04）

在暫存資料上做過一次完整演練，沒有動到正式資料庫。資料是 30 筆項目、30 個向量、5 份快照、推播訂閱與行為紀錄，共 27 張資料表。

| 情境 | 結果 |
|---|---|
| 伺服器執行中，用 API 觸發備份 | 成功，zip 內有資料庫、5 份快照與 `backup.json` |
| 伺服器執行中執行還原 | 拒絕，資料沒有變動 |
| 停機後刪除整個資料夾，再 `--latest` 還原 | 27 張資料表逐列比對、快照逐檔比對都和備份前一致；重啟後 API、全文搜尋、快照都正常 |
| `BACKUP_SINK=git`，遠端是空的 bare repo | 推送成功；從新 clone 的 repo 還原，結果一致 |
| `BACKUP_SINK=rclone`，用 rclone v1.75.2 的 local 後端當遠端 | 推送、`rclone copy` 取回、還原都成功，結果一致 |

建議每隔幾個月演練一次：在另一台機器或另一個資料夾，設定好 `DATABASE_PATH`、`SNAPSHOT_DIR`、`BACKUP_DIR` 環境變數，把最新的備份還原進去並啟動確認。不要直接對正式資料庫演練。
