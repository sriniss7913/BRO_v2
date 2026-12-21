---
name: auto_failure_schedule_watch_job
description: Auto-learned failure playbook for tool `schedule_watch_job` (contract_error)
device: pi
triggers:
  - schedule_watch_job
  - contract_error
---
# Auto Failure Playbook: schedule_watch_job
- Error code: `contract_error` (seen 1x, last 2026-12-18 17:44:52 IST)
- Error: Watch-job recursion blocked: schedule_watch_job cannot be called inside a watch follow-up turn.
- Failing args sample: `{"description": "Wait for Galaxy S24 (100.78.190.60) to come back online on Tailscale, then run ADB battery check", "target_host": "100.78.190.60", "expect_state": "online", "delay_seconds": 1800, "followup_instruction":`
- Hint: n/a
- Working fix: `{"description": "Check if PC (stark 100.79.188.19) came online after UPS servo press", "target_host": "100.79.188.19", "expect_state": "online", "delay_seconds": 90, "followup_instruction": "Ping 100.79.188.19 and curl h`
