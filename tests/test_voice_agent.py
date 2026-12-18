"""Unit tests for Bro Pi voice-first agent (gemini-3.8-live + Flash worker)."""

from __future__ import annotations

import array
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import PiConfig
from voice_agent import BroPiVoiceAgent, compute_ac_rms_s16


def _make_config(tmp_path: Path) -> PiConfig:
    shared = tmp_path / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    return PiConfig(
        base_dir=tmp_path,
        db_path=tmp_path / "pi_state.db",
        soul_path=tmp_path / "SOUL.md",
        gemini_api_key="test-key",
        gemini_live_model="gemini-3.8-live",
        gemini_reasoning_model="gemini-3.8-flash",
        gemini_fast_model="gemini-3.5-flash-lite",
        daily_budget_inr=30.0,
        live_idle_timeout_sec=1,
        allowed_roots=[shared],
    )


def test_compute_ac_rms_s16_removes_dc_offset() -> None:
    dc = array.array("h", [2500] * 400).tobytes()
    assert compute_ac_rms_s16(dc) == pytest.approx(0.0, abs=1e-3)


def test_background_model_routing_and_tier3_gate(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = BroPiVoiceAgent(cfg)
    try:
        # Below 70% budget -> gemini-3.8-flash
        assert agent.select_background_model() == "gemini-3.8-flash"

        # Tier-3 destructive task requires explicit confirmation
        blocked = agent.execute_deep_task("delete notes.txt", confirmed_destructive=False)
        assert blocked["ok"] is False
        assert blocked["requires_confirmation"] is True

        # Non-destructive task logs tokens into usage_ledger
        fake_resp = SimpleNamespace(
            text="Checked shared folder.",
            usage_metadata=SimpleNamespace(prompt_token_count=200, candidates_token_count=50),
        )
        agent.client = MagicMock()
        agent.client.models.generate_content.return_value = fake_resp
        ok_res = agent.execute_deep_task("list files in shared")
        assert ok_res["ok"] is True
        assert ok_res["model"] == "gemini-3.8-flash"
        assert agent.state.get_daily_spend_inr() > 0.0

        # Exceed 70% of 30 INR (21 INR) -> falls back to gemini-3.5-flash-lite
        agent.state.record_live_minutes("gemini-3.8-live", 50.0, source="test")
        assert agent.select_background_model() == "gemini-3.5-flash-lite"
    finally:
        agent.state.close()


@pytest.mark.asyncio
async def test_live_session_restores_a2dp_and_logs_usage(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = BroPiVoiceAgent(cfg)
    profiles_set: list[str] = []

    class _FakeLiveSession:
        def receive(self):
            async def _gen():
                if False:
                    yield None

            return _gen()

        async def send_realtime_input(self, **_kwargs):
            return None

    class _FakeConnectCtx:
        async def __aenter__(self):
            return _FakeLiveSession()

        async def __aexit__(self, *_args):
            return False

    fake_proc = MagicMock()
    fake_proc.returncode = None
    fake_proc.stdout = MagicMock()

    async def _fake_readexactly(_n):
        await __import__("asyncio").sleep(0.05)
        return b"\x00" * 3200

    fake_proc.stdout.readexactly = _fake_readexactly

    async def _fake_wait():
        fake_proc.returncode = 0
        return 0

    fake_proc.wait = _fake_wait

    try:
        agent.client = MagicMock()
        agent.client.aio.live.connect.return_value = _FakeConnectCtx()

        with (
            patch.object(agent, "set_bt_profile", side_effect=lambda p: profiles_set.append(p) or True),
            patch("voice_agent.asyncio.create_subprocess_exec", return_value=fake_proc),
        ):
            reason = await agent.run_live_session()

        assert reason == "websocket_closed"
        assert profiles_set[0] == "headset-head-unit-cvsd"
        assert profiles_set[-1] == "a2dp-sink"

        rows = agent.state._conn.execute("SELECT * FROM usage_ledger WHERE source = 'pi_live'").fetchall()
        assert len(rows) == 1
        assert rows[0]["model"] == "gemini-3.8-live"
    finally:
        agent.state.close()


@pytest.mark.asyncio
async def test_hey_jarvis_wake_word_gates_live_session(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = BroPiVoiceAgent(cfg)

    fake_oww = MagicMock()
    # First 80ms frame: below 0.5; second 80ms frame: > 0.5 triggers wake!
    fake_oww.predict.side_effect = [{"hey_jarvis": 0.12}, {"hey_jarvis": 0.87}]
    agent._oww_model = fake_oww

    fake_proc = MagicMock()
    fake_proc.returncode = None
    fake_proc.stdout = MagicMock()
    calls = 0

    async def _fake_readexactly(n: int):
        nonlocal calls
        calls += 1
        return b"\x00" * n

    fake_proc.stdout.readexactly = _fake_readexactly

    async def _fake_wait():
        fake_proc.returncode = 0
        return 0

    fake_proc.wait = _fake_wait

    try:
        with patch("voice_agent.asyncio.create_subprocess_exec", return_value=fake_proc):
            triggered_pcm = await agent._wait_for_speech_or_notification()

        assert triggered_pcm is not None
        assert len(triggered_pcm) == 2560
        assert calls == 2
        assert "You are Bro" in agent._build_system_instruction()
    finally:
        agent.state.close()


@pytest.mark.asyncio
async def test_live_switch_to_text_mode_tool_exits_cleanly(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg = PiConfig(**{**cfg.__dict__, "live_idle_timeout_sec": 5})
    agent = BroPiVoiceAgent(cfg)
    profiles_set: list[str] = []

    class _FakeLiveSession:
        async def send_tool_response(self, **_kwargs):
            return None

        async def send_realtime_input(self, **_kwargs):
            return None

        def receive(self):
            async def _gen():
                yield SimpleNamespace(
                    server_content=None,
                    tool_call=SimpleNamespace(
                        function_calls=[SimpleNamespace(id="tc-1", name="switch_to_text_mode", args={"reason": "voice"})]
                    ),
                )
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        interrupted=False,
                        input_transcription=SimpleNamespace(text="switch to text mode"),
                        output_transcription=SimpleNamespace(text="Switching to text mode, bro."),
                        model_turn=None,
                        turn_complete=True,
                    ),
                    tool_call=None,
                )

            return _gen()

    class _FakeConnectCtx:
        async def __aenter__(self):
            return _FakeLiveSession()

        async def __aexit__(self, *_args):
            return False

    fake_proc = MagicMock()
    fake_proc.returncode = None
    fake_proc.stdout = MagicMock()

    async def _fake_readexactly(_n):
        await asyncio.sleep(0.05)
        return b"\x00" * 3200

    fake_proc.stdout.readexactly = _fake_readexactly

    async def _fake_wait():
        fake_proc.returncode = 0
        return 0

    fake_proc.wait = _fake_wait

    import asyncio

    try:
        agent.set_bt_profile = lambda p: profiles_set.append(p) or True  # type: ignore[method-assign]
        agent.client = MagicMock()
        agent.client.aio.live.connect.return_value = _FakeConnectCtx()
        with patch("voice_agent.asyncio.create_subprocess_exec", return_value=fake_proc):
            reason = await agent.run_live_session()

        assert reason == "switch_to_text"
        assert profiles_set[0] == "headset-head-unit-cvsd"
        assert profiles_set[-1] == "a2dp-sink"
    finally:
        agent.state.close()


@pytest.mark.asyncio
async def test_run_text_cli_uses_flash_lite_and_switches_back_to_live(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = BroPiVoiceAgent(cfg)
    prompts = iter(["check disk", "/live"])

    fake_resp = SimpleNamespace(
        text="Disk has plenty of space, bro.",
        usage_metadata=SimpleNamespace(prompt_token_count=120, candidates_token_count=30),
    )
    agent.client = MagicMock()
    agent.client.models.generate_content.return_value = fake_resp

    try:
        res = await agent.run_text_cli(input_fn=lambda _p: next(prompts))
        assert res == "switch_to_live"
        call_kwargs = agent.client.models.generate_content.call_args.kwargs
        assert call_kwargs["model"] == "gemini-3.5-flash-lite"
        assert agent.state.get_daily_spend_inr() > 0.0
    finally:
        agent.state.close()


@pytest.mark.asyncio
async def test_play_wake_ack_plays_prerecorded_wav(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    ack = tmp_path / "assets" / "wake_ack.wav"
    ack.parent.mkdir(parents=True, exist_ok=True)
    ack.write_bytes(b"RIFF")
    t_ack = tmp_path / "assets" / "text_mode_ack.wav"
    t_ack.write_bytes(b"RIFF")

    agent = BroPiVoiceAgent(cfg)
    fake_proc = MagicMock()

    async def _wait():
        return 0

    fake_proc.wait = _wait
    try:
        with patch("voice_agent.asyncio.create_subprocess_exec", return_value=fake_proc) as mocked_exec:
            await agent._play_wake_ack()
            await agent._play_text_mode_ack()
        assert mocked_exec.call_count == 2
        assert mocked_exec.call_args_list[0].args[0] == "pw-play"
        assert str(ack) in mocked_exec.call_args_list[0].args
        assert str(t_ack) in mocked_exec.call_args_list[1].args
    finally:
        agent.state.close()


def test_web_search_and_live_tool_registration(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = BroPiVoiceAgent(cfg)
    try:
        live_cfg = agent.build_live_config()
        tool_names = {fn.__name__ for fn in live_cfg.tools}
        for expected in {
            "list_dir",
            "navigate",
            "read_file",
            "open_file",
            "create_file",
            "remember_fact",
            "recall_memory",
            "forget_memory",
            "web_search",
            "switch_to_text_mode",
            "execute_deep_task",
        }:
            assert expected in tool_names

        fake_resp = SimpleNamespace(
            text="Chennai weather is 30C and clear.",
            usage_metadata=SimpleNamespace(prompt_token_count=90, candidates_token_count=20),
            candidates=[
                SimpleNamespace(
                    grounding_metadata=SimpleNamespace(
                        grounding_chunks=[
                            SimpleNamespace(web=SimpleNamespace(title="Weather", uri="https://example.com/weather"))
                        ]
                    )
                )
            ],
        )
        agent.client = MagicMock()
        agent.client.models.generate_content.return_value = fake_resp
        ws = agent.web_search("Chennai weather", max_results=3)
        assert ws["ok"] is True
        assert "30C" in ws["summary"]
        assert ws["sources"][0]["uri"] == "https://example.com/weather"
        assert agent.state.get_daily_spend_inr() > 0.0
    finally:
        agent.state.close()


@pytest.mark.asyncio
async def test_play_wake_ack_plays_prerecorded_wav(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    ack = tmp_path / "assets" / "wake_ack.wav"
    ack.parent.mkdir(parents=True, exist_ok=True)
    ack.write_bytes(b"RIFF")
    t_ack = tmp_path / "assets" / "text_mode_ack.wav"
    t_ack.write_bytes(b"RIFF")

    agent = BroPiVoiceAgent(cfg)
    fake_proc = MagicMock()

    async def _wait():
        return 0

    fake_proc.wait = _wait
    try:
        with patch("voice_agent.asyncio.create_subprocess_exec", return_value=fake_proc) as mocked_exec:
            await agent._play_wake_ack()
            await agent._play_text_mode_ack()
        assert mocked_exec.call_count == 2
        assert mocked_exec.call_args_list[0].args[0] == "pw-play"
        assert str(ack) in mocked_exec.call_args_list[0].args
        assert str(t_ack) in mocked_exec.call_args_list[1].args
    finally:
        agent.state.close()
