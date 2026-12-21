# BRO Upgrade — Phase 1 Spec (written 2026-12-21, Pi online)

Source: plan `pl_dd6dd70527` (Dec 17) — "BRO upgrade: shizuku-next, nimotron API (claude/opencode), deskdive, graphify".
Note: no earlier written spec existed; this file is the first concrete one.

## Phase 1 — Pi-only, no PC needed (DONE 2026-12-21)
### 1A. nimotron (NVIDIA NIM) provider parity
- Problem: `llm_provider=nvidia` worked only in the main tool loop; `_plan_turn` / `_replan_turn` fell back to Gemini (mixed-provider bug), and `nimotron` was not accepted as an alias.
- Fix (orchestrator_v2.py):
  - new `_llm_for_provider(provider)` -> `NvidiaNimClient` for `nvidia|nimotron`, else `DeepSeekClient`.
  - planner + replanner + unified loop all route through it.
  - registry snapshot reports correct `active_model_id` / `active_endpoint` (https://integrate.api.nvidia.com/v1).
  - `handle_chat` normalizes `nimotron` -> `nvidia`.
- Fix (bro_state.py): `set_llm_provider` accepts aliases `nimotron`, `nvidia_nim`, `nemotron` -> `nvidia`.
- Config: `NVIDIA_API_KEY` + `NVIDIA_MODEL` in `.env` (or config_kv `nvidia_api_key` / `nvidia_model`). **Key not yet set on Pi.**
- Backups: `orchestrator_v2.py.bak_phase1_*`, `bro_state.py.bak_phase1_*`.

## Phase 2 — needs PC online (deskdive)
- PC worker desktop automation/vision layer (`F:\BRO\jarvis-pc`): screenshot -> vision -> click/type loop, reuse `adb_ui_agent` pattern.

## Phase 3 — needs phone + Shizuku (shizuku-next)
- Replace ADB UI control with Shizuku binder API in BRO Android app (`bro-android-repo`), Pi side `phone_adb.py` fallback.

## Phase 4 — graphify
- Knowledge graph over `memories` + `brain/*.md`: entity/relation extraction nightly, `search_memories` graph-expanded retrieval.

## Phase 5 — opencode / claude routing
- opencode inference is Anthropic-compatible (ANTHROPIC_BASE_URL) -> needs a separate client adapter, not OpenAI-compatible.
