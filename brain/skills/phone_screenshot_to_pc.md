---
name: phone_screenshot_to_pc
description: Capture a screenshot from the Galaxy S24 via ADB and display it on the Windows PC monitor.
device: pi
triggers:
  - phone screenshot to pc
  - take phone screenshot and show on pc
  - phone screen on pc monitor
  - screenshot phone show pc
---
# phone_screenshot_to_pc
1. Capture the phone screenshot via ADB to the Pi shared folder:
   run_pi_command: `adb exec-out screencap -p > /home/tony/shared/phone_screen.png && ls -l /home/tony/shared/phone_screen.png`
   (If adb is not on PATH, use the full path or `adb devices` first to confirm the S24 is connected.)
2. Verify the file exists and is non-empty.
3. Push it to the PC and open it on the monitor:
   push_file_to_pc(path="/home/tony/shared/phone_screen.png", show_on_monitor=true)
4. Confirm to the user concisely that the phone screenshot is now displayed on the PC monitor.
