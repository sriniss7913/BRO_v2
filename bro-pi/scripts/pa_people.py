#!/usr/bin/env python3
"""PA Mode — People card + Commitment tracker (Phase 3).

For a plan (title + details), find the people involved, pull their latest
WhatsApp journal context (last message / pending ask) and any open
commitments ("share the link", "schedule a call Thursday", "send pannuga").

Best-effort: any failure returns the original message untouched.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
DB_PATH = Path("/home/tony/bro-pi/bro_state.db")

# Senders that are brands / notification bots, not people
BLOCKLIST = {
    "amazon", "swiggy", "groww", "cred", "redbus", "flixbus", "flixbusindia",
    "intrcity", "kotak811", "baskin robbins", "whatsapp", "zomato", "flipkart",
    "myntra", "phonepe", "paytm", "hdfc bank", "icici bank", "sbi", "axis bank",
    "grt jewellers", "linkedin", "google", "instagram", "youtube", "netflix",
    "bank auction property", "ak prime properties", "divya dream house properties",
    "3 missed calls", "mentioned you", "fide team", "origin of  happiness",
}

COMMITMENT_PATTERNS = [
    r"\b(i will|i'll|i shall|will send|will share|will call|will schedule|will check|will update|will revert|will do)\b",
    r"\b(let'?s schedule|schedule a call|let'?s catch up|catch up on|let'?s do)\b",
    r"\b(send pannu|send pannuga|share pannu|share pannuga|call pannu|call pannuga|check pannu|check pannuga|update pannu|update pannuga|confirm pannu|confirm pannuga)\b",
    r"(அனுப்புறேன்|அனுப்புகிறேன்|பண்ணுறேன்|பார்க்கிறேன்|சொல்றேன்)",
    r"\b(tomorrow|friday|monday|tuesday|wednesday|thursday|saturday|sunday)\b.{0,40}\b(send|share|call|schedule|meet|confirm|catch up)\b",
]
COMMITMENT_RE = re.compile("|".join(COMMITMENT_PATTERNS), re.IGNORECASE)

ASK_RE = re.compile(r"(\?|please|pls|can you|could you|need you to|share the|send the|pannunga|pannu\b|குடுங்க|அனுப்புங்க)", re.IGNORECASE)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pa_commitments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dedupe_hash TEXT UNIQUE,
            person TEXT,
            text TEXT,
            source_id INTEGER,
            detected_at_ist TEXT,
            status TEXT DEFAULT 'open'
        )"""
    )
    conn.commit()


def _fmt_ist(raw: str) -> str:
    """'2026-12-21T12:04:10.031+05:30' -> '21 Dec 12:04 PM'"""
    try:
        dt = datetime.fromisoformat(raw)
        return dt.strftime("%d %b %I:%M %p").replace(" 0", " ")
    except Exception:
        return (raw or "")[:16]


def _clean_person(name: str) -> str:
    n = (name or "").strip()
    n = re.sub(r"^~\s*", "", n)
    n = re.sub(r"\s*\(\d+ messages?\)", "", n)
    if ":" in n:
        n = n.split(":", 1)[1].strip()
    n = re.sub(r"^~\s*", "", n)
    return n.strip()


def _is_person(name: str) -> bool:
    n = _clean_person(name).lower()
    if len(n) < 3:
        return False
    if n in BLOCKLIST:
        return False
    if re.fullmatch(r"[\d\s+\-()]+", n):
        return False
    return True


def _candidate_people(conn: sqlite3.Connection) -> list[str]:
    names: list[str] = []
    try:
        for r in conn.execute("SELECT name FROM entities WHERE entity_type='name'"):
            if _is_person(r["name"]):
                names.append(_clean_person(r["name"]))
    except Exception:
        pass
    try:
        for r in conn.execute("SELECT DISTINCT sender FROM chat_journal"):
            p = _clean_person(r["sender"])
            if _is_person(p):
                names.append(p)
    except Exception:
        pass
    # longest first so "Umesh Karishya" wins over "Karishya"
    seen, out = set(), []
    for n in sorted(names, key=len, reverse=True):
        k = n.lower()
        if k not in seen:
            seen.add(k)
            out.append(n)
    return out


def people_in_text(conn: sqlite3.Connection, text: str, limit: int = 3) -> list[str]:
    low = (text or "").lower()
    hits: list[str] = []
    for n in _candidate_people(conn):
        if n.lower() in low:
            # skip if already covered by a longer matched name
            if any(n.lower() in h.lower() for h in hits):
                continue
            hits.append(n)
        if len(hits) >= limit:
            break
    return hits


