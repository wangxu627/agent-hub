#!/bin/sh
# 文件用途：macOS / Linux 免 Clone 一键安装 AgentHub Daemon。
# 主要内容：准备 uv 与运行时、兑换一次性配对码、写入 600 配置、注册 launchd/systemd（或 nohup），并做 15 秒在线探针。
# 既可被 Hub 替换占位符后通过 curl | sh 下发，也可在本地用环境变量覆盖后直接运行。

set -eu

# 与 WP-1 占位符严格一致。环境变量优先；未被替换的 __TOKEN__ 在下方回退为默认值。
HUB_URL="${AGENTHUB_URL:-__AGENTHUB_BASE_URL__}"
ONBOARD_CODE="${AGENTHUB_ONBOARD_CODE:-__ONBOARD_CODE__}"
CLI_TOOL="${AGENTHUB_TOOL:-__CLI_TOOL__}"
INSTALL_SERVICE="${AGENTHUB_SERVICE:-__INSTALL_SERVICE__}"
NO_COLLECTOR="${AGENTHUB_NO_COLLECTOR:-__NO_COLLECTOR__}"

# 占位符仍以 __ 开头或为空时，回退到安全默认值，保证本地直接运行也能工作。
resolve_placeholder() {
  current="$1"
  fallback="$2"
  if [ -z "$current" ] || [ "${current#__}" != "$current" ]; then
    printf '%s\n' "$fallback"
  else
    printf '%s\n' "$current"
  fi
}

HUB_URL=$(resolve_placeholder "$HUB_URL" "http://127.0.0.1:8765")
ONBOARD_CODE=$(resolve_placeholder "$ONBOARD_CODE" "")
CLI_TOOL=$(resolve_placeholder "$CLI_TOOL" "claude")
INSTALL_SERVICE=$(resolve_placeholder "$INSTALL_SERVICE" "1")
NO_COLLECTOR=$(resolve_placeholder "$NO_COLLECTOR" "0")
HUB_URL=$(printf '%s' "$HUB_URL" | sed 's:/*$::')

HOME_DIR="${HOME:-$(printf '%s\n' ~)}"
RUNTIME_ROOT="$HOME_DIR/.agenthub/runtime"
CURRENT="$RUNTIME_ROOT/current"
BIN_DIR="$HOME_DIR/.agenthub/bin"
BOTS_DIR="$HOME_DIR/.agenthub/bots"
LOG_DIR="$HOME_DIR/.agenthub/logs"
CURSOR_DIR="$HOME_DIR/.agenthub/cursors"
LOCAL_BIN="$HOME_DIR/.local/bin"
export PATH="$LOCAL_BIN:$HOME_DIR/.cargo/bin:$PATH"
umask 077

# 下载 URL 到目标文件。优先 curl，其次 wget。失败则返回非 0。
download_file() {
  url="$1"
  dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$url" -o "$dest"
    return $?
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -qO "$dest" "$url"
    return $?
  fi
  echo "需要 curl 或 wget 才能下载 $url" >&2
  return 1
}

# POST JSON 并输出响应体。用于一次性配对码兑换。
post_json() {
  url="$1"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL -X POST -H "Content-Type: application/json" -H "Accept: application/json" --data "{}" "$url"
    return $?
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -qO- --header="Content-Type: application/json" --header="Accept: application/json" --post-data="{}" "$url"
    return $?
  fi
  echo "需要 curl 或 wget 才能请求 $url" >&2
  return 1
}

# 带 Bearer Token 的 GET。探针失败时由调用方决定是否忽略退出码。
get_auth() {
  url="$1"
  token="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -sS -H "Authorization: Bearer ${token}" -H "Accept: application/json" "$url"
    return $?
  fi
  wget -qO- --header="Authorization: Bearer ${token}" --header="Accept: application/json" "$url"
}

