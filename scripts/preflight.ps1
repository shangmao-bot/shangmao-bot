# 啄客AI 零依赖本机环境前置体检脚本（Windows PowerShell）
# 推荐单次执行方式：powershell -ExecutionPolicy Bypass -File scripts/preflight.ps1
# 只读检测，绝不自动安装软件、不修改用户全局配置、不输出主机名/用户名/环境变量明文。
$ErrorActionPreference = "SilentlyContinue"
$ProgressPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Test-Cmd($name) {
    return [bool](Get-Command $name -ErrorAction SilentlyContinue)
}

function Test-PortInUse([int]$port) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", $port, $null, $null)
        $wait = $iar.AsyncWaitHandle.WaitOne(300, $false)
        if ($wait -and $client.Connected) {
            $client.EndConnect($iar)
            $client.Close()
            return $true
        }
        $client.Close()
        return $false
    } catch {
        return $false
    }
}

function Find-FreePort([int]$startPort) {
    for ($i = 0; $i -lt 20; $i++) {
        $candidate = $startPort + $i
        if (-not (Test-PortInUse $candidate)) {
            return $candidate
        }
    }
    return $startPort
}

function Test-UrlReachable([string]$url) {
    try {
        $resp = Invoke-WebRequest -Uri $url -Method Head -TimeoutSec 5 -UseBasicParsing
        return ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400)
    } catch {
        return $false
    }
}

$hasGit = Test-Cmd "git"
$hasPy = (Test-Cmd "python") -or (Test-Cmd "py")
$hasUv = Test-Cmd "uv"
$hasDocker = Test-Cmd "docker"
$hasPgDump = Test-Cmd "pg_dump"
$hasPsql = Test-Cmd "psql"
$hasNode = Test-Cmd "node"
$hasGh = Test-Cmd "gh"
$hasCloudflared = Test-Cmd "cloudflared"

# 便携版不调用 docker info，未探测的守护进程状态保持未知。
$dockerRunning = if ($hasDocker) { $null } else { $false }

$pyVersion = ""
$pyGe311 = $false
if (Test-Cmd "python") {
    $pyVersion = (& python -I -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null)
    & python -I -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) { $pyGe311 = $true }
}

$pg5433Busy = Test-PortInUse 5433
$web8000Busy = Test-PortInUse 8000
$suggestPg = Find-FreePort 5433
$suggestWeb = Find-FreePort 8000

$hasPyPath = (-not [string]::IsNullOrEmpty($env:PYTHONPATH)) -or (-not [string]::IsNullOrEmpty($env:PYTHONHOME))

$diskFreeGb = -1
try {
    $driveName = (Get-Location).Drive.Name
    $di = [System.IO.DriveInfo]::new($driveName)
    if ($di -and $di.IsReady -and $di.AvailableFreeSpace -ge 0) {
        $diskFreeGb = [int]([math]::Floor($di.AvailableFreeSpace / 1GB))
    } else {
        $drv = Get-PSDrive -Name $driveName
        if ($drv -and $null -ne $drv.Free) {
            $diskFreeGb = [int]([math]::Floor($drv.Free / 1GB))
        }
    }
} catch {}

$netGithub = Test-UrlReachable "https://github.com"
$netPypi = Test-UrlReachable "https://pypi.org/simple/"
$netTuna = Test-UrlReachable "https://pypi.tuna.tsinghua.edu.cn/simple/"
# 阿里云 Maven 根目录 /repository/public/ 禁用目录浏览固定返回 404，必须探测具体元数据文件
$netAliyunMaven = Test-UrlReachable "https://maven.aliyun.com/repository/public/io/zonky/test/postgres/embedded-postgres-binaries-windows-amd64/maven-metadata.xml"

$result = [ordered]@{
    schema_version = "1.1"
    read_only_preflight = $true
    os = "Windows"
    arch = $env:PROCESSOR_ARCHITECTURE
    disk_free_gb = $diskFreeGb
    database_modes = [ordered]@{
        recommended = "embedded_pg16"
        docker_required = $false
        admin_uac_required = $false
    }
    tools = [ordered]@{
        git = $hasGit
        python = $hasPy
        python_version = [string]$pyVersion
        python_ge_311 = $pyGe311
        uv = $hasUv
        docker = $hasDocker
        docker_daemon_running = $dockerRunning
        pg_dump = $hasPgDump
        psql = $hasPsql
        node = $hasNode
        gh = $hasGh
        cloudflared = $hasCloudflared
    }
    ports = [ordered]@{
        default_pg_5433_occupied = $pg5433Busy
        default_web_8000_occupied = $web8000Busy
        suggested_pg_port = $suggestPg
        suggested_web_port = $suggestWeb
    }
    env_hygiene = [ordered]@{
        pythonpath_or_pythonhome_set = $hasPyPath
        advice = "windows-local.ps1 会在本次运行期间清理继承的 Python 路径，无需修改系统环境。"
    }
    network = [ordered]@{
        github_reachable = $netGithub
        pypi_reachable = $netPypi
        tsinghua_pypi_reachable = $netTuna
        aliyun_maven_reachable = $netAliyunMaven
        recommend_cn_pypi_mirror = ((-not $netPypi) -and $netTuna)
        cn_pypi_env = '$env:UV_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"'
    }
    install_hints = [ordered]@{
        windows_missing_core = "经老板确认后可执行：winget install astral-sh.uv（已内置免 Docker PostgreSQL 16，无需安装 Docker Desktop；如需 git 可再装 Git.Git）"
        next_steps = @(
            "1. 确认已安装 uv（无需安装、也无需启动 Docker Desktop）",
            "2. 首次安装（含 smb db start）：powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Install -PgPort $suggestPg",
            "3. 安装正常停库后，在独立桌面 PowerShell 启动：powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\windows-local.ps1 -Action Start -WebPort $suggestWeb",
            "4. 超时先用 -Action Status 检查同一实例，若已建库但初始化中断可用 -Action Resume"
        )
    }
}

$result | ConvertTo-Json -Depth 5
