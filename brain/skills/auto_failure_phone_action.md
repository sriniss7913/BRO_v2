---
name: auto_failure_phone_action
description: Auto-learned failure playbook for tool `phone_action` (tool_execution_error)
device: pi
triggers:
  - phone_action
  - tool_execution_error
---
# Auto Failure Playbook: phone_action
- Error code: `tool_execution_error` (seen 1x, last 2026-12-19 13:45:21 IST)
- Error: All N phone UI tiers failed. TierN=xml_blocked:low_nodes(N); TierN=None; TierN=vision_max_steps_exhausted
- Failing args sample: `{"action": "accessibility_app_control", "goal": "In the currently open Gmail conversation from Sahana, long-press on the email body text to bring up the text selection menu, then tap \"Select all\" and then tap \"Copy\" `
- Hint: Verify screen is unlocked and target app is reachable.
- Working fix: `{"action": "accessibility_app_control", "goal": "Open Gmail app (com.google.android.gm) and open the latest email from Sahana. Read subject and body."}`