def people_card(conn: sqlite3.Connection, text: str, limit: int = 3) -> list[dict]:
    """Latest chat context + pending ask for each person mentioned in text."""
    cards: list[dict] = []
    for person in people_in_text(conn, text, limit=limit):
        like = f"%{person.lower()}%"
        rows = conn.execute(
            """SELECT id, sender, conversation_title, message_preview, received_at_ist
               FROM chat_journal
               WHERE lower(sender) LIKE ? OR lower(conversation_title) LIKE ? OR lower(message_preview) LIKE ?
               ORDER BY received_epoch DESC LIMIT 15""",
            (like, like, like),
        ).fetchall()
        if not rows:
            continue
        last = rows[0]
        ask = None
        for r in rows:
            prev = (r["message_preview"] or "").strip()
            if prev and ASK_RE.search(prev) and "Reacted" not in prev:
                ask = prev
                break
        cards.append(
            {
                "person": person,
                "last_at_ist": last["received_at_ist"],
                "last_msg": (last["message_preview"] or "").strip(),
                "pending_ask": ask,
                "source_id": last["id"],
            }
        )
    return cards


def detect_commitments(conn: sqlite3.Connection, now_ist: datetime | None = None) -> list[dict]:
    """Scan chat_journal for promises / follow-ups and store new ones."""
    ensure_schema(conn)
    now_ist = now_ist or datetime.now(IST)
    new: list[dict] = []
    rows = conn.execute(
        """SELECT id, sender, conversation_title, message_preview, received_at_ist
           FROM chat_journal ORDER BY received_epoch DESC LIMIT 300"""
    ).fetchall()
    for r in rows:
        prev = (r["message_preview"] or "").strip()
        if not prev or "Reacted" in prev or "Sent a voice" in prev:
            continue
        if not COMMITMENT_RE.search(prev):
            continue
        person = _clean_person(r["sender"])
        if not _is_person(person):
            person = _clean_person(r["conversation_title"]) or person
        h = hashlib.sha1(f"{person}|{prev}".encode("utf-8", "ignore")).hexdigest()[:16]
        cur = conn.execute(
            """INSERT OR IGNORE INTO pa_commitments
               (dedupe_hash, person, text, source_id, detected_at_ist, status)
               VALUES (?,?,?,?,?, 'open')""",
            (h, person, prev[:300], r["id"], r["received_at_ist"]),
        )
        if cur.rowcount:
            new.append({"person": person, "text": prev[:200], "at": r["received_at_ist"]})
    conn.commit()
    return new


def open_commitments(conn: sqlite3.Connection, person: str | None = None, limit: int = 5) -> list[dict]:
    ensure_schema(conn)
    if person:
        rows = conn.execute(
            """SELECT person, text, detected_at_ist FROM pa_commitments
               WHERE status='open' AND lower(person) LIKE ?
               ORDER BY detected_at_ist DESC LIMIT ?""",
            (f"%{person.lower()}%", limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT person, text, detected_at_ist FROM pa_commitments
               WHERE status='open' ORDER BY detected_at_ist DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def enrich(stage: str, message: str, plan_id: str, title: str, det: dict, ev: datetime,
           conn: sqlite3.Connection, now_ist: datetime) -> str:
    """Append people context lines to a playbook message (best-effort)."""
    if stage not in ("prep_brief", "conflict_check"):
        return message
    try:
        text = f"{title} {json.dumps(det, ensure_ascii=False)}"
        cards = people_card(conn, text, limit=2)
        if not cards:
            return message
        lines: list[str] = []
        for c in cards:
            msg = re.sub(r"\s+", " ", c["last_msg"])[:80]
            line = f"👤 {c['person']} — last {_fmt_ist(c['last_at_ist'])}: {msg}"
            if c.get("pending_ask"):
                ask = re.sub(r"\s+", " ", c["pending_ask"])[:80]
                line += f"\n   ⏳ நிலுவை: {ask}"
            lines.append(line)
        for c in cards:
            for cm in open_commitments(conn, c["person"], limit=1):
                ctext = re.sub(r"\s+", " ", cm["text"])[:90]
                lines.append(f"📌 Commitment ({cm['person']}): {ctext}")
        if not lines:
            return message
        return message + "\n" + "\n".join(lines)
    except Exception:
        return message


if __name__ == "__main__":
    import sys

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    if len(sys.argv) > 1 and sys.argv[1] == "detect":
        res = detect_commitments(conn)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        pid = sys.argv[1] if len(sys.argv) > 1 else "pl_47a8be0160"
        row = conn.execute("SELECT * FROM plans WHERE plan_id=?", (pid,)).fetchone()
        if not row:
            print("plan not found:", pid)
            raise SystemExit(1)
        det = json.loads(row["details_json"] or "{}")
        ev = datetime.fromisoformat(row["event_time"]).replace(tzinfo=IST)
        print("=== people card ===")
        print(json.dumps(people_card(conn, f"{row['title']} {json.dumps(det, ensure_ascii=False)}"), ensure_ascii=False, indent=2))
        print("=== commitments (new) ===")
        print(json.dumps(detect_commitments(conn), ensure_ascii=False, indent=2))
        print("=== open commitments ===")
        print(json.dumps(open_commitments(conn, limit=10), ensure_ascii=False, indent=2))
        print("=== enriched prep_brief ===")
        print(enrich("prep_brief", "BASE MESSAGE", pid, row["title"], det, ev, conn, datetime.now(IST)))
