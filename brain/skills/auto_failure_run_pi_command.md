---
name: auto_failure_run_pi_command
description: Auto-learned failure playbook for tool `run_pi_command` (pi_command_failed)
device: pi
triggers:
  - run_pi_command
  - pi_command_failed
---
# Auto Failure Playbook: run_pi_command
- Error code: `pi_command_failed` (seen 1x, last 2026-12-18 08:43:10 IST)
- Error: {'command': 'cd /home/tony/bro-pi N>/dev/null && git remote -v; echo "=== BRO_vN dirs ==="; ls -d /home/tony/*BRO* /home/tony/*bro_vN* /home
- Failing args sample: `{"command": "cd /home/tony/bro-pi 2>/dev/null && git remote -v; echo \"=== BRO_v2 dirs ===\"; ls -d /home/tony/*BRO* /home/tony/*bro_v2* /home/tony/shared/*BRO* 2>/dev/null"}`
- Hint: n/a
- Working fix: `{"command": "ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_brov2 -N \"\" -C \"tonypi-brov2\" >/dev/null 2>&1; cat ~/.ssh/id_ed25519_brov2.pub; echo \"=== config ===\"; cat >> ~/.ssh/config << 'EOF'\nHost github-brov2\n  Hos`
