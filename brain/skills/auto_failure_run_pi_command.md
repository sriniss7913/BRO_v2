---
name: auto_failure_run_pi_command
description: Auto-learned failure playbook for tool `run_pi_command` (pi_command_failed)
device: pi
triggers:
  - run_pi_command
  - pi_command_failed
---
# Auto Failure Playbook: run_pi_command
- Error code: `pi_command_failed` (seen 1x, last 2026-12-21 16:47:37 IST)
- Error: {'command': 'cd /home/tony/bro-pi && pythonN - << \'EOF\'\nimport os,httpx\nfrom dotenv import load_dotenv\nload_dotenv()\nk=os.getenv("GEMI
- Failing args sample: `{"command": "cd /home/tony/bro-pi && python3 - << 'EOF'\nimport os,httpx\nfrom dotenv import load_dotenv\nload_dotenv()\nk=os.getenv(\"GEMINI_API_KEY\",\"\")\nprint(\"key len\",len(k), k[:6])\ntry:\n    r=httpx.get(\"htt`
- Hint: n/a
- Working fix: `{"command": "cd /home/tony/bro-pi && python3 - << 'EOF'\nimport os,httpx\nk=\"\"\nfor line in open(\".env\"):\n    if line.startswith(\"GEMINI_API_KEY=\"):\n        k=line.split(\"=\",1)[1].strip()\nprint(\"key len\",len`
