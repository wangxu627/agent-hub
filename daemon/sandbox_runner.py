"""Four-axis sandbox for colleague and public-channel execution.

Axes: readable files, environment variables, MCP/connectors, and network.
A tool that cannot be locked on all four is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from ipaddress import ip_address
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from urllib.parse import urlparse

# zero_tools: CLI flags remove file, shell, MCP, and web tools.
# os_sandbox: those flags are not sufficient, so an OS sandbox is mandatory.
VERIFIED_COLLEAGUE_TOOLS: Dict[str, str] = {
    "claude": "zero_tools",
    "omp": "zero_tools",
    "codex": "os_sandbox",
    "codebuddy": "os_sandbox",
    # grok / muse 靠原生只读旗标同时关掉文件、shell 与网页工具，可按 zero_tools 放行。
    "grok": "zero_tools",
    "muse": "zero_tools",
}

_TOOL_AUTH_ENV: Dict[str, tuple[str, ...]] = {
    "claude": ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
    "codebuddy": ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
    "codex": ("OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "omp": ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
    # 只保留该 CLI 自己的鉴权变量，其余密钥由 build_sanitized_env 丢弃。
    "grok": ("XAI_API_KEY", "GROK_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "muse": ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
}

_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_BLOCKED_ENV_EXACT = {
    "SSH_AUTH_SOCK",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "DATABASE_URL",
}
_BLOCKED_ENV_PREFIXES = ("AWS_", "AGENTHUB_", "TEAM_TODO_", "FALLBACK_")

_PRIVATE_NET_CIDRS = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
)

_SYSTEM_READ_ROOTS = (
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/Library",
    "/opt/homebrew",
    "/usr/local",
    "/opt",
    "/private/etc/ssl",
    "/private/etc",
    "/etc/ssl",
    "/dev",
    "/lib",
    "/lib64",
    # macOS /usr/bin/python3 is an xcrun shim into this toolchain. Colleague
    # acceptance probes and system Python need it readable; it is not a home directory.
    "/Applications/Xcode.app/Contents/Developer",
)


class SandboxUnavailableError(RuntimeError):
    """The colleague CLI cannot be isolated on this machine."""


def default_public_sandbox_dir() -> Path:
    return Path(os.path.join("~", ".agenthub", "public_sandbox")).expanduser()


def load_published_markdown(public_sandbox_dir: Optional[str], max_chars: int = 4500) -> str:
    """Read confirmed markdown under published/ only. drafts/ is never opened."""
    if max_chars <= 0:
        return ""
    root = Path(public_sandbox_dir).expanduser() if public_sandbox_dir else default_public_sandbox_dir()
    published = (root / "published").resolve()
    if not published.is_dir():
        return ""
    chunks: List[str] = []
    for path in sorted(published.glob("*.md")):
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not _is_relative_to(resolved, published):
            continue
        if not resolved.is_file():
            continue
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            chunks.append(text)
    combined = "\n\n".join(chunks).strip()
    if len(combined) > max_chars:
        return combined[:max_chars].rstrip()
    return combined


def os_sandbox_backend() -> Optional[str]:
    if sys.platform == "darwin" and os.path.isfile("/usr/bin/sandbox-exec"):
        return "sandbox-exec"
    if shutil.which("bwrap"):
        return "bwrap"
    return None


def is_private_or_loopback_host(host: str) -> bool:
    """True for loopback, link-local, and RFC1918 addresses."""
    value = (host or "").strip().strip("[]")
    if not value:
        return False
    if value.lower() in {"localhost", "localhost.localdomain"}:
        return True
    try:
        addr = ip_address(value)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


class SandboxRunner:
    def __init__(
        self,
        public_sandbox_dir: Optional[str],
        tool_key: str,
        isolated_root: Optional[str] = None,
        source_env: Optional[Dict[str, str]] = None,
        cli_executable: Optional[str] = None,
        allow_proxy: bool = True,
    ) -> None:
        self.public_sandbox_dir = str(
            Path(public_sandbox_dir).expanduser() if public_sandbox_dir else default_public_sandbox_dir()
        )
        self.tool_key = (tool_key or "").strip().lower()
        self.isolation_kind = VERIFIED_COLLEAGUE_TOOLS.get(self.tool_key, "")
        self.source_env = dict(source_env) if source_env is not None else dict(os.environ)
        self.cli_executable = cli_executable
        self.allow_proxy = bool(allow_proxy)
        self._root = Path(isolated_root) if isolated_root else None
        self.cwd_dir: Optional[Path] = None
        self.scratch_dir: Optional[Path] = None
        self.home_dir: Optional[Path] = None

    def published_dir(self) -> Path:
        return Path(self.public_sandbox_dir).expanduser() / "published"

    def load_published_context(self, max_chars: int = 4500) -> str:
        return load_published_markdown(self.public_sandbox_dir, max_chars=max_chars)

    def verify_isolation(self) -> None:
        if self.tool_key not in VERIFIED_COLLEAGUE_TOOLS:
            raise SandboxUnavailableError(
                f"{self.tool_key or 'unknown'} 不在同事自动响应白名单，已拒绝执行"
            )
        if self.isolation_kind == "os_sandbox" and os_sandbox_backend() is None:
            raise SandboxUnavailableError(
                f"{self.tool_key} 需要 sandbox-exec 或 bwrap 才能对同事开放，当前系统没有可用沙箱"
            )

    def prepare_isolated_dirs(self) -> tuple[Path, Path]:
        if self._root is None:
            self._root = Path(tempfile.mkdtemp(prefix="agenthub_pub_exec_"))
        else:
            self._root.mkdir(parents=True, exist_ok=True)
        self.cwd_dir = self._root / "cwd"
        self.scratch_dir = self._root / "scratch"
        self.home_dir = self._root / "home"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        return self.cwd_dir, self.home_dir

    def empty_mcp_config_path(self) -> Path:
        self.prepare_isolated_dirs()
        assert self.scratch_dir is not None
        path = self.scratch_dir / "empty_mcp.json"
        if not path.exists():
            path.write_text(json.dumps({"mcpServers": {}}, ensure_ascii=False), encoding="utf-8")
        return path

    def build_sanitized_env(self) -> Dict[str, str]:
        """Whitelist system keys plus one CLI's auth vars. Never copy the full environment."""
        self.prepare_isolated_dirs()
        assert self.home_dir is not None and self.scratch_dir is not None
        src = self.source_env
        env: Dict[str, str] = {
            "PATH": self._minimal_path(),
            "LANG": src.get("LANG") or "C.UTF-8",
            "LC_ALL": src.get("LC_ALL") or src.get("LANG") or "C.UTF-8",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "TERM": "dumb",
            "TMPDIR": str(self.scratch_dir),
            "HOME": str(self.home_dir),
            "TMP": str(self.scratch_dir),
            "TEMP": str(self.scratch_dir),
        }
        for key in _TOOL_AUTH_ENV.get(self.tool_key, ()):
            value = src.get(key)
            if value:
                env[key] = value
        if self.allow_proxy:
            for key in _PROXY_ENV:
                value = src.get(key)
                if value and not _proxy_targets_blocked(value):
                    env[key] = value
        for key in list(env):
            if key in _BLOCKED_ENV_EXACT or key.startswith(_BLOCKED_ENV_PREFIXES):
                env.pop(key, None)
        return env

    def render_sbpl(self) -> str:
        self.prepare_isolated_dirs()
        assert self.cwd_dir is not None and self.scratch_dir is not None and self.home_dir is not None
        home = str(Path.home())
        lines = [
            "(version 1)",
            "(deny default)",
            "(allow process-exec)",
            "(allow process-fork)",
            "(allow signal (target self))",
            "(allow sysctl-read)",
            "(allow mach-lookup)",
            "(allow ipc-posix-shm)",
            "(allow file-ioctl)",
            "(allow file-read-metadata)",
            "(allow file-map-executable)",
            "(allow system-socket)",
            # dyld stats the root directory itself. literal "/" does not grant child reads.
            '(allow file-read-data (literal "/"))',
        ]
        for root in _SYSTEM_READ_ROOTS:
            if os.path.exists(root):
                _sbpl_allow_read(lines, root)
        preboot = "/System/Volumes/Preboot"
        if os.path.isdir(preboot):
            _sbpl_allow_read(lines, preboot)
        # Last match wins: deny the real home, then re-allow only published/ and the empty dirs.
        lines.append(f'(deny file-read* (subpath "{_sbpl_quote(home)}"))')
        lines.append("(deny file-write*)")
        _sbpl_allow_read(lines, str(self.published_dir()))
        _sbpl_allow_read(lines, str(self.scratch_dir))
        _sbpl_allow_read(lines, str(self.cwd_dir))
        _sbpl_allow_read(lines, str(self.home_dir))
        _sbpl_allow_write(lines, str(self.scratch_dir))
        _sbpl_allow_write(lines, str(self.cwd_dir))
        _sbpl_allow_write(lines, str(self.home_dir))
        if self.cli_executable:
            exe_dir = str(Path(self.cli_executable).expanduser().resolve().parent)
            _sbpl_allow_read(lines, exe_dir)
        lines.extend(self._network_sbpl_lines())
        return "\n".join(lines) + "\n"

    def wrap_argv(self, argv: Sequence[str]) -> List[str]:
        self.verify_isolation()
        command = [str(part) for part in argv]
        backend = os_sandbox_backend()
        if backend == "sandbox-exec":
            self.prepare_isolated_dirs()
            assert self.scratch_dir is not None
            profile = self.scratch_dir / "isolate.sb"
            profile.write_text(self.render_sbpl(), encoding="utf-8")
            return ["/usr/bin/sandbox-exec", "-f", str(profile), *command]
        if backend == "bwrap":
            return self._bwrap_argv(command)
        if self.isolation_kind == "os_sandbox":
            raise SandboxUnavailableError("操作系统沙箱不可用")
        return command

    def _bwrap_argv(self, command: List[str]) -> List[str]:
        self.prepare_isolated_dirs()
        assert self.cwd_dir is not None
        bwrap = shutil.which("bwrap") or "bwrap"
        argv: List[str] = [bwrap, "--die-with-parent", "--unshare-pid"]
        for src in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ssl", "/etc/resolv.conf"):
            if os.path.exists(src):
                argv.extend(["--ro-bind", src, src])
        if os.path.isdir("/dev"):
            argv.extend(["--dev", "/dev"])
        if os.path.isdir("/proc"):
            argv.extend(["--proc", "/proc"])
        home = str(Path.home())
        argv.extend(["--tmpfs", home])
        published = self.published_dir()
        if published.is_dir():
            argv.extend(["--ro-bind", str(published), str(published)])
        if self.cli_executable:
            exe_dir = str(Path(self.cli_executable).expanduser().resolve().parent)
            if os.path.isdir(exe_dir) and not exe_dir.startswith(tuple(_SYSTEM_READ_ROOTS)):
                argv.extend(["--ro-bind", exe_dir, exe_dir])
        argv.extend(["--dir", str(self.cwd_dir), "--chdir", str(self.cwd_dir)])
        argv.extend(command)
        return argv

    def _minimal_path(self) -> str:
        parts: List[str] = []
        if self.cli_executable:
            parent = str(Path(self.cli_executable).expanduser().resolve().parent)
            if parent not in parts:
                parts.append(parent)
        for candidate in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
            if os.path.isdir(candidate) and candidate not in parts:
                parts.append(candidate)
        return os.pathsep.join(parts)

    def _network_sbpl_lines(self) -> List[str]:
        """Block loopback and, when seatbelt accepts it, RFC1918.

        Last match wins, so the broad allow comes first and the denies stay after it.
        An explicit proxy gateway is re-allowed last. Current macOS sandbox-exec only
        accepts host ``*`` or ``localhost`` in network addresses, so CIDR rules are
        emitted only when a probe shows this seatbelt can compile them. The intended
        ranges are always written into the profile text.
        """
        lines = ['(allow network-outbound (remote ip "*:*"))']
        if _seatbelt_supports_cidr():
            for cidr in _PRIVATE_NET_CIDRS:
                lines.append(f'(deny network-outbound (remote ip "{cidr}:*"))')
        else:
            lines.append(
                "; intended blocks when the seatbelt accepts CIDR hosts: "
                + " ".join(f"{cidr}" for cidr in _PRIVATE_NET_CIDRS)
            )
            lines.append('(deny network-outbound (remote ip "localhost:*"))')
        gateway = _configured_gateway(self.source_env if self.allow_proxy else {})
        if gateway:
            host, port = gateway
            sbpl_host = _sbpl_network_host(host, _seatbelt_supports_cidr())
            if sbpl_host:
                lines.append(f'(allow network-outbound (remote ip "{sbpl_host}:{port}"))')
        lines.append('(allow network-inbound (local ip "localhost:*"))')
        return lines


