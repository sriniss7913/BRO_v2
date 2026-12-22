---
name: auto_failure_run_pi_command
description: Auto-learned failure playbook for tool `run_pi_command` (pi_command_failed)
device: pi
triggers:
  - run_pi_command
  - pi_command_failed
---
# Auto Failure Playbook: run_pi_command
- Error code: `pi_command_failed` (seen 1x, last 2026-12-22 16:34:24 IST)
- Error: {'command': 'cd /home/tony/Karishya-CRM && grep -n "formatAIEngineBadge\\|formatSalaryRange\\|FileText\\|ArrowRight" frontend/src/app/dashbo
- Failing args sample: `{"command": "cd /home/tony/Karishya-CRM && grep -n \"formatAIEngineBadge\\|formatSalaryRange\\|FileText\\|ArrowRight\" frontend/src/app/dashboard/jobs/create/page.tsx; echo \"=== tsconfig ===\"; grep -n \"noUnused\" fron`
- Hint: n/a
- Working fix: `{"command": "cd /home/tony/Karishya-CRM && sed -n '270,332p' frontend/src/app/dashboard/jobs/create/page.tsx; echo \"-----\"; sed -n '455,500p' frontend/src/app/dashboard/jobs/create/page.tsx"}`