# 判断安装开关是否为真。空值与未知值视为假。
is_true() {
  value=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$value" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

# XML 文本转义，避免家目录路径破坏 plist。
xml_escape() {
  printf '%s' "$1" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g; s/"/\&quot;/g'
}

# 在 PATH、~/.local/bin、~/.cargo/bin 中查找 uv；没有则安装官方单文件二进制。
ensure_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  if [ -x "$LOCAL_BIN/uv" ]; then
    printf '%s\n' "$LOCAL_BIN/uv"
    return 0
  fi
  if [ -x "$HOME_DIR/.cargo/bin/uv" ]; then
    printf '%s\n' "$HOME_DIR/.cargo/bin/uv"
    return 0
  fi
  echo "未检测到 uv，正在调用 Astral 官方安装脚本（无需 root）..." >&2
  mkdir -p "$RUNTIME_ROOT" "$LOCAL_BIN"
  installer="$RUNTIME_ROOT/uv-install.sh"
  download_file "https://astral.sh/uv/install.sh" "$installer" || return 1
  # 官方等价命令: curl -LsSf https://astral.sh/uv/install.sh | sh
  UV_INSTALL_DIR="$LOCAL_BIN" sh "$installer" || return 1
  if [ -x "$LOCAL_BIN/uv" ]; then
    printf '%s\n' "$LOCAL_BIN/uv"
    return 0
  fi
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  echo "uv 安装失败" >&2
  return 1
}

