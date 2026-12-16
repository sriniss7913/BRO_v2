"""Unit tests for FastMCP server health endpoint and Bearer token auth."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import JarvisConfig
from mcp_server import build_mcp_server


def _make_config(tmp_path: Path, token: str = "secret-test-token") -> JarvisConfig:
    cfg = JarvisConfig(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        memories_dir=tmp_path / "data" / "memories",
        skills_dir=tmp_path / "data" / "skills",
        db_path=tmp_path / "data" / "jarvis.db",
        pc_worker_token=token,
        allowed_workspaces=[tmp_path],
    )
    cfg.ensure_directories()
    return cfg


def test_health_and_bearer_auth(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    cfg = _make_config(tmp_path, token="super-secret-token")
    _, app = build_mcp_server(cfg)

    with TestClient(app) as client:
        # /health is accessible without Bearer token
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        body = health_resp.json()
        assert body["status"] == "ok"
        assert body["camera_enabled"] is False
        assert body["live_stream_active"] is False

        # Protected MCP route rejects missing token
        unauth_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert unauth_resp.status_code == 401

        # Protected MCP route rejects wrong token
        bad_resp = client.post(
            "/mcp",
            headers={"Authorization": "Bearer wrong-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert bad_resp.status_code == 401

        # Protected MCP route accepts valid Bearer token (passes auth middleware)
        ok_resp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer super-secret-token",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert ok_resp.status_code != 401


def test_run_task_route_auth_and_handler(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    cfg = _make_config(tmp_path, token="pi-bridge-token")

    async def _fake_handler(task: str, critical: bool) -> str:
        return f"Executed({critical}): {task}"

    _, app = build_mcp_server(cfg, task_handler=_fake_handler)

    with TestClient(app) as client:
        assert client.post("/run-task", json={"task": "check disk"}).status_code == 401
        resp = client.post(
            "/run-task",
            headers={"Authorization": "Bearer pi-bridge-token"},
            json={"task": "check disk", "critical": True},
        )
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "result": "Executed(True): check disk"}


def test_chat_and_chat_cancel_routes(tmp_path: Path) -> None:
    from starlette.testclient import TestClient

    cfg = _make_config(tmp_path, token="pc-chat-token")

    async def _fake_chat(msg: str, turn_id: str, session_id: str, source_agent: str) -> str:
        return f"Reply[{session_id}/{source_agent}/{turn_id}]: {msg}"

    _, app = build_mcp_server(cfg, chat_handler=_fake_chat)

    with TestClient(app) as client:
        assert client.post("/chat", json={"message": "hi"}).status_code == 401
        assert client.post("/chat/cancel", json={"turn_id": "t-1"}).status_code == 401

        r = client.post(
            "/chat",
            headers={"Authorization": "Bearer pc-chat-token"},
            json={"message": "hello pc", "turn_id": "t-1", "session_id": "s-9", "source_agent": "phone_s24"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["target_agent"] == "pc_worker"
        assert "Reply[s-9/phone_s24/t-1]: hello pc" == data["reply"]

        c = client.post(
            "/chat/cancel",
            headers={"Authorization": "Bearer pc-chat-token"},
            json={"turn_id": "t-1"},
        )
        assert c.status_code == 200
        assert c.json()["cancelled"] == "t-1"
