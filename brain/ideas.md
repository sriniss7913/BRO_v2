# BRO Self-Improvement Backlog (Srini + BRO ideas)

> Status: `idea` -> `planned` -> `doing` -> `done`
> Created: 2026-12-17

## 1. Memory cleanup + consolidation  [status: done]
- Problem: `memories` table has junk/legacy rows (e.g. `user_note_194: the task which have told you`).
- Plan: nightly job -> dedupe, summarize, drop empty/noise rows, keep canonical facts.
- Files: `bro_state.db` (memories), new `scripts/memory_gc.py`
- Done 2026-12-17: script built + first run (shared_facts 4->0 junk, memories 3->3 kept); nightly systemd user timer `bro-memory-gc.timer` at 03:30 IST (lingering enabled, test run OK).

## 2. Failure-to-skill loop  [status: done]
- Problem: same tool errors repeat across turns.
- Plan: on tool failure, auto-write error+fix into `brain/skills/<name>.md` so next time it is avoided.
- Files: `brain/skills/`, orchestrator error handler
- Done 2026-12-17: `scripts/failure_to_skill.py` wired into `orchestrator_v2.py` (hooks + playbook in system prompt); ledger `data/failure_skills.json`; auto-skill `brain/skills/auto_failure_run_pi_command.md`.

## 3. Nightly DB backup + health check  [status: done]
- Plan: `sqlite3 bro_state.db ".backup ..."` nightly + check WAL size, disk free, service status; alert on phone if unhealthy.
- Files: new `scripts/nightly_health.sh`, cron/systemd timer
- Done 2026-12-17: `scripts/nightly_health.sh` + `bro-nightly-health.timer` daily 03:30 IST (backup, integrity_check, WAL/disk/service checks); agenda_listener crash-loop fixed.

## 4. Location access for BRO  [status: DONE via ADB - 2026-12-18 00:10]
- Problem: BRO has no live location context (needs manual "I'm in Chennai" notes).
- Solved: no PC needed. ADB: cmd location set-location-enabled true -> am start geo:0,0 intent (Maps forces a fix) -> dumpsys location last location -> nominatim reverse geocode. Skill: brain/skills/phone_location_adb.md
- Files: BroAccessibilityService / phone app, Pi endpoint to store current location in `bro_state.db` memories.

## 5. Voice input -> Gemini for clearer transcription  [status: planned - 2026-12-18 11:00]
- Problem: current voice input (Whisper) transcription is not clear enough, especially Tanglish/Tamil.
- Plan: switch voice input STT pipeline to Gemini (multimodal audio) for cleaner transcription.
- Files: phone mic_audio_whisper pipeline, Pi STT handler.

## 6. Morning briefing (09:00 IST)  [status: done]
- Problem: agenda, spend, reminders, weather are scattered across separate queries.
- Plan: daily 09:00 IST single short voice/chat push to phone: today's agenda + yesterday's spend + open reminders + weather.
- Files: `scripts/morning_briefing.py` + `PiScheduler` cron job `__bro_morning_briefing__` (CronTrigger 09:00 Asia/Kolkata).
- Done 2026-12-17: script verified (agenda/reminders/spend/weather OK); `on_morning_briefing` wired in `pi_agent.py` -> `PiScheduler`; job registered on restart (journal: Added job "PiScheduler._run_morning_briefing").

## 7. WhatsApp smart digest (19:00 IST)  [status: done]
- Problem: important unread WhatsApp messages get lost in noise.
- Plan: use passive `chat_journal` to build an evening summary (e.g. 19:00 IST) of only important unread messages; filter spam/OTP/groups, highlight ones needing a reply.
- Files: `scripts/whatsapp_digest.py` + `PiScheduler` cron job `__bro_whatsapp_digest__` (CronTrigger 19:00 Asia/Kolkata).
- Done 2026-12-17: script verified (69 rows, 4 need-reply, 46 noise filtered, 10 group msgs); `on_whatsapp_digest` wired in `pi_agent.py` -> `PiScheduler`; job registered on restart (journal: Added job "PiScheduler._run_whatsapp_digest").

## 8. Weekly self review  [status: done]
- Problem: no periodic reflection on what BRO did well / failed at.
- Plan: weekly summary (e.g. Sunday evening) of tool failures, skills learned, agenda completion, spend trends, and top improvement suggestions.
- Files: `data/failure_skills.json`, `bro_state.db`, new `scripts/weekly_review.py` + timer.

