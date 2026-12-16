"""Unit tests for Hermes-style bounded Markdown memory and SQLite WAL FTS5 search."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import JarvisConfig
from memory_engine import MemoryEngine


def _make_config(tmp_path: Path) -> JarvisConfig:
    cfg = JarvisConfig(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        memories_dir=tmp_path / "data" / "memories",
        skills_dir=tmp_path / "data" / "skills",
        db_path=tmp_path / "data" / "jarvis.db",
        max_user_memory_chars=180,
        max_memory_chars=220,
    )
    cfg.ensure_directories()
    return cfg


def test_bounded_markdown_memory_trims_oldest_entries(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    engine = MemoryEngine(cfg)
    try:
        for i in range(15):
            engine.append_memory("user", f"Preference number {i}: likes concise answers")
        content = engine.read_user_memory()
        assert len(content) <= cfg.max_user_memory_chars
        assert "Preference number 14" in content
        assert "Preference number 0" not in content
    finally:
        engine.close()


def test_sqlite_wal_and_fts5_session_search(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    engine = MemoryEngine(cfg)
    try:
        mode = engine._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        engine.log_message("sess-1", "user", "Configure FastMCP worker on Raspberry Pi 4")
        engine.log_message("sess-1", "assistant", "Done, port 8765 is ready.")
        engine.log_message("sess-2", "user", "Play lo-fi beats on YouTube")

        hits = engine.search_sessions("Raspberry Pi")
        assert len(hits) == 1
        assert hits[0]["session_id"] == "sess-1"
        assert "FastMCP" in hits[0]["content"]

        # Punctuation / special characters should not break FTS5
        safe_hits = engine.search_sessions("C++ / foo:bar?")
        assert isinstance(safe_hits, list)
    finally:
        engine.close()


def test_file_artifacts_persist_across_sessions_and_inject_into_prompt(tmp_path: Path) -> None:
    from local_pc_agent import LocalPCAgent

    cfg = _make_config(tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg.allowed_workspaces = [ws]

    excel_path = ws / "sample_data.xlsx"
    excel_path.write_text("dummy", encoding="utf-8")

    # Session 1 records the artifact
    agent1 = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        agent1._record_file_action("created", excel_path, summary="Q4 sales sheet")
        artifacts = agent1.memory.get_recent_file_artifacts(limit=15)
        assert len(artifacts) == 1
        assert artifacts[0]["filename"] == "sample_data.xlsx"
        assert artifacts[0]["full_path"] == str(excel_path.resolve())
    finally:
        agent1.memory.close()

    # Session 2 sees it in startup system prompt and via find_recent_files("excel") / ("xlsx")
    agent2 = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        sys_prompt = agent2._build_system_instruction()
        assert "Recent Files Created/Opened by Jarvis:" in sys_prompt
        assert "sample_data.xlsx" in sys_prompt
        assert str(excel_path.resolve()) in sys_prompt

        tool_map = {fn.__name__: fn for fn in agent2._get_tool_callables()}
        excel_hits = tool_map["find_recent_files"]("excel")
        xlsx_hits = tool_map["find_recent_files"]("xlsx")
        assert len(excel_hits) == 1
        assert excel_hits[0]["full_path"] == str(excel_path.resolve())
        assert xlsx_hits[0]["full_path"] == str(excel_path.resolve())

        # Workspace fallback when a file isn't in state.db yet
        untracked = ws / "untracked_report.xlsx"
        untracked.write_text("dummy2", encoding="utf-8")
        fallback_hits = tool_map["find_recent_files"]("untracked_report")
        assert len(fallback_hits) == 1
        assert fallback_hits[0]["full_path"] == str(untracked.resolve())
    finally:
        agent2.memory.close()
