"""Playwright Chromium web automation tools."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from config import JarvisConfig
from memory_engine import MemoryEngine
from safety import ApprovalRequest, SafetyError, SafetyGate, SafetyTier

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None  # type: ignore[assignment]


class BrowserOpsTools:
    """Managed headless/headed Chromium controller via Playwright."""

    def __init__(
        self,
        config: JarvisConfig,
        safety: SafetyGate,
        memory: MemoryEngine,
    ) -> None:
        self.config = config
        self.safety = safety
        self.memory = memory

    @staticmethod
    def _normalize_url(url: str) -> str:
        cleaned = url.strip()
        if not cleaned.startswith(("http://", "https://")):
            return f"https://{cleaned}"
        return cleaned

    def web_open_and_extract(self, url: str, instruction: str = "") -> dict[str, Any]:
        """Open a URL in Chromium and extract its title and visible text."""
        if sync_playwright is None:
            raise RuntimeError("playwright is required for web_open_and_extract.")

        target_url = self._normalize_url(url)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.config.playwright_headless)
            try:
                page = browser.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                title = page.title()
                text = page.inner_text("body")
            finally:
                browser.close()

        return {
            "ok": True,
            "url": target_url,
            "title": title,
            "instruction": instruction,
            "content": text[:12000],
        }

    def web_fill_and_submit(
        self,
        url: str,
        fields_json: str,
        submit_selector: str,
    ) -> dict[str, Any]:
        """Fill form fields and submit (Tier-3 gated by SafetyGate)."""
        req = ApprovalRequest(
            action="web_fill_and_submit",
            tier=SafetyTier.TIER_3_CRITICAL,
            reason="Submitting web forms/logins requires explicit Tier-3 approval",
            required_phrase="APPROVE SUBMIT",
            details={"url": url, "submit_selector": submit_selector},
        )
        if not self.safety.request_approval(req):
            raise SafetyError("Tier-3 web_fill_and_submit blocked by safety gate.")

        if sync_playwright is None:
            raise RuntimeError("playwright is required for web_fill_and_submit.")

        fields = json.loads(fields_json) if isinstance(fields_json, str) else dict(fields_json)
        target_url = self._normalize_url(url)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.config.playwright_headless)
            try:
                page = browser.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                for selector, value in fields.items():
                    page.fill(str(selector), str(value))
                page.click(submit_selector)
                page.wait_for_load_state("domcontentloaded", timeout=15000)
                final_url = page.url
                title = page.title()
            finally:
                browser.close()

        return {"ok": True, "url": final_url, "title": title}

    def web_screenshot(self, url: str, save_path: str) -> dict[str, Any]:
        """Navigate to a URL, save a screenshot, and record it in file_artifacts."""
        target = Path(save_path).expanduser().resolve()
        self.safety.assert_write_allowed(target)
        target.parent.mkdir(parents=True, exist_ok=True)

        if sync_playwright is None:
            raise RuntimeError("playwright is required for web_screenshot.")

        target_url = self._normalize_url(url)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=self.config.playwright_headless)
            try:
                page = browser.new_page()
                page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                page.screenshot(path=str(target), full_page=True)
            finally:
                browser.close()

        self.memory.record_file_artifact(target, "created", summary=f"Playwright screenshot of {target_url}")
        return {"ok": True, "url": target_url, "path": str(target)}
