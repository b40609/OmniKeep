<#
.SYNOPSIS
OmniKeep 安裝腳本（Windows）。

.DESCRIPTION
檢查 git、Python 3.12+、Node.js 22.22.2+ (22.x)、24.15.0+ (24.x) 或 26+；clone、建立 .venv、安裝依賴、產生 .env、
建置前端、建立 watchdog 排程（每分鐘檢查、登入時啟動）、啟動服務，
最後把 stdio MCP 與 omnikeep-setup Skill 註冊到 Claude Code、Codex、Antigravity。

可以重複執行：已完成的步驟會略過，不會覆寫既有的 .env 或資料庫。

一行安裝（PowerShell；Windows PowerShell 5.1 與 PowerShell 7 都可以）：
  & ([scriptblock]::Create((irm https://raw.githubusercontent.com/b40609/OmniKeep/v1.6.1/scripts/install.ps1).TrimStart([char]0xFEFF)))
指定連接埠：
  & ([scriptblock]::Create((irm https://raw.githubusercontent.com/b40609/OmniKeep/v1.6.1/scripts/install.ps1).TrimStart([char]0xFEFF))) -Port 51827

這個檔案開頭有 UTF-8 BOM（Windows PowerShell 5.1 用 -File 執行時靠它讀中文）。
一行安裝要先用 TrimStart 去掉它，否則 [scriptblock]::Create 會解析失敗。

先看會做什麼：
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1 -DryRun

.PARAMETER Port
新安裝的連接埠（預設 5000）。既有設定不會覆寫。
.PARAMETER InstallDir
安裝位置。預設：從 repo 內執行時用這個 repo；否則 $HOME\OmniKeep。

.PARAMETER DryRun
只列出會做的事，不改任何東西（包含不 clone、不註冊 agent）。

.PARAMETER InstallPrereqs
缺少 git、Python、Node.js 時用 winget 安裝。

.PARAMETER Force
watchdog 排程已存在、但指向別的資料夾時，改成指向這次的安裝。
同一個資料夾的舊版排程（wscript 跑 watchdog-hidden.vbs）不用加，重跑就會換成新版。

.PARAMETER Agents
只註冊這些 agent，逗號分隔：claude,codex,antigravity。預設：偵測到的全部。

.PARAMETER AgentHome
改用別的家目錄註冊 agent（測試用）；指定時直接寫設定檔，不呼叫 claude、codex 指令。
#>
[CmdletBinding()]
param(
    [string]$InstallDir,
    [ValidateRange(1,65535)][int]$Port,
    [string]$Repo = 'https://github.com/b40609/OmniKeep.git',
    [string]$Branch = 'v1.6.1',
    [switch]$DryRun,
    [switch]$InstallPrereqs,
    [switch]$NoStart,
    [switch]$NoWatchdog,
    [switch]$NoRegister,
    [switch]$Force,
    [string]$Agents,
    [string]$AgentHome
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# A PowerShell 7 profile can turn every non-zero exit code into an error. This script reads
# $LASTEXITCODE itself: a Python that is not there, or exit 3 from register_agents.py, is not one.
$PSNativeCommandUseErrorActionPreference = $false

$TaskName = 'OmniKeep Watchdog'
$MinPython = [version]'3.12'

function Write-Step([string]$message) { Write-Host "==> $message" -ForegroundColor Cyan }
function Write-Note([string]$message) { Write-Host "    $message" }
function Write-Warn([string]$message) { Write-Host "    [注意] $message" -ForegroundColor Yellow }

function Invoke-Action([string]$description, [scriptblock]$action) {
    if ($DryRun) {
        Write-Host "    [dry-run] $description" -ForegroundColor DarkGray
        return
    }
    Write-Note $description
    & $action
}

function Invoke-Native([string]$exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "指令失敗（exit $LASTEXITCODE）：$exe $($arguments -join ' ')"
    }
}

function Update-SessionPath {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = (@($machine, $user) | Where-Object { $_ }) -join ';'
}

# ── 1. 檢查必要工具 ──────────────────────────────────────────────

function Find-Python {
    $candidates = @(
        @{ Exe = 'py'; Args = @('-3') },
        @{ Exe = 'python'; Args = @() },
        @{ Exe = 'python3'; Args = @() }
    )
    foreach ($candidate in $candidates) {
        if (-not (Get-Command $candidate.Exe -ErrorAction SilentlyContinue)) { continue }
        try {
            # No double quotes: Windows PowerShell 5.1 strips them from native-command arguments.
            $probe = @($candidate.Args) + @('-c', 'import sys; print(*sys.version_info[:2], sep=chr(46)); print(sys.executable)')
            $output = @(& $candidate.Exe @probe 2>$null)
            if ($LASTEXITCODE -ne 0 -or $output.Count -lt 2) { continue }
            $version = [version]$output[0].Trim()
            if ($version -ge $MinPython) {
                return @{ Exe = $output[1].Trim(); Version = $version }
            }
        } catch {
            continue
        }
    }
    return $null
}

function Test-NodeVersion([string]$text) {
    if ($text -notmatch '^v?(\d+)\.(\d+)\.(\d+)$') { return $false }
    $v = [version]$text.TrimStart('v')
    return (($v.Major -eq 22 -and $v -ge [version]'22.22.2') -or
            ($v.Major -eq 24 -and $v -ge [version]'24.15.0') -or $v.Major -ge 26)
}

function Get-Prerequisites {
    $result = @{ Missing = @(); Python = $null }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { $result.Missing += 'git' }
    $result.Python = Find-Python
    if (-not $result.Python) { $result.Missing += 'python' }
    $node = Get-Command node -ErrorAction SilentlyContinue
    $npm = Get-Command npm -ErrorAction SilentlyContinue
    if (-not $node -or -not $npm -or -not (Test-NodeVersion ((& node --version) 2>$null))) {
        $result.Missing += 'node'
    }
    return $result
}

$WingetIds = @{ git = 'Git.Git'; python = 'Python.Python.3.14'; node = 'OpenJS.NodeJS.LTS' }
# --source winget: with no source named, winget searches msstore too, and when that source cannot be
# reached (a fresh Windows Sandbox, a company PC with the Store blocked) the whole install fails with
# 0x8a15003b and asks for --source (2026-12-08 fresh-install review, L1).
function Get-WingetArgs([string]$id) {
    return @('install', '--id', $id, '-e', '--source', 'winget',
        '--accept-source-agreements', '--accept-package-agreements')
}

Write-Step '檢查 git、Python 3.12+、Node.js 22.22.2+ (22.x)、24.15.0+ (24.x) 或 26+'
$prereq = Get-Prerequisites
if ($prereq.Missing.Count -gt 0) {
    $commands = $prereq.Missing | ForEach-Object {
        'winget ' + ((Get-WingetArgs $WingetIds[$_]) -join ' ')
    }
    if ($InstallPrereqs -and -not $DryRun) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw '找不到 winget，請手動安裝：' + ($prereq.Missing -join '、')
        }
        foreach ($name in $prereq.Missing) {
            Write-Note "用 winget 安裝 $name（$($WingetIds[$name])）"
            Invoke-Native 'winget' (Get-WingetArgs $WingetIds[$name])
        }
        Update-SessionPath
        $prereq = Get-Prerequisites
        if ($prereq.Missing.Count -gt 0) {
            throw ('安裝後仍找不到：' + ($prereq.Missing -join '、') + '。請開新的終端機再執行一次。')
        }
    } elseif ($DryRun) {
        Write-Warn ('缺少：' + ($prereq.Missing -join '、') + '。實際執行時需要先安裝：')
        $commands | ForEach-Object { Write-Note $_ }
    } else {
        Write-Host ('缺少：' + ($prereq.Missing -join '、') + '。可以加 -InstallPrereqs 自動安裝，或手動執行：') -ForegroundColor Red
        $commands | ForEach-Object { Write-Host "  $_" }
        # throw, not exit: run as a scriptblock (the one-line install), exit closes the user's
        # PowerShell window before the lines above can be read. Run with -File, an uncaught
        # throw still ends the process with exit code 1.
        throw '缺少必要工具，沒有繼續安裝。裝好上面列的工具後，再執行一次。'
    }
}
if ($prereq.Python) { Write-Note "Python $($prereq.Python.Version)：$($prereq.Python.Exe)" }
if (Get-Command node -ErrorAction SilentlyContinue) { Write-Note "Node.js $((& node --version) 2>$null)" }

$DenoId = 'DenoLand.Deno'
if (Get-Command deno -ErrorAction SilentlyContinue) {
    Write-Note "Deno：$((Get-Command deno).Source)"
} elseif ($InstallPrereqs -and -not $DryRun -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    try {
        Invoke-Native 'winget' (Get-WingetArgs $DenoId)
        Update-SessionPath
    } catch {
        Write-Warn 'Deno 安裝失敗，部分 YouTube 影片可能讀不到。'
    }
} else {
    Write-Warn '找不到 Deno，部分 YouTube 影片可能讀不到。一般網頁仍可收藏。'
    Write-Note ('winget ' + ((Get-WingetArgs $DenoId) -join ' '))
}

# ffmpeg is not needed for links, only for videos: short videos, speech without subtitles and
# text on long videos' frames need it (app/parsers/reel.py, transcript.py, screen.py).
$FfmpegId = 'Gyan.FFmpeg'
if (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Write-Note "ffmpeg：$((Get-Command ffmpeg).Source)"
} elseif ($InstallPrereqs -and -not $DryRun -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Note "用 winget 安裝 ffmpeg（$FfmpegId）"
    try {
        Invoke-Native 'winget' (Get-WingetArgs $FfmpegId)
        Update-SessionPath
    } catch {
        Write-Warn "ffmpeg 沒裝成功（$($_.Exception.Message)）：網頁連結照常收，影片之後可以再裝。"
    }
} else {
    Write-Warn "沒有 ffmpeg：網頁連結照常收，短影音與影片的畫面、聲音讀不到。要用就執行："
    Write-Note ('winget ' + ((Get-WingetArgs $FfmpegId) -join ' '))
}

# ── 2. 取得程式碼 ────────────────────────────────────────────────

function Test-OmniKeepRepo([string]$path) {
    return $path -and (Test-Path (Join-Path $path 'run.py') -PathType Leaf) -and
        (Test-Path (Join-Path $path 'mcp_server.py') -PathType Leaf)
}

if (-not $InstallDir) {
    $scriptRepo = if ($PSScriptRoot) { Split-Path $PSScriptRoot -Parent } else { $null }
    $InstallDir = if (Test-OmniKeepRepo $scriptRepo) { $scriptRepo } else { Join-Path $HOME 'OmniKeep' }
}
$InstallDir = [IO.Path]::GetFullPath($InstallDir)

Write-Step "取得程式碼：$InstallDir"
if (Test-OmniKeepRepo $InstallDir) {
    Write-Note '已經有 OmniKeep，略過 clone。請依 README 更新。'
} elseif ((Test-Path $InstallDir) -and @(Get-ChildItem -Force $InstallDir).Count -gt 0) {
    throw "$InstallDir 已存在而且不是空的，也不是 OmniKeep。請換一個 -InstallDir。"
} else {
    Invoke-Action "git clone --branch $Branch $Repo `"$InstallDir`"" {
        Invoke-Native 'git' @('clone', '--branch', $Branch, $Repo, $InstallDir)
    }
}

$portTool = Join-Path $InstallDir 'scripts\install_port.py'
$envExisted = Test-Path (Join-Path $InstallDir '.env')
function Get-ServicePort {
    if ($DryRun) {
        if ($Port) { return $Port }
        return 5000
    }
    $options = @($portTool, 'check')
    if ($Port) { $options += "$Port" }
    if (-not (Test-Path $portTool -PathType Leaf)) { throw "這份安裝缺少埠檢查工具，請依 README 更新舊版。" }
    $resolver = Join-Path $InstallDir '.venv\Scripts\python.exe'
    if (-not $envExisted -or -not (Test-Path $resolver -PathType Leaf)) { $resolver = $prereq.Python.Exe }
    $chosen = & $resolver @options
    if ($LASTEXITCODE -eq 2 -and $chosen) {
        if ($envExisted) { throw "埠 $chosen 已占用或不可用。保留既有設定，先確認原服務，請勿重複安裝。檢查：Get-NetTCPConnection -LocalPort $chosen" }
        $other = if ($chosen -eq 51827) { 51828 } else { 51827 }
        $script = (Join-Path $InstallDir 'scripts\install.ps1').Replace("'", "''")
        $retry = "& '$script' -Port $other"
        if ($NoRegister) { $retry += ' -NoRegister' }
        if ($NoWatchdog) { $retry += ' -NoWatchdog' }
        if ($NoStart) { $retry += ' -NoStart' }
        Write-Host "埠 $chosen 已占用或不可用。未停止任何服務。請改用空閒埠："
        Write-Host $retry
        throw "連接埠 $chosen 無法使用。"
    }
    if ($LASTEXITCODE -ne 0) { throw '無法確認連接埠，請檢查原設定及安裝版本。' }
    return [int]$chosen
}
$Port = Get-ServicePort
$HealthUrl = "http://127.0.0.1:$Port/health"
if (-not $DryRun -and -not $NoStart) {
    $expectedCommit = & git -C $InstallDir rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or -not $expectedCommit) { throw '找不到安裝版本。' }
}

$VenvPython = Join-Path $InstallDir '.venv\Scripts\python.exe'

# ── 3. Python 依賴 ───────────────────────────────────────────────

Write-Step '建立 .venv 並安裝 Python 依賴（第一次約需幾分鐘）'
if (Test-Path $VenvPython -PathType Leaf) {
    Write-Note '.venv 已存在。'
} else {
    $basePython = if ($prereq.Python) { $prereq.Python.Exe } else { 'python' }
    Invoke-Action "`"$basePython`" -m venv .venv" {
        Invoke-Native $basePython @('-m', 'venv', (Join-Path $InstallDir '.venv'))
    }
}
Invoke-Action 'pip install -r requirements.txt' {
    Invoke-Native $VenvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '-q', '--upgrade', 'pip')
    Invoke-Native $VenvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '-q', '-r', (Join-Path $InstallDir 'requirements.txt'))
}
# Text on the screen of long videos (about 165 MB, no account, nothing downloaded at run time). Kept
# out of requirements.txt so a Python too new for onnxruntime still gets the base install; here a
# failure only leaves that feature off.
Invoke-Action 'pip install -r requirements-ocr.txt（長影片畫面文字）' {
    try {
        Invoke-Native $VenvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '-q', '-r', (Join-Path $InstallDir 'requirements-ocr.txt'))
    } catch {
        Write-Note "長影片畫面文字沒裝成（$($_.Exception.Message)），其他功能照常；之後可以再跑 pip install -r requirements-ocr.txt。"
    }
}

