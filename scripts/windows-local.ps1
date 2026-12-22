# Windows PowerShell 5.1。用 powershell -NoProfile -File 启动，环境变量只在该子进程生效。
param(
    [Parameter(Mandatory = $true)][ValidateSet('Install','Resume','Start','Status','Stop')][string]$Action,
    [string]$ConfigDir = (Join-Path $HOME '.shangmao'),
    [ValidateRange(1,65535)][int]$PgPort = 5433,
    [ValidateRange(1,65535)][int]$WebPort = 8000,
    [switch]$Offline,
    [switch]$NoOpen,
    [switch]$NoShortcut
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:SHANGMAO_HOME = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ConfigDir)
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)

# 不继承 WorkBuddy 的 Python 目录、其他项目虚拟环境或测试库连接。
$env:PYTHONPATH = $null
$env:PYTHONHOME = $null
$env:VIRTUAL_ENV = $null
$env:UV_PROJECT_ENVIRONMENT = $null
$env:SMB_DB_PORT = $null
$env:SMB_DB_HOST = $null
$env:SMB_PG_PORT = $null
$env:SMB_DB_NAME = $null
$env:SMB_DATABASE_URL = $null
$env:SMB_MIGRATION_DATABASE_URL = $null
$env:SMB_PG_APP_PASSWORD = $null
$env:SMB_PG_SUPER_PASSWORD = $null
$env:SMB_LINK_SECRET = $null
$env:SMB_SKIP_RUNTIME_ENV = $null
$env:SMB_DEMO_MODE = $null
if ($env:SMB_ENVIRONMENT -eq 'test') { $env:SMB_ENVIRONMENT = $null }
$env:SMB_PG_HOST = '127.0.0.1'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
if ($Offline) {
    $env:SMB_ZERO_EGRESS = '1'
    $env:SMB_SCHEDULER = '0'
}

$python = Join-Path $PWD '.venv\Scripts\python.exe'
function Invoke-ZhuokeCli {
    & $python -m shangmao.cli @args
    if ($LASTEXITCODE -ne 0) { throw "smb $args 失败，退出码 $LASTEXITCODE" }
}

$installed = Test-Path -LiteralPath (Join-Path $env:SHANGMAO_HOME 'manifest.json')
$installing = $Action -in 'Install','Resume'
if ($installing -and $installed) {
    throw '此目录已有实例。启动请用 -Action Start，升级请先备份并按升级指南操作。'
}
if ($Action -eq 'Install') {
    uv sync --locked
    if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请检查 uv 和网络。' }
} elseif (-not (Test-Path -LiteralPath $python)) {
    throw '缺少本项目 Python 环境，请先安装。'
}
if ($installing -or $Action -eq 'Status') {
    $db = Invoke-ZhuokeCli db status --json | ConvertFrom-Json
    $initialized = Test-Path -LiteralPath (Join-Path $db.data_dir 'PG_VERSION')
    if ($Action -eq 'Install') {
        if ($initialized) { throw '此目录已有数据库。请先核对实例，首次安装中断才可使用 Resume。' }
        Invoke-ZhuokeCli setup-security --pg-port $PgPort --skip-db-alter | Out-Null
    } else {
        Write-Host "本实例 PostgreSQL 运行中=$($db.running)，端口 $($db.port)"
    }
    if ($Action -eq 'Resume' -and -not $initialized) {
        throw '未找到已初始化的数据目录，请核对 -ConfigDir 和首次安装进度。'
    }
    if ($Action -eq 'Status' -and -not $db.running) {
        if (-not $initialized) { throw '此目录尚未建库，请核对 -ConfigDir 后再安装。' }
        if (-not $installed) { throw '首次安装中断，请核对目录后使用 Resume。' }
        throw '数据库未运行。若看板窗口仍在，请先在该窗口按 Ctrl+C，再从桌面运行 Start。'
    }
}
if ($installing) {
    # db start 对已运行的同一实例复用原端口，实际连接并核对角色。
    Invoke-ZhuokeCli db start
    Invoke-ZhuokeCli setup-security | Out-Null
    Invoke-ZhuokeCli db upgrade
    Invoke-ZhuokeCli init
}

if ($Action -in 'Start','Stop') {
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    if ($listeners.Port -contains $WebPort) {
        throw "端口 $WebPort 已占用。请用 -Action Status 查状态。停止前请在相应看板窗口按 Ctrl+C。"
    }
    if ($Action -eq 'Stop') {
        Invoke-ZhuokeCli db stop
        return
    }
    if (-not $installed) { throw '实例尚未初始化，请核对 -ConfigDir 或先安装。' }
    Invoke-ZhuokeCli db start
}
$revision = Invoke-ZhuokeCli db current --json | ConvertFrom-Json
if ($Action -eq 'Status' -and -not $installed) {
    throw "数据库可连接，当前迁移 $($revision.current)。首次安装尚未完成，请在同一目录使用 Resume。"
}
if (-not $revision.up_to_date) {
    throw "数据库迁移未完成，当前 $($revision.current)，需要 $($revision.head)。请先备份并执行 smb db upgrade。"
}
Write-Host "PASS  数据库迁移已核对 $($revision.current)"
if ($installing) {
    Invoke-ZhuokeCli doctor
    Invoke-ZhuokeCli connectors validate --all
    # 让常驻进程由桌面会话启动，避免安装任务退出时强制回收数据库进程。
    Invoke-ZhuokeCli db stop
    if (-not $NoShortcut) {
        try {
            Invoke-ZhuokeCli create-shortcut --port $WebPort
        } catch {
            Write-Host "WARN  未能自动创建桌面快捷方式（可稍后运行 uv run smb create-shortcut --port $WebPort）：$($_.Exception.Message)"
        }
    }
    Write-Host '安装完成，已正常停库。请在桌面 PowerShell 用 -Action Start 启动。'
    return
}

$url = "http://127.0.0.1:$WebPort/readyz"
if ($Action -eq 'Start') {
    # 独立控制台保留服务输出，允许用户按 Ctrl+C 正常停止。不会注册系统服务。
    $server = Start-Process -FilePath $python -ArgumentList "-m shangmao.cli serve --host 127.0.0.1 --port $WebPort" -PassThru
    Write-Host "看板进程 $($server.Id)，等待 $url"
}
$deadline = (Get-Date).AddSeconds(30)
do {
    try {
        $response = Invoke-RestMethod -Uri $url -TimeoutSec 3 -UseBasicParsing
    } catch {
        if ($_.Exception.Response) { break }
    }
    if ($response.status -eq 'ready') {
        Write-Host "PASS  $url 已就绪"
        if ($Action -eq 'Start') {
            if (-not $NoOpen) {
                if ($NoShortcut) {
                    Invoke-ZhuokeCli open-cockpit --port $WebPort --no-shortcut
                } else {
                    Invoke-ZhuokeCli open-cockpit --port $WebPort
                }
            } elseif (-not $NoShortcut) {
                try {
                    Invoke-ZhuokeCli create-shortcut --port $WebPort
                } catch {
                    Write-Host "WARN  未能更新桌面快捷方式：$($_.Exception.Message)"
                }
            }
        }
        return
    }
    if ($Action -eq 'Status' -or $server.HasExited) { break }
    Start-Sleep -Milliseconds 500
} while ((Get-Date) -lt $deadline)
if ($Action -eq 'Start') { Invoke-ZhuokeCli db status }
throw "$url 未就绪。请检查看板窗口并运行同一实例的 smb doctor，勿重复安装。"
