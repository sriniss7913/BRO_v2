#!/bin/bash
# BRO live / AEC mode keep-awake via ADB (tonypi-side only, no app code change)
# Usage: aec_keepawake.sh on|on_batt|off|status
DEV="${BRO_PHONE_ADB:-100.78.190.60:5555}"
A="adb -s $DEV"
PIDF=/tmp/aec_wake.pid

ensure() {
  adb connect "$DEV" >/dev/null 2>&1
  sleep 1
  adb devices | grep -q "$DEV" || { echo "ADB_NOT_CONNECTED ($DEV) - enable Wireless debugging on phone"; exit 1; }
}

stop_watcher() {
  if [ -f "$PIDF" ]; then
    kill "$(cat $PIDF)" 2>/dev/null
    rm -f "$PIDF"
  fi
  pkill -f "aec_keepawake.sh _watch" 2>/dev/null
}

case "$1" in
  on)
    ensure
    stop_watcher
    $A shell settings put global stay_on_while_plugged_in 7   # AC|USB|WIRELESS
    $A shell settings put system screen_off_timeout 1800000   # 30 min
    $A shell input keyevent KEYCODE_WAKEUP
    echo "AEC_KEEP_AWAKE=ON (charger mode: stay_on=7, timeout=30min)"
    ;;
  on_batt)
    ensure
    stop_watcher
    $A shell settings put global stay_on_while_plugged_in 0
    $A shell settings put system screen_off_timeout 2147483647  # max (~24 days)
    $A shell input keyevent KEYCODE_WAKEUP
    nohup "$0" _watch >/tmp/aec_wake.log 2>&1 &
    echo $! > "$PIDF"
    echo "AEC_KEEP_AWAKE=ON_BATTERY (timeout=max + wake-watcher pid=$(cat $PIDF))"
    ;;
  _watch)
    while true; do
      st=$($A shell dumpsys power 2>/dev/null | grep -m1 "mWakefulness=" | cut -d= -f2 | tr -d ' \r')
      if [ "$st" != "Awake" ]; then
        $A shell input keyevent KEYCODE_WAKEUP >/dev/null 2>&1
        $A shell wm dismiss-keyguard >/dev/null 2>&1
      fi
      sleep 5
    done
    ;;
  off)
    ensure
    stop_watcher
    $A shell settings put global stay_on_while_plugged_in 0
    $A shell settings put system screen_off_timeout 60000
    echo "AEC_KEEP_AWAKE=OFF (restored, watcher stopped)"
    ;;
  status)
    ensure
    echo -n "stay_on_while_plugged_in="; $A shell settings get global stay_on_while_plugged_in
    echo -n "screen_off_timeout="; $A shell settings get system screen_off_timeout
    echo -n "plugged="; $A shell dumpsys battery | grep -m1 plugged
    echo -n "wakefulness="; $A shell dumpsys power | grep -m1 mWakefulness=
    echo -n "focus="; $A shell dumpsys window | grep -m1 mCurrentFocus
    if [ -f "$PIDF" ] && kill -0 "$(cat $PIDF)" 2>/dev/null; then echo "watcher=RUNNING pid=$(cat $PIDF)"; else echo "watcher=STOPPED"; fi
    ;;
  *) echo "usage: $0 on|on_batt|off|status"; exit 2;;
esac
