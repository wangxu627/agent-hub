#!/bin/sh
# 文件用途：macOS / Linux 免 Clone 一键安装 AgentHub Daemon（Route A 版本化零锁运行时）。
# 主要内容：按 ETag 安装 ~/.agenthub/runtime/versions/<etag12>，写 active.json 与统一 agenthub shim，
# 单主机监督进程热加载新 Bot；绝不删除正在运行的 runtime/current。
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
AGENTHUB_HOME="$HOME_DIR/.agenthub"
RUNTIME_ROOT="$AGENTHUB_HOME/runtime"
CURRENT="$RUNTIME_ROOT/current"
VERSIONS_DIR="$RUNTIME_ROOT/versions"
BIN_DIR="$AGENTHUB_HOME/bin"
BOTS_DIR="$AGENTHUB_HOME/bots"
LOG_DIR="$AGENTHUB_HOME/logs"
CURSOR_DIR="$AGENTHUB_HOME/cursors"
LOCAL_BIN="$HOME_DIR/.local/bin"
SUPERVISOR_LOG="$LOG_DIR/supervisor.log"
ACTIVE=""
ETAG12=""
FULL_ETAG=""
RUNTIME_CHANGED=0
HEADER_ETAG=""
DOWNLOAD_CODE=""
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

# JSON 字符串转义，供 active.json 与 host.yaml 使用。
json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

