---
name: auto_failure_phone_action
description: Auto-learned failure playbook for tool `phone_action` (device_busy_single_flight)
device: pi
triggers:
  - phone_action
  - device_busy_single_flight
---
# Auto Failure Playbook: phone_action
- Error code: `device_busy_single_flight` (seen 4x, last 2026-12-18 00:45:39 IST)
- Error: phone_sN already has an active step in flight.
- Failing args sample: `{"action": "accessibility_app_control", "goal": "Open Imou Life app (com.mm.android.smartlifeiot) and go to the camera E7214 device settings to find RTSP/ONVIF stream URL or third-party authorization details"}`
- Hint: n/a
- Working fix: `{"action": "accessibility_app_control", "goal": "Launch Imou Life app (package com.mm.android.smartlifeiot) and open the Front Door camera's Device Info / device settings page to read the Device Serial Number (SN) and De`
