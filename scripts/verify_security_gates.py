#!/usr/bin/env python3
"""Compile, scan, and run the AgentHub zero-token security acceptance gates.

Personal project names are matched by SHA256 of their UTF-8 bytes so this
script does not repeat them. A hit fails the scan.
"""

from __future__ import annotations

import hashlib
import py_compile
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOTS = (ROOT / "server", ROOT / "daemon")

# SHA256(utf-8) of legacy personal tokens that must not remain in source.
# Lengths: 6, 12, 12, 17, 12.
_BANNED_BY_LENGTH: dict[int, set[str]] = {
    6: {
        "4b77e9b36dfc867a31a2e4cdf5650f45585101edd3345c15eb72d5afe827886a",
    },
    12: {
        "1e5e948b8150ee414ad9cd70ad6bba0776480f85c8956bb44392e18f87d8cc86",
        "c3ac60df68cd2ec1d72861ee73bfa603f2e3096b4157ef2b08a7896b9e8d3283",
        "7b7c5746195ad0476bea69b18efae5890123492ea1e005a8142046367f6d4b12",
    },
    17: {
        "b9bdfc49a8b28cc1ab6eb1e99092aaee33797fa568ce2f075eb4b4adee218d12",
    },
}

_GENERIC_PRIVACY_TERMS = frozenset({"password", "credential", "private key", "secret"})

_GATES = (
    "test_gate01_colleague_blocked_from_workspace_ledger_l0_and_abspath",
    "test_gate02_unverified_cli_and_custom_cmd_rejected_for_colleague",
    "test_gate03_missing_identity_spoofed_sender_and_dev_mode_blocked",
    "test_gate04_debounce_window_isolates_owner_and_colleague",
    "test_gate05_owner_in_group_room_does_not_leak_private_data",
    "test_gate06_unauth_api_blocked_and_ws_events_scoped_by_owner_and_room",
    "test_gate07_non_model_channels_zero_leak",
    "test_gate08_colleague_cannot_trigger_sandbox_prep_worktree",
    "test_gate09_reconnect_over_50_failure_no_cursor_advance_and_idempotency",
    "test_gate10_revoked_permissions_block_queued_and_active_sessions",
    "test_gate11_console_strictly_bound_to_real_owner_no_impersonation",
    "test_gate12_console_zero_hub_persistence_and_standard_privacy_guard",
    "test_gate13_onboard_code_one_time_ssrf_guard_and_botv1_isolation",
)


def _python_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        files.append(path)
    return sorted(files)


def compile_sources() -> list[str]:
    errors: list[str] = []
    for root in SOURCE_ROOTS:
        for path in _python_files(root):
            try:
                py_compile.compile(str(path), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"{path.relative_to(ROOT)}: {exc}")
    return errors


def scan_banned_tokens() -> list[str]:
    hits: list[str] = []
    windows = tuple(_BANNED_BY_LENGTH)
    for root in SOURCE_ROOTS:
        for path in _python_files(root):
            data = path.read_bytes()
            for length in windows:
                banned = _BANNED_BY_LENGTH[length]
                if len(data) < length:
                    continue
                for index in range(len(data) - length + 1):
                    digest = hashlib.sha256(data[index : index + length]).hexdigest()
                    if digest in banned:
                        hits.append(f"{path.relative_to(ROOT)}:{index}:sha256={digest}")
    return hits


def check_generic_privacy_terms() -> list[str]:
    sys.path.insert(0, str(ROOT))
    from daemon.collector.privacy import _GENERIC_PRIVATE_KEYWORDS

    found = tuple(_GENERIC_PRIVATE_KEYWORDS)
    if set(found) != _GENERIC_PRIVACY_TERMS:
        return [f"privacy keywords are not the generic set: {found!r}"]
    return []


def run_pytest() -> tuple[int, str]:
    command = [sys.executable, "-m", "pytest", "-v", "tests"]
    print("+", " ".join(command), flush=True)
    completed = subprocess.run(
        command,
        cwd=str(ROOT),
        text=True,
        capture_output=True,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    print(output, end="" if output.endswith("\n") or not output else "\n")
    return completed.returncode, output


def gate_status(pytest_output: str) -> dict[str, str]:
    status = {name: "FAIL" for name in _GATES}
    for line in pytest_output.splitlines():
        for name in _GATES:
            if name not in line:
                continue
            if " PASSED" in line:
                status[name] = "PASS"
            elif " FAILED" in line or " ERROR" in line:
                status[name] = "FAIL"
    return status


def run_web_build() -> tuple[str, int]:
    modules = ROOT / "web" / "node_modules"
    if not modules.is_dir():
        print("[SKIP] web/node_modules is absent; npm build not run")
        return "SKIP", 0
    # Windows 上 npm 多为 npm.cmd；which 失败时回退到 PATH 中的 npm，兼容 macOS/Linux。
    npm_bin = shutil.which("npm") or "npm"
    command = [npm_bin, "--prefix", "web", "run", "build"]
    print("+", " ".join(command), flush=True)
    completed = subprocess.run(command, cwd=str(ROOT), text=True)
    if completed.returncode != 0:
        return "FAIL", completed.returncode
    return "PASS", 0


def main() -> int:
    print("== 1. py_compile server/ and daemon/ ==")
    compile_errors = compile_sources()
    if compile_errors:
        print("[FAIL] syntax")
        for item in compile_errors:
            print(item)
    else:
        print("[PASS] syntax")

    print("== 2. banned-token scan and generic privacy terms ==")
    scan_hits = scan_banned_tokens()
    privacy_errors = check_generic_privacy_terms()
    if scan_hits or privacy_errors:
        print("[FAIL] source scan")
        for item in scan_hits + privacy_errors:
            print(item)
    else:
        print("[PASS] source scan")

    print("== 3. pytest ==")
    pytest_code, pytest_output = run_pytest()
    gates = gate_status(pytest_output)

    print("== 4. web build ==")
    web_status, web_code = run_web_build()

    print("== 13-gate summary ==")
    failed = False
    for index, name in enumerate(_GATES, start=1):
        mark = gates[name]
        print(f"[{mark}] Gate {index:02d} {name}")
        if mark != "PASS":
            failed = True
    print(f"[{'PASS' if not compile_errors else 'FAIL'}] py_compile")
    print(f"[{'PASS' if not scan_hits and not privacy_errors else 'FAIL'}] source scan")
    print(f"[{'PASS' if pytest_code == 0 else 'FAIL'}] pytest")
    print(f"[{web_status}] web build")

    if compile_errors or scan_hits or privacy_errors or pytest_code != 0 or web_code != 0 or failed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
