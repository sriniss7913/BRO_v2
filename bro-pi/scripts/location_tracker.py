#!/usr/bin/env python3
"""Hourly phone location tracker via ADB -> bro_state.db location_history.
Turns Location ON, waits for a fresh fix, saves it, then turns Location OFF
to save battery. Works with the phone locked (ADB shell has the permission)."""
import re, sqlite3, subprocess, json, time, urllib.request
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
DB = "/home/tony/bro-pi/bro_state.db"
def _detect_serial():
    import os
    env = os.getenv("BRO_PHONE_ADB", "").strip()
    if env:
        return env
    try:
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
    except Exception:
        pass
    env2 = os.getenv("PHONE_ADB_TARGET", "").strip()
    if env2:
        return env2
    try:
        import sys as _sys
        _sys.path.insert(0, "/home/tony/bro-pi")
        import phone_adb_discover
        ep = phone_adb_discover.discover("100.78.190.60")
        if ep:
            return ep
    except Exception:
        pass
    return "100.78.190.60:34695"

SERIAL = _detect_serial()
WAIT_FIX = 15   # seconds to wait for a fresh GPS/network fix

def adb(*args, timeout=30):
    return subprocess.run(["adb", "-s", SERIAL, "shell", *args],
                          capture_output=True, text=True, timeout=timeout).stdout

def ensure_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS location_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_ist TEXT NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        accuracy REAL,
        address TEXT,
        source TEXT
    )""")
    c.commit()

def parse_loc(out):
    m = re.search(r"last location=Location\[(\w+)\s+([-\d.]+),([-\d.]+)\s+hAcc=([\d.]+)", out)
    if not m:
        return None
    return {"provider": m.group(1), "lat": float(m.group(2)),
            "lon": float(m.group(3)), "acc": float(m.group(4))}

def reverse_geocode(lat, lon):
    try:
        url = ("https://nominatim.openstreetmap.org/reverse?format=json&lat=%s&lon=%s&zoom=16"
               % (lat, lon))
        req = urllib.request.Request(url, headers={"User-Agent": "bro-pi-location-tracker/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode())
        return d.get("display_name", "")[:300]
    except Exception:
        return None

def main():
    was_on = adb("cmd location is-location-enabled").strip() == "true"
    loc = None
    try:
        if not was_on:
            adb("cmd location set-location-enabled true")
            time.sleep(WAIT_FIX)
        # poll up to 3 times for a fix
        for _ in range(3):
            loc = parse_loc(adb("dumpsys location"))
            if loc:
                break
            time.sleep(5)
    finally:
        if not was_on:
            adb("cmd location set-location-enabled false")

    if not loc:
        print("no location from adb")
        return 1

    addr = reverse_geocode(loc["lat"], loc["lon"])
    ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    c = sqlite3.connect(DB)
    ensure_table(c)
    c.execute("INSERT INTO location_history (ts_ist,lat,lon,accuracy,address,source) VALUES (?,?,?,?,?,?)",
              (ts, loc["lat"], loc["lon"], loc["acc"], addr, "adb:" + loc["provider"]))
    c.commit()
    print(f"saved {ts} {loc['lat']},{loc['lon']} acc={loc['acc']} addr={addr} (loc_was_on={was_on})")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
