---
name: large_app_page_analysis
description: Reusable playbook to auto-analyze a large multi-page web app (Next.js/FastAPI style) page-by-page in the background and produce a REPORT.md with complexity scores, issues and suggestions.
device: pi
triggers:
  - analyse this big application
  - page by page analysis
  - full app analysis
  - analyze all pages of the app
  - menu by menu analysis
  - big app audit
  - karishya crm analysis
  - app complexity report
---
# large_app_page_analysis
# Large App Page-by-Page Analysis (proven on Karishya CRM, 22 pages)

## When to use
User asks to fully analyze a big application (many pages/menus) — "full ah ovonna analyse pana", "page by page", "menu by menu".

## Working directory pattern
- Repo: e.g. /home/tony/Karishya-CRM (Next.js frontend/src/app/**/page.tsx + FastAPI backend/app/api/routes/*.py)
- Output dir: /home/tony/shared/<app>_analysis/
  - batch_analyze.py, build_report.py, state.json, batch.log, items/<slug>.json, REPORT.md

## Steps
1. **Discover pages**: `find <repo>/frontend/src/app -name page.tsx` (sorted). Count them first and tell the user the total.
2. **Build item list** (build_items): for each page.tsx collect:
   - route path (strip /page.tsx, [id] -> :id)
   - page source text
   - one-level local imports (`from "@/..."` -> frontend/src/*.tsx) via resolve_imports()
   - related backend route files: map route segments to backend/app/api/routes/*<seg>*.py
   - sidebar/menu label if found in a Sidebar component
3. **Per-page LLM analysis** (DeepSeek via /home/tony/bro-pi/deepseek_client.py, load .env from /home/tony/bro-pi/.env):
   Ask for strict JSON with keys:
   route, menu_path, purpose, ui_elements, user_flow, api_endpoints, complexity (big|medium|simplified), complexity_score (1-10), complexity_reason, issues[], suggestions[]
   - Prompt must include the page code + imported components + backend route code (truncate long files).
   - Save each result to items/<slug>.json immediately (resumable).
4. **Run in background, NOT in the turn**:
   - MUST use the bro-pi venv python (system python lacks openai module):
     `cd /home/tony/shared/<app>_analysis && setsid nohup /home/tony/bro-pi/venv/bin/python batch_analyze.py >> batch.out 2>&1 &`
   - state.json tracks done slugs so re-runs resume.
   - ~15-20s per page -> 25 pages ≈ 7-8 min.
5. **Watch job**: after launching, call schedule_watch_job(expect_state="timer", delay_seconds=600, followup_instruction="check state.json; if all pages done run build_report.py and push REPORT.md to phone").
6. **Build report** (build_report.py): summary table (# | Route | Menu | Complexity | Score | Purpose) + per-page sections (purpose, UI elements, user flow, API endpoints, complexity reason, issues, suggestions). Write REPORT.md.
7. **Deliver**: push_file_to_phone(REPORT.md). Then summarize: counts of big/medium/simplified, top-3 by issue count, and the Big-N list with one-line problem each.
8. **Persist**: save the Big-N summary into bro_state.db memories (key like <app>_big8_analysis) so it can be recalled later.

## Pitfalls learned
- system python3 has no `openai` -> always use /home/tony/bro-pi/venv/bin/python.
- Long-running analysis must be detached (setsid nohup) or it dies when the turn ends.
- Don't retry a failed run more than twice; check batch.log for the real error.
- Keep the user-facing summary simple: table of counts + Big list, avoid dumping raw JSON.
- Report file is large (~200KB for 22 pages) — push as file, don't paste in chat.