# ── 4. 首次設定檔 ────────────────────────────────────────────────

Write-Step '產生 .env（只在不存在時；存取金鑰隨機產生，不會顯示）'
$envExisted = Test-Path (Join-Path $InstallDir '.env')
if ($envExisted) {
    Write-Note '.env 已存在，不覆寫。'
} else {
    Invoke-Action 'python scripts\bootstrap_env.py' {
        Invoke-Native $VenvPython @((Join-Path $InstallDir 'scripts\bootstrap_env.py'), '--project-dir', $InstallDir, '--port', "$Port")
    }
}

# ── 5. 前端 ──────────────────────────────────────────────────────

Write-Step '建置前端（npm ci、npm run build）'
$frontendDir = Join-Path $InstallDir 'frontend'
# Invoke-Native looks the name up like any PowerShell command, and a bare "npm" resolves to
# npm.ps1 before npm.cmd. Under the Restricted execution policy PowerShell refuses to run
# npm.ps1, so call npm.cmd; keep the bare name only when no npm.cmd is on PATH.
$Npm = if (Get-Command 'npm.cmd' -ErrorAction SilentlyContinue) { 'npm.cmd' } else { 'npm' }
Invoke-Action 'npm ci; npm run build' {
    Push-Location $frontendDir
    try {
        Invoke-Native $Npm @('ci', '--no-audit', '--no-fund')
        Invoke-Native $Npm @('run', 'build')
    } finally {
        Pop-Location
    }
}

