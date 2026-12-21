---
name: auto_failure_pc_action
description: Auto-learned failure playbook for tool `pc_action` (pc_http_404)
device: pi
triggers:
  - pc_action
  - pc_http_404
---
# Auto Failure Playbook: pc_action
- Error code: `pc_http_404` (seen 1x, last 2026-12-20 15:57:00 IST)
- Error: PC returned HTTP N: {"ok":false,"error":"Not found: D:\\"}
- Failing args sample: `{"action": "pc_file_ops", "params": {"op": "list_dir", "path": "D:\\"}}`
- Hint: Verify exact Windows path from pc_worker device_manifest.
- Working fix: `{"action": "pc_file_ops", "params": {"op": "list_dir", "path": "E:\\"}}`
