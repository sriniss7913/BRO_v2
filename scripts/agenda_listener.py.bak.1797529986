#!/usr/bin/env python3
import os, re, json, sqlite3, hashlib, datetime

DB = '/home/tony/bro-pi/bro_state.db'
MEM_DIR = '/mnt/ssd/bro-memory'
AGENDA_MD = os.path.join(MEM_DIR, 'agenda.md')
MEMORY_MD = os.path.join(MEM_DIR, 'MEMORY.md')
CURSOR_FILE = '/home/tony/bro-pi/.agenda_listener_cursor'

GROUP_UNREAD_RE = re.compile(r'(\b\d+\s+unread\b|messages from \d+ chats|unread messages)', re.I)

def ensure_memory_files():
    os.makedirs(MEM_DIR, exist_ok=True)
    for p in (AGENDA_MD, MEMORY_MD):
        if not os.path.exists(p):
            open(p, 'a').close()
    for link, target in (('/mnt/ssd/agenda.md', AGENDA_MD), ('/mnt/ssd/MEMORY.md', MEMORY_MD)):
        try:
            if os.path.islink(link) or os.path.exists(link):
                os.remove(link)
            os.symlink(target, link)
        except Exception as e:
            print('symlink warn', link, e)

def get_cursor():
    try:
        return int(open(CURSOR_FILE).read().strip())
    except Exception:
        return 0

def set_cursor(v):
    open(CURSOR_FILE, 'w').write(str(v))

def plan_id_for(title, event_time, source):
    h = hashlib.sha256(f'{title}|{event_time}|{source}'.encode()).hexdigest()
    return h[:32]

def upsert_plan(conn, title, event_time, source, details_json, status='pending', conflict_with=None):
    plan_id = hashlib.sha256(f"{title}|{event_time}|{source}".encode()).hexdigest()[:32]
    conn.execute(
        "INSERT OR IGNORE INTO plans (plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (plan_id, title, event_time, source, status, conflict_with, details_json, 0, datetime.now(IST).isoformat())
    )
    conn.commit()
    return plan_id