def _configured_gateway(env: Dict[str, str]) -> Optional[tuple[str, str]]:
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        raw = (env.get(key) or "").strip()
        if not raw:
            continue
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        host = parsed.hostname or ""
        if not host:
            continue
        port = str(parsed.port or (443 if parsed.scheme == "https" else 80))
        return host, port
    return None


def _proxy_targets_blocked(value: str) -> bool:
    """Allow only an explicit gateway. Reject a proxy that is missing a host."""
    raw = (value or "").strip()
    if not raw:
        return True
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    return not bool(parsed.hostname)


def _sbpl_quote(path: str) -> str:
    return path.replace("\\", "\\\\").replace('"', '\\"')


def _sbpl_path_variants(path: str) -> List[str]:
    """Return the path as given and its resolved form. /tmp is /private/tmp on macOS."""
    raw = os.path.abspath(os.path.expanduser(path))
    variants = [raw]
    try:
        resolved = str(Path(raw).resolve())
    except OSError:
        resolved = raw
    if resolved not in variants:
        variants.append(resolved)
    return variants


def _sbpl_allow_read(lines: List[str], path: str) -> None:
    for variant in _sbpl_path_variants(path):
        lines.append(f'(allow file-read* (subpath "{_sbpl_quote(variant)}"))')


def _sbpl_allow_write(lines: List[str], path: str) -> None:
    for variant in _sbpl_path_variants(path):
        lines.append(f'(allow file-write* (subpath "{_sbpl_quote(variant)}"))')


