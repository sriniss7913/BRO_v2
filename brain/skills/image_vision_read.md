---
name: image_vision_read
description: Read/analyze any image or phone screenshot using the vision model (analyze_image) and report what is actually on screen.
device: pi
triggers:
  - image read
  - read the image
  - analyze image
  - analyze screenshot
  - vision
  - இமேஜ் ரீட்
  - ஸ்கிரீன்ஷாட் அனலைஸ்
  - screenshot analyze
  - what is on screen
---
# image_vision_read
When Srini asks to "read the image", "analyze this screenshot", or "இமேஜ் ரீட் பண்ணு" (vision model):

1. Identify the exact image path first:
   - Phone screenshot: take/confirm the latest screenshot file (e.g. /sdcard/... or the pushed copy on Pi/PC like F:\BRO\shared_files\adb_*_<name>.png).
   - Pi file: /home/tony/shared/... or /mnt/ssd/...
   - If unsure of the path, use search_file_index or list_phone_files to locate the newest file.
2. Call analyze_image(path=...) with the exact file path (or file_id if provided). This runs the vision model (supports_vision=true) on the actual pixels.
3. NEVER guess or fabricate screen contents from the filename. Report ONLY what the vision model actually returned.
4. Structure the reply (concise, Srini's language - Tamil/Tanglish):
   - One-line summary of what the screen/image actually is.
   - Bullet list of the key visible elements (top bar, banners, offers, buttons, text) with approximate coordinates if the vision output gives them.
   - If the image is NOT what the user assumed (e.g. they said "score screen" but it's a location screen), say so clearly first.
5. If analyze_image fails or returns empty, retry at most once; then report the exact error instead of inventing content.
6. Keep voice reply to 2-3 short sentences; put the detailed breakdown in chat text.
