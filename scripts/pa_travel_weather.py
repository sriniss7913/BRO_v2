#!/usr/bin/env python3
"""PA Mode — Travel + Weather engine (Phase 2).

For any open plan with a place/venue (or geocodable title):
  - origin  : latest row of location_history (phone GPS/network)
  - dest    : details_json lat/lon, else Nominatim geocode of location/venue/place/address/title
  - ETA     : OSRM driving route (distance km + duration min)
  - buffer  : 15 min local, 60 min if distance > 60 km (outstation trip mode)
  - leave_by: event_time - duration - buffer
  - weather : Open-Meteo hourly rain probability + temp at destination
              rain prob > 40% -> umbrella reminder

Results are cached in pa_travel_cache (TTL 30 min) so the 10s playbook tick
does not hammer the public APIs. All network failures degrade silently.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = Path("/home/tony/bro-pi/bro_state.db")

OSRM_URL = "https://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=false"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
UA = {"User-Agent": "BRO-PA/1.0 (personal assistant, srini)"}

LOCAL_BUFFER_MIN = 15
OUTSTATION_KM = 60
OUTSTATION_BUFFER_MIN = 60
RAIN_UMBRELLA_PCT = 40
CACHE_TTL_SEC = 30 * 60
GEO_TTL_SEC = 30 * 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS pa_travel_cache (
  plan_id TEXT PRIMARY KEY,
  computed_epoch INTEGER NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pa_geo_cache (
  query TEXT PRIMARY KEY,
  lat REAL NOT NULL,
  lon REAL NOT NULL,
  display_name TEXT NOT NULL DEFAULT '',
  computed_epoch INTEGER NOT NULL
);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _fmt_ist(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def latest_location(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        "SELECT ts_ist, lat, lon, address FROM location_history ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row or row["lat"] is None or row["lon"] is None:
        return None
    addr = (row["address"] or "").split(",")
    short = ", ".join(a.strip() for a in addr[:2]) if addr else "current location"
    return {"lat": float(row["lat"]), "lon": float(row["lon"]), "label": short, "ts_ist": row["ts_ist"]}


def geocode(conn: sqlite3.Connection, query: str) -> dict | None:
    q = (query or "").strip()
    if not q:
        return None
    key = q.lower()
    row = conn.execute("SELECT * FROM pa_geo_cache WHERE query=?", (key,)).fetchone()
    now = int(time.time())
    if row and now - int(row["computed_epoch"]) < GEO_TTL_SEC:
        return {"lat": float(row["lat"]), "lon": float(row["lon"]), "label": row["display_name"] or q}
    try:
        r = requests.get(
            NOMINATIM_URL,
            params={"q": q, "format": "json", "limit": 1, "countrycodes": "in"},
            headers=UA,
            timeout=8,
        )
        r.raise_for_status()
        data = r.json()
        if not data:
            return None
        hit = data[0]
        lat, lon = float(hit["lat"]), float(hit["lon"])
        name = (hit.get("display_name") or q).split(",")[0]
        conn.execute(
            "INSERT OR REPLACE INTO pa_geo_cache(query, lat, lon, display_name, computed_epoch) VALUES (?,?,?,?,?)",
            (key, lat, lon, name, now),
        )
        conn.commit()
        return {"lat": lat, "lon": lon, "label": name}
    except Exception:
        return None


def route_eta(origin: dict, dest: dict) -> dict | None:
    try:
        url = OSRM_URL.format(lon1=origin["lon"], lat1=origin["lat"], lon2=dest["lon"], lat2=dest["lat"])
        r = requests.get(url, headers=UA, timeout=10)
        r.raise_for_status()
        data = r.json()
        if data.get("code") != "Ok" or not data.get("routes"):
            return None
        rt = data["routes"][0]
        return {
            "distance_km": round(rt["distance"] / 1000.0, 1),
            "duration_min": int(round(rt["duration"] / 60.0)),
        }
    except Exception:
        return None


def weather_at(lat: float, lon: float, when_ist: datetime) -> dict | None:
    try:
        day = when_ist.strftime("%Y-%m-%d")
        r = requests.get(
            OPEN_METEO_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "hourly": "temperature_2m,precipitation_probability",
                "timezone": "Asia/Kolkata",
                "start_date": day,
                "end_date": day,
            },
            headers=UA,
            timeout=10,
        )
        r.raise_for_status()
        h = r.json().get("hourly", {})
        times = h.get("time", [])
        target = when_ist.strftime("%Y-%m-%dT%H:00")
        idx = times.index(target) if target in times else None
        if idx is None:
            return None
        temps = h.get("temperature_2m", [])
        probs = h.get("precipitation_probability", [])
        return {
            "temp_c": temps[idx] if idx < len(temps) else None,
            "rain_prob": probs[idx] if idx < len(probs) else None,
        }
    except Exception:
        return None


def _dest_from_details(det: dict) -> str:
    for k in ("location", "venue", "place", "address", "destination"):
        v = det.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


_NOISE = re.compile(
    r"\b(meeting|demo|call|discussion|review|sync|standup|follow[- ]?up|appointment|"
    r"interview|session|training|workshop|presentation|launch|visit|plan|planning|"
    r"reminder|check|update|test|testing|products?|screening|leads?|bd|hr|ai)\b",
    re.IGNORECASE,
)


def _dest_candidates(det: dict, title: str) -> list[str]:
    """Ordered place-name candidates: explicit details fields first, then cleaned title."""
    cands: list[str] = []
    explicit = _dest_from_details(det)
    if explicit:
        cands.append(explicit)
    t = re.sub(r"\([^)]*\)", " ", title or "")
    t = re.sub(r"[-–—|/]", " ", t)
    t = _NOISE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,.-")
    if t:
        cands.append(t)
        # last 1-2 words often hold the place name
        words = t.split()
        if len(words) > 2:
            cands.append(" ".join(words[-2:]))
        if len(words) > 1:
            cands.append(words[-1])
    seen, out = set(), []
    for c in cands:
        c = c.strip()
        if c and c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return out


def compute_travel(conn: sqlite3.Connection, plan_id: str, title: str, det: dict, ev: datetime,
                   now_ist: datetime, force: bool = False) -> dict | None:
    """Return cached-or-fresh travel/weather payload for a plan."""
    ensure_schema(conn)
    now_epoch = int(now_ist.timestamp())
    if not force:
        row = conn.execute("SELECT * FROM pa_travel_cache WHERE plan_id=?", (plan_id,)).fetchone()
        if row and now_epoch - int(row["computed_epoch"]) < CACHE_TTL_SEC:
            try:
                return json.loads(row["payload_json"])
            except Exception:
                pass

    origin = latest_location(conn)
    if not origin:
        return None

    dest = None
    if det.get("lat") is not None and det.get("lon") is not None:
        try:
            dest = {"lat": float(det["lat"]), "lon": float(det["lon"]), "label": _dest_from_details(det) or title[:40]}
        except Exception:
            dest = None
    if dest is None:
        for q in _dest_candidates(det, title):
            dest = geocode(conn, q)
            if dest:
                break

    rt = route_eta(origin, dest) if dest else None
    if not rt:
        # No geocodable destination -> still give weather at current location
        wx = weather_at(origin["lat"], origin["lon"], ev)
        payload = {
            "origin": origin["label"],
            "dest": None,
            "no_route": True,
            "distance_km": None,
            "duration_min": None,
            "buffer_min": LOCAL_BUFFER_MIN,
            "outstation": False,
            "leave_by_ist": (ev - timedelta(minutes=LOCAL_BUFFER_MIN)).strftime("%Y-%m-%d %H:%M"),
            "leave_by_label": _fmt_ist(ev - timedelta(minutes=LOCAL_BUFFER_MIN)),
            "temp_c": (wx or {}).get("temp_c"),
            "rain_prob": (wx or {}).get("rain_prob"),
            "umbrella": bool(wx and (wx.get("rain_prob") or 0) > RAIN_UMBRELLA_PCT),
            "computed_at": now_ist.strftime("%Y-%m-%d %H:%M"),
        }
        conn.execute(
            "INSERT OR REPLACE INTO pa_travel_cache(plan_id, computed_epoch, payload_json) VALUES (?,?,?)",
            (plan_id, now_epoch, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
        return payload

    outstation = rt["distance_km"] > OUTSTATION_KM
    buffer_min = OUTSTATION_BUFFER_MIN if outstation else LOCAL_BUFFER_MIN
    leave_by = ev - timedelta(minutes=rt["duration_min"] + buffer_min)
    wx = weather_at(dest["lat"], dest["lon"], ev)

    payload = {
        "origin": origin["label"],
        "dest": dest["label"],
        "distance_km": rt["distance_km"],
        "duration_min": rt["duration_min"],
        "buffer_min": buffer_min,
        "outstation": outstation,
        "leave_by_ist": leave_by.strftime("%Y-%m-%d %H:%M"),
        "leave_by_label": _fmt_ist(leave_by),
        "temp_c": (wx or {}).get("temp_c"),
        "rain_prob": (wx or {}).get("rain_prob"),
        "umbrella": bool(wx and (wx.get("rain_prob") or 0) > RAIN_UMBRELLA_PCT),
        "computed_at": now_ist.strftime("%Y-%m-%d %H:%M"),
    }
    conn.execute(
        "INSERT OR REPLACE INTO pa_travel_cache(plan_id, computed_epoch, payload_json) VALUES (?,?,?)",
        (plan_id, now_epoch, json.dumps(payload, ensure_ascii=False)),
    )
    conn.commit()
    return payload


def travel_lines(p: dict) -> list[str]:
    lines = []
    if p.get("no_route"):
        lines.append(f"📍 இடம்: {p['origin']} (dest இடம் plan-ல இல்ல)")
        lines.append(f"⏰ கிளம்ப வேண்டியது: {p['leave_by_label']} ({p['buffer_min']} min buffer)")
    else:
        trip = " 🧳 Outstation trip" if p.get("outstation") else ""
        lines.append(
            f"🚗 {p['origin']} → {p['dest']}: {p['distance_km']} km, ~{p['duration_min']} min{trip}"
        )
        lines.append(f"⏰ கிளம்ப வேண்டியது: {p['leave_by_label']} ({p['buffer_min']} min buffer)")
    if p.get("umbrella"):
        lines.append(f"🌧️ மழை வாய்ப்பு {p['rain_prob']}% — umbrella எடுத்துக்கோங்க.")
    elif p.get("rain_prob") is not None:
        t = f", {p['temp_c']}°C" if p.get("temp_c") is not None else ""
        lines.append(f"☀️ மழை வாய்ப்பு {p['rain_prob']}%{t}.")
    return lines


def enrich(stage: str, message: str, plan_id: str, title: str, det: dict, ev: datetime,
           conn: sqlite3.Connection, now_ist: datetime) -> str:
    """Append travel/weather lines to a playbook message (best-effort)."""
    if stage not in ("prep_brief", "conflict_check", "leave_now"):
        return message
    try:
        p = compute_travel(conn, plan_id, title, det, ev, now_ist)
    except Exception:
        p = None
    if not p:
        return message
    if stage == "leave_now":
        if p.get("no_route"):
            extra = [f"⏰ {p['leave_by_label']} கிளம்பணும் ({p['buffer_min']} min buffer)."]
        else:
            extra = [f"🚗 {p['distance_km']} km / ~{p['duration_min']} min + {p['buffer_min']} min buffer → {p['leave_by_label']} கிளம்பணும்."]
        if p.get("umbrella"):
            extra.append(f"🌧️ மழை வாய்ப்பு {p['rain_prob']}% — umbrella.")
    else:
        extra = travel_lines(p)
    return message + "\n" + "\n".join(extra)


if __name__ == "__main__":
    import sys

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    pid = sys.argv[1] if len(sys.argv) > 1 else "pl_47a8be0160"
    row = conn.execute("SELECT * FROM plans WHERE plan_id=?", (pid,)).fetchone()
    if not row:
        print("plan not found:", pid)
        raise SystemExit(1)
    det = json.loads(row["details_json"] or "{}")
    ev = datetime.fromisoformat(row["event_time"]).replace(tzinfo=IST)
    p = compute_travel(conn, pid, row["title"], det, ev, datetime.now(IST), force=True)
    print(json.dumps(p, ensure_ascii=False, indent=2))
    if p:
        print("\n".join(travel_lines(p)))
