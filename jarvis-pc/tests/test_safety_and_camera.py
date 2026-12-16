"""Unit tests for SafetyGate tiers and strictly opt-in CameraStreamManager."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import JarvisConfig
from safety import ApprovalRequest, SafetyError, SafetyGate, SafetyTier
from tools_pc.camera_stream import CameraStreamManager


def _make_config(tmp_path: Path) -> JarvisConfig:
    cfg = JarvisConfig(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        memories_dir=tmp_path / "data" / "memories",
        skills_dir=tmp_path / "data" / "skills",
        db_path=tmp_path / "data" / "jarvis.db",
        allowed_workspaces=[tmp_path / "workspace"],
        auto_approve_all=False,
    )
    (tmp_path / "workspace").mkdir(parents=True, exist_ok=True)
    cfg.ensure_directories()
    return cfg


def test_camera_disabled_by_default_and_never_opens_on_init(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    safety = SafetyGate(cfg)
    with patch("tools_pc.camera_stream.cv2") as mock_cv2:
        cam = CameraStreamManager(cfg, safety)
        assert cfg.CAMERA_ENABLED is False
        assert cfg.LIVE_STREAM_ACTIVE is False
        mock_cv2.VideoCapture.assert_not_called()
        assert cam.get_latest_frame() is None


def test_camera_blocked_without_explicit_tier3_approval(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    seen_requests: list[ApprovalRequest] = []

    def deny_all(req: ApprovalRequest) -> bool:
        seen_requests.append(req)
        return False

    safety = SafetyGate(cfg, approval_callback=deny_all)
    with patch("tools_pc.camera_stream.cv2") as mock_cv2:
        cam = CameraStreamManager(cfg, safety)
        with pytest.raises(SafetyError):
            cam.capture_single_frame("Test capture")

        mock_cv2.VideoCapture.assert_not_called()
        assert len(seen_requests) == 1
        assert seen_requests[0].tier == SafetyTier.TIER_3_CRITICAL
        assert seen_requests[0].required_phrase == "APPROVE CAMERA"
        assert cfg.CAMERA_ENABLED is False
        assert cfg.LIVE_STREAM_ACTIVE is False


def test_camera_releases_hardware_and_clears_hud_on_stop(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    hud_states: list[bool] = []
    safety = SafetyGate(cfg, approval_callback=lambda _req: True)

    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = True
    mock_cap.read.return_value = (True, "fake_frame")

    with patch("tools_pc.camera_stream.cv2") as mock_cv2:
        mock_cv2.VideoCapture.return_value = mock_cap
        mock_cv2.imencode.return_value = (True, b"jpegbytes")

        cam = CameraStreamManager(cfg, safety, on_state_change=hud_states.append)
        frame = cam.capture_single_frame("Approved single shot")
        assert frame == b"jpegbytes"

        # Single frame capture must immediately release hardware and revoke approval
        mock_cap.release.assert_called_once()
        assert cfg.CAMERA_ENABLED is False
        assert cfg.LIVE_STREAM_ACTIVE is False
        assert safety.camera_approved is False
        assert hud_states == [True, False]


def test_safety_tiers_for_commands_and_writes(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    safety = SafetyGate(cfg, approval_callback=lambda _req: False)

    assert safety.classify_command("Get-Process") == SafetyTier.TIER_1_SAFE
    assert safety.classify_command("rm -rf C:\\") == SafetyTier.TIER_3_CRITICAL
    with pytest.raises(SafetyError):
        safety.assert_command_allowed("Remove-Item -Recurse -Force C:\\temp")

    inside = tmp_path / "workspace" / "hello.txt"
    outside = tmp_path / "outside.txt"
    assert safety.classify_file_write(inside) == SafetyTier.TIER_2_MODERATE
    assert safety.classify_file_write(outside) == SafetyTier.TIER_3_CRITICAL
    with pytest.raises(SafetyError):
        safety.assert_write_allowed(outside)