# ── 6. watchdog 排程 ─────────────────────────────────────────────

# 排程用 .venv 的 pythonw.exe 跑 scripts\watchdog_launcher.py，由它不開視窗地執行 watchdog.ps1。
# 以前是 wscript 跑 watchdog-hidden.vbs；Windows 沒有 VBScript 時（選用功能，微軟預計之後改成預設不裝），
# 排程每分鐘都失敗、服務永遠起不來。舊安裝留下的 .vbs 不再使用，重跑本腳本會把排程改成新版。
$VenvPythonw = Join-Path $InstallDir '.venv\Scripts\pythonw.exe'
$LauncherPath = Join-Path $InstallDir 'scripts\watchdog_launcher.py'
$LegacyVbsPath = Join-Path $InstallDir 'scripts\watchdog-hidden.vbs'

$watchdogReady = $false
if ($NoWatchdog) {
    Write-Step '略過 watchdog（-NoWatchdog）'
} elseif (-not $DryRun -and -not (Test-Path $VenvPythonw -PathType Leaf)) {
    Write-Step "略過 watchdog 排程「$TaskName」"
    Write-Warn "找不到 $VenvPythonw；這次直接啟動 OmniKeep，但開機後不會自動啟動。刪掉 .venv 資料夾後重跑本腳本會重建。"
} else {
    Write-Step "建立 watchdog 排程「$TaskName」（每分鐘檢查、登入時啟動）"
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    $pointsHere = $false
    $legacyHere = $false
    if ($existing) {
        # Windows paths ignore case, and $InstallDir keeps whatever case the user typed (cd omnikeep).
        $taskArgs = @($existing.Actions | ForEach-Object { [string]$_.Arguments })
        $pointsHere = @($taskArgs | Where-Object { $_.IndexOf($LauncherPath, [StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count -gt 0
        $legacyHere = @($taskArgs | Where-Object { $_.IndexOf($LegacyVbsPath, [StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count -gt 0
    }
    if ($existing -and $pointsHere) {
        Write-Note '排程已存在並指向這次的安裝。'
        $watchdogReady = $true
    } elseif ($existing -and -not $legacyHere -and -not $Force) {
        Write-Warn "排程「$TaskName」已存在，但指向別的資料夾；沒有改動。要改成這次的安裝，加 -Force 重跑。"
    } else {
        if ($legacyHere) {
            Write-Note '排程是舊版（wscript 跑 watchdog-hidden.vbs），改成不需要 VBScript 的新版。'
        }
        Invoke-Action "Register-ScheduledTask `"$TaskName`" → pythonw `"$LauncherPath`"" {
            $action = New-ScheduledTaskAction -Execute $VenvPythonw -Argument "-I `"$LauncherPath`"" `
                -WorkingDirectory $InstallDir
            $everyMinute = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
                -RepetitionInterval (New-TimeSpan -Minutes 1)
            $atLogon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
            $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
                -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
            $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
                -LogonType Interactive -RunLevel Limited
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($everyMinute, $atLogon) `
                -Settings $settings -Principal $principal -Force | Out-Null
        }
        $watchdogReady = $true
    }
}

# ── 7. 啟動 ──────────────────────────────────────────────────────

function Test-Health {
    & $VenvPython $portTool health $Port $expectedCommit
    return ($LASTEXITCODE -eq 0)
}

$serviceUp = $false
$RegisterResult = @{ NoAgent = $false }
if ($NoStart) {
    Write-Step '略過啟動（-NoStart）'
} else {
    Write-Step '啟動 OmniKeep'
    if ($watchdogReady) {
        Invoke-Action "Start-ScheduledTask `"$TaskName`"" { Start-ScheduledTask -TaskName $TaskName }
    } else {
        Invoke-Action '在背景執行 .venv\Scripts\python.exe run.py' {
            $logDir = Join-Path $env:LOCALAPPDATA 'OmniKeep\logs'
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
            $stamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
            $previousPort = $env:PORT
            try {
                $env:PORT = "$Port"
                Start-Process -FilePath $VenvPython -ArgumentList @('-B', "`"$(Join-Path $InstallDir 'run.py')`"") `
                -WorkingDirectory $InstallDir -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $logDir "service-$stamp.stdout.log") `
                -RedirectStandardError (Join-Path $logDir "service-$stamp.stderr.log") | Out-Null
            } finally { $env:PORT = $previousPort }
        }
    }
    if (-not $DryRun) {
        $healthy = $false
        for ($i = 0; $i -lt 45 -and -not $healthy; $i++) {
            Start-Sleep -Seconds 2
            $healthy = Test-Health
        }
        if ($healthy) {
            $serviceUp = $true
            Write-Note "OmniKeep 已啟動：http://127.0.0.1:$Port"
        } else {
            Write-Warn "90 秒內沒等到 $HealthUrl 回應。看 %LOCALAPPDATA%\OmniKeep\logs 的 service-*.stderr.log。"
            if ($watchdogReady) {
                # No logs at all means the task never got as far as watchdog.ps1; its exit code says why.
                $taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
                if ($taskInfo) {
                    Write-Note "排程「$TaskName」上次結果：$($taskInfo.LastTaskResult)（0 是正常；logs 資料夾裡連 watchdog.log 都沒有時，把這個數字貼給 agent）。"
                }
            }
            throw "啟動驗證失敗，請檢查 $HealthUrl 的 service、status 和 commit。"
        }
    }
}

# ── 8. 註冊到 agent ──────────────────────────────────────────────

if ($NoRegister) {
    Write-Step '略過 agent 註冊（-NoRegister）'
} else {
    Write-Step '註冊 MCP 與 Skill 到 Claude Code、Codex、Antigravity'
    $registerScript = Join-Path $InstallDir 'scripts\register_agents.py'
    $RegisterArgs = @()
    if ($Agents) { $RegisterArgs += @('--agents', $Agents) }
    if ($AgentHome) { $RegisterArgs += @('--home', $AgentHome) }
    # Not Invoke-Native: exit 3 means "no agent on this computer", which leaves OmniKeep
    # installed and usable from the browser (scripts\register_agents.py EXIT_NO_AGENTS).
    function Invoke-Register([string]$python, [string[]]$arguments) {
        & $python @arguments
        if ($LASTEXITCODE -eq 3) {
            # A hashtable: Invoke-Action runs this in a child scope, where assigning a
            # variable would only make a local copy.
            $RegisterResult.NoAgent = $true
            $global:LASTEXITCODE = 0
        } elseif ($LASTEXITCODE -ne 0) {
            throw "指令失敗（exit $LASTEXITCODE）：$python $($arguments -join ' ')"
        }
    }
    if ($DryRun -and (Test-Path $registerScript -PathType Leaf)) {
        $runner = if (Test-Path $VenvPython -PathType Leaf) { $VenvPython } elseif ($prereq.Python) { $prereq.Python.Exe } else { 'python' }
        Invoke-Register $runner (@($registerScript, '--project-dir', $InstallDir, '--python', $VenvPython, '--dry-run') + $RegisterArgs)
    } else {
        Invoke-Action "python scripts\register_agents.py --project-dir `"$InstallDir`"" {
            Invoke-Register $VenvPython (@($registerScript, '--project-dir', $InstallDir, '--python', $VenvPython) + $RegisterArgs)
        }
    }
}

Write-Host ''
if ($DryRun) {
    Write-Host '以上是 dry-run，沒有改動任何東西。' -ForegroundColor Green
} else {
    if ($serviceUp) {
        Write-Host '安裝完成。' -ForegroundColor Green
    } else {
        Write-Host '檔案已備妥，已略過啟動及健康檢查。'
    }
    if ($serviceUp -and -not $envExisted) {
        Write-Host "在這台電腦用瀏覽器打開 http://127.0.0.1:$Port 就能直接使用，不用登入。"
    } elseif ($serviceUp) {
        # An older .env may still say LOCAL_AUTO_LOGIN=false, which keeps the login page.
        Write-Host "在這台電腦用瀏覽器打開 http://127.0.0.1:$Port 就能使用，預設不用登入。"
        Write-Host '看到登入頁的話（例如 .env 裡寫了 LOCAL_AUTO_LOGIN=false），輸入 .env 的 API_KEY。'
    }
    if ($NoRegister) { return }
    if ($RegisterResult.NoAgent) {
        Write-Host '這台電腦沒有 Claude Code、Codex 或 Antigravity，所以沒有註冊到 agent；網頁照常可以用，設定都在右上角頭像選單的「設定」。'
        Write-Host "之後裝了 agent，再執行一次：& `"$VenvPython`" `"$(Join-Path $InstallDir 'scripts\register_agents.py')`""
    } else {
        Write-Host '下一步：開一個新的 agent session（Claude Code、Codex 或 Antigravity），說「幫我設定 OmniKeep」。'
    }
}
