---
name: ups_control
description: Turn on or off the Raspberry Pi UPS / power relay via ups_on.py
device: pi
triggers:
  - turn on ups
  - turn off ups
  - ups on
  - ups off
  - switch on ups
  - switch off ups
  - ups podu
  - ups on pannu
  - ups off pannu
command: sudo -n python3 /home/tony/ups_on.py
---
# UPS Control Playbook
Run `sudo -n python3 /home/tony/ups_on.py` on `tonypi` when the user asks to toggle or turn on/off the UPS.
