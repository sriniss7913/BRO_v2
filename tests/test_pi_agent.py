"""Unit tests for Bro Pi Primary Agent."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import PiConfig
from pc_bridge import PCBridge
from pc_ssh import PCSSHTools
from pi_agent import create_app
from pi_files import PiFileTools, PiSafetyError
from pi_state import PiStateDB


def _make_config(tmp_path: Path) -> PiConfig:
    shared = tmp_path / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    return PiConfig(
        base_dir=tmp_path,
        db_path=tmp_path / "pi_state.db",
        soul_path=tmp_path / "SOUL.md",
        gemini_api_key="",
        pc_agent_url="http://10.255.255.1:8766",
        pc_agent_token="pi-secret-token",
        pc_health_timeout_sec=0.2,
        allowed_roots=[shared],
        allowed_read_roots=[shared],
    )


def test_pi_files_sandboxing_and_tier3_delete(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    tools = PiFileTools(cfg, approval_fn=lambda _action: False)

    # Normal write/read inside allowed root works
    w = tools.write_text_file(str(cfg.allowed_roots[0] / "notes.txt"), "hello pi")
    assert w["ok"] is True
    r = tools.read_text_file(str(cfg.allowed_roots[0] / "notes.txt"))
    assert r["content"] == "hello pi"

    # .. traversal outside PI_ALLOWED_ROOTS is blocked
    with pytest.raises(PiSafetyError):
        tools.read_text_file(str(cfg.allowed_roots[0] / ".." / "outside.txt"))

    # delete_path is blocked without Tier-3 approval
    with pytest.raises(PiSafetyError):
        tools.delete_path(str(cfg.allowed_roots[0] / "notes.txt"))

    # delete_path succeeds when explicitly approved
    d = tools.delete_path(str(cfg.allowed_roots[0] / "notes.txt"), approved=True)
    assert d["ok"] is True


def test_pi_files_full_fs_read_and_system_write_block(tmp_path: Path) -> None:
    outside = tmp_path / "home_tony"
    outside.mkdir(parents=True, exist_ok=True)
    target_file = outside / "test.py"
    target_file.write_text("print('hi bro')\n", encoding="utf-8")

    shared = tmp_path / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    cfg = PiConfig(
        base_dir=tmp_path,
        db_path=tmp_path / "pi_state.db",
        soul_path=tmp_path / "SOUL.md",
        allowed_roots=[shared],
        allowed_read_roots=[Path("/").resolve()],
    )
    tools = PiFileTools(cfg, approval_fn=lambda _action: False)

    # Reading/listing/searching outside ~/shared works when allowed_read_roots=['/']
    r = tools.read_text_file(str(target_file))
    assert r["ok"] is True
    assert "hi bro" in r["content"]
    s = tools.search_files("test.py", root_path=str(outside))
    assert str(target_file.resolve()) in s["matches"]

    # Writing or deleting inside /proc, /sys, /dev is always blocked
    with pytest.raises(PiSafetyError):
        tools.write_text_file("/proc/bro_test", "nope")
    with pytest.raises(PiSafetyError):
        tools.delete_path("/dev/null", approved=True)


def test_pc_bridge_offline_timeout_and_queuing(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    state = PiStateDB(cfg.db_path)
    bridge = PCBridge(cfg, state)
    try:
        with patch("pc_bridge.httpx.Client.get", side_effect=httpx.ConnectTimeout("timed out")):
            status = bridge.check_pc_status()
            assert status["online"] is False

            # Without queue_if_offline, returns fast offline message
            res1 = bridge.delegate_to_pc("Open Excel", critical=False, queue_if_offline=False)
            assert res1["ok"] is False
            assert res1["pc_online"] is False
            assert res1["queued"] is False

            # With queue_if_offline=True, saves into pending_pc_tasks
            res2 = bridge.delegate_to_pc("Run critical backup", critical=True, queue_if_offline=True)
            assert res2["ok"] is True
            assert res2["queued"] is True
    finally:
        state.close()


def test_sync_checkin_and_idempotent_state_merge(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(cfg)
    headers = {"Authorization": "Bearer pi-secret-token"}

    with TestClient(app) as client:
        # Enqueue a pending PC task
        app.state.agent.state.enqueue_pc_task("Process invoice.xlsx", critical=True)

        # Unauthenticated /sync/checkin is rejected
        assert client.post("/sync/checkin").status_code == 401

        # Authenticated /sync/checkin pops pending task once
        r1 = client.post("/sync/checkin", headers=headers)
        assert r1.status_code == 200
        assert len(r1.json()["pending_tasks"]) == 1
        assert r1.json()["pending_tasks"][0]["task"] == "Process invoice.xlsx"

        r2 = client.post("/sync/checkin", headers=headers)
        assert r2.json()["pending_tasks"] == []

        # /sync/state merges memories idempotently
        payload = {
            "memories": [
                {"key": "user_city", "value": "Chennai", "updated_at": "2026-12-14T00:00:00Z"},
            ],
            "usage": [],
        }
        assert client.post("/sync/state", headers=headers, json=payload).status_code == 200
        assert client.post("/sync/state", headers=headers, json=payload).status_code == 200
        mems = app.state.agent.state.list_memories()
        assert len(mems) == 1
        assert mems[0]["value"] == "Chennai"


def test_pc_parity_file_tools_and_fts5_memory(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    tools = PiFileTools(cfg, approval_fn=lambda _action: False)
    db = PiStateDB(tmp_path / "mem.db")
    try:
        # create_file & overwrite Tier-3 gate
        f_path = cfg.allowed_roots[0] / "sub" / "demo.txt"
        c1 = tools.create_file(str(f_path), "line1\nline2\nline3\nline4")
        assert c1["ok"] is True

        c_no_ow = tools.create_file(str(f_path), "new", overwrite=False)
        assert c_no_ow["ok"] is False

        with pytest.raises(PiSafetyError):
            tools.create_file(str(f_path), "new", overwrite=True, approved=False)

        c_ow = tools.create_file(str(f_path), "line1\nline2\nline3\nline4", overwrite=True, approved=True)
        assert c_ow["ok"] is True

        # navigate + relative read_file(offset, limit) + open_file
        nav = tools.navigate(str(cfg.allowed_roots[0] / "sub"))
        assert nav["ok"] is True
        assert Path(nav["cwd"]) == (cfg.allowed_roots[0] / "sub").resolve()

        rf = tools.read_file("demo.txt", offset=2, limit=2)
        assert rf["ok"] is True
        assert rf["content"] == "line2\nline3"
        assert rf["total_lines"] == 4

        of = tools.open_file("demo.txt")
        assert of["ok"] is True
        assert of["is_text"] is True
        assert "line1" in of["preview"]

        # FTS5 remember_fact / recall_memory / forget_memory
        db.remember_fact("earbuds_model", "OnePlus Nord Buds 4 Pro", category="fact")
        db.remember_fact("last_session", "Tested live voice in Tamil", category="summary")
        recalled = db.recall_memory("OnePlus")
        assert len(recalled) == 1
        assert recalled[0]["key"] == "earbuds_model"
        summaries = db.recall_memory(category="summary")
        assert len(summaries) == 1
        fg = db.forget_memory("earbuds_model")
        assert fg["deleted"] == 1
        assert db.recall_memory("OnePlus") == []
    finally:
        db.close()


def test_pi_bridge_endpoints_turns_context_cancel_and_wol(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.pc_mac_address = "AA:BB:CC:DD:EE:FF"
    app = create_app(cfg)
    headers = {"Authorization": "Bearer pi-secret-token"}

    with TestClient(app) as client:
        # Auth enforced on /sync/turns, /context/recent, /wake-pc, /chat/cancel
        assert client.post("/sync/turns", json={"turns": []}).status_code == 401
        assert client.get("/context/recent").status_code == 401
        assert client.post("/wake-pc").status_code == 401
        assert client.post("/chat/cancel", json={"turn_id": "t1"}).status_code == 401

        # /sync/turns idempotent upsert + /context/recent chronological order
        t_payload = {
            "turns": [
                {
                    "turn_id": "t-1",
                    "session_id": "s-1",
                    "source_agent": "phone_s24",
                    "target_agent": "pi_bro",
                    "role": "user",
                    "content": "Vanakkam Bro",
                    "created_at": "2026-12-14T10:00:00Z",
                },
                {
                    "turn_id": "t-2",
                    "session_id": "s-1",
                    "source_agent": "pc_worker",
                    "target_agent": "phone_s24",
                    "role": "assistant",
                    "content": "Vanakkam! PC ready.",
                    "created_at": "2026-12-14T10:00:05Z",
                },
            ]
        }
        r1 = client.post("/sync/turns", headers=headers, json=t_payload)
        assert r1.status_code == 200
        assert r1.json()["turns_merged"] == 2
        r2 = client.post("/sync/turns", headers=headers, json=t_payload)
        assert r2.json()["turns_merged"] == 0

        ctx = client.get("/context/recent?session_id=s-1&limit=20", headers=headers)
        assert ctx.status_code == 200
        turns = ctx.json()["turns"]
        assert [t["turn_id"] for t in turns] == ["t-1", "t-2"]

        # /chat/cancel
        c_resp = client.post("/chat/cancel", headers=headers, json={"turn_id": "t-99"})
        assert c_resp.status_code == 200
        assert c_resp.json()["cancelled"] == "t-99"

        # /wake-pc dispatches WOL magic packet
        with patch("pi_agent.socket.socket") as mock_sock:
            w_resp = client.post("/wake-pc", headers=headers)
            assert w_resp.status_code == 200
            assert w_resp.json()["ok"] is True
            assert w_resp.json()["dispatched"] is True
            assert mock_sock.return_value.__enter__.return_value.sendto.called


def test_pc_ssh_tools_tier3_and_ensure_agent(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.pc_agent_url = "http://100.79.188.19:8766"
    ssh_tools = PCSSHTools(cfg)

    blocked = ssh_tools.pc_ssh_run("Remove-Item C:\\important.txt", confirmed=False)
    assert blocked["ok"] is False
    assert blocked["requires_confirmation"] is True

    with patch("pc_ssh.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "PORT_8766=True\nTailscale=Running\nsshd=Running"
        mock_run.return_value.stderr = ""
        st = ssh_tools.pc_ssh_status()
        assert st["ok"] is True
        assert st["port_8766_listening"] is True

        mock_run.return_value.stdout = "STARTED_PC_AGENT"
        ens = ssh_tools.pc_ssh_ensure_agent(restart=False)
        assert ens["ok"] is True
        assert ens["action"] == "started"


def test_run_pi_command(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    tools = PiFileTools(cfg)
    res = tools.run_pi_command("echo hello_servo")
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert "hello_servo" in res["stdout"]


def test_pi_memory_hub_and_ups_skill(tmp_path: Path) -> None:
    from pi_memory_hub import PiMemoryHub

    hub = PiMemoryHub(tmp_path / "ssd_mem")
    assert (tmp_path / "ssd_mem" / "shared_state.db").exists()
    assert (tmp_path / "ssd_mem" / "MEMORY.md").exists()
    assert (tmp_path / "ssd_mem" / "skills.json").exists()

    # Pre-seeded ups_control skill matches English, Tanglish, and Tamil
    for q in ("turn on ups", "ups podu", "யுபிஎஸ் ஆன்"):
        matches = hub.match_skills(q)
        assert matches and matches[0]["name"] == "ups_control"
        assert "ups_on.py" in matches[0]["command"]

    hub.record_turn("phone", "remember my bike is TVS Raider", "Noted!", {})
    ctx = hub.get_context("pc", query="ups on pannu")
    assert "TVS Raider" in ctx["memory_md"]
    assert any(t["device"] == "phone" for t in ctx["recent_turns"])
    assert ctx["matched_skills"][0]["name"] == "ups_control"
    hub.close()
