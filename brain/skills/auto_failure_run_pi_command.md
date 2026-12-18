---
name: auto_failure_run_pi_command
description: Auto-learned failure playbook for tool `run_pi_command` (pi_step_exception)
device: pi
triggers:
  - run_pi_command
  - pi_step_exception
---
# Auto Failure Playbook: run_pi_command
- Error code: `pi_step_exception` (seen 1x, last 2026-12-18 08:35:42 IST)
- Error: Command 'for r in jarvis-pc bro-pc bro jarvis bro-pi BRO; do echo "=== $r ==="; timeout N git ls-remote git@github.com:srinissN/$r.git N>&N 
- Failing args sample: `{"command": "for r in jarvis-pc bro-pc bro jarvis bro-pi BRO; do echo \"=== $r ===\"; timeout 10 git ls-remote git@github.com:sriniss7913/$r.git 2>&1 | head -3; done"}`
- Hint: n/a
- Working fix: `{"command": "timeout 8 git ls-remote git@github.com:sriniss7913/jarvis-pc.git 2>&1 | head -3; echo \"---\"; timeout 8 git ls-remote git@github.com:sriniss7913/bro-pi.git 2>&1 | head -3"}`
