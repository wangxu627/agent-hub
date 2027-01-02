"""Unit tests for the official `agenthub` CLI (`daemon/cli.py`)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daemon import cli


def _make_bundle_tar_gz(files: Dict[str, bytes]) -> Tuple[bytes, str]:
    """Build an in-memory daemon-bundle.tar.gz and return (bytes, sha256_etag)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 0
            tf.addfile(info, io.BytesIO(content))
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


class _MockHubState:
    def __init__(self) -> None:
        self.exchanges: Dict[str, Dict[str, Any]] = {}
        self.whoami_by_token: Dict[str, Dict[str, Any]] = {}
        self.whoami_calls: int = 0
        self.bundle_bytes: bytes = b""
        self.bundle_etag: str = ""
        self.bundle_requests: List[Dict[str, Any]] = []


@pytest.fixture()
def mock_hub() -> Any:
    """Spin up a lightweight local HTTP server emulating AgentHub onboarding, whoami & bundle routes."""
    state = _MockHubState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            if self.path.startswith("/api/onboard/") and self.path.endswith("/exchange"):
                code = self.path[len("/api/onboard/") : -len("/exchange")]
                if code in state.exchanges:
                    payload = dict(state.exchanges[code])
                    payload.setdefault("hub_http_url", f"http://127.0.0.1:{self.server.server_port}")
                    payload.setdefault("hub_ws_url", f"ws://127.0.0.1:{self.server.server_port}/ws/agent")
                    self._send_json(200, payload)
                    return
                self._send_json(410, {"error": "配对码无效", "error_code": "ONBOARD_CODE_INVALID"})
                return
            self._send_json(404, {"error": "not found"})

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/bot/v1/whoami":
                state.whoami_calls += 1
                auth = self.headers.get("Authorization") or ""
                token = auth[len("Bearer ") :] if auth.startswith("Bearer ") else ""
                if token in state.whoami_by_token:
                    resp = state.whoami_by_token[token]
                    if callable(resp):
                        resp = resp(state.whoami_calls)
                    self._send_json(200, resp)
                    return
                self._send_json(401, {"error": "unauthorized"})
                return

            if self.path == "/install/daemon-bundle.tar.gz":
                inm = (self.headers.get("If-None-Match") or "").strip()
                state.bundle_requests.append({"if_none_match": inm})
                etag_header = f'"{state.bundle_etag}"'
                if inm and (inm == etag_header or inm.strip('"') == state.bundle_etag):
                    self.send_response(304)
                    self.send_header("ETag", etag_header)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("ETag", etag_header)
                self.send_header("Content-Length", str(len(state.bundle_bytes)))
                self.end_headers()
                self.wfile.write(state.bundle_bytes)
                return

            self._send_json(404, {"error": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base_url, state
    finally:
        server.shutdown()
        server.server_close()


def _run_cli(argv: List[str], capsys: pytest.CaptureFixture[str]) -> Tuple[int, str, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. setup & add tests
# ---------------------------------------------------------------------------


def test_setup_exchanges_onboard_code_writes_secret_yaml_and_never_leaks_token(
    tmp_path: Path,
    mock_hub: Tuple[str, _MockHubState],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_url, state = mock_hub
    secret_token = "agt_super_secret_token_alpha_12345"
    state.exchanges["code-alpha"] = {
        "ok": True,
        "handle": "alpha_bot",
        "display_name": "Alpha",
        "token": secret_token,
        "cli_tool": "codex",
        "no_collector": False,
    }
    state.whoami_by_token[secret_token] = {
        "agent": {"handle": "alpha_bot", "display_name": "Alpha"},
        "ws_online": True,
    }

    tightened: List[Path] = []
    orig_tighten = cli._tighten_secret_permissions

    def spy_tighten(p: Path) -> None:
        tightened.append(p)
        orig_tighten(p)

    monkeypatch.setattr(cli, "_tighten_secret_permissions", spy_tighten)
    monkeypatch.setattr(cli, "WAIT_ONLINE_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(cli, "WAIT_ONLINE_TIMEOUT", 1.0)
    # Pretend supervisor is already running so setup touches reload.trigger without registering real OS task.
    monkeypatch.setattr(cli, "is_supervisor_running", lambda h: (True, 4242))

    home = tmp_path / "ah_home"
    code, out, err = _run_cli(
        ["--home", str(home), "setup", "code-alpha", "--hub", base_url, "--json"],
        capsys,
    )
    assert code == 0, err
    assert secret_token not in out
    assert secret_token not in err

    data = json.loads(out)
    assert data["ok"] is True
    assert data["handle"] == "alpha_bot"
    assert data["display_name"] == "Alpha"
    assert data["cli_tool"] == "codex"
    assert data["ws_online"] is True
    assert "token" not in data

    bot_yaml = home / "bots" / "alpha_bot.yaml"
    assert bot_yaml.is_file()
    assert bot_yaml in tightened
    if os.name != "nt":
        mode = stat.S_IMODE(bot_yaml.stat().st_mode)
        assert mode == 0o600

    cfg = yaml.safe_load(bot_yaml.read_text(encoding="utf-8"))
    assert cfg["handle"] == "alpha_bot"
    assert cfg["display_name"] == "Alpha"
    assert cfg["token"] == secret_token
    assert cfg["hub"] == f"{base_url.replace('http://', 'ws://')}/ws/agent"
    assert cfg["hub_http_url"] == base_url
    assert cfg["adapter"] == "cli"
    assert cfg["cli_tool"] == "codex"
    assert cfg["enabled"] is True
    assert cfg["no_collector"] is False

    # host.yaml persisted hub_url and reload.trigger touched
    host_cfg = yaml.safe_load((home / "host.yaml").read_text(encoding="utf-8"))
    assert host_cfg["hub_url"] == base_url
    assert (home / "reload.trigger").is_file()


def test_setup_with_token_discovers_identity_via_whoami(
    tmp_path: Path,
    mock_hub: Tuple[str, _MockHubState],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_url, state = mock_hub
    token = "agt_direct_token_999"
    state.whoami_by_token[token] = {
        "agent": {"handle": "token_bot", "display_name": "TokenBot"},
        "ws_online": True,
    }
    monkeypatch.setattr(cli, "WAIT_ONLINE_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(cli, "is_supervisor_running", lambda h: (True, 1111))

    home = tmp_path / "ah_token"
    code, out, err = _run_cli(
        ["--home", str(home), "setup", "--token", token, "--hub", base_url, "--tool", "claude"],
        capsys,
    )
    assert code == 0, err
    assert token not in out
    assert "✅ @TokenBot (token_bot)" in out
    assert (home / "bots" / "token_bot.yaml").is_file()


def test_add_infers_hub_from_host_yaml_and_active_json_and_existing_bot(
    tmp_path: Path,
    mock_hub: Tuple[str, _MockHubState],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_url, state = mock_hub
    monkeypatch.setattr(cli, "WAIT_ONLINE_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(cli, "is_supervisor_running", lambda h: (True, 7777))

    # Case A: infer from host.yaml
    home_a = tmp_path / "home_a"
    home_a.mkdir()
    (home_a / "host.yaml").write_text(f"hub_url: {base_url}\n", encoding="utf-8")
    tok_a = "agt_secret_beta_a"
    state.exchanges["code-beta-a"] = {
        "handle": "beta_a",
        "display_name": "Beta A",
        "token": tok_a,
        "cli_tool": "grok",
    }
    code, out, err = _run_cli(["--home", str(home_a), "add", "code-beta-a", "--no-wait", "--json"], capsys)
    assert code == 0, err
    assert tok_a not in out
    assert json.loads(out)["handle"] == "beta_a"
    assert (home_a / "reload.trigger").is_file()
    assert state.bundle_requests == []  # ZERO bundle download!

    # Case B: infer from runtime/active.json
    home_b = tmp_path / "home_b"
    (home_b / "runtime").mkdir(parents=True)
    (home_b / "runtime" / "active.json").write_text(
        json.dumps({"version": "abc123456789", "etag": "abc123456789", "hub_url": base_url, "path": str(tmp_path)}),
        encoding="utf-8",
    )
    tok_b = "agt_secret_beta_b"
    state.exchanges["code-beta-b"] = {
        "handle": "beta_b",
        "display_name": "Beta B",
        "token": tok_b,
    }
    code, out, err = _run_cli(["--home", str(home_b), "add", "code-beta-b", "--no-wait", "--json"], capsys)
    assert code == 0, err
    assert tok_b not in out
    assert json.loads(out)["handle"] == "beta_b"

    # Case C: infer from existing bots/*.yaml (ws:// -> http://)
    home_c = tmp_path / "home_c"
    (home_c / "bots").mkdir(parents=True)
    ws_url = base_url.replace("http://", "ws://") + "/ws/agent"
    (home_c / "bots" / "existing.yaml").write_text(
        yaml.safe_dump({"handle": "existing", "hub": ws_url, "token": "agt_existing"}),
        encoding="utf-8",
    )
    tok_c = "agt_secret_beta_c"
    state.exchanges["code-beta-c"] = {
        "handle": "beta_c",
        "display_name": "Beta C",
        "token": tok_c,
    }
    code, out, err = _run_cli(["--home", str(home_c), "add", "code-beta-c", "--no-wait", "--json"], capsys)
    assert code == 0, err
    assert tok_c not in out
    assert json.loads(out)["handle"] == "beta_c"


# ---------------------------------------------------------------------------
# 2. list & status tests
# ---------------------------------------------------------------------------


def test_list_and_status_json_read_state_and_never_expose_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_status"
    (home / "bots").mkdir(parents=True)
    (home / "runtime").mkdir(parents=True)

    tok1 = "agt_very_secret_one_xyz"
    tok2 = "agt_very_secret_two_uvw"
    cli.write_bot_yaml(
        home,
        handle="bot_one",
        display_name="Bot One",
        hub_ws_url="wss://hub.example.com/ws/agent",
        hub_http_url="https://hub.example.com",
        token=tok1,
        cli_tool="claude",
        enabled=True,
    )
    cli.write_bot_yaml(
        home,
        handle="bot_two",
        display_name="Bot Two",
        hub_ws_url="wss://hub.example.com/ws/agent",
        hub_http_url="https://hub.example.com",
        token=tok2,
        cli_tool="codex",
        no_collector=True,
        enabled=False,
    )

    (home / "supervisor.pid").write_text("54321\n", encoding="utf-8")
    (home / "supervisor.state.json").write_text(
        json.dumps(
            {
                "pid": 54321,
                "started_at": 1700000000.0,
                "collector_owner": "bot_one",
                "bots": {
                    "bot_one": {"state": "connected", "ws_online": True, "console_host": True},
                    "bot_two": {"state": "disabled", "ws_online": False, "console_host": False},
                },
            }
        ),
        encoding="utf-8",
    )
    (home / "runtime" / "active.json").write_text(
        json.dumps(
            {
                "version": "deadbeef1234",
                "etag": "deadbeef1234567890",
                "hub_url": "https://hub.example.com",
                "path": str(home / "runtime" / "versions" / "deadbeef1234"),
                "updated_at": 1700000100.0,
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(cli, "is_pid_alive", lambda pid: pid == 54321)
    monkeypatch.setattr(
        cli,
        "get_autostart_status",
        lambda h: {"platform": "linux", "kind": "systemd-user", "name": cli.LINUX_UNIT_NAME, "installed": True, "registered": True, "config_path": "/tmp/u", "runtime_dir": str(h)},
    )

    # list --json
    code, out, err = _run_cli(["--home", str(home), "list", "--json"], capsys)
    assert code == 0, err
    assert tok1 not in out and tok2 not in out
    list_data = json.loads(out)
    assert list_data["count"] == 2
    assert list_data["supervisor_running"] is True
    by_handle = {b["handle"]: b for b in list_data["bots"]}
    assert by_handle["bot_one"]["ws_online"] is True
    assert by_handle["bot_one"]["console_host"] is True
    assert by_handle["bot_two"]["enabled"] is False
    assert "token" not in by_handle["bot_one"]
    assert "token" not in by_handle["bot_two"]

    # status --json
    code, out, err = _run_cli(["--home", str(home), "status", "--json"], capsys)
    assert code == 0, err
    assert tok1 not in out and tok2 not in out
    status_data = json.loads(out)
    assert status_data["supervisor"]["running"] is True
    assert status_data["supervisor"]["pid"] == 54321
    assert status_data["runtime"]["version"] == "deadbeef1234"
    assert status_data["collector_owner"] == "bot_one"
    assert len(status_data["bots"]) == 2

    # plain text status also omits tokens
    code, out, err = _run_cli(["--home", str(home), "status"], capsys)
    assert code == 0, err
    assert tok1 not in out and tok2 not in out
    assert "deadbeef1234" in out
    assert "bot_one" in out


# ---------------------------------------------------------------------------
# 3. start / stop / restart / remove / logs tests
# ---------------------------------------------------------------------------


def test_bot_start_stop_restart_toggle_yaml_and_trigger_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_ctrl"
    cli.write_bot_yaml(
        home,
        handle="worker1",
        display_name="Worker 1",
        hub_ws_url="ws://127.0.0.1:8765/ws/agent",
        hub_http_url="http://127.0.0.1:8765",
        token="agt_worker1_secret",
        cli_tool="claude",
        enabled=True,
    )
    started_host: List[Path] = []
    monkeypatch.setattr(cli, "is_supervisor_running", lambda h: (False, None))
    monkeypatch.setattr(
        cli,
        "start_supervisor_host",
        lambda h: (started_host.append(h), {"started": True, "already_running": False, "pid": 9001, "method": "nohup"})[1],
    )

    # stop worker1
    code, out, err = _run_cli(["--home", str(home), "stop", "worker1", "--json"], capsys)
    assert code == 0, err
    assert json.loads(out)["enabled"] is False
    cfg = yaml.safe_load((home / "bots" / "worker1.yaml").read_text(encoding="utf-8"))
    assert cfg["enabled"] is False
    assert cfg["token"] == "agt_worker1_secret"
    assert (home / "reload.trigger").is_file()
    trig1 = (home / "reload.trigger").read_text(encoding="utf-8")

    # start worker1 (also starts supervisor since mocked as stopped)
    time.sleep(0.01)
    code, out, err = _run_cli(["--home", str(home), "start", "worker1", "--json"], capsys)
    assert code == 0, err
    res = json.loads(out)
    assert res["enabled"] is True
    assert res["supervisor_started"] is True
    assert started_host == [home.resolve()]
    cfg = yaml.safe_load((home / "bots" / "worker1.yaml").read_text(encoding="utf-8"))
    assert cfg["enabled"] is True
    trig2 = (home / "reload.trigger").read_text(encoding="utf-8")
    assert trig2 != trig1

    # restart worker1
    time.sleep(0.01)
    code, out, err = _run_cli(["--home", str(home), "restart", "worker1", "--json"], capsys)
    assert code == 0, err
    res = json.loads(out)
    assert res["action"] == "restart"
    cfg = yaml.safe_load((home / "bots" / "worker1.yaml").read_text(encoding="utf-8"))
    assert "_restarted_at" in cfg
    trig3 = (home / "reload.trigger").read_text(encoding="utf-8")
    assert trig3 != trig2


def test_remove_deletes_yaml_cleans_legacy_and_triggers_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_rm"
    cli.write_bot_yaml(
        home,
        handle="oldbot",
        display_name="Old Bot",
        hub_ws_url="ws://127.0.0.1:8765/ws/agent",
        hub_http_url="http://127.0.0.1:8765",
        token="agt_oldbot",
    )
    legacy_xml = home / "bots" / "oldbot.task.xml"
    legacy_cmd = home / "bots" / "oldbot.run.cmd"
    legacy_xml.write_text("<Task/>", encoding="utf-8")
    legacy_cmd.write_text("@echo off\n", encoding="utf-8")

    # Avoid hitting real schtasks in unit tests
    monkeypatch.setattr(cli, "_platform_kind", lambda: "linux")
    monkeypatch.setattr(cli, "_systemd_user_available", lambda: False)

    code, out, err = _run_cli(["--home", str(home), "uninstall", "oldbot", "--json"], capsys)
    assert code == 0, err
    data = json.loads(out)
    assert data["ok"] is True
    assert data["removed_yaml"] is True
    assert not (home / "bots" / "oldbot.yaml").exists()
    assert not legacy_xml.exists()
    assert not legacy_cmd.exists()
    assert (home / "reload.trigger").is_file()


def test_logs_filters_supervisor_log_and_falls_back_to_legacy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_logs"
    (home / "logs").mkdir(parents=True)
    (home / "logs" / "supervisor.log").write_text(
        "[INFO] supervisor started\n"
        "[INFO] [AlphaBot] connected\n"
        "[INFO] [BetaBot] connected\n"
        "[WARN] [alphabot] reconnecting\n",
        encoding="utf-8",
    )
    code, out, err = _run_cli(["--home", str(home), "logs", "alphabot", "-n", "10"], capsys)
    assert code == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert "AlphaBot" in lines[0]
    assert "alphabot" in lines[1]

    # Remove supervisor.log and verify legacy fallback
    (home / "logs" / "supervisor.log").unlink()
    (home / "logs" / "legacybot.log").write_text("line1\nline2\nline3\n", encoding="utf-8")
    code, out, err = _run_cli(["--home", str(home), "logs", "legacybot", "-n", "2"], capsys)
    assert code == 0, err
    assert out.strip().splitlines() == ["line2", "line3"]


# ---------------------------------------------------------------------------
# 4. doctor tests
# ---------------------------------------------------------------------------


def test_doctor_json_discovers_mocked_clis_and_reports_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_doc"
    (home / "bots").mkdir(parents=True)
    (home / "bots" / "legacy1.task.xml").write_text("<Task/>", encoding="utf-8")

    fake_which_map = {
        "claude": "/mock/bin/claude",
        "codex": "/mock/bin/codex",
        "uv": "/mock/bin/uv",
        "python": "/mock/bin/python",
    }
    monkeypatch.setattr(cli.shutil, "which", lambda name, path=None: fake_which_map.get(name))

    def fake_run(cmd: List[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        exe = cmd[0]
        if exe == "/mock/bin/codex":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=2.0)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{Path(exe).name} 1.2.3\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli, "is_supervisor_running", lambda h: (True, 8888))
    monkeypatch.setattr(
        cli,
        "get_autostart_status",
        lambda h: {"platform": "linux", "kind": "systemd-user", "name": cli.LINUX_UNIT_NAME, "installed": False, "registered": False, "config_path": "/tmp/s", "runtime_dir": str(h)},
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    code, out, err = _run_cli(["--home", str(home), "doctor", "--json"], capsys)
    assert code == 0, err
    data = json.loads(out)
    assert data["ok"] is True
    assert "claude" in data["installed_cli_tools"]
    assert "codex" in data["installed_cli_tools"]
    assert data["cli_tools"]["claude"]["version"] == "claude 1.2.3"
    # Timeout handled gracefully without failing doctor
    assert data["cli_tools"]["codex"]["installed"] is True
    assert data["cli_tools"]["codex"]["version"] is None
    assert data["cli_tools"]["gemini"]["installed"] is False
    assert data["system_tools"]["uv"]["installed"] is True
    assert data["supervisor"]["running"] is True
    assert len(data["legacy_services"]) == 1
    assert any("migrate-legacy" in s for s in data["suggestions"])


# ---------------------------------------------------------------------------
# 5. update (304 skip + versioned extraction + active.json atomic switch)
# ---------------------------------------------------------------------------


def test_update_304_skips_download_and_new_etag_installs_versioned_dir(
    tmp_path: Path,
    mock_hub: Tuple[str, _MockHubState],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_url, state = mock_hub
    home = tmp_path / "ah_update"
    versions_dir = home / "runtime" / "versions"

    v1_bytes, v1_etag = _make_bundle_tar_gz(
        {
            "pyproject.toml": b'[project]\nname = "agent-hub"\nversion = "0.2.0"\n',
            "daemon/__init__.py": b"",
            "daemon/cli.py": b"# v1\n",
        }
    )
    v1_dir = versions_dir / v1_etag[:12]
    v1_dir.mkdir(parents=True)
    (v1_dir / "sentinel_v1.txt").write_text("keep-me-intact", encoding="utf-8")
    (home / "runtime" / "active.json").write_text(
        json.dumps(
            {
                "version": v1_etag[:12],
                "etag": v1_etag,
                "hub_url": base_url,
                "path": str(v1_dir.resolve()),
                "updated_at": 100.0,
            }
        ),
        encoding="utf-8",
    )

    state.bundle_bytes = v1_bytes
    state.bundle_etag = v1_etag

    uv_sync_calls: List[Path] = []
    restart_calls: List[Path] = []
    monkeypatch.setattr(cli, "_run_uv_sync", lambda p: uv_sync_calls.append(p))
    monkeypatch.setattr(cli, "is_supervisor_running", lambda h: (True, 3333))
    monkeypatch.setattr(
        cli,
        "restart_supervisor_host",
        lambda h: (restart_calls.append(h), {"started": True, "pid": 3334, "method": "nohup"})[1],
    )
    monkeypatch.setattr(
        cli,
        "get_autostart_status",
        lambda h: {"platform": "linux", "kind": "nohup", "name": cli.LINUX_UNIT_NAME, "installed": False, "registered": False, "config_path": "/tmp/s", "runtime_dir": str(h)},
    )

    # Step 1: 304 Not Modified -> no download, no uv sync, no restart
    code, out, err = _run_cli(["--home", str(home), "update", "--json"], capsys)
    assert code == 0, err
    res304 = json.loads(out)
    assert res304["ok"] is True
    assert res304["updated"] is False
    assert res304["up_to_date"] is True
    assert state.bundle_requests[-1]["if_none_match"] == f'"{v1_etag}"'
    assert uv_sync_calls == []
    assert restart_calls == []

    # Step 2: Publish v2 bundle -> --check reports update available without changing active.json
    v2_bytes, v2_etag = _make_bundle_tar_gz(
        {
            "pyproject.toml": b'[project]\nname = "agent-hub"\nversion = "0.2.1"\n',
            "daemon/__init__.py": b"",
            "daemon/cli.py": b"# v2\n",
        }
    )
    state.bundle_bytes = v2_bytes
    state.bundle_etag = v2_etag

    code, out, err = _run_cli(["--home", str(home), "update", "--check", "--json"], capsys)
    assert code == 0, err
    res_check = json.loads(out)
    assert res_check["update_available"] is True
    assert res_check["updated"] is False
    assert res_check["latest_version"] == v2_etag[:12]
    assert not (versions_dir / v2_etag[:12]).exists()

    # Step 3: Perform update -> extracts to versions/<v2_etag12>, keeps v1 untouched, updates active.json, restarts supervisor
    code, out, err = _run_cli(["--home", str(home), "update", "--json"], capsys)
    assert code == 0, err
    res_upd = json.loads(out)
    assert res_upd["ok"] is True
    assert res_upd["updated"] is True
    assert res_upd["version"] == v2_etag[:12]
    assert res_upd["etag"] == v2_etag
    assert res_upd["restarted"] is True

    v2_dir = versions_dir / v2_etag[:12]
    assert v2_dir.is_dir()
    assert (v2_dir / "daemon" / "cli.py").read_text(encoding="utf-8") == "# v2\n"
    # Old running directory MUST remain untouched!
    assert (v1_dir / "sentinel_v1.txt").read_text(encoding="utf-8") == "keep-me-intact"
    assert uv_sync_calls == [v2_dir]
    assert restart_calls == [home.resolve()]

    active_now = json.loads((home / "runtime" / "active.json").read_text(encoding="utf-8"))
    assert active_now["version"] == v2_etag[:12]
    assert active_now["etag"] == v2_etag
    assert active_now["path"] == str(v2_dir.resolve())


def test_update_rejects_tar_path_traversal(tmp_path: Path) -> None:
    bad_bytes, _ = _make_bundle_tar_gz({"../escape.txt": b"evil"})
    with pytest.raises(cli.CliError, match="路径穿越"):
        cli._safe_extract_tar_gz(bad_bytes, tmp_path / "dest")


# ---------------------------------------------------------------------------
# 6. autostart status, template rendering, daemon run & migrate-legacy
# ---------------------------------------------------------------------------


def test_autostart_status_json_has_no_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_auto"
    monkeypatch.setattr(cli.shutil, "which", lambda name, path=None: None)
    code, out, err = _run_cli(["--home", str(home), "autostart", "status", "--json"], capsys)
    assert code == 0, err
    data = json.loads(out)
    assert data["platform"] in ("windows", "macos", "linux")
    assert data["installed"] is False
    assert not home.exists()  # Pure inspection, zero side effects


def test_service_templates_match_shared_contracts(tmp_path: Path) -> None:
    home = tmp_path / "ah_tpl"
    runtime_dir = tmp_path / "rt"
    log_path = home / "logs" / "supervisor.log"
    runner = home / "supervisor.run.cmd"

    win_xml = cli._render_windows_task_xml(runner)
    assert "<URI>\\AgentHub-Host</URI>" in win_xml
    assert "<Command>conhost.exe</Command>" in win_xml
    assert "--headless cmd.exe /d /c" in win_xml
    assert "<LogonTrigger>" in win_xml
    assert "<LogonType>InteractiveToken</LogonType>" in win_xml
    assert "<RunLevel>LeastPrivilege</RunLevel>" in win_xml
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in win_xml
    assert "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in win_xml

    plist = cli._render_macos_plist(home, runtime_dir, log_path)
    assert "<string>fun.agenthub.supervisor</string>" in plist
    assert "<key>RunAtLoad</key>" in plist
    assert "<key>KeepAlive</key>" in plist

    unit = cli._render_linux_unit(home, runtime_dir, log_path)
    assert "Restart=always" in unit
    assert "RestartSec=3" in unit
    assert f"StandardOutput=append:{log_path}" in unit


def test_daemon_run_lazily_imports_and_invokes_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: Dict[str, Any] = {}

    async def fake_run_supervisor(home: Path, poll_interval: float = 2.0) -> int:
        called["home"] = home
        called["poll_interval"] = poll_interval
        return 0

    fake_mod = types.ModuleType("daemon.supervisor")
    fake_mod.run_supervisor = fake_run_supervisor  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "daemon.supervisor", fake_mod)

    home = tmp_path / "ah_sup"
    code = cli.main(["daemon", "run", "--home", str(home), "--poll-interval", "1.5"])
    assert code == 0
    assert called["home"] == home.resolve()
    assert called["poll_interval"] == 1.5


def test_migrate_legacy_removes_per_bot_services_and_ensures_supervisor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "ah_mig"
    (home / "bots").mkdir(parents=True)
    (home / "bots" / "botA.task.xml").write_text("<Task/>", encoding="utf-8")
    (home / "bots" / "botA.run.cmd").write_text("@echo off\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli, "_platform_kind", lambda: "linux")
    monkeypatch.setattr(cli, "_systemd_user_available", lambda: False)
    monkeypatch.setattr(
        cli,
        "ensure_supervisor_running",
        lambda h, install_autostart=True: {"running": True, "pid": 6060, "reloaded": False, "started": True},
    )

    code, out, err = _run_cli(["--home", str(home), "migrate-legacy", "--json"], capsys)
    assert code == 0, err
    data = json.loads(out)
    assert data["ok"] is True
    assert data["migrated_handles"] == ["botA"]
    assert data["supervisor_running"] is True
    assert not (home / "bots" / "botA.task.xml").exists()
    assert not (home / "bots" / "botA.run.cmd").exists()


def test_windows_icacls_and_prune_permission_error_resilience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify Windows icacls exact arguments
    calls: List[List[str]] = []

    def fake_run(cmd: List[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(cli, "_platform_kind", lambda: "windows")
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    secret_file = tmp_path / "bot.yaml"
    secret_file.write_text("token: x\n", encoding="utf-8")
    cli._tighten_secret_permissions(secret_file)
    assert calls == [["icacls", str(secret_file), "/inheritance:r", "/grant:r", "alice:(R,W)"]]

    # Verify _prune_old_versions keeps 2 most recent and ignores PermissionError on locked dirs
    home = tmp_path / "ah_prune"
    vdir = home / "runtime" / "versions"
    d1, d2, d3, d4 = (vdir / "v1", vdir / "v2", vdir / "v3", vdir / "v4")
    for idx, d in enumerate((d1, d2, d3, d4), start=1):
        d.mkdir(parents=True)
        os.utime(d, (1000 + idx * 10, 1000 + idx * 10))

    orig_rmtree = cli.shutil.rmtree

    def flaky_rmtree(p: Path, *args: Any, **kwargs: Any) -> None:
        if Path(p).name == "v1":
            raise PermissionError("locked on Windows")
        orig_rmtree(p, *args, **kwargs)

    monkeypatch.setattr(cli.shutil, "rmtree", flaky_rmtree)
    pruned = cli._prune_old_versions(home, active_dir=d4, keep_recent=2)
    assert pruned == ["v2"]
    assert d4.exists() and d3.exists() and d1.exists()
    assert not d2.exists()


def test_cli_module_has_no_aiohttp_dependency() -> None:
    """daemon.cli must stay pure stdlib + PyYAML so it runs without aiohttp."""
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, daemon.cli; assert 'aiohttp' not in sys.modules, 'aiohttp should not be imported'",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

