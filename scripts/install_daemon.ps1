# 文件用途：Windows 免 Clone 一键安装 AgentHub Daemon（Route A 版本化零锁运行时）。
# 主要内容：按 ETag 安装 %USERPROFILE%\.agenthub\runtime\versions\<etag12>，写 active.json 与统一 agenthub.cmd，
# 只注册一个 \AgentHub-Host 计划任务；绝不删除正在运行、可能被锁住的 runtime\current。
# 占位符与 install_daemon.sh / WP-1 保持一致；未被替换且仍以 __ 开头时回退环境变量或默认值。
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
} catch {
    # 旧运行时没有 Tls12 枚举时继续，后续下载失败会单独报错。
}

# 与 WP-1 占位符严格一致。环境变量优先于尚未被服务端替换的占位符。
$HUB_URL = if ($env:AGENTHUB_URL) { $env:AGENTHUB_URL } else { "__AGENTHUB_BASE_URL__" }
$ONBOARD_CODE = if ($env:AGENTHUB_ONBOARD_CODE) { $env:AGENTHUB_ONBOARD_CODE } else { "__ONBOARD_CODE__" }
$CLI_TOOL = if ($env:AGENTHUB_TOOL) { $env:AGENTHUB_TOOL } else { "__CLI_TOOL__" }
$INSTALL_SERVICE = if ($env:AGENTHUB_SERVICE) { $env:AGENTHUB_SERVICE } else { "__INSTALL_SERVICE__" }
$NO_COLLECTOR = if ($env:AGENTHUB_NO_COLLECTOR) { $env:AGENTHUB_NO_COLLECTOR } else { "__NO_COLLECTOR__" }

function Resolve-InstallValue {
    # 占位符未替换或为空时返回默认值。参数 Current 为当前值，Fallback 为回退值。
    param([string]$Current, [string]$Fallback)
    if ([string]::IsNullOrWhiteSpace($Current) -or $Current.StartsWith("__")) {
        return $Fallback
    }
    return $Current
}

function Test-Truthy {
    # 把 1/true/yes/on 视为真，其余视为假。空字符串返回 false。
    param([string]$Value)
    if ([string]::IsNullOrWhiteSpace($Value)) {
        return $false
    }
    switch ($Value.ToLowerInvariant()) {
        "1" { return $true }
        "true" { return $true }
        "yes" { return $true }
        "on" { return $true }
        default { return $false }
    }
}

function ConvertTo-YamlDoubleQuoted {
    # 把字符串转成 YAML 双引号标量，避免 token 中的引号破坏配置文件。
    param([string]$Value)
    if ($null -eq $Value) {
        $Value = ""
    }
    $escaped = $Value.Replace('\', '\\').Replace('"', '\"')
    return '"' + $escaped + '"'
}

function Escape-JsonText {
    # 转义 JSON 字符串。Windows 路径中的反斜杠必须写成 \\。
    param([string]$Value)
    if ($null -eq $Value) {
        return ""
    }
    return $Value.Replace('\', '\\').Replace('"', '\"')
}

function Escape-XmlText {
    # 转义 XML 文本，供计划任务 Arguments 使用。返回转义后的字符串。
    param([string]$Text)
    if ($null -eq $Text) {
        return ""
    }
    return $Text.Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;').Replace('"', '&quot;')
}

function Normalize-ETag {
    # 去掉 ETag 的弱校验前缀和引号，并转成小写，便于和 active.json 比较。
    param([string]$Raw)
    if ([string]::IsNullOrWhiteSpace($Raw)) {
        return ""
    }
    $value = $Raw.Trim()
    if ($value.StartsWith("W/") -or $value.StartsWith("w/")) {
        $value = $value.Substring(2).Trim()
    }
    return $value.Trim('"').ToLowerInvariant()
}

function Get-Etag12 {
    # 从规范化 ETag 取前 12 位十六进制作为版本目录名。空输入返回空字符串。
    param([string]$ETag)
    if ([string]::IsNullOrWhiteSpace($ETag)) {
        return ""
    }
    $hex = [regex]::Replace($ETag.ToLowerInvariant(), "[^0-9a-f]", "")
    if ($hex.Length -le 12) {
        return $hex
    }
    return $hex.Substring(0, 12)
}

function Find-Uv {
    # 在 PATH、%USERPROFILE%\.local\bin 与 .cargo\bin 中查找 uv.exe。找不到返回 $null。
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            return $candidate
        }
    }
    return $null
}