## 9. PC auto-wake closed loop  [status: idea]
- Problem: PC often ASLEEP; PC tasks fail and user has to ask "turn on PC" separately.
- Plan: if a PC task is requested while pc_worker offline -> auto `ups_servo_control` on, poll until online (max ~90s), then run the task; report if still offline.
- Files: orchestrator PC dispatch path, `ups_on.py`, watch job.

## 10. Stale watch-job janitor  [status: idea]
- Problem: `jobs` table can hold `watch_scheduled` rows past `next_run_at` (missed after restart) or orphaned watches.
- Plan: nightly check -> re-arm overdue watches, cancel dead ones, report count in weekly review.
- Files: `scripts/nightly_health.sh` or new `scripts/jobs_janitor.py`.

## 11. Daily conversation -> memory summarizer  [status: idea]
- Problem: important facts said in chat (decisions, names, dates) never reach `memories`.
- Plan: nightly 23:30 IST summarize the day's session into 3-5 key facts -> `memories` (dedupe + confidence), skip noise.
- Files: new `scripts/day_memory_summary.py` + PiScheduler cron.

## 12. Spend anomaly alert  [status: idea]
- Problem: spend is only checked when asked; sudden big debit goes unnoticed.
- Plan: daily 21:00 IST compare today's spend vs 7-day average; alert phone if > 2x or single txn above threshold.
- Files: `get_spend_summary` logic, new `scripts/spend_alert.py` + PiScheduler cron.

## 13. Agenda conflict detector  [status: idea]
- Problem: overlapping plans are only caught when asked.
- Plan: on every new plan insert, check +/- 60 min overlap -> warn immediately + set `conflict_with`.
- Files: plan insert path in orchestrator/pi_agent.

## 14. Stale plan auto-expiry + duplicate guard  [status: idea]
- Problem (real, found 2026-12-17): 3 plans from Dec 16 still `pending` ("ARRIVING TODAY!" x2 duplicate, "New Calendar Event") and clutter the agenda.
- Plan: nightly job -> plans with `event_time < now - 6h` and status in (open, pending, reminded) -> `closed` (or `expired`); on insert, if same title within +/-10 min exists -> skip/merge.
- Files: new `scripts/plan_janitor.py` + PiScheduler cron (03:45 IST), plan insert path.

## 15. UPI spend auto-ingest from phone notifications  [status: idea]
- Problem (real): `transactions` has only 5 rows, so `get_spend_summary` is mostly empty; spend is only captured when asked.
- Plan: parse bank/UPI notification text from `chat_journal`/phone notifications (amount, merchant, direction, ref) -> insert into `transactions` with `dedupe_hash`; then daily 21:00 IST spend-vs-7-day-avg alert.
- Files: new `scripts/upi_ingest.py` + PiScheduler cron, `transactions` table.

## 16. Nightly incremental file index refresh  [status: idea]
- Problem (real): `file_index` has only 106 rows across pi/pc/phone -> `search_file_index` misses files.
- Plan: nightly 03:50 IST incremental scan (mtime > last_scan) of phone Downloads/WhatsApp, PC Downloads/Desktop/shared, Pi shared/ssd -> upsert `file_index`; skip when PC offline.
- Files: new `scripts/file_index_refresh.py` + PiScheduler cron.

## 17. DB hygiene: lost_and_found + agent_logs retention  [status: idea]
- Problem (real): `lost_and_found` = 2698 rows, `agent_logs` = 295 rows and growing, no retention policy.
- Plan: nightly prune -> lost_and_found older than 7 days, agent_logs older than 30 days (keep errors), then VACUUM monthly; report freed MB in weekly review.
- Files: `scripts/nightly_health.sh` or new `scripts/db_hygiene.py`.

## 18. Service watchdog + backup restore test  [status: idea]
- Problem: if `bro-pi.service` crash-loops or a backup is corrupt, nobody knows until Srini notices.
- Plan: weekly -> check NRestarts in last 24h (alert phone if > 3 with last journal error); monthly -> restore latest `.bak` into a temp DB and run `integrity_check` + row counts.
- Files: `scripts/nightly_health.sh`, `scripts/weekly_review.py`.