# 把 bundle 解压到 runtime/current，并在必要时剥掉唯一的顶层目录。
install_bundle() {
  bundle="$RUNTIME_ROOT/daemon-bundle.tar.gz"
  stage="$RUNTIME_ROOT/bundle-stage"
  download_file "$HUB_URL/install/daemon-bundle.tar.gz" "$bundle" || return 1
  rm -rf "$stage"
  mkdir -p "$stage"
  tar -xzf "$bundle" -C "$stage" || return 1
  root="$stage"
  if [ ! -f "$root/pyproject.toml" ]; then
    only=""
    for child in "$stage"/*; do
      if [ -d "$child" ]; then
        if [ -n "$only" ]; then
          only=""
          break
        fi
        only="$child"
      fi
    done
    if [ -n "$only" ] && [ -f "$only/pyproject.toml" ]; then
      root="$only"
    fi
  fi
  if [ ! -f "$root/pyproject.toml" ] || [ ! -d "$root/daemon" ]; then
    echo "daemon bundle 缺少 pyproject.toml 或 daemon/" >&2
    return 1
  fi
  rm -rf "$CURRENT"
  mkdir -p "$CURRENT"
  cp -R "$root"/. "$CURRENT"/
  rm -rf "$stage"
  # 把 uv 所在目录放进 PATH 后执行字面命令 uv sync，拉起 Python>=3.10 与依赖。
  PATH="$(dirname "$UV_BIN"):$PATH"
  export PATH
  (cd "$CURRENT" && uv sync) || return 1
}

# 用受管 Python 解析兑换或 whoami JSON，输出可被 sh source 的赋值。
parse_identity_json() {
  json_path="$1"
  "$UV_BIN" run --directory "$CURRENT" --project "$CURRENT" python - "$json_path" <<'PY'
import json
import shlex
import sys

with open(sys.argv[1], "r", encoding="utf-8") as handle:
    data = json.load(handle)
if not isinstance(data, dict):
    data = {}

def pick(*keys):
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return ""

pairs = {
    "EX_TOKEN": pick("token"),
    "EX_HANDLE": pick("handle", "agent_handle"),
    "EX_DISPLAY": pick("display_name", "displayName"),
    "EX_HUB_WS": pick("hub_ws_url", "hub_url", "hub"),
}
for key, value in pairs.items():
    print("%s=%s" % (key, shlex.quote(value)))
PY
}

# 把 HTTP(S) 基址转成 daemon 使用的 WebSocket 地址。
derive_ws_url() {
  base=$(printf '%s' "$1" | sed 's:/*$::')
  case "$base" in
    wss://*|ws://*) printf '%s\n' "$base" ;;
    https://*) printf 'wss://%s/ws/agent\n' "${base#https://}" ;;
    http://*) printf 'ws://%s/ws/agent\n' "${base#http://}" ;;
    *) printf 'ws://%s/ws/agent\n' "$base" ;;
  esac
}

# 写入 bots/<handle>.yaml。敏感字段只出现在文件里，不进入进程参数。
write_bot_yaml() {
  no_col="false"
  if is_true "$NO_COLLECTOR"; then
    no_col="true"
  fi
  AGENTHUB_WRITE_PATH="$YAML" \
  AGENTHUB_WRITE_HUB="$HUB_WS" \
  AGENTHUB_WRITE_TOKEN="$TOKEN" \
  AGENTHUB_WRITE_TOOL="$CLI_TOOL" \
  AGENTHUB_WRITE_CURSOR="$CURSOR" \
  AGENTHUB_WRITE_NO_COLLECTOR="$no_col" \
  "$UV_BIN" run --directory "$CURRENT" --project "$CURRENT" python - <<'PY'
import os
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

payload = {
    "hub": os.environ["AGENTHUB_WRITE_HUB"],
    "token": os.environ["AGENTHUB_WRITE_TOKEN"],
    "adapter": "cli",
    "cli_tool": os.environ["AGENTHUB_WRITE_TOOL"],
    "cursor_file": os.environ["AGENTHUB_WRITE_CURSOR"],
    "no_collector": os.environ["AGENTHUB_WRITE_NO_COLLECTOR"] == "true",
}
path = Path(os.environ["AGENTHUB_WRITE_PATH"])
path.parent.mkdir(parents=True, exist_ok=True)
if yaml is not None:
    text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
else:
    lines = []
    for key, value in payload.items():
        if isinstance(value, bool):
            lines.append("%s: %s" % (key, "true" if value else "false"))
        else:
            escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
            lines.append('%s: "%s"' % (key, escaped))
    text = "\n".join(lines) + "\n"
path.write_text(text, encoding="utf-8")
PY
  chmod 600 "$YAML"
}

# 生成 ~/.local/bin/agenthub-bot，支持 status/logs/restart/stop/uninstall。
write_wrapper() {
  mkdir -p "$LOCAL_BIN"
  cat > "$LOCAL_BIN/agenthub-bot" <<'EOF_WRAPPER'
#!/bin/sh
# AgentHub Bot 管理包装：status / logs / restart / stop / uninstall <handle>
set -eu
ACTION="${1:-}"
HANDLE="${2:-}"
if [ -z "$ACTION" ] || [ -z "$HANDLE" ]; then
  echo "用法: agenthub-bot status|logs|restart|stop|uninstall <handle>" >&2
  exit 1
fi
case "$HANDLE" in
  *[!A-Za-z0-9._-]*) echo "非法 handle" >&2; exit 1 ;;
esac
HOME_DIR="${HOME:-$(printf '%s\n' ~)}"
LOG="$HOME_DIR/.agenthub/logs/${HANDLE}.log"
YAML="$HOME_DIR/.agenthub/bots/${HANDLE}.yaml"
PIDFILE="$HOME_DIR/.agenthub/bots/${HANDLE}.pid"
PLIST="$HOME_DIR/Library/LaunchAgents/fun.agenthub.bot.${HANDLE}.plist"
UNIT="$HOME_DIR/.config/systemd/user/agenthub-bot-${HANDLE}.service"
CURRENT="$HOME_DIR/.agenthub/runtime/current"
export PATH="$HOME_DIR/.local/bin:$HOME_DIR/.cargo/bin:$PATH"

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  if [ -x "$HOME_DIR/.local/bin/uv" ]; then
    printf '%s\n' "$HOME_DIR/.local/bin/uv"
    return 0
  fi
  if [ -x "$HOME_DIR/.cargo/bin/uv" ]; then
    printf '%s\n' "$HOME_DIR/.cargo/bin/uv"
    return 0
  fi
  return 1
}

start_nohup() {
  uv_bin=$(find_uv) || { echo "找不到 uv" >&2; return 1; }
  mkdir -p "$(dirname "$LOG")"
  nohup "$uv_bin" run --directory "$CURRENT" --project "$CURRENT" python -m daemon.agent_daemon --agent-config "$YAML" >>"$LOG" 2>&1 &
  echo $! > "$PIDFILE"
}

case "$ACTION" in
  status)
    if [ -f "$PLIST" ]; then
      launchctl list | grep "fun.agenthub.bot.${HANDLE}" || echo "launchd 未加载"
    elif [ -f "$UNIT" ] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user status "agenthub-bot-${HANDLE}.service" --no-pager || true
    elif [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "nohup 运行中 pid=$(cat "$PIDFILE")"
    else
      echo "未运行"
      exit 1
    fi
    ;;
  logs)
    if [ ! -f "$LOG" ]; then
      echo "日志不存在: $LOG" >&2
      exit 1
    fi
    tail -n 80 "$LOG"
    ;;
  stop)
    if [ -f "$PLIST" ]; then
      launchctl unload "$PLIST" >/dev/null 2>&1 || true
    fi
    if [ -f "$UNIT" ] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user stop "agenthub-bot-${HANDLE}.service" >/dev/null 2>&1 || true
    fi
    if [ -f "$PIDFILE" ]; then
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE"
    fi
    ;;
  restart)
    if [ -f "$PLIST" ]; then
      launchctl unload "$PLIST" >/dev/null 2>&1 || true
      launchctl load -w "$PLIST"
    elif [ -f "$UNIT" ] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user restart "agenthub-bot-${HANDLE}.service"
    else
      if [ -f "$PIDFILE" ]; then
        kill "$(cat "$PIDFILE")" 2>/dev/null || true
      fi
      start_nohup
    fi
    ;;
  uninstall)
    if [ -f "$PLIST" ]; then
      launchctl unload "$PLIST" >/dev/null 2>&1 || true
      rm -f "$PLIST"
    fi
    if [ -f "$UNIT" ] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user disable --now "agenthub-bot-${HANDLE}.service" >/dev/null 2>&1 || true
      rm -f "$UNIT"
      systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
    if [ -f "$PIDFILE" ]; then
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE"
    fi
    rm -f "$YAML" "$HOME_DIR/.agenthub/bots/${HANDLE}.service-kind"
    echo "已卸载 agenthub-bot ${HANDLE}"
    ;;
  *)
    echo "未知命令: $ACTION" >&2
    exit 1
    ;;
esac
EOF_WRAPPER
  chmod 755 "$LOCAL_BIN/agenthub-bot"
}

# macOS：写 LaunchAgent，unload 旧项后 load -w。日志指向 ~/.agenthub/logs/<handle>.log。
start_launchd() {
  plist="$HOME_DIR/Library/LaunchAgents/fun.agenthub.bot.${HANDLE}.plist"
  mkdir -p "$HOME_DIR/Library/LaunchAgents" "$LOG_DIR"
  uv_xml=$(xml_escape "$UV_BIN")
  current_xml=$(xml_escape "$CURRENT")
  yaml_xml=$(xml_escape "$YAML")
  log_xml=$(xml_escape "$LOG")
  cat > "$plist" <<EOF_PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>fun.agenthub.bot.${HANDLE}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${uv_xml}</string>
    <string>run</string>
    <string>--directory</string>
    <string>${current_xml}</string>
    <string>--project</string>
    <string>${current_xml}</string>
    <string>python</string>
    <string>-m</string>
    <string>daemon.agent_daemon</string>
    <string>--agent-config</string>
    <string>${yaml_xml}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${current_xml}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${log_xml}</string>
  <key>StandardErrorPath</key>
  <string>${log_xml}</string>
</dict>
</plist>
EOF_PLIST
  launchctl unload "$plist" >/dev/null 2>&1 || true
  launchctl load -w "$plist"
  printf '%s\n' "launchd" > "$BOTS_DIR/${HANDLE}.service-kind"
}

# 无 systemd 时降级为 nohup。规格示例是 nohup ... >/dev/null 2>&1 &，这里改写入日志以便探针回看。
start_nohup() {
  mkdir -p "$LOG_DIR"
  nohup "$UV_BIN" run --directory "$CURRENT" --project "$CURRENT" python -m daemon.agent_daemon --agent-config "$YAML" >>"$LOG" 2>&1 &
  echo $! > "$BOTS_DIR/${HANDLE}.pid"
  printf '%s\n' "nohup" > "$BOTS_DIR/${HANDLE}.service-kind"
}

# Linux：优先 systemd --user；用户总线不可用时回退 nohup 并记录 pid。
start_linux() {
  unit_dir="$HOME_DIR/.config/systemd/user"
  unit="$unit_dir/agenthub-bot-${HANDLE}.service"
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    mkdir -p "$unit_dir" "$LOG_DIR"
    cat > "$unit" <<EOF_UNIT
[Unit]
Description=AgentHub Bot ${HANDLE}
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${CURRENT}
ExecStart="${UV_BIN}" run --directory "${CURRENT}" --project "${CURRENT}" python -m daemon.agent_daemon --agent-config "${YAML}"
Restart=always
RestartSec=3
StandardOutput=append:${LOG}
StandardError=append:${LOG}

[Install]
WantedBy=default.target
EOF_UNIT
    if systemctl --user daemon-reload && systemctl --user enable --now "agenthub-bot-${HANDLE}.service"; then
      printf '%s\n' "systemd" > "$BOTS_DIR/${HANDLE}.service-kind"
      return 0
    fi
    echo "systemctl --user 启用失败，降级为 nohup" >&2
  fi
  start_nohup
}

# 最多轮询 15 秒。连上后打印绿色成功提示，否则输出最后 20 行日志。
probe_online() {
  i=0
  while [ "$i" -lt 15 ]; do
    body=$(get_auth "$HUB_URL/api/bot/v1/whoami" "$TOKEN" || true)
    compact=$(printf '%s' "$body" | tr -d '[:space:]')
    case "$compact" in
      *'"ws_online":true'*)
        printf '\033[1;32m✅ @%s (%s) 已实时连入 AgentHub 并由后台常驻守护！\033[0m\n' "$DISPLAY_NAME" "$HANDLE"
        return 0
        ;;
    esac
    i=$((i + 1))
    sleep 1
  done
  echo "15 秒内未检测到 ws_online，最后 20 行日志：" >&2
  if [ -f "$LOG" ]; then
    tail -n 20 "$LOG" >&2 || true
  else
    echo "(日志文件尚不存在: $LOG)" >&2
  fi
  return 1
}

case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*)
    echo "Windows 请运行 scripts/install_daemon.ps1" >&2
    exit 1
    ;;
esac

mkdir -p "$RUNTIME_ROOT" "$BIN_DIR" "$BOTS_DIR" "$LOG_DIR" "$CURSOR_DIR" "$LOCAL_BIN"
UV_BIN=$(ensure_uv)
install_bundle
download_file "$HUB_URL/install/bot_cli.py" "$BIN_DIR/bot_cli.py"

if [ -n "$ONBOARD_CODE" ]; then
  exchange_file="$RUNTIME_ROOT/exchange.json"
  post_json "$HUB_URL/api/onboard/${ONBOARD_CODE}/exchange" > "$exchange_file"
  # shellcheck disable=SC1090
  eval "$(parse_identity_json "$exchange_file")"
  rm -f "$exchange_file"
  TOKEN="${EX_TOKEN:-}"
  HANDLE="${EX_HANDLE:-}"
  DISPLAY_NAME="${EX_DISPLAY:-$HANDLE}"
  HUB_WS="${EX_HUB_WS:-}"
elif [ -n "${AGENTHUB_TOKEN:-}" ]; then
  TOKEN="$AGENTHUB_TOKEN"
  HANDLE="${AGENTHUB_HANDLE:-}"
  DISPLAY_NAME="${AGENTHUB_DISPLAY_NAME:-}"
  HUB_WS="${AGENTHUB_HUB_WS:-}"
  if [ -z "$HANDLE" ]; then
    who_file="$RUNTIME_ROOT/whoami.json"
    get_auth "$HUB_URL/api/bot/v1/whoami" "$TOKEN" > "$who_file" || true
    if [ -s "$who_file" ]; then
      eval "$(parse_identity_json "$who_file")"
      HANDLE="${EX_HANDLE:-}"
      if [ -z "$DISPLAY_NAME" ]; then
        DISPLAY_NAME="${EX_DISPLAY:-}"
      fi
      if [ -z "$HUB_WS" ]; then
        HUB_WS="${EX_HUB_WS:-}"
      fi
    fi
    rm -f "$who_file"
  fi
else
  echo "需要 ONBOARD_CODE 或 AGENTHUB_TOKEN" >&2
  exit 1
fi

case "$HANDLE" in
  ""|*[!A-Za-z0-9._-]*)
    echo "兑换结果缺少合法 handle" >&2
    exit 1
    ;;
esac
if [ -z "$TOKEN" ]; then
  echo "兑换结果缺少 token" >&2
  exit 1
fi
if [ -z "$DISPLAY_NAME" ]; then
  DISPLAY_NAME="$HANDLE"
fi
if [ -z "$HUB_WS" ]; then
  HUB_WS=$(derive_ws_url "$HUB_URL")
fi

YAML="$BOTS_DIR/${HANDLE}.yaml"
CURSOR="$CURSOR_DIR/cursor_${HANDLE}.json"
LOG="$LOG_DIR/${HANDLE}.log"
mkdir -p "$CURSOR_DIR"
: >> "$LOG"
write_bot_yaml
write_wrapper

if ! is_true "$INSTALL_SERVICE"; then
  echo "INSTALL_SERVICE=0，前台运行 daemon（进程参数仅含 --agent-config）"
  cd "$CURRENT"
  exec "$UV_BIN" run --directory "$CURRENT" --project "$CURRENT" python -m daemon.agent_daemon --agent-config "$YAML"
fi

case "$(uname -s)" in
  Darwin) start_launchd ;;
  Linux) start_linux ;;
  *) start_nohup ;;
esac

probe_online
