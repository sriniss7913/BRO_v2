---
name: auto_failure_run_pi_command
description: Auto-learned failure playbook for tool `run_pi_command` (pi_command_failed)
device: pi
triggers:
  - run_pi_command
  - pi_command_failed
---
# Auto Failure Playbook: run_pi_command
- Error code: `pi_command_failed` (seen 1x, last 2026-12-22 16:41:16 IST)
- Error: {'command': 'cd /home/tony/bro-pi && systemctl --user restart bro-pi.service; sleep N; systemctl --user show bro-pi.service -p ActiveState -
- Failing args sample: `{"command": "cd /home/tony/bro-pi && systemctl --user restart bro-pi.service; sleep 3; systemctl --user show bro-pi.service -p ActiveState -p SubState -p MainPID; echo \"=== git ===\"; git status --short | head -20"}`
- Hint: n/a
- Working fix: `{"command": "systemctl --user show bro-pi.service -p ActiveState -p SubState -p MainPID; echo \"=== git ===\"; cd /home/tony/bro-pi && git status --short | head -20"}`