function Install-UvIfMissing {
    # 缺少 uv 时调用 Astral 官方安装脚本，安装到用户目录，不需要管理员权限。
    $found = Find-Uv
    if ($found) {
        return $found
    }
    Write-Host "未检测到 uv，正在调用 Astral 官方安装脚本..."
    $installDir = Join-Path $env:USERPROFILE ".local\bin"
    New-Item -ItemType Directory -Force -Path $installDir | Out-Null
    $env:UV_INSTALL_DIR = $installDir
    $env:Path = "$installDir;$env:USERPROFILE\.cargo\bin;" + $env:Path
    # 官方等价命令: irm https://astral.sh/uv/install.ps1 | iex
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    if ($LASTEXITCODE -ne 0) {
        throw "uv 官方安装脚本失败，退出码 $LASTEXITCODE"
    }
    $found = Find-Uv
    if (-not $found) {
        throw "uv 安装后仍未在用户目录找到 uv.exe"
    }
    return $found
}

function Get-BundleRoot {
    # 定位解压后的项目根。唯一顶层目录含 pyproject.toml 时自动下钻。
    param([string]$Stage)
    if (Test-Path -LiteralPath (Join-Path $Stage "pyproject.toml")) {
        return $Stage
    }
    $children = @(Get-ChildItem -LiteralPath $Stage -Directory)
    if ($children.Count -eq 1 -and (Test-Path -LiteralPath (Join-Path $children[0].FullName "pyproject.toml"))) {
        return $children[0].FullName
    }
    throw "daemon bundle 缺少 pyproject.toml"
}

function ConvertTo-WsUrl {
    # 把 HTTP 基址转成 daemon 使用的 WebSocket 地址。已是 ws/wss 时原样返回。
    param([string]$BaseUrl)
    $trimmed = $BaseUrl.TrimEnd("/")
    if ($trimmed.StartsWith("wss://") -or $trimmed.StartsWith("ws://")) {
        return $trimmed
    }
    if ($trimmed.StartsWith("https://")) {
        return "wss://" + $trimmed.Substring(8) + "/ws/agent"
    }
    if ($trimmed.StartsWith("http://")) {
        return "ws://" + $trimmed.Substring(7) + "/ws/agent"
    }
    return "ws://$trimmed/ws/agent"
}

function Get-WhoField {
    # 从 whoami 顶层或嵌套 agent 对象读取字段。缺失时返回空字符串。
    param($Who, [string]$Name)
    if ($null -eq $Who) {
        return ""
    }
    $direct = [string]$Who.$Name
    if (-not [string]::IsNullOrWhiteSpace($direct)) {
        return $direct
    }
    if ($Who.agent) {
        $nested = [string]$Who.agent.$Name
        if (-not [string]::IsNullOrWhiteSpace($nested)) {
            return $nested
        }
    }
    return ""
}

