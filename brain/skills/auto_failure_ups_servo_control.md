---
name: auto_failure_ups_servo_control
description: Auto-learned failure playbook for tool `ups_servo_control` (device_busy_single_flight)
device: pi
triggers:
  - ups_servo_control
  - device_busy_single_flight
---
# Auto Failure Playbook: ups_servo_control
- Error code: `device_busy_single_flight` (seen 2x, last 2026-12-18 09:54:53 IST)
- Error: pi_bro already has an active step in flight.
- Failing args sample: `{}`
- Hint: n/a
- Working fix: `{}`
