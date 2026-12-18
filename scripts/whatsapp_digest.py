#!/usr/bin/env python3
"""B.R.O. WhatsApp smart digest builder (19:00 IST daily).

Reads passive chat_journal notifications for the last 24h, filters out
OTP/spam/promotional noise and noisy groups, and highlights direct
messages that likely need a reply (one line per sender, latest message).
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DB_PATH = Path("/home/tony/bro-pi/bro_state.db")
IST = ZoneInfo("Asia/Kolkata")

_NOISE_RE = re.compile(
    r"(otp|one[\s-]?time\s?password|verification code|is your .*code|"
    r"offer|discount|sale|% off|flat \d|deal of the day|limited time|"
    r"unsubscribe|click here|apply now|win a|lottery|loan approved|"
    r"pre-approved|easy emi|credit card offer|insurance plan|policy|"
    r"welcome to|ongoing (voice|video) call|missed (voice|video) call|is on a (voice|video) call|ringing|"
    r"^sending|successfully placed|your order|receipt|free .*alert|"
    r"shop on amazon|reacted .* to|https?://|www\.)",
    re.IGNORECASE,
)

_IMPORTANT_RE = re.compile(
    r"(urgent|asap|important|call me|please call|need your|confirm|"
    r"payment|due|deadline|tomorrow|today|meeting|come|reach|"
    r"emergency|help|hospital|accident|money|transfer)",
    re.IGNORECASE,
)

_TRIVIAL_RE = re.compile(
    r"^(ok(ay)?|k|hmm+|yes|yeah|yep|no|nope|thanks?|thank you|thx|"
    r"good (morning|night|evening|afternoon)|gm|gn|fine|cool|great|"
    r"done|noted|sure|👍+|🙏+|😂+|😊+|❤️+)"
    r"(\s+(bro|da|machan|anna|nanba|thala))?[\s.!]*$",
    re.IGNORECASE,
)

_BUSINESS_HINTS = (
    "ltd", "limited", "bank", "insurance", "service", "support", "care",
    "official", "notifications", "alerts", "info", "team", "store", "shop",
    "mart", "pay", "paytm", "amazon", "flipkart", "swiggy", "zomato",
    "uber", "ola", "irctc", "redbus", "jio", "airtel", "vi ", "vodafone",
    "whatsapp", ".com", "robbins", "restaurant", "cafe", "hotel", "travel",
    "traders", "food", "pvt", "corp", "booking", "makemytrip", "goibibo",
    "kotak", "811", "axis", "icici", "sbi", "hdfc", "groww", "zerodha",
    "upstox", "flixbus", "indigo", "ixigo", "abhibus", "blinkit", "zepto",
    "bigbasket", "dmart", "myntra", "ajio", "meesho", "cred", "phonepe",
    "gpay", "google pay", "bhim", "npci", "ticket", "airlines", "railway",
)


def _looks_like_business(sender: str) -> bool:
    s = (sender or "").lower()
    if any(h in s for h in _BUSINESS_HINTS):
        return True
    digits = re.sub(r"[^\d]", "", s)
    return len(digits) >= 10 and len(digits) >= len(s) - 4


def _emoji_only(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    return not re.search(r"[A-Za-z0-9\u0B80-\u0BFF]", t)


def _clean(text: str, limit: int = 140) -> str:
    t = re.sub(r"\s+", " ", (text or "").replace("\\n", " ")).strip()
    return t[:limit] + ("…" if len(t) > limit else "")


def build_digest(db_path: Path | str = DB_PATH, hours: int = 24) -> dict:
    now = datetime.now(IST)
    since = time.time() - hours * 3600

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM chat_journal WHERE received_epoch >= ? ORDER BY received_epoch ASC",
            (since,),
        ).fetchall()
    finally:
        conn.close()

    replied_after: dict[str, float] = {}
    for r in rows:
        if (r["sender"] or "").strip().lower() == "you":
            key = (r["conversation_title"] or r["sender"] or "").strip().lower()
            replied_after[key] = max(replied_after.get(key, 0.0), float(r["received_epoch"] or 0))

    need_reply: dict[str, tuple[str, str]] = {}
    important: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    noise_count = 0
    group_count = 0

    for r in rows:
        sender = (r["sender"] or "").strip()
        preview = (r["message_preview"] or "").strip()
        if not preview or sender.lower() == "you":
            continue
        if _NOISE_RE.search(preview) or _NOISE_RE.search(sender):
            noise_count += 1
            continue
        if int(r["is_group"] or 0) == 1:
            group_count += 1
            if _IMPORTANT_RE.search(preview):
                key = (sender.lower(), preview[:60].lower())
                if key not in seen:
                    seen.add(key)
                    important.append((sender, _clean(preview)))
            continue
        if _looks_like_business(sender):
            noise_count += 1
            continue
        if _emoji_only(preview) or _TRIVIAL_RE.match(preview.strip()):
            noise_count += 1
            continue
        key = (sender.lower(), preview[:60].lower())
        if key in seen:
            continue
        seen.add(key)
        conv_key = (r["conversation_title"] or sender).strip().lower()
        replied = replied_after.get(conv_key, 0.0) > float(r["received_epoch"] or 0)
        if not replied:
            need_reply[sender] = (_clean(preview), r["received_at_ist"] or "")
        elif _IMPORTANT_RE.search(preview):
            important.append((sender, _clean(preview)))

    lines = [f"WhatsApp digest — {now.strftime('%d %b %Y, %H:%M')}"]
    if need_reply:
        lines.append(f"Needs reply ({len(need_reply)}):")
        for sender, (preview, _) in list(need_reply.items())[-8:]:
            lines.append(f"  • {sender}: {preview}")
    if important:
        lines.append(f"Important ({len(important)}):")
        for sender, preview in important[-5:]:
            lines.append(f"  • {sender}: {preview}")
    if not need_reply and not important:
        lines.append("No important unread messages. All quiet.")
    lines.append(f"(filtered {noise_count} noise, {group_count} group msgs)")

    return {
        "ok": True,
        "as_of_ist": now.isoformat(),
        "window_hours": hours,
        "total_rows": len(rows),
        "need_reply_count": len(need_reply),
        "important_count": len(important),
        "noise_filtered": noise_count,
        "group_messages": group_count,
        "text": "\n".join(lines),
    }


if __name__ == "__main__":
    print(json.dumps(build_digest(), ensure_ascii=False, indent=2))