# 去掉 ETag 的弱校验前缀与引号，并转成小写，便于和 active.json 比较。
normalize_etag() {
  value=$(printf '%s' "$1" | tr -d '\r' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
  case "$value" in
    [Ww]/\"*|[Ww]/*) value=${value#??} ;;
  esac
  value=$(printf '%s' "$value" | tr -d '"')
  printf '%s\n' "$value" | tr '[:upper:]' '[:lower:]'
}

# 从规范化 ETag 取前 12 位十六进制作为版本目录名。空输入返回空字符串。
etag12_of() {
  printf '%s' "$1" | tr -cd '0-9a-f' | cut -c1-12
}

# 从 active.json 读取一个字符串字段。文件不存在或字段缺失时返回空行，不视为失败。
read_active_field() {
  key="$1"
  file="$RUNTIME_ROOT/active.json"
  if [ ! -f "$file" ]; then
    printf '\n'
    return 0
  fi
  tr '\n' ' ' < "$file" | sed -n "s/.*\"${key}\"[[:space:]]*:[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p" | awk 'NR==1 { print; exit }'
  return 0
}

# 计算文件 SHA-256。服务端省略 ETag 时用它派生版本号。
sha256_file() {
  file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
    return 0
  fi
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
    return 0
  fi
  if command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$file" | awk '{print $NF}'
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$file"
    return 0
  fi
  echo "无法计算 SHA-256: $file" >&2
  return 1
}

# 版本目录可直接复用：同时存在 pyproject.toml 与 .venv。
version_dir_ready() {
  dir="$1"
  [ -n "$dir" ] && [ -f "$dir/pyproject.toml" ] && [ -d "$dir/.venv" ]
}

# 用 HTTP HEAD 读取远端 ETag。失败时返回空，由后续 If-None-Match GET 兜底。
query_remote_etag() {
  url="$1"
  hdr="$RUNTIME_ROOT/etag.headers"
  rm -f "$hdr"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSI --max-time 30 "$url" >"$hdr" 2>/dev/null || true
  elif command -v wget >/dev/null 2>&1; then
    wget -qS --spider --timeout=30 "$url" >"$hdr" 2>&1 || true
  else
    printf '\n'
    return 0
  fi
  raw=$(grep -i 'etag:' "$hdr" | head -n 1 | sed 's/.*[Ee][Tt][Aa][Gg]:[[:space:]]*//' | tr -d '\r' || true)
  printf '%s\n' "$raw"
}

# 下载 daemon-bundle.tar.gz。若带 If-None-Match 且服务端返回 304，不覆盖已有包。
# 成功时设置 DOWNLOAD_CODE 与 HEADER_ETAG。
download_bundle() {
  dest="$1"
  inm="$2"
  url="$HUB_URL/install/daemon-bundle.tar.gz"
  hdr="$RUNTIME_ROOT/bundle.headers"
  tmp="$dest.partial"
  rm -f "$hdr" "$tmp"
  HEADER_ETAG=""
  DOWNLOAD_CODE="000"
  if command -v curl >/dev/null 2>&1; then
    if [ -n "$inm" ]; then
      DOWNLOAD_CODE=$(curl -sS -D "$hdr" -o "$tmp" -w "%{http_code}" -H "If-None-Match: \"$inm\"" "$url" || printf '000')
    else
      DOWNLOAD_CODE=$(curl -sS -D "$hdr" -o "$tmp" -w "%{http_code}" "$url" || printf '000')
    fi
  elif command -v wget >/dev/null 2>&1; then
    if [ -n "$inm" ]; then
      wget -S -O "$tmp" --header="If-None-Match: \"$inm\"" "$url" >"$hdr" 2>&1 || true
    else
      wget -S -O "$tmp" "$url" >"$hdr" 2>&1 || true
    fi
    if grep -E -q 'HTTP/.* 304' "$hdr"; then
      DOWNLOAD_CODE="304"
    elif [ -s "$tmp" ]; then
      DOWNLOAD_CODE="200"
    fi
  else
    echo "需要 curl 或 wget 才能下载 $url" >&2
    return 1
  fi
  HEADER_ETAG=$(grep -i 'etag:' "$hdr" | head -n 1 | sed 's/.*[Ee][Tt][Aa][Gg]:[[:space:]]*//' | tr -d '\r' || true)
  if [ "$DOWNLOAD_CODE" = "200" ] && [ -s "$tmp" ]; then
    mv -f "$tmp" "$dest"
    return 0
  fi
  rm -f "$tmp"
  if [ "$DOWNLOAD_CODE" = "304" ]; then
    return 0
  fi
  echo "下载 daemon-bundle.tar.gz 失败 (HTTP $DOWNLOAD_CODE)" >&2
  return 1
}

# 把 bundle 解进指定版本目录。只覆盖该目录内文件，绝不 rm -rf 正在运行的 runtime/current。
extract_bundle_to() {
  dest="$1"
  bundle="$RUNTIME_ROOT/daemon-bundle.tar.gz"
  stage="$RUNTIME_ROOT/bundle-stage"
  rm -rf "$stage"
  mkdir -p "$stage" "$dest"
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
    rm -rf "$stage"
    return 1
  fi
  cp -R "$root"/. "$dest"/
  rm -rf "$stage"
}

# 原子写入 runtime/active.json。path 指向 versions/<etag12>，不指向可被锁住的 current。
write_active_json() {
  tmp="$RUNTIME_ROOT/active.json.tmp.$$"
  now=$(date +%s)
  printf '{"version":"%s","etag":"%s","hub_url":"%s","path":"%s","updated_at":%s}\n' \
    "$(json_escape "$ETAG12")" \
    "$(json_escape "$FULL_ETAG")" \
    "$(json_escape "$HUB_URL")" \
    "$(json_escape "$ACTIVE")" \
    "$now" >"$tmp"
  mv -f "$tmp" "$RUNTIME_ROOT/active.json"
}

# current 是符号链接或尚不存在时，原子指向新版本。已是真实目录则保持不动，避免打断旧进程。
update_current_symlink() {
  if [ -L "$CURRENT" ] || [ ! -e "$CURRENT" ]; then
    ln -sfn "$ACTIVE" "$CURRENT"
  fi
}

# 命中已安装版本时打印固定提示。路径不一致才重写 active.json，避免无谓重启已有 Bot。
mark_runtime_fresh() {
  RUNTIME_CHANGED=0
  update_current_symlink
  recorded_path=$(read_active_field path)
  if [ ! -f "$RUNTIME_ROOT/active.json" ] || [ "$recorded_path" != "$ACTIVE" ]; then
    write_active_json
    if [ -n "$recorded_path" ] && [ "$recorded_path" != "$ACTIVE" ]; then
      RUNTIME_CHANGED=1
    fi
  fi
  printf '✅ 本机运行时已是最新版本 (%s)，跳过重复下载与 uv sync，直接增量绑定 Bot...\n' "$ETAG12"
}

# 按 ETag 安装版本化运行时。远端未变且 versions/<etag12> 完整时跳过下载与 uv sync。
install_versioned_runtime() {
  bundle="$RUNTIME_ROOT/daemon-bundle.tar.gz"
  local_etag=$(normalize_etag "$(read_active_field etag)")
  remote_etag=$(normalize_etag "$(query_remote_etag "$HUB_URL/install/daemon-bundle.tar.gz")")
  if [ -n "$remote_etag" ] && [ "$remote_etag" = "$local_etag" ]; then
    ETAG12=$(etag12_of "$remote_etag")
    ACTIVE="$VERSIONS_DIR/$ETAG12"
    if version_dir_ready "$ACTIVE"; then
      FULL_ETAG="$remote_etag"
      mark_runtime_fresh
      return 0
    fi
  fi

  # 本地包哈希已等于远端 ETag 时不再重复下载。
  need_download=1
  if [ -n "$remote_etag" ] && [ -f "$bundle" ]; then
    have=$(sha256_file "$bundle" || true)
    if [ -n "$have" ] && [ "$have" = "$remote_etag" ]; then
      need_download=0
      FULL_ETAG="$remote_etag"
    fi
  fi
  if [ "$need_download" = "1" ]; then
    echo "正在下载 /install/daemon-bundle.tar.gz ..."
    download_bundle "$bundle" "$local_etag" || return 1
    if [ "$DOWNLOAD_CODE" = "304" ]; then
      if [ -n "$local_etag" ]; then
        ETAG12=$(etag12_of "$local_etag")
        ACTIVE="$VERSIONS_DIR/$ETAG12"
        if version_dir_ready "$ACTIVE"; then
          FULL_ETAG="$local_etag"
          mark_runtime_fresh
          return 0
        fi
      fi
      download_bundle "$bundle" "" || return 1
    fi
    header_etag=$(normalize_etag "$HEADER_ETAG")
    if [ -n "$header_etag" ]; then
      FULL_ETAG="$header_etag"
    elif [ -n "$remote_etag" ]; then
      FULL_ETAG="$remote_etag"
    else
      FULL_ETAG=$(sha256_file "$bundle")
    fi
  fi
  if [ -z "$FULL_ETAG" ]; then
    FULL_ETAG=$(sha256_file "$bundle")
  fi
  ETAG12=$(etag12_of "$FULL_ETAG")
  if [ -z "$ETAG12" ]; then
    echo "无法从 ETag 派生版本目录名" >&2
    return 1
  fi
  ACTIVE="$VERSIONS_DIR/$ETAG12"
  if version_dir_ready "$ACTIVE" && [ -n "$local_etag" ] && [ "$FULL_ETAG" = "$local_etag" ]; then
    mark_runtime_fresh
    return 0
  fi
  echo "正在安装运行时 versions/$ETAG12 ..."
  extract_bundle_to "$ACTIVE" || return 1
  PATH="$(dirname "$UV_BIN"):$PATH"
  export PATH
  (cd "$ACTIVE" && uv sync) || return 1
  write_active_json
  update_current_symlink
  RUNTIME_CHANGED=1
}

# 运行时未更新且 bot_cli.py 已存在时跳过下载。
ensure_bot_cli() {
  dest="$BIN_DIR/bot_cli.py"
  if [ "$RUNTIME_CHANGED" = "0" ] && [ -s "$dest" ]; then
    return 0
  fi
  download_file "$HUB_URL/install/bot_cli.py" "$dest"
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

# 用受管 Python 解析兑换或 whoami JSON，输出可被 sh source 的赋值。
# whoami 的身份字段可能在顶层，也可能嵌在 agent 对象里。
parse_identity_json() {
  json_path="$1"
  "$UV_BIN" run --directory "$ACTIVE" --project "$ACTIVE" python - "$json_path" <<'PY'
import json
import shlex
import sys

with open(sys.argv[1], "r", encoding="utf-8") as handle:
    data = json.load(handle)
if not isinstance(data, dict):
    data = {}
agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}

def pick(*keys):
    for source in (data, agent):
        for key in keys:
            value = source.get(key)
            if value is not None and str(value).strip():
                return str(value)
    return ""

pairs = {
    "EX_TOKEN": pick("token"),
    "EX_HANDLE": pick("handle", "agent_handle"),
    "EX_DISPLAY": pick("display_name", "displayName"),
    "EX_HUB_WS": pick("hub_ws_url", "hub_url", "hub"),
    "EX_HUB_HTTP": pick("hub_http_url"),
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

# 写入 bots/<handle>.yaml。敏感字段只出现在文件里，不进入进程参数。随后 chmod 600。
write_bot_yaml() {
  no_col="false"
  if is_true "$NO_COLLECTOR"; then
    no_col="true"
  fi
  AGENTHUB_WRITE_PATH="$YAML" \
  AGENTHUB_WRITE_HANDLE="$HANDLE" \
  AGENTHUB_WRITE_DISPLAY="$DISPLAY_NAME" \
  AGENTHUB_WRITE_HUB="$HUB_WS" \
  AGENTHUB_WRITE_HUB_HTTP="$HUB_HTTP" \
  AGENTHUB_WRITE_TOKEN="$TOKEN" \
  AGENTHUB_WRITE_TOOL="$CLI_TOOL" \
  AGENTHUB_WRITE_CURSOR="$CURSOR" \
  AGENTHUB_WRITE_NO_COLLECTOR="$no_col" \
  "$UV_BIN" run --directory "$ACTIVE" --project "$ACTIVE" python - <<'PY'
import os
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

payload = {
    "handle": os.environ["AGENTHUB_WRITE_HANDLE"],
    "display_name": os.environ["AGENTHUB_WRITE_DISPLAY"],
    "hub": os.environ["AGENTHUB_WRITE_HUB"],
    "hub_http_url": os.environ["AGENTHUB_WRITE_HUB_HTTP"],
    "token": os.environ["AGENTHUB_WRITE_TOKEN"],
    "adapter": "cli",
    "cli_tool": os.environ["AGENTHUB_WRITE_TOOL"],
    "cursor_file": os.environ["AGENTHUB_WRITE_CURSOR"],
    "no_collector": os.environ["AGENTHUB_WRITE_NO_COLLECTOR"] == "true",
    "enabled": True,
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

# 写入或更新 host.yaml 的 hub_url，保留其他已有键。
write_host_yaml() {
  host_file="$AGENTHUB_HOME/host.yaml"
  AGENTHUB_HOST_FILE="$host_file" \
  AGENTHUB_HOST_URL="$HUB_URL" \
  "$UV_BIN" run --directory "$ACTIVE" --project "$ACTIVE" python - <<'PY'
import os
from pathlib import Path

path = Path(os.environ["AGENTHUB_HOST_FILE"])
url = os.environ["AGENTHUB_HOST_URL"].replace("\\", "\\\\").replace('"', '\\"')
lines = []
if path.is_file():
    lines = path.read_text(encoding="utf-8").splitlines()
found = False
out = []
for line in lines:
    stripped = line.lstrip()
    if stripped.startswith("hub_url:"):
        out.append('hub_url: "%s"' % url)
        found = True
    else:
        out.append(line)
if not found:
    out.append('hub_url: "%s"' % url)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
PY
  chmod 600 "$host_file"
}

# 统一 CLI shim：~/.local/bin/agenthub。读取 runtime/active.json，缺失时回退 runtime/current。
write_agenthub_shim() {
  mkdir -p "$LOCAL_BIN"
  cat > "$LOCAL_BIN/agenthub" <<'EOF_SHIM'
#!/bin/sh
# 统一 agenthub CLI：按 active.json 选择版本化运行时，否则回退 runtime/current。
set -eu
HOME_DIR="${HOME:-$(printf '%s\n' ~)}"
ACTIVE_JSON="$HOME_DIR/.agenthub/runtime/active.json"
active="$HOME_DIR/.agenthub/runtime/current"
if [ -f "$ACTIVE_JSON" ]; then
  parsed=$(tr '\n' ' ' < "$ACTIVE_JSON" | sed -n 's/.*"path"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | awk 'NR==1 { print; exit }')
  if [ -n "$parsed" ] && [ -d "$parsed" ]; then
    active="$parsed"
  fi
fi
uv_bin=""
if [ -x "$HOME_DIR/.local/bin/uv" ]; then
  uv_bin="$HOME_DIR/.local/bin/uv"
elif [ -x "$HOME_DIR/.cargo/bin/uv" ]; then
  uv_bin="$HOME_DIR/.cargo/bin/uv"
elif command -v uv >/dev/null 2>&1; then
  uv_bin=$(command -v uv)
else
  echo "找不到 uv" >&2
  exit 1
fi
exec "$uv_bin" run --directory "$active" --project "$active" python -m daemon.cli "$@"
EOF_SHIM
  chmod 755 "$LOCAL_BIN/agenthub"
}

# 向后兼容 agenthub-bot：把 status/logs/restart/stop/uninstall <handle> 转发给统一 agenthub。
write_bot_wrapper() {
  mkdir -p "$LOCAL_BIN"
  cat > "$LOCAL_BIN/agenthub-bot" <<'EOF_WRAPPER'
#!/bin/sh
# AgentHub Bot 兼容包装：status / logs / restart / stop / uninstall <handle>
set -eu
ACTION="${1:-}"
HANDLE="${2:-}"
if [ -z "$ACTION" ] || [ -z "$HANDLE" ]; then
  echo "用法: agenthub-bot status|logs|restart|stop|uninstall <handle>" >&2
  exit 1
fi
HOME_DIR="${HOME:-$(printf '%s\n' ~)}"
exec "$HOME_DIR/.local/bin/agenthub" "$@"
EOF_WRAPPER
  chmod 755 "$LOCAL_BIN/agenthub-bot"
}

# 单主机监督进程是否已在运行。macOS 看 launchd PID，Linux 看 supervisor.pid 或 systemd。
supervisor_is_running() {
  case "$(uname -s)" in
    Darwin)
      launchctl list 2>/dev/null | awk '$3 == "fun.agenthub.supervisor" && $1 != "-" { found = 1 } END { exit found ? 0 : 1 }'
      ;;
    Linux)
      pidfile="$AGENTHUB_HOME/supervisor.pid"
      if [ -f "$pidfile" ]; then
        pid=$(tr -d '[:space:]' < "$pidfile" || true)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
          return 0
        fi
      fi
      if command -v systemctl >/dev/null 2>&1 && systemctl --user is-active --quiet agenthub-supervisor.service; then
        return 0
      fi
      return 1
      ;;
    *)
      return 1
      ;;
  esac
}

# 监督进程接管前卸下旧的按 Bot 服务，避免两个 Python 进程抢同一 Bot。
stop_legacy_posix() {
  case "$(uname -s)" in
    Darwin)
      for plist in "$HOME_DIR/Library/LaunchAgents"/fun.agenthub.bot.*.plist; do
        if [ -f "$plist" ]; then
          launchctl unload "$plist" >/dev/null 2>&1 || true
        fi
      done
      ;;
    Linux)
      if command -v systemctl >/dev/null 2>&1; then
        for unit in "$HOME_DIR/.config/systemd/user"/agenthub-bot-*.service; do
          if [ -f "$unit" ]; then
            systemctl --user disable --now "$(basename "$unit")" >/dev/null 2>&1 || true
          fi
        done
      fi
      for pidfile in "$BOTS_DIR"/*.pid; do
        if [ -f "$pidfile" ]; then
          pid=$(tr -d '[:space:]' < "$pidfile" || true)
          if [ -n "$pid" ]; then
            kill "$pid" 2>/dev/null || true
          fi
          rm -f "$pidfile"
        fi
      done
      ;;
  esac
}

# macOS：单一 LaunchAgent fun.agenthub.supervisor。日志写入 ~/.agenthub/logs/supervisor.log。
start_macos_supervisor() {
  plist="$HOME_DIR/Library/LaunchAgents/fun.agenthub.supervisor.plist"
  mkdir -p "$HOME_DIR/Library/LaunchAgents" "$LOG_DIR"
  : >> "$SUPERVISOR_LOG"
  shim_xml=$(xml_escape "$LOCAL_BIN/agenthub")
  log_xml=$(xml_escape "$SUPERVISOR_LOG")
  work_xml=$(xml_escape "$AGENTHUB_HOME")
  cat > "$plist" <<EOF_PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>fun.agenthub.supervisor</string>
  <key>ProgramArguments</key>
  <array>
    <string>${shim_xml}</string>
    <string>daemon</string>
    <string>run</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${work_xml}</string>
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
  stop_legacy_posix
  launchctl unload "$plist" >/dev/null 2>&1 || true
  launchctl load -w "$plist"
}

# 无 systemd 时降级为 nohup，并把 PID 写入 ~/.agenthub/supervisor.pid。
start_nohup_supervisor() {
  mkdir -p "$LOG_DIR"
  : >> "$SUPERVISOR_LOG"
  pidfile="$AGENTHUB_HOME/supervisor.pid"
  if [ -f "$pidfile" ]; then
    old=$(tr -d '[:space:]' < "$pidfile" || true)
    if [ -n "$old" ]; then
      kill "$old" 2>/dev/null || true
    fi
  fi
  nohup "$LOCAL_BIN/agenthub" daemon run >>"$SUPERVISOR_LOG" 2>&1 &
  echo $! > "$pidfile"
}

# Linux：优先 systemd --user 的 agenthub-supervisor.service，失败再 nohup。
start_linux_supervisor() {
  unit_dir="$HOME_DIR/.config/systemd/user"
  unit="$unit_dir/agenthub-supervisor.service"
  mkdir -p "$LOG_DIR"
  : >> "$SUPERVISOR_LOG"
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    mkdir -p "$unit_dir"
    shim_quoted="$LOCAL_BIN/agenthub"
    cat > "$unit" <<EOF_UNIT
[Unit]
Description=AgentHub Host Supervisor
After=network-online.target

[Service]
Type=simple
ExecStart="${shim_quoted}" daemon run
Restart=always
RestartSec=3
StandardOutput=append:${SUPERVISOR_LOG}
StandardError=append:${SUPERVISOR_LOG}

[Install]
WantedBy=default.target
EOF_UNIT
    stop_legacy_posix
    if systemctl --user daemon-reload && systemctl --user enable --now agenthub-supervisor.service; then
      systemctl --user restart agenthub-supervisor.service || true
      return 0
    fi
    echo "systemctl --user 启用失败，降级为 nohup" >&2
  fi
  stop_legacy_posix
  start_nohup_supervisor
}

# 写 reload.trigger 时间戳，让已运行的 DaemonSupervisor 在 1 秒内热加载新 Bot。
write_reload_trigger() {
  date +%s > "$AGENTHUB_HOME/reload.trigger"
  echo "运行时未变化且主机监督进程已在运行，已写入 reload.trigger，热加载新 Bot。"
}

# 最多轮询 15 秒。连上后打印绿色成功提示，否则输出 supervisor.log 最后 20 行。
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
  if [ -f "$SUPERVISOR_LOG" ]; then
    tail -n 20 "$SUPERVISOR_LOG" >&2 || true
  else
    echo "(日志文件尚不存在: $SUPERVISOR_LOG)" >&2
  fi
  return 1
}

case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*)
    echo "Windows 请运行 scripts/install_daemon.ps1" >&2
    exit 1
    ;;
esac

mkdir -p "$RUNTIME_ROOT" "$VERSIONS_DIR" "$BIN_DIR" "$BOTS_DIR" "$LOG_DIR" "$CURSOR_DIR" "$LOCAL_BIN"
UV_BIN=$(ensure_uv)
install_versioned_runtime
ensure_bot_cli
write_agenthub_shim
write_bot_wrapper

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
  HUB_HTTP="${EX_HUB_HTTP:-$HUB_URL}"
elif [ -n "${AGENTHUB_TOKEN:-}" ]; then
  TOKEN="$AGENTHUB_TOKEN"
  HANDLE="${AGENTHUB_HANDLE:-}"
  DISPLAY_NAME="${AGENTHUB_DISPLAY_NAME:-}"
  HUB_WS="${AGENTHUB_HUB_WS:-}"
  HUB_HTTP="$HUB_URL"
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
      if [ -n "${EX_HUB_HTTP:-}" ]; then
        HUB_HTTP="$EX_HUB_HTTP"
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
if [ -z "$HUB_HTTP" ]; then
  HUB_HTTP="$HUB_URL"
fi

YAML="$BOTS_DIR/${HANDLE}.yaml"
CURSOR="$CURSOR_DIR/cursor_${HANDLE}.json"
mkdir -p "$CURSOR_DIR" "$LOG_DIR"
: >> "$SUPERVISOR_LOG"
write_bot_yaml
write_host_yaml

if ! is_true "$INSTALL_SERVICE"; then
  echo "INSTALL_SERVICE=0，前台运行 daemon（进程参数仅含 --agent-config）"
  cd "$ACTIVE"
  exec "$UV_BIN" run --directory "$ACTIVE" --project "$ACTIVE" python -m daemon.agent_daemon --agent-config "$YAML"
fi

# 运行时没变且单主机服务已在跑时只触摸 reload.trigger，避免重启已有 Bot。
if [ "$RUNTIME_CHANGED" = "0" ] && supervisor_is_running; then
  write_reload_trigger
else
  case "$(uname -s)" in
    Darwin) start_macos_supervisor ;;
    Linux) start_linux_supervisor ;;
    *) start_nohup_supervisor ;;
  esac
fi

probe_online
