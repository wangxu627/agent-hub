# 文件用途：Windows 免 Clone 一键安装 AgentHub Daemon，并注册无黑框计划任务。
# 主要内容：准备 uv 与运行时、兑换一次性配对码、icacls 收紧 YAML、用 conhost --headless 拉起常驻服务，并做 15 秒在线探针。
# 占位符与 install_daemon.sh / WP-1 保持一致；未被替换且仍以 __ 开头时回退环境变量或默认值。
$ErrorActionPreference = "Stop"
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
    $escaped = $Value.Replace('\', '\\').Replace('"', '\"')
    return '"' + $escaped + '"'
}

function Escape-XmlText {
    # 转义 XML 文本，供计划任务 Arguments 使用。返回转义后的字符串。
    param([string]$Text)
    return $Text.Replace('&', '&amp;').Replace('<', '&lt;').Replace('>', '&gt;').Replace('"', '&quot;')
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

function Invoke-Uv {
    # 在 runtime/current 中执行 uv，失败时抛出带退出码的异常。
    param([string]$UvPath, [string]$ProjectDir, [string[]]$UvArgs)
    & $UvPath @UvArgs
    if ($LASTEXITCODE -ne 0) {
        throw "uv $($UvArgs -join ' ') 失败，退出码 $LASTEXITCODE"
    }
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

function Write-BotYaml {
    # 写入 bots/<handle>.yaml，并用 icacls 去掉继承、只保留当前用户读写。
    param(
        [string]$Path,
        [string]$Hub,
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
        "hub: $(ConvertTo-YamlDoubleQuoted $Hub)",
        "token: $(ConvertTo-YamlDoubleQuoted $Token)",
        "adapter: cli",
        "cli_tool: $(ConvertTo-YamlDoubleQuoted $CliTool)",
        "cursor_file: $(ConvertTo-YamlDoubleQuoted $CursorFile)",
        "no_collector: $flag"
    )
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    [System.IO.File]::WriteAllText($Path, ($lines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding $false))
    & icacls.exe $Path /inheritance:r /grant:r "${env:USERNAME}:(R,W)"
    if ($LASTEXITCODE -ne 0) {
        throw "icacls 收紧 YAML 权限失败，退出码 $LASTEXITCODE"
    }
}

function Write-ManagerCmd {
    # 生成 %USERPROFILE%\.agenthub\bin\agenthub-bot.cmd，支持 status/logs/restart/stop/uninstall。
    param([string]$Path)
    $content = @'
@echo off
setlocal EnableExtensions
set "ACTION=%~1"
set "HANDLE=%~2"
if "%ACTION%"=="" goto usage
if "%HANDLE%"=="" goto usage
set "TASK=AgentHub-%HANDLE%"
set "LOG=%USERPROFILE%\.agenthub\logs\%HANDLE%.log"
set "YAML=%USERPROFILE%\.agenthub\bots\%HANDLE%.yaml"
set "RUNNER=%USERPROFILE%\.agenthub\bots\%HANDLE%.run.cmd"
set "TASKXML=%USERPROFILE%\.agenthub\bots\%HANDLE%.task.xml"
if /I "%ACTION%"=="status" goto do_status
if /I "%ACTION%"=="logs" goto do_logs
if /I "%ACTION%"=="restart" goto do_restart
if /I "%ACTION%"=="stop" goto do_stop
if /I "%ACTION%"=="uninstall" goto do_uninstall
goto usage

:do_status
schtasks /Query /TN "%TASK%" /FO LIST
exit /b %ERRORLEVEL%

:do_logs
if not exist "%LOG%" (
  echo 日志不存在: %LOG%
  exit /b 1
)
powershell -NoProfile -Command "Get-Content -LiteralPath '%LOG%' -Tail 80 -ErrorAction Stop"
exit /b %ERRORLEVEL%

:do_stop
schtasks /End /TN "%TASK%"
exit /b 0

:do_restart
schtasks /End /TN "%TASK%" >nul 2>&1
schtasks /Run /TN "%TASK%"
exit /b %ERRORLEVEL%

:do_uninstall
schtasks /End /TN "%TASK%" >nul 2>&1
schtasks /Delete /TN "%TASK%" /F
if exist "%YAML%" del /f /q "%YAML%"
if exist "%RUNNER%" del /f /q "%RUNNER%"
if exist "%TASKXML%" del /f /q "%TASKXML%"
echo 已卸载 %TASK%
exit /b 0

:usage
echo 用法: agenthub-bot status^|logs^|restart^|stop^|uninstall ^<handle^>
exit /b 1
'@
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    [System.IO.File]::WriteAllText($Path, $content.Replace("`n", "`r`n"), (New-Object System.Text.UTF8Encoding $false))
}

function Register-HeadlessTask {
    # 生成 run.cmd 与 UTF-16 计划任务 XML，注册后立即无黑框启动。
    param(
        [string]$Handle,
        [string]$UvPath,
        [string]$ProjectDir,
        [string]$YamlPath,
        [string]$LogPath,
        [string]$RunPath,
        [string]$XmlPath
    )
    $runLines = @(
        "@echo off",
        "setlocal",
        "set PYTHONUTF8=1",
        "set PYTHONIOENCODING=utf-8",
        "cd /d `"$ProjectDir`"",
        "`"$UvPath`" run --directory `"$ProjectDir`" --project `"$ProjectDir`" python -m daemon.agent_daemon --agent-config `"$YamlPath`" >> `"$LogPath`" 2>&1"
    )
    [System.IO.File]::WriteAllText($RunPath, ($runLines -join "`r`n") + "`r`n", (New-Object System.Text.UTF8Encoding $false))
    $runQuoted = Escape-XmlText $RunPath
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>AgentHub bot $Handle</Description>
    <URI>\AgentHub-$Handle</URI>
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
    & schtasks.exe /Create /TN "AgentHub-$Handle" /XML $XmlPath /F
    if ($LASTEXITCODE -ne 0) {
        throw "schtasks /Create 失败，退出码 $LASTEXITCODE"
    }
    & schtasks.exe /Run /TN "AgentHub-$Handle"
    if ($LASTEXITCODE -ne 0) {
        throw "schtasks /Run 失败，退出码 $LASTEXITCODE"
    }
}

function Wait-BotOnline {
    # 最多轮询 15 秒 whoami。ws_online 为真时打印绿色成功提示，否则输出最后 20 行日志。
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

$HubUrl = (Resolve-InstallValue $HUB_URL "http://127.0.0.1:8765").TrimEnd("/")
$OnboardCode = Resolve-InstallValue $ONBOARD_CODE ""
$CliTool = Resolve-InstallValue $CLI_TOOL "claude"
$InstallService = Resolve-InstallValue $INSTALL_SERVICE "1"
$NoCollectorText = Resolve-InstallValue $NO_COLLECTOR "0"

$RuntimeRoot = Join-Path $env:USERPROFILE ".agenthub\runtime"
$Current = Join-Path $RuntimeRoot "current"
$BinDir = Join-Path $env:USERPROFILE ".agenthub\bin"
$BotsDir = Join-Path $env:USERPROFILE ".agenthub\bots"
$LogDir = Join-Path $env:USERPROFILE ".agenthub\logs"
$CursorDir = Join-Path $env:USERPROFILE ".agenthub\cursors"
foreach ($dir in @($RuntimeRoot, $BinDir, $BotsDir, $LogDir, $CursorDir, (Join-Path $env:USERPROFILE ".local\bin"))) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

$Uv = Install-UvIfMissing
$env:Path = "$(Split-Path -Parent $Uv);$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;" + $env:Path

$bundle = Join-Path $RuntimeRoot "daemon-bundle.tar.gz"
Invoke-WebRequest -Uri "$HubUrl/install/daemon-bundle.tar.gz" -OutFile $bundle -UseBasicParsing
$stage = Join-Path $RuntimeRoot "bundle-stage"
if (Test-Path -LiteralPath $stage) {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $stage | Out-Null
& tar.exe -xzf $bundle -C $stage
if ($LASTEXITCODE -ne 0) {
    throw "解压 daemon-bundle.tar.gz 失败，退出码 $LASTEXITCODE"
}
$root = Get-BundleRoot $stage
if (Test-Path -LiteralPath $Current) {
    Remove-Item -LiteralPath $Current -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $Current | Out-Null
Copy-Item -Path (Join-Path $root "*") -Destination $Current -Recurse -Force
Remove-Item -LiteralPath $stage -Recurse -Force
Push-Location $Current
try {
    # 在 runtime/current 中执行 uv sync，拉起 Python>=3.10 与依赖。
    & uv sync
    if ($LASTEXITCODE -ne 0) {
        throw "uv sync 失败，退出码 $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

$botCli = Join-Path $BinDir "bot_cli.py"
Invoke-WebRequest -Uri "$HubUrl/install/bot_cli.py" -OutFile $botCli -UseBasicParsing

$Token = ""
$Handle = ""
$DisplayName = ""
$HubWs = ""
if (-not [string]::IsNullOrWhiteSpace($OnboardCode)) {
    $exchanged = Invoke-RestMethod -Method Post -Uri "$HubUrl/api/onboard/$OnboardCode/exchange" -ContentType "application/json" -Body "{}"
    $Token = [string]$exchanged.token
    $Handle = [string]$exchanged.handle
    $DisplayName = [string]$exchanged.display_name
    $HubWs = [string]$exchanged.hub_ws_url
} elseif (-not [string]::IsNullOrWhiteSpace($env:AGENTHUB_TOKEN)) {
    $Token = $env:AGENTHUB_TOKEN
    $Handle = [string]$env:AGENTHUB_HANDLE
    $DisplayName = [string]$env:AGENTHUB_DISPLAY_NAME
    $HubWs = [string]$env:AGENTHUB_HUB_WS
    if ([string]::IsNullOrWhiteSpace($Handle)) {
        $who = Invoke-RestMethod -Uri "$HubUrl/api/bot/v1/whoami" -Headers @{ Authorization = "Bearer $Token" }
        $Handle = [string]$who.handle
        if ([string]::IsNullOrWhiteSpace($DisplayName)) {
            $DisplayName = [string]$who.display_name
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
$LogPath = Join-Path $LogDir "$Handle.log"
$RunPath = Join-Path $BotsDir "$Handle.run.cmd"
$XmlPath = Join-Path $BotsDir "$Handle.task.xml"
if (-not (Test-Path -LiteralPath $LogPath)) {
    New-Item -ItemType File -Path $LogPath | Out-Null
}
Write-BotYaml -Path $YamlPath -Hub $HubWs -Token $Token -CliTool $CliTool -CursorFile $CursorFile -NoCollector (Test-Truthy $NoCollectorText)
Write-ManagerCmd -Path (Join-Path $BinDir "agenthub-bot.cmd")

if (-not (Test-Truthy $InstallService)) {
    Write-Host "INSTALL_SERVICE=0，前台运行 daemon（进程参数仅含 --agent-config）"
    Push-Location $Current
    try {
        & $Uv run --directory $Current --project $Current python -m daemon.agent_daemon --agent-config $YamlPath
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

Register-HeadlessTask -Handle $Handle -UvPath $Uv -ProjectDir $Current -YamlPath $YamlPath -LogPath $LogPath -RunPath $RunPath -XmlPath $XmlPath
Wait-BotOnline -HubUrl $HubUrl -Token $Token -DisplayName $DisplayName -Handle $Handle -LogPath $LogPath