function Read-ActiveDocument {
    # 读取 runtime/active.json。不存在或损坏时返回 $null，不中断安装。
    $path = Join-Path $script:RuntimeRoot "active.json"
    if (-not (Test-Path -LiteralPath $path)) {
        return $null
    }
    try {
        return (Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Test-VersionReady {
    # 版本目录可直接复用：同时存在 pyproject.toml 与 .venv。
    param([string]$Dir)
    if ([string]::IsNullOrWhiteSpace($Dir)) {
        return $false
    }
    $project = Join-Path $Dir "pyproject.toml"
    $venv = Join-Path $Dir ".venv"
    return (Test-Path -LiteralPath $project) -and (Test-Path -LiteralPath $venv)
}

function Get-RemoteETag {
    # 用 HTTP HEAD 读取远端 ETag。失败时返回空，由后续 If-None-Match GET 兜底。
    param([string]$Url)
    try {
        $head = Invoke-WebRequest -Uri $Url -Method Head -UseBasicParsing
        $etag = $head.Headers["ETag"]
        if (-not $etag) {
            $etag = $head.Headers.ETag
        }
        return [string]$etag
    } catch {
        return ""
    }
}

function Get-FileSha256 {
    # 计算文件 SHA-256 小写十六进制。服务端省略 ETag 时用它派生版本号。
    param([string]$Path)
    return (Get-FileHash -Algorithm SHA256 -Path $Path).Hash.ToLowerInvariant()
}

function Save-DaemonBundle {
    # 下载 daemon-bundle.tar.gz。带 If-None-Match 且返回 304 时不覆盖已有包。
    # 返回 HTTP 状态码，并把响应 ETag 写入脚本变量 HeaderETag。
    param([string]$Url, [string]$Dest, [string]$KnownETag)
    $headers = @{}
    if (-not [string]::IsNullOrWhiteSpace($KnownETag)) {
        $headers["If-None-Match"] = '"' + $KnownETag + '"'
    }
    $tmp = "$Dest.partial"
    if (Test-Path -LiteralPath $tmp) {
        Remove-Item -LiteralPath $tmp -Force
    }
    $script:HeaderETag = ""
    try {
        $resp = Invoke-WebRequest -Uri $Url -Headers $headers -OutFile $tmp -UseBasicParsing -PassThru
        $etag = $resp.Headers["ETag"]
        if (-not $etag) {
            $etag = $resp.Headers.ETag
        }
        $script:HeaderETag = [string]$etag
        Move-Item -LiteralPath $tmp -Destination $Dest -Force
        return 200
    } catch {
        $code = 0
        $response = $_.Exception.Response
        if ($null -eq $response -and $_.Exception.InnerException) {
            $response = $_.Exception.InnerException.Response
        }
        if ($response) {
            try {
                $code = [int]$response.StatusCode
            } catch {
                $code = 0
            }
            try {
                $script:HeaderETag = [string]$response.Headers["ETag"]
            } catch {
                $script:HeaderETag = ""
            }
        }
        if (Test-Path -LiteralPath $tmp) {
            Remove-Item -LiteralPath $tmp -Force
        }
        if ($code -eq 304) {
            return 304
        }
        throw
    }
}

function Copy-BundleTree {
    # 把解压根复制进版本目录。不删除目标目录本身，因此不会碰别的正在运行的版本。
    param([string]$Root, [string]$Dest)
    New-Item -ItemType Directory -Force -Path $Dest | Out-Null
    Get-ChildItem -LiteralPath $Root -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $Dest -Recurse -Force
    }
}

function Write-ActiveJson {
    # 原子写入 runtime/active.json。path 指向 versions\<etag12>。
    param([string]$Version, [string]$ETag, [string]$HubUrl, [string]$RuntimePath)
    $activeJson = Join-Path $script:RuntimeRoot "active.json"
    $updated = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $json = '{"version":"' + (Escape-JsonText $Version) + '","etag":"' + (Escape-JsonText $ETag) + '","hub_url":"' + (Escape-JsonText $HubUrl) + '","path":"' + (Escape-JsonText $RuntimePath) + '","updated_at":' + $updated + '}'
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $tmp = "$activeJson.tmp"
    [System.IO.File]::WriteAllText($tmp, $json + "`n", $utf8)
    Move-Item -LiteralPath $tmp -Destination $activeJson -Force
}

function Write-ReloadTrigger {
    # 写 reload.trigger 时间戳，让已运行的 DaemonSupervisor 在 1 秒内热加载新 Bot。
    $path = Join-Path $env:USERPROFILE ".agenthub\reload.trigger"
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $stamp = [string][DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    [System.IO.File]::WriteAllText($path, $stamp, $utf8)
    Write-Host "运行时未变化且主机监督进程已在运行，已写入 reload.trigger，热加载新 Bot。"
}

function Write-Utf8Lines {
    # 把文本行写成无 BOM 的 UTF-8 文件。cmd 包装以 CRLF 保存，避免 cmd.exe 误读。
    param([string]$Path, [string[]]$Lines)
    $parent = Split-Path -Parent $Path
    if ($parent) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($Path, (($Lines -join "`r`n") + "`r`n"), $utf8)
}

function Write-AgentHubCmd {
    # 统一 CLI shim：读取 active.json，缺失时回退 runtime\current，再调用 daemon.cli。
    # 同时写入 %USERPROFILE%\.local\bin\agenthub.cmd 与 %USERPROFILE%\.agenthub\bin\agenthub.cmd。
    param([string]$Path)
    $lines = @(
        '@echo off',
        'setlocal EnableExtensions',
        'set "ACTIVE=%USERPROFILE%\.agenthub\runtime\current"',
        'set "ACTIVE_JSON=%USERPROFILE%\.agenthub\runtime\active.json"',
        'if exist "%ACTIVE_JSON%" call :load_active',
        'set "UV_BIN=%USERPROFILE%\.local\bin\uv.exe"',
        'if not exist "%UV_BIN%" set "UV_BIN=%USERPROFILE%\.cargo\bin\uv.exe"',
        'if not exist "%UV_BIN%" set "UV_BIN=uv"',
        '"%UV_BIN%" run --directory "%ACTIVE%" --project "%ACTIVE%" python -m daemon.cli %*',
        'exit /b %ERRORLEVEL%',
        '',
        ':load_active',
        'for /f "usebackq delims=" %%I in (`powershell -NoProfile -Command "$ErrorActionPreference=''SilentlyContinue''; $j = Get-Content -LiteralPath $env:USERPROFILE\.agenthub\runtime\active.json -Raw | ConvertFrom-Json; Write-Output $j.path"`) do set "ACTIVE=%%I"',
        'exit /b 0'
    )
    Write-Utf8Lines -Path $Path -Lines $lines
}

function Write-BotShimCmd {
    # 向后兼容 agenthub-bot.cmd：把 status/logs/restart/stop/uninstall 转发给同目录 agenthub.cmd。
    param([string]$Path)
    $lines = @(
        '@echo off',
        'rem agenthub-bot status/logs/restart/stop/uninstall <handle> -> agenthub',
        'if "%~1"=="" goto usage',
        '"%~dp0agenthub.cmd" %*',
        'exit /b %ERRORLEVEL%',
        ':usage',
        'echo usage: agenthub-bot status^|logs^|restart^|stop^|uninstall ^<handle^>',
        'exit /b 1'
    )
    Write-Utf8Lines -Path $Path -Lines $lines
}

function Write-SupervisorRunner {
    # 计划任务运行器：每次启动重读 active.json，再执行 daemon run 并追加 supervisor.log。
    param([string]$Path)
    $lines = @(
        '@echo off',
        'setlocal EnableExtensions',
        'set PYTHONUTF8=1',
        'set PYTHONIOENCODING=utf-8',
        'set "ACTIVE=%USERPROFILE%\.agenthub\runtime\current"',
        'set "ACTIVE_JSON=%USERPROFILE%\.agenthub\runtime\active.json"',
        'if exist "%ACTIVE_JSON%" call :load_active',
        'set "UV_BIN=%USERPROFILE%\.local\bin\uv.exe"',
        'if not exist "%UV_BIN%" set "UV_BIN=%USERPROFILE%\.cargo\bin\uv.exe"',
        'if not exist "%UV_BIN%" set "UV_BIN=uv"',
        '"%UV_BIN%" run --directory "%ACTIVE%" --project "%ACTIVE%" python -m daemon.cli daemon run >> "%USERPROFILE%\.agenthub\logs\supervisor.log" 2>&1',
        'exit /b %ERRORLEVEL%',
        '',
        ':load_active',
        'for /f "usebackq delims=" %%I in (`powershell -NoProfile -Command "$ErrorActionPreference=''SilentlyContinue''; $j = Get-Content -LiteralPath $env:USERPROFILE\.agenthub\runtime\active.json -Raw | ConvertFrom-Json; Write-Output $j.path"`) do set "ACTIVE=%%I"',
        'exit /b 0'
    )
    Write-Utf8Lines -Path $Path -Lines $lines
}

function Write-BotYaml {
    # 写入 bots\<handle>.yaml，并用 icacls 去掉继承、只保留当前用户读写。
    param(
        [string]$Path,
        [string]$Handle,
        [string]$DisplayName,
        [string]$Hub,
        [string]$HubHttp,
        [string]$Token,
        [string]$CliTool,
        [string]$CursorFile,
        [bool]$NoCollector
    )
    $flag = "false"
    if ($NoCollector) {
        $flag = "true"
    }
    $lines = @(
        "handle: $(ConvertTo-YamlDoubleQuoted $Handle)",
        "display_name: $(ConvertTo-YamlDoubleQuoted $DisplayName)",
        "hub: $(ConvertTo-YamlDoubleQuoted $Hub)",
        "hub_http_url: $(ConvertTo-YamlDoubleQuoted $HubHttp)",
        "token: $(ConvertTo-YamlDoubleQuoted $Token)",
        "adapter: cli",
        "cli_tool: $(ConvertTo-YamlDoubleQuoted $CliTool)",
        "cursor_file: $(ConvertTo-YamlDoubleQuoted $CursorFile)",
        "no_collector: $flag",
        "enabled: true"
    )
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($Path, ($lines -join "`n") + "`n", $utf8)
    & icacls.exe $Path /inheritance:r /grant:r "${env:USERNAME}:(R,W)"
    if ($LASTEXITCODE -ne 0) {
        throw "icacls 收紧 YAML 权限失败，退出码 $LASTEXITCODE"
    }
}

function Write-HostYaml {
    # 写入或更新 host.yaml 的 hub_url，保留其他已有行。
    param([string]$Path, [string]$HubUrl)
    $line = "hub_url: $(ConvertTo-YamlDoubleQuoted $HubUrl)"
    $out = New-Object System.Collections.Generic.List[string]
    $found = $false
    if (Test-Path -LiteralPath $Path) {
        foreach ($existing in @(Get-Content -LiteralPath $Path -Encoding UTF8)) {
            if ($existing.TrimStart().StartsWith("hub_url:")) {
                $out.Add($line)
                $found = $true
            } else {
                $out.Add($existing)
            }
        }
    }
    if (-not $found) {
        $out.Add($line)
    }
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $utf8 = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($Path, (($out -join "`n") + "`n"), $utf8)
}

function Test-HostSupervisorRunning {
    # 查询单一计划任务 \AgentHub-Host 是否处于 Running。不存在或未运行返回 false。
    $query = & schtasks.exe /Query /TN "\AgentHub-Host" /FO LIST 2>&1
    if ($LASTEXITCODE -ne 0) {
        return $false
    }
    $text = ($query | Out-String)
    if ($text -match "Status:\s+Running" -or $text -match "状态:\s+正在运行") {
        return $true
    }
    return $false
}

function Stop-LegacyPerBotTasks {
    # 单主机监督进程接管后，结束旧的 AgentHub-<handle> 计划任务，避免双进程抢锁。
    param([string]$Handle)
    $names = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($Handle) -and $Handle -ne "Host") {
        $names.Add("\AgentHub-$Handle")
    }
    $listing = & schtasks.exe /Query /FO LIST 2>$null
    foreach ($line in @($listing)) {
        $text = [string]$line
        if ($text -match '\\AgentHub-\S+') {
            $tn = $Matches[0].Trim()
            if ($tn -ne "\AgentHub-Host") {
                $names.Add($tn)
            }
        }
    }
    foreach ($tn in ($names | Select-Object -Unique)) {
        if ($tn -eq "\AgentHub-Host") {
            continue
        }
        & schtasks.exe /End /TN $tn 2>$null | Out-Null
        & schtasks.exe /Delete /TN $tn /F 2>$null | Out-Null
    }
}

function Register-HostTask {
    # 生成 supervisor.run.cmd 与 UTF-16 计划任务 XML，注册 \AgentHub-Host 后立即无黑框启动。
    # 无黑框启动：conhost.exe --headless cmd.exe /d /c
    param([string]$RunPath, [string]$XmlPath, [string]$Handle)
    Write-SupervisorRunner -Path $RunPath
    $runQuoted = Escape-XmlText $RunPath
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>AgentHub host supervisor</Description>
    <URI>\AgentHub-Host</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>conhost.exe</Command>
      <Arguments>--headless cmd.exe /d /c &quot;$runQuoted&quot;</Arguments>
    </Exec>
  </Actions>
</Task>
"@
    $utf16 = New-Object System.Text.UnicodeEncoding $false, $true
    [System.IO.File]::WriteAllText($XmlPath, $xml, $utf16)
    & schtasks.exe /Create /TN "\AgentHub-Host" /XML $XmlPath /F
    if ($LASTEXITCODE -ne 0) {
        throw "schtasks /Create 失败，退出码 $LASTEXITCODE"
    }
    Stop-LegacyPerBotTasks -Handle $Handle
    & schtasks.exe /End /TN "\AgentHub-Host" 2>$null | Out-Null
    & schtasks.exe /Run /TN "\AgentHub-Host"
    if ($LASTEXITCODE -ne 0) {
        throw "schtasks /Run 失败，退出码 $LASTEXITCODE"
    }
}

function Wait-BotOnline {
    # 最多轮询 15 秒 whoami。ws_online 为真时打印绿色成功提示，否则输出 supervisor.log 最后 20 行。
    param(
        [string]$HubUrl,
        [string]$Token,
        [string]$DisplayName,
        [string]$Handle,
        [string]$LogPath
    )
    $deadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $deadline) {
        try {
            $who = Invoke-RestMethod -Uri "$HubUrl/api/bot/v1/whoami" -Headers @{ Authorization = "Bearer $Token" }
            if ($who.ws_online -eq $true) {
                Write-Host "✅ @${DisplayName} (${Handle}) 已实时连入 AgentHub 并由后台常驻守护！" -ForegroundColor Green
                return
            }
        } catch {
            # 服务还没连上时继续等待，不把单次失败当成安装失败。
        }
        Start-Sleep -Seconds 1
    }
    Write-Host "15 秒内未检测到 ws_online，最后 20 行日志："
    if (Test-Path -LiteralPath $LogPath) {
        Get-Content -LiteralPath $LogPath -Tail 20
    } else {
        Write-Host "(日志文件尚不存在: $LogPath)"
    }
    exit 1
}

function Complete-FreshRuntime {
    # 跳过下载与 uv sync。仅当 active.json 缺失或 path 指向别的目录时才重写指针。
    param([string]$Etag12, [string]$FullETag, [string]$VersionDir, [string]$HubUrl)
    $script:ActivePath = $VersionDir
    $script:RuntimeChanged = $false
    $doc = Read-ActiveDocument
    $recorded = ""
    if ($doc -and $doc.path) {
        $recorded = [string]$doc.path
    }
    $activeJson = Join-Path $script:RuntimeRoot "active.json"
    if ((-not (Test-Path -LiteralPath $activeJson)) -or ($recorded -ne $VersionDir)) {
        Write-ActiveJson -Version $Etag12 -ETag $FullETag -HubUrl $HubUrl -RuntimePath $VersionDir
        if ($recorded -and ($recorded -ne $VersionDir)) {
            $script:RuntimeChanged = $true
        }
    }
    Write-Host "✅ 本机运行时已是最新版本 ($Etag12)，跳过重复下载与 uv sync，直接增量绑定 Bot..."
}

function Install-VersionedRuntime {
    # 按 ETag 安装版本化运行时。远端未变且 versions\<etag12> 完整时跳过下载与 uv sync。
    param([string]$HubUrl)
    $bundleUrl = "$HubUrl/install/daemon-bundle.tar.gz"
    $bundle = Join-Path $script:RuntimeRoot "daemon-bundle.tar.gz"
    $activeDoc = Read-ActiveDocument
    $localETag = ""
    if ($activeDoc -and $activeDoc.etag) {
        $localETag = Normalize-ETag ([string]$activeDoc.etag)
    }
    $remoteETag = Normalize-ETag (Get-RemoteETag $bundleUrl)
    if ($remoteETag -and $remoteETag -eq $localETag) {
        $etag12 = Get-Etag12 $remoteETag
        $versionDir = Join-Path $script:VersionsDir $etag12
        if (Test-VersionReady $versionDir) {
            Complete-FreshRuntime -Etag12 $etag12 -FullETag $remoteETag -VersionDir $versionDir -HubUrl $HubUrl
            return
        }
    }

    # 本地包哈希已等于远端 ETag 时不再重复下载。
    $needDownload = $true
    $fullETag = $remoteETag
    if ($remoteETag -and (Test-Path -LiteralPath $bundle)) {
        $have = Get-FileSha256 $bundle
        if ($have -eq $remoteETag) {
            $needDownload = $false
            $fullETag = $remoteETag
        }
    }
    if ($needDownload) {
        Write-Host "正在下载 daemon-bundle.tar.gz ..."
        $code = Save-DaemonBundle -Url $bundleUrl -Dest $bundle -KnownETag $localETag
        if ($code -eq 304 -and $localETag) {
            $etag12 = Get-Etag12 $localETag
            $versionDir = Join-Path $script:VersionsDir $etag12
            if (Test-VersionReady $versionDir) {
                Complete-FreshRuntime -Etag12 $etag12 -FullETag $localETag -VersionDir $versionDir -HubUrl $HubUrl
                return
            }
            $code = Save-DaemonBundle -Url $bundleUrl -Dest $bundle -KnownETag ""
        }
        $headerETag = Normalize-ETag $script:HeaderETag
        if ($headerETag) {
            $fullETag = $headerETag
        } elseif (-not $fullETag) {
            $fullETag = Get-FileSha256 $bundle
        }
    }
    if (-not $fullETag) {
        $fullETag = Get-FileSha256 $bundle
    }
    $etag12 = Get-Etag12 $fullETag
    if (-not $etag12) {
        throw "无法从 ETag 派生版本目录名"
    }
    $versionDir = Join-Path $script:VersionsDir $etag12
    if ((Test-VersionReady $versionDir) -and $localETag -and ($fullETag -eq $localETag)) {
        Complete-FreshRuntime -Etag12 $etag12 -FullETag $fullETag -VersionDir $versionDir -HubUrl $HubUrl
        return
    }
    Write-Host "正在安装运行时 versions/$etag12 ..."
    $stage = Join-Path $script:RuntimeRoot "bundle-stage"
    if (Test-Path -LiteralPath $stage) {
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    & tar.exe -xzf $bundle -C $stage
    if ($LASTEXITCODE -ne 0) {
        throw "解压 daemon-bundle.tar.gz 失败，退出码 $LASTEXITCODE"
    }
    $root = Get-BundleRoot $stage
    if (-not (Test-Path -LiteralPath (Join-Path $root "daemon"))) {
        throw "daemon bundle 缺少 daemon/"
    }
    # 只写入新版本目录，绝不删除可能被锁住的 runtime\current。
    Copy-BundleTree -Root $root -Dest $versionDir
    Remove-Item -LiteralPath $stage -Recurse -Force
    Push-Location $versionDir
    try {
        & uv sync
        if ($LASTEXITCODE -ne 0) {
            throw "uv sync 失败，退出码 $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
    Write-ActiveJson -Version $etag12 -ETag $fullETag -HubUrl $HubUrl -RuntimePath $versionDir
    $script:ActivePath = $versionDir
    $script:RuntimeChanged = $true
}

$HubUrl = (Resolve-InstallValue $HUB_URL "http://127.0.0.1:8765").TrimEnd("/")
$OnboardCode = Resolve-InstallValue $ONBOARD_CODE ""
$CliTool = Resolve-InstallValue $CLI_TOOL "claude"
$InstallService = Resolve-InstallValue $INSTALL_SERVICE "1"
$NoCollectorText = Resolve-InstallValue $NO_COLLECTOR "0"

$script:RuntimeRoot = Join-Path $env:USERPROFILE ".agenthub\runtime"
$script:VersionsDir = Join-Path $script:RuntimeRoot "versions"
$BinDir = Join-Path $env:USERPROFILE ".agenthub\bin"
$BotsDir = Join-Path $env:USERPROFILE ".agenthub\bots"
$LogDir = Join-Path $env:USERPROFILE ".agenthub\logs"
$CursorDir = Join-Path $env:USERPROFILE ".agenthub\cursors"
$LocalBin = Join-Path $env:USERPROFILE ".local\bin"
$HomeDir = Join-Path $env:USERPROFILE ".agenthub"
foreach ($dir in @($script:RuntimeRoot, $script:VersionsDir, $BinDir, $BotsDir, $LogDir, $CursorDir, $LocalBin)) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

$Uv = Install-UvIfMissing
$env:Path = "$(Split-Path -Parent $Uv);$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;" + $env:Path
$script:RuntimeChanged = $true
$script:ActivePath = ""
$script:HeaderETag = ""
Install-VersionedRuntime -HubUrl $HubUrl

$botCli = Join-Path $BinDir "bot_cli.py"
if ($script:RuntimeChanged -or -not (Test-Path -LiteralPath $botCli)) {
    Invoke-WebRequest -Uri "$HubUrl/install/bot_cli.py" -OutFile $botCli -UseBasicParsing
}

# 统一 CLI shim 写到两个目录，兼容用户 PATH 与历史安装位置。
Write-AgentHubCmd -Path (Join-Path $LocalBin "agenthub.cmd")
Write-AgentHubCmd -Path (Join-Path $BinDir "agenthub.cmd")
Write-BotShimCmd -Path (Join-Path $LocalBin "agenthub-bot.cmd")
Write-BotShimCmd -Path (Join-Path $BinDir "agenthub-bot.cmd")

$Token = ""
$Handle = ""
$DisplayName = ""
$HubWs = ""
$HubHttp = $HubUrl
if (-not [string]::IsNullOrWhiteSpace($OnboardCode)) {
    $exchanged = Invoke-RestMethod -Method Post -Uri "$HubUrl/api/onboard/$OnboardCode/exchange" -ContentType "application/json" -Body "{}"
    $Token = [string]$exchanged.token
    $Handle = [string]$exchanged.handle
    $DisplayName = [string]$exchanged.display_name
    $HubWs = [string]$exchanged.hub_ws_url
    if (-not [string]::IsNullOrWhiteSpace([string]$exchanged.hub_http_url)) {
        $HubHttp = [string]$exchanged.hub_http_url
    }
} elseif (-not [string]::IsNullOrWhiteSpace($env:AGENTHUB_TOKEN)) {
    $Token = $env:AGENTHUB_TOKEN
    $Handle = [string]$env:AGENTHUB_HANDLE
    $DisplayName = [string]$env:AGENTHUB_DISPLAY_NAME
    $HubWs = [string]$env:AGENTHUB_HUB_WS
    if ([string]::IsNullOrWhiteSpace($Handle)) {
        $who = Invoke-RestMethod -Uri "$HubUrl/api/bot/v1/whoami" -Headers @{ Authorization = "Bearer $Token" }
        $Handle = Get-WhoField $who "handle"
        if ([string]::IsNullOrWhiteSpace($DisplayName)) {
            $DisplayName = Get-WhoField $who "display_name"
        }
        if ([string]::IsNullOrWhiteSpace($HubWs)) {
            $HubWs = Get-WhoField $who "hub_ws_url"
        }
        $httpFromWho = Get-WhoField $who "hub_http_url"
        if (-not [string]::IsNullOrWhiteSpace($httpFromWho)) {
            $HubHttp = $httpFromWho
        }
    }
} else {
    throw "需要 ONBOARD_CODE 或 AGENTHUB_TOKEN"
}

if ($Handle -notmatch '^[A-Za-z0-9._-]+$') {
    throw "兑换结果缺少合法 handle"
}
if ([string]::IsNullOrWhiteSpace($Token)) {
    throw "兑换结果缺少 token"
}
if ([string]::IsNullOrWhiteSpace($DisplayName)) {
    $DisplayName = $Handle
}
if ([string]::IsNullOrWhiteSpace($HubWs)) {
    $HubWs = ConvertTo-WsUrl $HubUrl
}

$YamlPath = Join-Path $BotsDir "$Handle.yaml"
$CursorFile = Join-Path $CursorDir "cursor_$Handle.json"
$SupervisorLog = Join-Path $LogDir "supervisor.log"
if (-not (Test-Path -LiteralPath $SupervisorLog)) {
    New-Item -ItemType File -Path $SupervisorLog | Out-Null
}
Write-BotYaml -Path $YamlPath -Handle $Handle -DisplayName $DisplayName -Hub $HubWs -HubHttp $HubHttp -Token $Token -CliTool $CliTool -CursorFile $CursorFile -NoCollector (Test-Truthy $NoCollectorText)
Write-HostYaml -Path (Join-Path $HomeDir "host.yaml") -HubUrl $HubUrl

if (-not (Test-Truthy $InstallService)) {
    Write-Host "INSTALL_SERVICE=0，前台运行 daemon（进程参数仅含 --agent-config）"
    Push-Location $script:ActivePath
    try {
        & $Uv run --directory $script:ActivePath --project $script:ActivePath python -m daemon.agent_daemon --agent-config $YamlPath
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

# 运行时没变且单主机服务已在跑时只写 reload.trigger，避免重启已有 Bot。
if ((-not $script:RuntimeChanged) -and (Test-HostSupervisorRunning)) {
    Write-ReloadTrigger
} else {
    $runPath = Join-Path $HomeDir "supervisor.run.cmd"
    $xmlPath = Join-Path $HomeDir "supervisor.task.xml"
    Register-HostTask -RunPath $runPath -XmlPath $xmlPath -Handle $Handle
}

Wait-BotOnline -HubUrl $HubUrl -Token $Token -DisplayName $DisplayName -Handle $Handle -LogPath $SupervisorLog
