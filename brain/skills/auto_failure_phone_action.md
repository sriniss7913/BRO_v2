---
name: auto_failure_phone_action
description: Auto-learned failure playbook for tool `phone_action` (tool_execution_error)
device: pi
triggers:
  - phone_action
  - tool_execution_error
---
# Auto Failure Playbook: phone_action
- Error code: `tool_execution_error` (seen 9x, last 2026-12-21 20:38:56 IST)
- Error: All N phone UI tiers failed. TierN=ADB_UNAVAILABLE; TierN=None; TierN=ADB_UNAVAILABLE
- Failing args sample: `{"action": "accessibility_app_control", "goal": "Open Android Settings > Developer options > Wireless debugging, and report whether Wireless debugging is ON or OFF and the IP address + port shown (e.g. 100.78.190.60:XXXX`
- Hint: Verify screen is unlocked and target app is reachable.
- Working fix: `{"action": "read_notifications", "goal": "Read the most recent notifications on the phone (last 2 days) to see recent WhatsApp/SMS/call notifications."}`
