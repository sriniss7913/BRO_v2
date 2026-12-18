---
name: phone_location_adb
description: Get Srini's live phone location via ADB (no PC needed)
device: pi
triggers:
  - where am i
  - current location
  - phone location
  - எங்க இருக்கேன்
  - location details
---
# phone_location_adb
1) adb connect 100.78.190.60:5555
2) Ensure location ON: adb -s 100.78.190.60:5555 shell cmd location set-location-enabled true (and settings put secure location_mode 3)
3) Trigger a fresh fix: adb -s 100.78.190.60:5555 shell am start -a android.intent.action.VIEW -d "geo:0,0?q=my+location" ; sleep 8-10
4) Read fix: adb -s 100.78.190.60:5555 shell dumpsys location | grep "last location=" | grep -v null | head -3  (fused provider line has lat,lon)
5) Close Maps: adb shell input keyevent KEYCODE_HOME
6) Reverse geocode: curl -s -A "bro-pi/1.0" "https://nominatim.openstreetmap.org/reverse?format=jsonv2&lat=LAT&lon=LON"
Note: dumpsys returns null if location is OFF or no app has requested a fix recently — the Maps intent is what forces a fresh fix. No PC required.
