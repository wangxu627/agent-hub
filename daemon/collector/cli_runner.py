"""Cross-platform headless CLI runner for local Agent summarization, MCP queries, and Q&A."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .privacy import DEFAULT_RUNTIME_DIR, INTERNAL_SENTINEL

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class LocalCLIRunner:
    """Invokes a local Agent CLI in isolated, read-only, non-interactive mode."""

    def __init__(
        self,
        cli_tool: str = "omp",
        model: str = "dbx-ai-gateway-chat/system.ai.deepseek-v4-1-flash-1017",
        cli_cmd: str = "",
        timeout: float = 120.0,
        runtime_dir: Optional[Path] = None,
    ) -> None:
        self.cli_tool = (cli_tool or "omp").strip().lower()
        self.model = (model or "").strip()
        self.cli_cmd = (cli_cmd or "").strip()
        self.timeout = float(timeout)
        self.runtime_dir = Path(runtime_dir or DEFAULT_RUNTIME_DIR).expanduser()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _build_env() -> Dict[str, str]:
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        home = Path.home()
        extra_bins = [
            str(home / ".local" / "bin"),
            str(Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "omp"),
            str(Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "agy" / "bin"),
            str(Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "codebuddy" / "bin"),
            r"C:\nvm4w\nodejs",
            str(Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "npm"),
        ]
        if sys.platform == "darwin":
            extra_bins.extend(["/opt/homebrew/bin", "/usr/local/bin", str(home / ".npm-global" / "bin")])
        cur = env.get("PATH", "")
        add = [b for b in extra_bins if os.path.isdir(b) and b not in cur.split(os.pathsep)]
        if add:
            env["PATH"] = os.pathsep.join(add + ([cur] if cur else []))
        return env

    def _resolve_exe(self, exe_name: str, env: Dict[str, str]) -> Optional[str]:
        found = shutil.which(exe_name, path=env.get("PATH"))
        if found:
            return found
        return None

    def build_invocation(
        self,
        prompt: str,
        mcp_names: Optional[List[str]] = None,
    ) -> Tuple[List[str], Optional[bytes]]:
        """Build (argv, stdin_bytes) for the configured local CLI tool."""
        tagged_prompt = prompt if INTERNAL_SENTINEL in prompt else f"{INTERNAL_SENTINEL}\n{prompt}"

        if self.cli_cmd:
            parts = shlex.split(self.cli_cmd, posix=(os.name != "nt"))
            parts = [p.strip("\"'") if (len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"')) else p for p in parts]
            if any("{prompt}" in p for p in parts):
                return [p.replace("{prompt}", tagged_prompt[:6500]) for p in parts], None
            return parts, tagged_prompt.encode("utf-8")

        tool = self.cli_tool
        if tool == "omp":
            args = ["omp", "-p", "--no-session"]
            if mcp_names:
                args.extend(["--only-mcp", ",".join(mcp_names), "--approval-mode", "yolo"])
            else:
                args.extend(["--no-tools", "--no-extensions", "--no-skills", "--no-rules", "--no-context-files"])
            if self.model:
                args.extend(["--model", self.model])
            return args, tagged_prompt.encode("utf-8")

        if tool == "claude":
            args = ["claude", "-p", "--allowedTools", ""]
            if self.model:
                args.extend(["--model", self.model])
            return args, tagged_prompt.encode("utf-8")

        if tool == "codex":
            args = ["codex", "exec", "--sandbox", "read-only"]
            if self.model:
                args.extend(["-m", self.model])
            args.append("-")
            return args, tagged_prompt.encode("utf-8")

        if tool == "codebuddy":
            return ["codebuddy", "-p", "--allowedTools", "Read,Grep,Glob"], tagged_prompt.encode("utf-8")

        if tool == "zcode":
            return ["zcode", "-p"], tagged_prompt.encode("utf-8")

        if tool == "mcode":
            return ["mcode", "exec", "--permission", "smart", tagged_prompt[:6500]], None

        if tool == "agy":
            return ["agy", "-p", tagged_prompt[:6500], "--mode", "plan"], None

        if tool == "gemini":
            return ["gemini", "-p"], tagged_prompt.encode("utf-8")

        if tool == "copilot":
            args = ["copilot", "-s", "--no-color", "--no-ask-user", "--no-custom-instructions"]
            if self.model:
                args.extend(["--model", self.model])
            args.extend(["-p", tagged_prompt[:6500]])
            return args, None

        if tool == "opencode":
            args = ["opencode", "run", "--pure"]
            if self.model:
                args.extend(["-m", self.model])
            args.append(tagged_prompt[:6500])
            return args, None

        raise ValueError(f"Unsupported local CLI tool: {self.cli_tool}")

    def run_prompt(self, prompt: str, mcp_names: Optional[List[str]] = None) -> str:
        """Run prompt synchronously and return stdout text (raises RuntimeError on failure)."""
        env = self._build_env()
        argv, stdin_bytes = self.build_invocation(prompt, mcp_names=mcp_names)
        resolved = self._resolve_exe(argv[0], env)
        if not resolved:
            raise RuntimeError(f"Executable not found for CLI '{argv[0]}'")

        cmd = [resolved, *argv[1:]]
        if os.name == "nt":
            ext = Path(resolved).suffix.lower()
            if ext in (".cmd", ".bat"):
                cmd = ["cmd.exe", "/d", "/c", *cmd]
            elif ext == ".ps1":
                cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *cmd]

        kwargs: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": str(self.runtime_dir),
            "env": env,
            "timeout": self.timeout,
        }
        if stdin_bytes is not None:
            kwargs["input"] = stdin_bytes
        else:
            kwargs["stdin"] = subprocess.DEVNULL
        if NO_WINDOW:
            kwargs["creationflags"] = NO_WINDOW

        try:
            proc = subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"CLI '{self.cli_tool}' timed out after {self.timeout:.0f}s") from exc

        stdout = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 and not stdout:
            raise RuntimeError(f"CLI '{self.cli_tool}' failed (exit={proc.returncode}): {stderr[:300]}")
        return stdout
