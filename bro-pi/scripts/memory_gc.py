#!/usr/bin/env python3
"""BRO Memory GC + consolidation (idea #1).

Cleans junk/duplicate rows from:
  1. bro_state.db  -> memories  (+ rebuild memories_fts)
  2. shared_state.db -> shared_facts  (+ regenerate MEMORY.md)

Usage:
  python3 scripts/memory_gc.py            # apply
  python3 scripts/memory_gc.py --dry-run  # report only
  python3 scripts/memory_gc.py --json     # machine-readable summary
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BRO_DB = Path("/home/tony/bro-pi/bro_state.db")
SHARED_DB = Path("/mnt/ssd/bro-memory/shared_state.db")
MEMORY_MD = Path("/mnt/ssd/bro-memory/MEMORY.md")
BACKUP_DIR = Path("/home/tony/bro-pi/backups")
LOG_FILE = Path("/home/tony/bro-pi/logs/memory_gc.log")

# Clear-noise patterns (conservative: only obvious junk, never real facts)
NOISE_PATTERNS = [
    re.compile(r"^\s*$"),
    re.compile(r"^(the task which|the task that)\b", re.I),
    re.compile(r"^(about|regarding|check|ask)\s+(the|via|about)\b", re.I),
    re.compile(r"\b(check via|so check|which have told|which i told)\b", re.I),
    re.compile(r"^(my|what|where|when|who|how|is|are|do|does|can|could|why)\b.*\?\s*$", re.I),
    re.compile(r"^\W+$"),
]
MIN_LEN = 12


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9\u0b80-\u0bff]+", " ", (text or "").lower()).strip()


def is_noise(value: str) -> str | None:
    """Return reason string if the value is junk, else None."""
    v = (value or "").strip()
    if not v:
        return "empty"
    if len(v) < MIN_LEN:
        return "too_short"
    if v.endswith("?"):
        return "question_not_fact"
    for pat in NOISE_PATTERNS:
        if pat.search(v):
            return f"pattern:{pat.pattern[:28]}"
    return None


def backup_db(db: Path, stamp: str) -> str | None:
    if not db.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"{db.stem}.memory_gc_{stamp}.db"
    try:
        subprocess.run(
            ["sqlite3", str(db), f".backup '{dest}'"],
            check=True, capture_output=True, text=True,
        )
        return str(dest)
    except Exception as exc:  # pragma: no cover
        print(f"WARN backup failed for {db}: {exc}", file=sys.stderr)
        return None


def gc_bro_memories(conn: sqlite3.Connection, dry_run: bool) -> dict:
    rows = conn.execute(
        "SELECT id, key, value, updated_at FROM memories ORDER BY updated_at DESC, id DESC"
    ).fetchall()
    seen: dict[str, int] = {}
    drop_noise, drop_dup = [], []
    for rid, key, value, updated in rows:
        reason = is_noise(value)
        if reason:
            drop_noise.append({"id": rid, "key": key, "reason": reason, "value": value[:80]})
            continue
        n = _norm(value)
        if n in seen:
            drop_dup.append({"id": rid, "key": key, "dup_of": seen[n], "value": value[:80]})
            continue
        seen[n] = rid

    drop_ids = [r["id"] for r in drop_noise + drop_dup]
    if drop_ids and not dry_run:
        conn.executemany("DELETE FROM memories WHERE id = ?", [(i,) for i in drop_ids])
        conn.commit()

    # Rebuild FTS index from surviving rows
    fts_rebuilt = 0
    if not dry_run:
        try:
            conn.execute("DELETE FROM memories_fts")
            cur = conn.execute(
                "INSERT INTO memories_fts(key, value, category) "
                "SELECT key, value, category FROM memories"
            )
            fts_rebuilt = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.commit()
        except sqlite3.Error as exc:
            print(f"WARN fts rebuild skipped: {exc}", file=sys.stderr)

    remaining = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    return {
        "db": str(BRO_DB),
        "before": len(rows),
        "after": remaining,
        "dropped_noise": drop_noise,
        "dropped_duplicates": drop_dup,
        "fts_rows": fts_rebuilt,
    }


def gc_shared_facts(conn: sqlite3.Connection, dry_run: bool) -> dict:
    rows = conn.execute(
        "SELECT key, value, source_device, updated_at FROM shared_facts "
        "ORDER BY updated_at DESC"
    ).fetchall()
    seen: dict[str, str] = {}
    drop_noise, drop_dup = [], []
    for key, value, dev, updated in rows:
        reason = is_noise(value)
        if reason:
            drop_noise.append({"key": key, "reason": reason, "value": value[:80]})
            continue
        n = _norm(value)
        if n in seen:
            drop_dup.append({"key": key, "dup_of": seen[n], "value": value[:80]})
            continue
        seen[n] = key

    drop_keys = [r["key"] for r in drop_noise + drop_dup]
    if drop_keys and not dry_run:
        conn.executemany("DELETE FROM shared_facts WHERE key = ?", [(k,) for k in drop_keys])
        conn.commit()

    # Regenerate MEMORY.md: keep header + canonical (non user_note) lines,
    # then append surviving user_note lines from shared_facts.
    md_rebuilt = False
    if not dry_run and MEMORY_MD.exists():
        old = MEMORY_MD.read_text(encoding="utf-8")
        keep_lines = [
            ln for ln in old.splitlines()
            if ln.strip() and not re.match(r"^\s*-\s*\[[^\]]+\]\s*user_note_\d+:", ln)
        ]
        surviving = conn.execute(
            "SELECT key, value, source_device FROM shared_facts "
            "WHERE key LIKE 'user_note_%' ORDER BY updated_at DESC"
        ).fetchall()
        new_lines = keep_lines + [
            f"- [{dev}] {key}: {value}" for key, value, dev in surviving
        ]
        MEMORY_MD.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        md_rebuilt = True

    remaining = conn.execute("SELECT COUNT(*) FROM shared_facts").fetchone()[0]
    return {
        "db": str(SHARED_DB),
        "before": len(rows),
        "after": remaining,
        "dropped_noise": drop_noise,
        "dropped_duplicates": drop_dup,
        "memory_md_rebuilt": md_rebuilt,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backups = []
    if not args.dry_run:
        for db in (BRO_DB, SHARED_DB):
            b = backup_db(db, stamp)
            if b:
                backups.append(b)

    summary: dict = {"timestamp": stamp, "dry_run": args.dry_run, "backups": backups}

    if BRO_DB.exists():
        c = sqlite3.connect(str(BRO_DB))
        try:
            summary["bro_memories"] = gc_bro_memories(c, args.dry_run)
        finally:
            c.close()

    if SHARED_DB.exists():
        c = sqlite3.connect(str(SHARED_DB))
        try:
            summary["shared_facts"] = gc_shared_facts(c, args.dry_run)
        finally:
            c.close()

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False) + "\n")

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        for section in ("bro_memories", "shared_facts"):
            s = summary.get(section)
            if not s:
                continue
            print(f"[{section}] {s['before']} -> {s['after']} rows "
                  f"(noise={len(s['dropped_noise'])}, dup={len(s['dropped_duplicates'])})")
            for d in s["dropped_noise"]:
                print(f"   - noise {d.get('key') or d.get('id')}: {d['reason']} | {d['value']}")
            for d in s["dropped_duplicates"]:
                print(f"   - dup   {d.get('key') or d.get('id')} of {d.get('dup_of')} | {d['value']}")
        print("dry-run" if args.dry_run else f"backups: {backups}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
