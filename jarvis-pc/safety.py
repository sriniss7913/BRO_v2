"""Tiered safety guardrail engine and explicit Tier-3 approval gate for Jarvis."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Callable

from config import JarvisConfig


class SafetyTier(IntEnum):
    """Risk classification for PC actions."""

    TIER_1_SAFE = 1      # Read-only inspection, media controls, memory reads
    TIER_2_MODERATE = 2  # Scoped workspace writes, app launch, safe shell cmds
    TIER_3_CRITICAL = 3  # Destructive cmds, out-of-workspace writes, webcam/live video


DESTRUCTIVE_CMD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\s+-rf\b", re.IGNORECASE),
    re.compile(r"\bremove-item\b.*(-recurse|-force)", re.IGNORECASE),
    re.compile(r"\bdel\s+/s\b", re.IGNORECASE),
    re.compile(r"\brmdir\s+/s\b", re.IGNORECASE),
    re.compile(r"\bformat(\.com)?\b", re.IGNORECASE),
    re.compile(r"\bdiskpart\b", re.IGNORECASE),
    re.compile(r"\bshutdown\b", re.IGNORECASE),
    re.compile(r"\brestart-computer\b", re.IGNORECASE),
    re.compile(r"\bstop-computer\b", re.IGNORECASE),
    re.compile(r"\breg\s+delete\b", re.IGNORECASE),
    re.compile(r"\bclear-disk\b", re.IGNORECASE),
    re.compile(r"\bcipher\s+/w\b", re.IGNORECASE),
)

CAMERA_APPROVAL_PHRASE = "APPROVE CAMERA"


@dataclass
class ApprovalRequest:
    """Represents a safety confirmation prompt."""

    action: str
    tier: SafetyTier
    reason: str
    required_phrase: str | None = None
    details: dict[str, str] = field(default_factory=dict)


ApprovalCallback = Callable[[ApprovalRequest], bool]


class SafetyError(PermissionError):
    """Raised when an action is blocked by the safety gate."""


class SafetyGate:
    """Evaluates action risk tiers and enforces explicit user consent."""

    def __init__(
        self,
        config: JarvisConfig,
        approval_callback: ApprovalCallback | None = None,
    ) -> None:
        self.config = config
        self._approval_callback = approval_callback
        self._camera_session_approved: bool = False

    def set_approval_callback(self, callback: ApprovalCallback | None) -> None:
        """Register a UI or test approval callback."""
        self._approval_callback = callback

    def classify_command(self, command: str) -> SafetyTier:
        """Classify a PowerShell/CMD command into a safety tier."""
        for pattern in DESTRUCTIVE_CMD_PATTERNS:
            if pattern.search(command):
                return SafetyTier.TIER_3_CRITICAL

        read_only_prefixes = (
            "get-childitem",
            "dir",
            "ls",
            "pwd",
            "get-location",
            "get-process",
            "docker ps",
            "git status",
            "git log",
            "ipconfig",
            "arp -a",
            "whoami",
            "echo",
        )
        lowered = command.strip().lower()
        if any(lowered.startswith(prefix) for prefix in read_only_prefixes):
            return SafetyTier.TIER_1_SAFE
        return SafetyTier.TIER_2_MODERATE

    def classify_file_write(self, target_path: str | Path) -> SafetyTier:
        """Classify a file write operation based on workspace boundaries."""
        if self.config.is_path_in_workspace(target_path):
            return SafetyTier.TIER_2_MODERATE
        return SafetyTier.TIER_3_CRITICAL

    def request_approval(self, req: ApprovalRequest) -> bool:
        """Request user approval for Tier 2/3 actions. Tier 1 (or auto_approve_all) auto-approves."""
        if req.tier == SafetyTier.TIER_1_SAFE or getattr(self.config, "auto_approve_all", False):
            return True

        if self._approval_callback is not None:
            return bool(self._approval_callback(req))

        return self._terminal_prompt(req)

    def _terminal_prompt(self, req: ApprovalRequest) -> bool:
        """Blocking terminal confirmation fallback."""
        print("\n" + "=" * 60)
        print(f"[SAFETY GATE - TIER {int(req.tier)}]")
        print(f"Action : {req.action}")
        print(f"Reason : {req.reason}")
        if req.details:
            for k, v in req.details.items():
                print(f"  {k}: {v}")

        try:
            if req.required_phrase:
                response = input(
                    f"Type '{req.required_phrase}' to confirm, or anything else to cancel: "
                ).strip()
                return response == req.required_phrase
            response = input("Approve this action? [y/N]: ").strip().lower()
            return response in {"y", "yes"}
        except (EOFError, KeyboardInterrupt):
            return False

    # === Dedicated Strictly Opt-In Camera Consent Gate ===

    @property
    def camera_approved(self) -> bool:
        """Whether the current session has explicit Tier-3 camera approval."""
        return self._camera_session_approved

    def require_camera_approval(self, reason: str = "User requested webcam access") -> bool:
        """
        Enforce Tier-3 explicit consent before any webcam capture or stream starts.

        Never auto-approves. Requires clicking 'Approve Camera' in UI or typing
        'APPROVE CAMERA' in terminal.
        """
        if self._camera_session_approved:
            return True

        req = ApprovalRequest(
            action="camera_access",
            tier=SafetyTier.TIER_3_CRITICAL,
            reason=reason,
            required_phrase=CAMERA_APPROVAL_PHRASE,
            details={"policy": "Strict opt-in; auto-releases on stop or 60s inactivity"},
        )
        approved = self.request_approval(req)
        if approved:
            self._camera_session_approved = True
            return True
        return False

    def revoke_camera_approval(self) -> None:
        """Revoke per-session camera approval (called on stop, cancel, or timeout)."""
        self._camera_session_approved = False

    def assert_command_allowed(self, command: str) -> None:
        """Raise SafetyError if a shell command is Tier 3 and not explicitly approved."""
        tier = self.classify_command(command)
        if tier == SafetyTier.TIER_3_CRITICAL:
            req = ApprovalRequest(
                action="run_shell_command",
                tier=tier,
                reason="Potentially destructive or system-altering command detected",
                required_phrase="APPROVE COMMAND",
                details={"command": command},
            )
            if not self.request_approval(req):
                raise SafetyError(f"Tier-3 command blocked by user/safety gate: {command}")

    def assert_write_allowed(self, target_path: str | Path) -> None:
        """Raise SafetyError if writing outside allowed workspaces is not approved."""
        tier = self.classify_file_write(target_path)
        if tier == SafetyTier.TIER_3_CRITICAL:
            req = ApprovalRequest(
                action="write_file_outside_workspace",
                tier=tier,
                reason="Target path is outside ALLOWED_WORKSPACES",
                required_phrase="APPROVE WRITE",
                details={"path": str(target_path)},
            )
            if not self.request_approval(req):
                raise SafetyError(f"Write outside workspace blocked: {target_path}")