_CIDR_FILTERS_OK: Optional[bool] = None


def _seatbelt_supports_cidr() -> bool:
    """True when sandbox-exec accepts a CIDR host. macOS 27 only allows * and localhost."""
    global _CIDR_FILTERS_OK
    if _CIDR_FILTERS_OK is not None:
        return _CIDR_FILTERS_OK
    if os_sandbox_backend() != "sandbox-exec":
        _CIDR_FILTERS_OK = False
        return False
    import subprocess
    import tempfile

    profile = (
        "(version 1)\n(deny default)\n"
        '(deny network-outbound (remote ip "127.0.0.0/8:*"))\n'
        "(allow process-exec)\n"
    )
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".sb", delete=False) as handle:
            handle.write(profile)
            path = handle.name
        result = subprocess.run(
            ["/usr/bin/sandbox-exec", "-f", path, "/usr/bin/true"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        err = result.stderr or ""
        _CIDR_FILTERS_OK = result.returncode != 65 and "host must be" not in err
    except (OSError, subprocess.SubprocessError):
        _CIDR_FILTERS_OK = False
    finally:
        try:
            os.unlink(path)
        except (OSError, UnboundLocalError):
            pass
    return _CIDR_FILTERS_OK


def _sbpl_network_host(host: str, cidr_ok: bool) -> Optional[str]:
    """Map a gateway host onto a filter this seatbelt can compile."""
    value = (host or "").strip().strip("[]")
    if not value:
        return None
    if value in {"*", "localhost"}:
        return value
    try:
        addr = ip_address(value)
    except ValueError:
        addr = None
    if addr is not None and addr.is_loopback:
        return "localhost"
    if cidr_ok:
        return value
    return None


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False
