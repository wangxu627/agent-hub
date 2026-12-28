"""Tests for scripts/side_service.py."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from scripts import side_service


def test_side_service_health_status_and_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(side_service, "STATE_DIR", tmp_path)
    monkeypatch.setattr(side_service, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(side_service, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(side_service, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(side_service, "MAIN_LOG_FILE", tmp_path / "main.log")

    async def fake_health(_port: int):
        return {"online": True, "status": 200, "health": {"counts": {"total": 3}}, "pids": [1234]}

    monkeypatch.setattr(side_service, "check_main_server_health", fake_health)

    async def scenario() -> None:
        app = side_service.create_side_app(main_port=8765, side_port=8766, auth_token="secret123")
        async with TestClient(TestServer(app)) as client:
            r_html = await client.get("/")
            assert r_html.status == 200
            text = await r_html.text()
            assert "Team Todo" in text

            r_health = await client.get("/api/health")
            assert r_health.status == 200
            h = await r_health.json()
            assert h["ok"] is True
            assert h["mainHealth"]["online"] is True

            r_status = await client.get("/api/status")
            assert r_status.status == 200
            s = await r_status.json()
            assert s["requiresToken"] is True

            # Unauthorized without token
            r_unauth = await client.post("/api/jobs", json={"prompt": "test"})
            assert r_unauth.status == 401

            # Empty prompt rejected with token
            r_bad = await client.post("/api/jobs", headers={"X-Side-Token": "secret123"}, json={"prompt": "   "})
            assert r_bad.status == 400

    asyncio.run(scenario())


def test_list_main_server_pids_excludes_self() -> None:
    pids = side_service._list_main_server_pids(8765)
    assert os.getpid() not in pids