## 19. AEC mode app-level wake-lock (BRO live)  [status: idea]
- Problem (real, 2026-12-21): during BRO live / AEC mode the phone must not sleep. Current workaround is Pi ADB (`scripts/aec_keepawake.sh on|on_batt|off`) — `on` needs charger, `on_batt` keeps screen ON (~10-15%/hr drain) and has ~5s wake delay that can pause mic.
- Plan: app-level fix in BRO Android app -> Foreground Service (`foregroundServiceType="microphone"`) + `PARTIAL_WAKE_LOCK` (with timeout) + `FLAG_KEEP_SCREEN_ON` only while AEC active. Works with screen OFF, no charger, no ADB, no watcher delay.
- Files: `bro-android-repo` (BroAccessibilityService / AEC foreground service), needs PC online to rebuild + install APK.
- Note: Srini decided (2026-12-21) to do this later; until then use `aec_keepawake.sh`.

## 20. Unified entity graph + location-time linking (Layer 1+2)  [status: implemented 2026-12-21]
- Problem: agenda, travel plans, memories, expenses, WhatsApp/SMS messages are stored in separate tables with no cross-links; location history (hourly) was not related to anything.
- Implemented (2026-12-21):
  - New tables: `entities` (134), `entity_mentions` (307), `links` (220) with indexes.
  - `scripts/entity_linker.py` — regex extractor (amount/date/time/phone/email/PNR/known names) + nearest-time location join (±60 min window, `link_type='location_time'`).
  - `scripts/agenda_listener.py` — `entity_linker.link_new_rows(conn, cursor)` hook in the 15s poll loop (live, incremental, idempotent).
  - Backfill done: 126 chat_journal + 35 plans + 33 transactions; Karishya entity 25 mentions linked to plans.
- Remaining / next:
  - SMS ingest (notification listener package filter + ADB `content://sms/inbox` backfill) — needs PC online for APK rebuild / ADB wireless.
  - Gmail ingest (OAuth) — later.
  - Place entities (locality names from addresses) as first-class entities — DONE 2026-12-21: 11 place entities (West Saidapet, Mambalam, Kodambakkam, Vadapalani, Porur, Poonamallee, Ashok Nagar, Chennai, Bengaluru, Bangalore, Electronic City), 145 `place_visit` links, 154 place mentions via `link_location_places()`.

## 21. PA Mode — Event Playbook + Travel/Weather + People/Commitments + PA discipline (phased)  [status: idea]
- Problem (real): BRO is a tool, not a PA. It answers when asked but never thinks ahead about an event (conflict check, prep brief, leave-by time, weather/umbrella, post-meeting notes, follow-ups).
- Idea: one unified "PA Mode" — every plan gets a lifecycle; phases below are interlinked and can be implemented phase-by-phase.
- Phase 1 — Event Playbook lifecycle (core):
  - On plan create -> auto-schedule: T-24h prep brief (who/where/docs/money/travel time), T-2h conflict + feasibility check (overlap + travel gap), T-1h "leave now" with live ETA + buffer, T+0 notes capture (2-3 questions: decision, next action, follow-up date), T+1h "how did it go?" -> save notes to memories/entities + create follow-up plan.
  - Files: `scripts/pa_playbook.py` + PiScheduler, `plans` lifecycle hooks.
- Phase 2 — Travel + Weather engine:
  - Event with location -> travel time from current location (OSRM/Maps) + 15 min buffer -> auto-push "leave 1 hour early".
  - Same push includes weather: rain prob > 40% -> "umbrella எடுத்துக்கோங்க"; AQI/heat; outstation trip mode (PNR, check-in, destination weather, return plan).
  - Files: `scripts/pa_travel_weather.py`, web_search/weather API.
- Phase 3 — People & Commitment memory:
  - People card: last talked, topic, asks -> 2-line context before meeting.
  - Commitment tracker: "நான் Friday proposal அனுப்புறேன்" detected in chat/meeting -> auto follow-up plan + chase before deadline.
  - Files: `scripts/pa_people.py`, `entities`/`entity_mentions` (idea #20) reuse.
- Phase 4 — PA discipline (anti-spam guardrails):
  - Nudge budget: max 3-4 proactive pushes/day, priority rank, quiet hours 23:00-08:00.
  - Confirm-before-create: auto-detected plans ask "சேர்க்கட்டுமா?" instead of silent insert.
  - Evening wrap 20:30: today summary + tomorrow preview + tonight prep.
  - Files: `scripts/pa_nudges.py`, `plans`/`reminders` integration.
- Example (Thursday 11:00 Karishya demo): Wed 21:00 wrap -> Thu 09:00 brief -> Thu 10:15 leave-now -> Thu 12:15 notes capture -> follow-up plan.
- Note: Srini decided (2026-12-21) to add as one combined idea; implement phase-by-phase as needed.
