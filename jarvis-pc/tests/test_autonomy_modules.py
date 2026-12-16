"""Comprehensive unit tests for all 6 autonomous agent modules."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autonomy.knowledge_engine import KnowledgeEngine
from autonomy.mcp_client import MCPClientManager
from autonomy.proactive_daemon import ProactiveDaemon
from autonomy.router_and_guard import AuditLogger, BudgetAndCircuitBreaker, ModelRouter
from autonomy.task_runner import TaskRunner
from config import JarvisConfig
from memory_engine import MemoryEngine
from safety import SafetyError, SafetyGate, SafetyTier
from tools_pc.browser_ops import BrowserOpsTools
from tools_pc.desktop_ops import DesktopOpsTools


def _make_config(tmp_path: Path) -> JarvisConfig:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = JarvisConfig(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        memories_dir=tmp_path / "data" / "memories",
        skills_dir=tmp_path / "data" / "skills",
        logs_dir=tmp_path / "data" / "logs",
        log_file=tmp_path / "data" / "logs" / "jarvis.log",
        audit_log_file=tmp_path / "data" / "logs" / "autonomy_audit.jsonl",
        mcp_servers_file=tmp_path / "data" / "mcp_servers.json",
        db_path=tmp_path / "data" / "jarvis.db",
        allowed_workspaces=[ws],
        autonomy_max_steps=12,
        autonomy_task_budget_inr=10.0,
        daily_budget_inr=50.0,
        max_consecutive_errors=3,
    )
    cfg.ensure_directories()
    return cfg


# === 1. TaskRunner Tests ===


@pytest.mark.asyncio
async def test_task_runner_plan_execute_verify_and_retry(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    mem = MemoryEngine(cfg)
    safety = SafetyGate(cfg)
    audit = AuditLogger(cfg.audit_log_file)
    router = ModelRouter(cfg)
    budget = BudgetAndCircuitBreaker(cfg, mem, audit)

    attempts = 0

    def _flaky_tool(value: str = "bad") -> dict:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"ok": False, "error": "First attempt failed"}
        return {"ok": True, "value": value}

    fake_client = MagicMock()
    # 1st call: planner; 2nd call: retry diagnosis
    fake_client.models.generate_content.side_effect = [
        SimpleNamespace(
            text='[{"step": 1, "action": "Run flaky", "tool": "flaky_tool", "args": {"value": "bad"}, "verify": "ok"}]',
            usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=50),
        ),
        SimpleNamespace(
            text='{"tool": "flaky_tool", "args": {"value": "good"}}',
            usage_metadata=SimpleNamespace(prompt_token_count=80, candidates_token_count=30),
        ),
    ]

    runner = TaskRunner(
        config=cfg,
        memory=mem,
        safety=safety,
        router=router,
        budget=budget,
        audit=audit,
        tool_provider=lambda: {"flaky_tool": _flaky_tool},
        tier_classifier=lambda _n, _a: SafetyTier.TIER_1_SAFE,
        client=fake_client,
    )
    try:
        res = await runner.run_autonomous_task("Test retry goal")
        assert res["ok"] is True
        assert res["status"] == "completed"
        assert attempts == 2
        assert res["steps"][0]["attempts"] == 2
        runs = mem.get_recent_task_runs()
        assert len(runs) == 1
        assert runs[0]["status"] == "completed"
    finally:
        mem.close()


@pytest.mark.asyncio
async def test_task_runner_enforces_max_steps_and_tier3_pause(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    mem = MemoryEngine(cfg)
    safety = SafetyGate(cfg, approval_callback=lambda _req: False)
    audit = AuditLogger(cfg.audit_log_file)
    router = ModelRouter(cfg)
    budget = BudgetAndCircuitBreaker(cfg, mem, audit)

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = SimpleNamespace(
        text='[{"step": 1, "action": "Click", "tool": "desktop_click", "args": {"x": 10, "y": 20}, "verify": "ok"}]',
        usage_metadata=None,
    )

    runner = TaskRunner(
        config=cfg,
        memory=mem,
        safety=safety,
        router=router,
        budget=budget,
        audit=audit,
        tool_provider=lambda: {"desktop_click": lambda x, y: {"ok": True}},
        tier_classifier=lambda n, _a: SafetyTier.TIER_3_CRITICAL if n == "desktop_click" else SafetyTier.TIER_1_SAFE,
        client=fake_client,
    )
    try:
        res = await runner.run_autonomous_task("Dangerous click", max_steps=1)
        assert res["ok"] is False
        assert res["status"] == "blocked_tier3"
    finally:
        mem.close()


# === 2. ProactiveDaemon (APScheduler + watchdog) Tests ===


@pytest.mark.asyncio
async def test_proactive_daemon_apscheduler_and_watchdog(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    mem = MemoryEngine(cfg)
    audit = AuditLogger(cfg.audit_log_file)
    budget = BudgetAndCircuitBreaker(cfg, mem, audit)
    triggered_goals: list[str] = []

    async def _runner(goal: str) -> dict:
        triggered_goals.append(goal)
        return {"ok": True}

    daemon = ProactiveDaemon(cfg, mem, budget, audit, goal_runner=_runner)
    daemon.start(loop=asyncio.get_running_loop())
    try:
        sched = daemon.schedule_task("daily_brief", "every 10m", "Summarize inbox")
        assert sched["ok"] is True
        jobs = daemon.list_scheduled_tasks()
        assert len(jobs) == 1
        assert jobs[0]["name"] == "daily_brief"

        watch_dir = cfg.allowed_workspaces[0]
        w_res = daemon.watch_folder(str(watch_dir), "*.csv", "Process new CSV")
        assert w_res["ok"] is True

        # Trigger watchdog by creating a matching .csv file
        csv_file = watch_dir / "sales.csv"
        csv_file.write_text("a,b\n1,2\n", encoding="utf-8")
        for _ in range(20):
            if triggered_goals:
                break
            await asyncio.sleep(0.1)

        assert any("Process new CSV" in g and "sales.csv" in g for g in triggered_goals)
        daemon.remove_scheduled_task("daily_brief")
        assert daemon.list_scheduled_tasks() == []
    finally:
        daemon.shutdown()
        mem.close()


# === 3. BrowserOps & DesktopOps Tests ===


def test_browser_ops_and_desktop_ops_tier3_gating(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    mem = MemoryEngine(cfg)
    safety = SafetyGate(cfg, approval_callback=lambda _req: False)
    browser = BrowserOpsTools(cfg, safety, mem)
    desktop = DesktopOpsTools(cfg, safety, mem)

    fake_page = MagicMock()
    fake_page.title.return_value = "Example Domain"
    fake_page.inner_text.return_value = "Hello from Playwright"
    fake_browser = MagicMock()
    fake_browser.new_page.return_value = fake_page
    fake_pw = MagicMock()
    fake_pw.chromium.launch.return_value = fake_browser

    class _FakeSyncPW:
        def __enter__(self):
            return fake_pw

        def __exit__(self, *_args):
            return False

    try:
        with patch("tools_pc.browser_ops.sync_playwright", return_value=_FakeSyncPW()):
            ext = browser.web_open_and_extract("example.com", "get text")
            assert ext["ok"] is True
            assert ext["title"] == "Example Domain"

            shot_path = cfg.allowed_workspaces[0] / "page.png"
            shot = browser.web_screenshot("example.com", str(shot_path))
            assert shot["ok"] is True
            artifacts = mem.get_recent_file_artifacts()
            assert any(a["filename"] == "page.png" for a in artifacts)

        # Tier-3 actions blocked without approval
        with pytest.raises(SafetyError):
            browser.web_fill_and_submit("example.com", '{"#u": "a"}', "#submit")
        with pytest.raises(SafetyError):
            desktop.desktop_click(100, 100)
        with pytest.raises(SafetyError):
            desktop.desktop_type("hello")
    finally:
        mem.close()


# === 4. MCPClientManager Tests ===


@pytest.mark.asyncio
async def test_mcp_client_discovers_tools_from_json(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    safety = SafetyGate(cfg)
    cfg.mcp_servers_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {
                        "transport": "stdio",
                        "command": "echo",
                        "args": [],
                        "enabled": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    mgr = MCPClientManager(cfg, safety)

    fake_list_resp = SimpleNamespace(
        tools=[
            SimpleNamespace(
                name="list_issues",
                description="List repo issues",
                inputSchema={"type": "object"},
            ),
            SimpleNamespace(
                name="delete_issue",
                description="Delete an issue",
                inputSchema={"type": "object"},
            ),
        ]
    )

    async def _fake_with_session(_cfg, fn):
        fake_session = MagicMock()

        async def _list_tools():
            return fake_list_resp

        fake_session.list_tools = _list_tools
        return await fn(fake_session)

    with patch.object(mgr, "_with_server_session", side_effect=_fake_with_session):
        discovered = await mgr.discover_all_tools()

    names = {t.full_name: t.tier for t in discovered}
    assert names["mcp_github_list_issues"] == SafetyTier.TIER_1_SAFE
    assert names["mcp_github_delete_issue"] == SafetyTier.TIER_3_CRITICAL
    wrappers = mgr.build_tool_callables()
    assert {w.__name__ for w in wrappers} == {"mcp_github_list_issues", "mcp_github_delete_issue"}


# === 5. KnowledgeEngine Tests ===


def test_knowledge_engine_skills_and_fts5_docs(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    mem = MemoryEngine(cfg)
    ke = KnowledgeEngine(cfg, mem)
    try:
        save_res = ke.save_skill(
            "export_sales_csv",
            "Export monthly sales report to CSV",
            json.dumps([{"tool": "run_shell", "args": {"command": "echo ok"}}]),
        )
        assert save_res["ok"] is True
        found = ke.find_skill("sales")
        assert len(found) == 1
        assert found[0]["name"] == "export_sales_csv"

        ws = cfg.allowed_workspaces[0]
        (ws / "architecture_notes.md").write_text(
            "Jarvis uses FastMCP on port 8765 and SQLite WAL FTS5.", encoding="utf-8"
        )
        idx_res = ke.index_workspace()
        assert idx_res["ok"] is True
        assert idx_res["indexed_files"] == 1

        docs = ke.search_local_docs("FastMCP 8765")
        assert len(docs) == 1
        assert docs[0]["filename"] == "architecture_notes.md"
    finally:
        mem.close()


# === 6. ModelRouter, BudgetAndCircuitBreaker & AuditLogger Tests ===


def test_router_budget_circuit_breaker_and_audit_log(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.daily_budget_inr = 5.0
    cfg.max_consecutive_errors = 3
    mem = MemoryEngine(cfg)
    audit = AuditLogger(cfg.audit_log_file)
    router = ModelRouter(cfg)
    budget = BudgetAndCircuitBreaker(cfg, mem, audit)

    try:
        assert router.select_model("fast") == cfg.gemini_fast_model
        assert router.select_model("reasoning") == cfg.gemini_reasoning_model
        assert router.select_model("fast", failed_previously=True) == cfg.gemini_reasoning_model

        # Exceed daily budget
        budget.record_usage(cfg.gemini_fast_model, 1000, 500, source="test", cost_override_inr=6.0)
        assert budget.is_budget_exceeded() is True
        assert router.select_model("live", budget_exceeded=True) == cfg.gemini_fast_model

        # Circuit breaker pauses job after MAX_CONSECUTIVE_ERRORS (3)
        mem._conn.execute(
            "INSERT INTO scheduled_jobs (name, schedule_expr, goal, enabled, consecutive_errors, created_at) "
            "VALUES ('nightly', 'every 1d', 'backup', 1, 0, '2026-12-14T00:00:00Z')"
        )
        mem._conn.commit()
        assert budget.record_job_result("nightly", False)["paused"] is False
        assert budget.record_job_result("nightly", False)["paused"] is False
        assert budget.record_job_result("nightly", False)["paused"] is True

        audit_lines = cfg.audit_log_file.read_text(encoding="utf-8").splitlines()
        assert any("circuit_breaker_pause" in line for line in audit_lines)
    finally:
        mem.close()
