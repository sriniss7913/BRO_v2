# Jarvis PC Assistant

A modular, production-structured personal AI assistant for Windows built with Python 3.11+ and the official `google-genai` SDK.

## Key Features
- **Official `google-genai` SDK:** Configurable model IDs (`gemini-3.8-flash` default, `gemini-3.8-live` optional).
- **Low-Cost Hybrid Voice Pipeline (`VOICE_MODE=hybrid_tts`):** Streams text-only output from Gemini, splits sentences in real time, and speaks via `edge-tts` + in-memory `miniaudio` + `sounddevice` with instant barge-in cancellation.
- **Strictly Opt-In Camera Policy:** `CAMERA_ENABLED=False` and `LIVE_STREAM_ACTIVE=False` on every startup. Any webcam capture or stream requires explicit Tier-3 approval (`Approve Camera` / `APPROVE CAMERA`), displays a red `CAMERA LIVE` HUD badge, and auto-releases hardware on stop, cancel, or 60s of inactivity.
- **Hermes-Style Bounded Memory & FTS5 Search:** Bounded `USER.md` / `MEMORY.md` + SQLite WAL FTS5 session search.
- **Progressive Skills:** YAML-frontmatter `SKILL.md` loader + `save_skill`.
- **Raspberry Pi 4 Readiness:** `mcp_server.py` exposes all PC tools over `FastMCP` Streamable HTTP with `Authorization: Bearer <PC_WORKER_TOKEN>` and `/health`.
- **Antigravity Supervisor:** `antigravity_supervisor.py` invokes `agy` CLI with an automated `ruff` + `pytest` feedback loop.

## Setup
```powershell
cd jarvis-pc
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

## Run Standalone Agent
```powershell
python local_pc_agent.py
```

## Run FastMCP Worker Server
```powershell
python mcp_server.py
```

## Run Tests
```powershell
pytest -v
```
