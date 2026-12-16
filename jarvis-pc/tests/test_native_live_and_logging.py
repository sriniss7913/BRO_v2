"""Unit tests for native_live config, barge-in queue flushing, manual tool safety routing, and logging."""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import JarvisConfig
from local_pc_agent import LocalPCAgent
from logging_setup import setup_logging
from voice_engine import VoiceEngine


def _make_config(tmp_path: Path) -> JarvisConfig:
    cfg = JarvisConfig(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        memories_dir=tmp_path / "data" / "memories",
        skills_dir=tmp_path / "data" / "skills",
        logs_dir=tmp_path / "data" / "logs",
        log_file=tmp_path / "data" / "logs" / "jarvis.log",
        db_path=tmp_path / "data" / "jarvis.db",
        allowed_workspaces=[tmp_path / "workspace"],
        voice_mode="native_live",
        live_response_modality="AUDIO",
        live_voice_name="Kore",
        gemini_live_model="gemini-4-live",
    )
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    cfg.ensure_directories()
    return cfg


def test_live_connect_config_construction(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        live_cfg = agent.build_live_connect_config()
        assert types.Modality.AUDIO in live_cfg.response_modalities
        assert live_cfg.speech_config.voice_config.prebuilt_voice_config.voice_name == "Kore"
        assert live_cfg.input_audio_transcription is not None
        assert live_cfg.output_audio_transcription is not None
        assert live_cfg.system_instruction is not None
        assert live_cfg.realtime_input_config is not None
        assert (
            live_cfg.realtime_input_config.automatic_activity_detection.start_of_speech_sensitivity
            == types.StartSensitivity.START_SENSITIVITY_LOW
        )
        assert live_cfg.realtime_input_config.activity_handling == types.ActivityHandling.NO_INTERRUPTION

        cfg.live_allow_barge_in = True
        barge_cfg = agent.build_live_connect_config()
        assert (
            barge_cfg.realtime_input_config.activity_handling
            == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS
        )
        tool_names = {
            fn.__name__
            for fn in live_cfg.tools
            if callable(fn)
        }
        has_google_search = any(
            isinstance(t, types.Tool) and t.google_search is not None
            for t in live_cfg.tools
        )
        assert has_google_search is True
        assert {
            "play_youtube",
            "run_shell",
            "open_url",
            "web_search",
            "end_live_session",
            "write_file",
            "capture_screenshot_b64",
            "arp_scan",
            "start_camera",
            "stop_camera",
            "search_memory",
            "save_skill",
            "run_agy_task",
        }.issubset(tool_names)

        fallback_cfg = agent.build_live_connect_config(include_google_search=False)
        assert not any(
            isinstance(t, types.Tool) and t.google_search is not None
            for t in fallback_cfg.tools
        )
        assert "web_search" in {fn.__name__ for fn in fallback_cfg.tools if callable(fn)}
    finally:
        agent.memory.close()


def test_barge_in_flushes_pcm_playback_queue(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    voice = VoiceEngine(cfg)
    mock_stream = MagicMock()
    voice._pcm_out_stream = mock_stream

    voice.enqueue_pcm24(b"\x01\x02" * 100)
    voice.enqueue_pcm24(b"\x03\x04" * 100)
    assert not voice._pcm_play_queue.empty()

    voice.flush_pcm_playback()
    assert voice._pcm_play_queue.empty()
    assert voice.is_speaking is False
    mock_stream.abort.assert_called_once()
    mock_stream.start.assert_called_once()


@pytest.mark.asyncio
async def test_manual_live_tool_call_safety_routing(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    agent.safety.set_approval_callback(lambda _req: False)
    try:
        # Tier-1 read-only tool succeeds
        mem_res = await agent._execute_live_tool_call(
            types.FunctionCall(id="call-1", name="search_memory", args={"query": "anything"})
        )
        assert mem_res["ok"] is True

        # Tier-3 destructive shell command is blocked
        shell_res = await agent._execute_live_tool_call(
            types.FunctionCall(id="call-2", name="run_shell", args={"command": "rm -rf C:\\"})
        )
        assert shell_res["ok"] is False
        assert "blocked" in shell_res["error"].lower()

        # Tier-3 out-of-workspace write is blocked
        write_res = await agent._execute_live_tool_call(
            types.FunctionCall(
                id="call-3",
                name="write_file",
                args={"path": str(tmp_path / "outside.txt"), "content": "nope"},
            )
        )
        assert write_res["ok"] is False
        assert "blocked" in write_res["error"].lower()

        # Tier-3 camera remains strictly blocked without explicit approval
        cam_res = await agent._execute_live_tool_call(
            types.FunctionCall(id="call-4", name="start_camera", args={"reason": "test"})
        )
        assert cam_res["ok"] is False
        assert cfg.CAMERA_ENABLED is False
        assert cfg.LIVE_STREAM_ACTIVE is False
    finally:
        agent.memory.close()


def test_rotating_file_logging_setup_clears_console_handlers(tmp_path: Path) -> None:
    log_path = tmp_path / "data" / "logs" / "jarvis.log"
    root = logging.getLogger()
    console = logging.StreamHandler()
    root.addHandler(console)

    logger = setup_logging(log_path)
    try:
        assert not any(
            type(h) is logging.StreamHandler for h in root.handlers
        )
        logger.info("test-log-entry")
        logging.getLogger("google_genai.types").warning("Warning: non-text parts in response")
        for h in root.handlers:
            h.flush()

        text = log_path.read_text(encoding="utf-8")
        assert "test-log-entry" in text
        assert "non-text parts in response" in text
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()


def test_half_duplex_mic_gate_and_manual_mute(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.live_allow_barge_in = False
    cfg.live_speaker_cooldown_ms = 350
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        # Initially mic is live
        assert agent.should_send_live_mic_chunk() is True

        # Active playback suppresses mic in speaker mode
        agent.voice.enqueue_pcm24(b"\x01\x02" * 50)
        assert agent.should_send_live_mic_chunk() is False

        # Cooldown window after playback finishes still suppresses mic
        while not agent.voice._pcm_play_queue.empty():
            agent.voice._pcm_play_queue.get_nowait()
        agent.voice._is_speaking = False
        agent.voice._last_playback_end_ts = time.monotonic()
        assert agent.should_send_live_mic_chunk() is False

        # After cooldown elapses, mic opens again
        agent.voice._last_playback_end_ts = time.monotonic() - 0.5
        assert agent.should_send_live_mic_chunk() is True

        # Manual mute suppresses mic regardless of playback state
        assert agent.toggle_live_mic_mute() is True
        assert agent.should_send_live_mic_chunk() is False
        assert agent.toggle_live_mic_mute() is False
        assert agent.should_send_live_mic_chunk() is True
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_youtube_playback_triggers_auto_mute_when_enabled(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.live_auto_mute_on_media = True
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        with patch.object(
            agent.youtube,
            "play_youtube",
            return_value={"ok": True, "title": "Lo-Fi Beats", "url": "https://youtube.com/watch?v=123"},
        ):
            res = await agent._execute_live_tool_call(
                types.FunctionCall(id="yt-1", name="play_youtube", args={"query": "lofi"})
            )
            assert res["ok"] is True
            assert agent._pending_auto_mute_on_media is True
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_native_live_multi_turn_receive_loop_stays_alive(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    stop_event = threading.Event()

    def _make_turn_msg(user_txt: str | None = None, model_txt: str | None = None, turn_complete: bool = False):
        sc = SimpleNamespace(
            interrupted=False,
            input_transcription=SimpleNamespace(text=user_txt) if user_txt else None,
            output_transcription=SimpleNamespace(text=model_txt) if model_txt else None,
            model_turn=None,
            turn_complete=turn_complete,
        )
        return SimpleNamespace(server_content=sc, tool_call=None)

    turn_batches = [
        [
            _make_turn_msg(user_txt="Hello Jarvis"),
            _make_turn_msg(model_txt="Hi there!", turn_complete=True),
        ],
        [
            _make_turn_msg(user_txt="What time is it?"),
            _make_turn_msg(model_txt="It is 10 PM.", turn_complete=True),
        ],
    ]
    receive_calls = 0

    class _FakeSession:
        def receive(self):
            nonlocal receive_calls
            idx = receive_calls
            receive_calls += 1

            async def _gen():
                if idx < len(turn_batches):
                    for item in turn_batches[idx]:
                        yield item
                # After 2nd turn closes its iterator, 3rd call yields nothing -> websocket_closed

            return _gen()

        async def send_realtime_input(self, **_kwargs):
            return None

    async def _fake_mic_stream(_stop_ev, chunk_ms: int = 100):
        if False:
            yield b""

    try:
        with patch.object(agent.voice, "iter_pcm16_chunks", side_effect=_fake_mic_stream):
            reason = await agent._run_live_session_loop(_FakeSession(), stop_event)

        assert reason == "websocket_closed"
        assert receive_calls == 3

        msgs = agent.memory.get_recent_messages(agent.session_id, limit=10)
        contents = [(m["role"], m["content"]) for m in msgs]
        assert contents == [
            ("user", "Hello Jarvis"),
            ("assistant", "Hi there!"),
            ("user", "What time is it?"),
            ("assistant", "It is 10 PM."),
        ]
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_open_url_tool_registration_and_execution(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        with patch("tools_pc.system_ops.webbrowser.open", return_value=True) as mock_open:
            res = await agent._execute_live_tool_call(
                types.FunctionCall(id="url-1", name="open_url", args={"url": "linkedin.com"})
            )
            assert res["ok"] is True
            assert res["url"] == "https://linkedin.com"
            mock_open.assert_called_once_with("https://linkedin.com")
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_end_live_session_triggers_clean_exit(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    stop_event = threading.Event()

    tool_call_msg = SimpleNamespace(
        server_content=None,
        tool_call=SimpleNamespace(
            function_calls=[
                types.FunctionCall(id="end-1", name="end_live_session", args={"reason": "user said bye"})
            ]
        ),
    )
    goodbye_msg = SimpleNamespace(
        server_content=SimpleNamespace(
            interrupted=False,
            input_transcription=None,
            output_transcription=SimpleNamespace(text="Goodbye!"),
            model_turn=None,
            turn_complete=True,
        ),
        tool_call=None,
    )

    class _FakeSession:
        def __init__(self) -> None:
            self.tool_responses: list[object] = []

        def receive(self):
            async def _gen():
                yield tool_call_msg
                yield goodbye_msg

            return _gen()

        async def send_tool_response(self, function_responses):
            self.tool_responses.extend(function_responses)

        async def send_realtime_input(self, **_kwargs):
            return None

    async def _fake_mic_stream(_stop_ev, chunk_ms: int = 100):
        if False:
            yield b""

    fake_session = _FakeSession()
    try:
        with patch.object(agent.voice, "iter_pcm16_chunks", side_effect=_fake_mic_stream):
            reason = await agent._run_live_session_loop(fake_session, stop_event)

        assert reason == "voice_exit"
        assert stop_event.is_set()
        assert len(fake_session.tool_responses) == 1
        assert fake_session.tool_responses[0].name == "end_live_session"
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_cli_text_mode_retains_multi_turn_context(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.voice_mode = "hybrid_tts"
    cfg.gemini_api_key = "test-key"
    agent = LocalPCAgent(config=cfg, enable_hud=False)

    seen_contents: list[list[types.Content]] = []

    async def _fake_stream(*, model, contents, config):
        seen_contents.append(list(contents))
        async def _gen():
            idx = len(seen_contents)
            if idx == 1:
                yield SimpleNamespace(text="Would you like me to open LinkedIn?")
            else:
                yield SimpleNamespace(text="Opening LinkedIn now.")
        return _gen()

    try:
        agent.client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_fake_stream))
        )
        reply1 = await agent.handle_turn(user_text="Can you check my profile?", speak=False)
        assert "LinkedIn" in reply1

        reply2 = await agent.handle_turn(user_text="yes", speak=False)
        assert "Opening LinkedIn" in reply2

        # Second turn must include prior user + model turns plus the new "yes" turn
        assert len(seen_contents) == 2
        second_turn_texts = [
            p.text for c in seen_contents[1] for p in (c.parts or []) if getattr(p, "text", None)
        ]
        assert second_turn_texts == [
            "Can you check my profile?",
            "Would you like me to open LinkedIn?",
            "yes",
        ]
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_self_upgrade_jarvis_blocked_without_tier3_approval(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    agent.safety.set_approval_callback(lambda _req: False)
    try:
        res = await agent._execute_live_tool_call(
            types.FunctionCall(
                id="upg-1",
                name="self_upgrade_jarvis",
                args={"feature_request": "Add a joke tool"},
            )
        )
        assert res["ok"] is False
        assert "blocked" in res["error"].lower()
        assert agent.restart_requested is False
    finally:
        agent.memory.close()


def test_self_upgrade_rollback_on_pytest_failure(tmp_path: Path) -> None:
    repo = tmp_path / "workspace" / "jarvis-pc"
    repo.mkdir(parents=True, exist_ok=True)
    target_py = repo / "sample.py"
    target_py.write_text("VALUE = 1\n", encoding="utf-8")

    cfg = _make_config(tmp_path)
    cfg.base_dir = repo
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        def _fake_run_task(repo_path, _prompt):
            (Path(repo_path) / "sample.py").write_text("VALUE = 999  # broken\n", encoding="utf-8")
            (Path(repo_path) / "new_broken.py").write_text("BROKEN\n", encoding="utf-8")
            return {"ok": True}

        with (
            patch.object(agent.agy, "run_task", side_effect=_fake_run_task),
            patch.object(
                agent.agy,
                "_run_tool",
                return_value=SimpleNamespace(returncode=1, stdout="1 failed", stderr=""),
            ),
        ):
            res = agent.agy.self_upgrade("Break sample", target_dir=repo)

        assert res["ok"] is False
        assert res["rolled_back"] is True
        assert res["restart_required"] is False
        assert target_py.read_text(encoding="utf-8") == "VALUE = 1\n"
        assert not (repo / "new_broken.py").exists()
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_self_upgrade_success_sets_restart_signal(tmp_path: Path) -> None:
    repo = tmp_path / "workspace" / "jarvis-pc"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")

    cfg = _make_config(tmp_path)
    cfg.base_dir = repo
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    agent.safety.set_approval_callback(lambda _req: True)
    try:
        with (
            patch.object(agent.agy, "run_task", return_value={"ok": True}),
            patch.object(
                agent.agy,
                "_run_tool",
                return_value=SimpleNamespace(returncode=0, stdout="17 passed", stderr=""),
            ),
        ):
            res = await agent._execute_live_tool_call(
                types.FunctionCall(
                    id="upg-2",
                    name="self_upgrade_jarvis",
                    args={"feature_request": "Add new capability"},
                )
            )

        assert res["ok"] is True
        assert res["restart_required"] is True
        assert res["exit_code"] == 42
        assert agent.restart_requested is True
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_file_actions_auto_remember_path_in_memory(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    target = tmp_path / "workspace" / "budget_2026.xlsx"
    try:
        write_res = await agent._execute_live_tool_call(
            types.FunctionCall(
                id="file-1",
                name="write_file",
                args={"path": str(target), "content": "col1,col2\n1,2\n"},
            )
        )
        assert write_res["ok"] is True

        hits = agent.memory.search_sessions("budget_2026")
        assert len(hits) >= 1
        assert str(target.resolve()) in hits[0]["content"]
        assert "budget_2026.xlsx" in agent.memory.read_long_term_memory()
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_live_idle_timeout_sleeps_cleanly(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.live_idle_timeout_sec = 0.08  # type: ignore[assignment]
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    stop_event = threading.Event()

    class _IdleSession:
        def receive(self):
            async def _gen():
                await asyncio.sleep(0.5)
                if False:
                    yield None

            return _gen()

        async def send_realtime_input(self, **_kwargs):
            return None

    async def _fake_mic_stream(_stop_ev, chunk_ms: int = 100):
        while not _stop_ev.is_set():
            await asyncio.sleep(0.02)
            yield b"\x00" * 320

    import asyncio

    try:
        with patch.object(agent.voice, "iter_pcm16_chunks", side_effect=_fake_mic_stream):
            reason = await agent._run_live_session_loop(_IdleSession(), stop_event)

        assert reason == "idle_timeout"
        assert stop_event.is_set()
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_wake_standby_transitions_to_live_and_returns_on_voice_exit(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    agent = LocalPCAgent(config=cfg, enable_hud=False)

    wake_calls = 0
    live_reasons = ["voice_exit", "user_quit"]
    live_calls = 0

    def _fake_wait_for_wake(stop_ev):
        nonlocal wake_calls
        wake_calls += 1
        return True

    async def _fake_live_session():
        nonlocal live_calls
        r = live_reasons[live_calls]
        live_calls += 1
        return r

    try:
        with (
            patch.object(agent.voice, "wait_for_wake_word", side_effect=_fake_wait_for_wake),
            patch.object(agent.voice, "play_wake_chime") as mock_chime,
            patch.object(agent, "run_native_live_session", side_effect=_fake_live_session),
        ):
            await agent.run_wake_standby()

        # 1st wake -> voice_exit -> returns to standby -> 2nd wake -> user_quit -> exits
        assert wake_calls == 2
        assert live_calls == 2
        assert mock_chime.call_count == 2
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_live_session_does_not_swallow_next_cli_stdin_command(tmp_path: Path, monkeypatch) -> None:
    import io

    cfg = _make_config(tmp_path)
    cfg.gemini_api_key = "test-key"
    agent = LocalPCAgent(config=cfg, enable_hud=False)

    # Simulate buffered stdin line waiting for CLI after Live exits
    fake_stdin = io.StringIO("/quit\n")
    monkeypatch.setattr(sys, "stdin", fake_stdin)

    class _FakeConnectCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    try:
        with (
            patch.object(agent.voice, "start_pcm_playback"),
            patch.object(agent.voice, "stop_pcm_playback"),
            patch.object(agent, "_run_live_session_loop", return_value="voice_exit"),
            patch("local_pc_agent.genai.Client") as mock_client_cls,
        ):
            mock_client_cls.return_value.aio.live.connect.return_value = _FakeConnectCtx()
            reason = await agent.run_native_live_session()

        assert reason == "voice_exit"
        # Non-blocking msvcrt reader must NOT have consumed stdin!
        assert sys.stdin.readline() == "/quit\n"
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_blocked_receive_cancels_within_one_second_on_idle_timeout(tmp_path: Path) -> None:
    import asyncio

    cfg = _make_config(tmp_path)
    cfg.live_idle_timeout_sec = 0.08  # type: ignore[assignment]
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    stop_event = threading.Event()
    never_resolves: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    class _ForeverBlockedSession:
        def receive(self):
            async def _gen():
                await never_resolves
                if False:
                    yield None

            return _gen()

        async def send_realtime_input(self, **_kwargs):
            return None

    async def _fake_mic_stream(_stop_ev, chunk_ms: int = 100):
        while not _stop_ev.is_set():
            await asyncio.sleep(0.02)
            yield b"\x00" * 320

    try:
        t0 = time.monotonic()
        with patch.object(agent.voice, "iter_pcm16_chunks", side_effect=_fake_mic_stream):
            reason = await asyncio.wait_for(
                agent._run_live_session_loop(_ForeverBlockedSession(), stop_event),
                timeout=1.0,
            )
        elapsed = time.monotonic() - t0
        assert reason == "idle_timeout"
        assert elapsed < 1.0
        assert stop_event.is_set()
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_key_listener_threads_stop_cleanly_before_cli_return(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.gemini_api_key = "test-key"
    agent = LocalPCAgent(config=cfg, enable_hud=False)

    class _FakeConnectCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return False

    try:
        with (
            patch.object(agent.voice, "start_pcm_playback"),
            patch.object(agent.voice, "stop_pcm_playback"),
            patch.object(agent, "_run_live_session_loop", return_value="idle_timeout"),
            patch("local_pc_agent.genai.Client") as mock_client_cls,
        ):
            mock_client_cls.return_value.aio.live.connect.return_value = _FakeConnectCtx()
            reason = await agent.run_native_live_session()

        assert reason == "idle_timeout"
        alive_ctrl_threads = [
            t for t in threading.enumerate() if t.name in {"jarvis-live-ctrl", "jarvis-wake-ctrl"} and t.is_alive()
        ]
        assert alive_ctrl_threads == []
    finally:
        agent.memory.close()


def test_broad_powershell_recurse_scan_is_guarded(tmp_path: Path) -> None:
    from safety import SafetyGate
    from tools_pc.system_ops import SystemOpsTools

    cfg = _make_config(tmp_path)
    sys_ops = SystemOpsTools(cfg, SafetyGate(cfg))
    guarded = sys_ops._guard_broad_scan("Get-ChildItem -Path C:\\ -Recurse -Filter '*bro*'")
    assert "-Depth 4" in guarded
    assert "-Exclude" in guarded
    assert "'Windows'" in guarded


def test_live_connect_config_text_modality_omits_audio_output_fields(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.live_response_modality = "TEXT"
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    try:
        text_cfg = agent.build_live_connect_config()
        assert text_cfg.response_modalities == [types.Modality.TEXT]
        assert text_cfg.speech_config is None
        assert text_cfg.output_audio_transcription is None
        assert text_cfg.input_audio_transcription is not None
        assert len(text_cfg.tools) > 1
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_text_modality_streams_part_text_and_skips_speaker_queue(
    tmp_path: Path, capsys
) -> None:
    cfg = _make_config(tmp_path)
    cfg.live_response_modality = "TEXT"
    cfg.live_idle_timeout_sec = 0
    agent = LocalPCAgent(config=cfg, enable_hud=False)
    stop_event = threading.Event()

    msg1 = SimpleNamespace(
        server_content=SimpleNamespace(
            interrupted=False,
            input_transcription=SimpleNamespace(text="Hello in text mode"),
            output_transcription=None,
            model_turn=SimpleNamespace(
                parts=[SimpleNamespace(text="Hi! ", inline_data=None)]
            ),
            turn_complete=False,
        ),
        tool_call=None,
    )
    msg2 = SimpleNamespace(
        server_content=SimpleNamespace(
            interrupted=False,
            input_transcription=None,
            output_transcription=None,
            model_turn=SimpleNamespace(
                parts=[SimpleNamespace(text="How can I help?", inline_data=None)]
            ),
            turn_complete=True,
        ),
        tool_call=None,
    )

    calls = 0

    class _FakeTextSession:
        def receive(self):
            nonlocal calls
            idx = calls
            calls += 1

            async def _gen():
                if idx == 0:
                    yield msg1
                    yield msg2

            return _gen()

        async def send_realtime_input(self, **_kwargs):
            return None

    async def _fake_mic_stream(_stop_ev, chunk_ms: int = 100):
        if False:
            yield b""

    try:
        with (
            patch.object(agent.voice, "iter_pcm16_chunks", side_effect=_fake_mic_stream),
            patch.object(agent.voice, "enqueue_pcm24") as mock_enqueue,
        ):
            reason = await agent._run_live_session_loop(
                _FakeTextSession(), stop_event, response_modality="TEXT"
            )

        assert reason == "websocket_closed"
        mock_enqueue.assert_not_called()

        captured = capsys.readouterr().out
        assert "You> Hello in text mode" in captured
        assert "Jarvis> Hi! How can I help?" in captured

        msgs = agent.memory.get_recent_messages(agent.session_id, limit=10)
        assert [(m["role"], m["content"]) for m in msgs] == [
            ("user", "Hello in text mode"),
            ("assistant", "Hi! How can I help?"),
        ]
    finally:
        agent.memory.close()


def test_adaptive_vad_preroll_and_min_speech_click_filter(tmp_path: Path) -> None:
    import numpy as np

    cfg = _make_config(tmp_path)
    cfg.mic_sample_rate = 16000
    cfg.vad_min_rms = 80.0
    cfg.vad_energy_multiplier = 2.2
    cfg.vad_min_speech_ms = 300
    cfg.vad_silence_ms = 200  # 4 chunks @ 50ms
    voice = VoiceEngine(cfg)

    chunk_samples = 800  # 50ms @ 16kHz
    quiet = np.full((chunk_samples, 1), 20, dtype=np.int16)
    loud = np.full((chunk_samples, 1), 1000, dtype=np.int16)

    # Calibration: 8 warmup chunks (400ms) + 12 ambient chunks (600ms)
    # Listen: 2 quiet -> 2 loud (100ms click < 300ms!) -> 5 quiet (resets!)
    # -> 4 quiet (pre-roll) -> 8 loud (400ms speech >= 300ms!) -> 5 quiet (silence cutoff)
    chunks = (
        [quiet] * 8
        + [quiet] * 12
        + [quiet] * 2
        + [loud] * 2
        + [quiet] * 5
        + [quiet] * 4
        + [loud] * 8
        + [quiet] * 5
    )
    idx = 0

    class _FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _n):
            nonlocal idx
            c = chunks[min(idx, len(chunks) - 1)]
            idx += 1
            return c, False

    with patch("voice_engine.sd.InputStream", return_value=_FakeStream()):
        noise = voice.calibrate_noise_floor(duration_sec=0.6, warmup_sec=0.4, chunk_ms=50)
        assert noise == pytest.approx(0.0, abs=1.0)
        assert voice.get_vad_threshold() == 80.0  # floored at VAD_MIN_RMS

        wav_bytes = voice.listen_until_silence(pre_roll_sec=0.2, chunk_ms=50)

    assert wav_bytes.startswith(b"RIFF")
    # 4 pre-roll + 8 loud + 4 silence = 16 chunks = 800ms -> 25600 bytes PCM + 44 header
    assert len(wav_bytes) >= 44 + 12 * chunk_samples * 2


@pytest.mark.asyncio
async def test_vad_text_turn_keeps_history_text_only(tmp_path: Path, capsys) -> None:
    cfg = _make_config(tmp_path)
    cfg.voice_mode = "vad_text"
    cfg.gemini_model = "gemini-3.5-flash-lite"
    cfg.gemini_api_key = "test-key"
    agent = LocalPCAgent(config=cfg, enable_hud=False)

    seen_contents: list[list[types.Content]] = []

    async def _fake_stream(*, model, contents, config):
        seen_contents.append(list(contents))

        async def _gen():
            yield SimpleNamespace(text="Checked! ")
            yield SimpleNamespace(text="It is sunny.")

        return _gen()

    try:
        agent.client = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=_fake_stream))
        )
        reply1 = await agent.run_vad_text_turn(b"RIFF_FAKE_WAV_1")
        assert reply1 == "Checked! It is sunny."

        reply2 = await agent.run_vad_text_turn(b"RIFF_FAKE_WAV_2")
        assert reply2 == "Checked! It is sunny."

        # Turn 2 history must NOT contain raw WAV inline_data from Turn 1
        turn2_history = seen_contents[1][:-1]
        for content in turn2_history:
            for part in content.parts or []:
                assert getattr(part, "inline_data", None) is None
                assert getattr(part, "text", None) is not None

        # Only the current turn carries audio/wav bytes
        current_turn_parts = seen_contents[1][-1].parts or []
        assert any(
            getattr(p, "inline_data", None) is not None and p.inline_data.data == b"RIFF_FAKE_WAV_2"
            for p in current_turn_parts
        )

        out = capsys.readouterr().out
        assert "Bro> Checked! It is sunny." in out
    finally:
        agent.memory.close()


@pytest.mark.asyncio
async def test_vad_text_loop_exits_cleanly_on_ctrl_c(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.voice_mode = "vad_text"
    agent = LocalPCAgent(config=cfg, enable_hud=False)

    try:
        with (
            patch.object(agent.voice, "calibrate_noise_floor", return_value=50.0),
            patch.object(agent.voice, "listen_until_silence", side_effect=KeyboardInterrupt),
        ):
            await agent.run_vad_text_loop()
        assert agent.hud.status == "Idle"
    finally:
        agent.memory.close()


def test_dc_offset_and_warmup_spike_do_not_inflate_noise_floor(tmp_path: Path) -> None:
    import numpy as np

    cfg = _make_config(tmp_path)
    cfg.mic_sample_rate = 16000
    voice = VoiceEngine(cfg)

    chunk_samples = 800  # 50ms
    # Huge +2700 DC offset with zero AC signal -> raw_rms=2700, dc_removed_rms=0
    dc_silent = np.full((chunk_samples, 1), 2700, dtype=np.int16)
    # Loud pop during 400ms warmup (8 chunks)
    warmup_pop = np.tile(np.array([[2000], [-2000]], dtype=np.int16), (chunk_samples // 2, 1))

    chunks = [warmup_pop] * 8 + [dc_silent] * 12
    idx = 0

    class _FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _n):
            nonlocal idx
            c = chunks[min(idx, len(chunks) - 1)]
            idx += 1
            return c, False

    with patch("voice_engine.sd.InputStream", return_value=_FakeStream()):
        noise = voice.calibrate_noise_floor(duration_sec=0.6, warmup_sec=0.4, chunk_ms=50)

    assert noise == pytest.approx(0.0, abs=1e-3)
    assert voice.get_vad_threshold() == cfg.vad_min_rms


def test_quiet_speech_around_200_rms_triggers_capture(tmp_path: Path) -> None:
    import numpy as np

    cfg = _make_config(tmp_path)
    cfg.mic_sample_rate = 16000
    cfg.vad_min_rms = 80.0
    cfg.vad_energy_multiplier = 2.2
    cfg.vad_min_speech_ms = 300
    cfg.vad_silence_ms = 200
    voice = VoiceEngine(cfg)

    chunk_samples = 800  # 50ms
    # Ambient with +2700 DC offset and ~25 AC RMS
    t = np.arange(chunk_samples, dtype=np.float32)
    ambient = (2700 + 35 * np.sin(2 * np.pi * 200 * t / 16000)).astype(np.int16).reshape(-1, 1)
    # Quiet speech with +2700 DC offset and ~210 AC RMS (amplitude ~300)
    quiet_speech = (2700 + 300 * np.sin(2 * np.pi * 300 * t / 16000)).astype(np.int16).reshape(-1, 1)

    chunks = [ambient] * 8 + [ambient] * 12 + [ambient] * 4 + [quiet_speech] * 8 + [ambient] * 5
    idx = 0

    class _FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _n):
            nonlocal idx
            c = chunks[min(idx, len(chunks) - 1)]
            idx += 1
            return c, False

    with patch("voice_engine.sd.InputStream", return_value=_FakeStream()):
        noise = voice.calibrate_noise_floor(duration_sec=0.6, warmup_sec=0.4, chunk_ms=50)
        assert noise < 40.0
        wav_bytes = voice.listen_until_silence(pre_roll_sec=0.2, chunk_ms=50)

    assert wav_bytes.startswith(b"RIFF")
    assert len(wav_bytes) > 44


def test_sentence_splitter_streaming_tokens_and_markdown_stripping() -> None:
    from voice_engine import SentenceSplitter

    splitter = SentenceSplitter()
    tokens = ["**Hello!** ", "How ", "are ", "you? ", "Dr. Smith ", "has 20.5 ", "items left."]
    emitted: list[str] = []
    for tok in tokens:
        emitted.extend(splitter.feed(tok))
    tail = splitter.flush()
    if tail:
        emitted.append(tail)

    assert emitted == [
        "Hello!",
        "How are you?",
        "Dr. Smith has 20.5 items left.",
    ]


@pytest.mark.asyncio
async def test_streaming_sentence_tts_pipelined_order_and_error_recovery(tmp_path: Path) -> None:
    from voice_engine import StreamingSentenceTTS

    cfg = _make_config(tmp_path)
    cfg.live_speaker_cooldown_ms = 200
    voice = VoiceEngine(cfg)

    played: list[str] = []

    async def _fake_synth(sentence: str):
        if "fail" in sentence.lower():
            # Simulate edge-tts NoAudioReceived / network failure handled gracefully
            return None
        return sentence.encode("utf-8"), 24000

    def _fake_play(pcm_bytes: bytes, _sr: int) -> None:
        played.append(pcm_bytes.decode("utf-8"))

    tts = StreamingSentenceTTS(voice, synthesize_fn=_fake_synth, play_fn=_fake_play)
    await tts.start()
    await tts.feed("First sentence. ")
    await tts.feed("This will fail. ")
    await tts.feed("Third sentence!")
    await tts.finish()

    assert played == ["First sentence.", "Third sentence!"]
    # Speaker cooldown should remain active immediately after playback finishes
    assert voice.is_speaker_active_or_cooling is True
    # Once cooldown window elapses, mic gate clears
    voice._last_playback_end_ts = time.monotonic() - 0.5
    assert voice.is_speaker_active_or_cooling is False
