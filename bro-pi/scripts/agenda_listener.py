#!/usr/bin/env python3
"""BRO Agenda Listener - long-running poller over chat_journal.

Watches chat_journal for new WhatsApp/SMS travel & event notifications and
upserts matching items into plans (bro_state.db) + agenda.md.
"""
import os, re, json, time, signal, sqlite3, hashlib, datetime, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import entity_linker
except Exception as _e:
    entity_linker = None

DB = '/home/tony/bro-pi/bro_state.db'
MEM_DIR = '/mnt/ssd/bro-memory'
AGENDA_MD = os.path.join(MEM_DIR, 'agenda.md')
MEMORY_MD = os.path.join(MEM_DIR, 'MEMORY.md')
CURSOR_FILE = '/home/tony/bro-pi/.agenda_listener_cursor'
POLL_SECONDS = 15

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

GROUP_UNREAD_RE = re.compile(r'(\b\d+\s+unread\b|messages from \d+ chats|unread messages)', re.I)

_running = True


def _stop(signum, frame):
    global _running
    _running = False


def log(msg):
    ts = datetime.datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
    print(f'[{ts}] {msg}', flush=True)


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
            log(f'symlink warn {link}: {e}')


def get_cursor():
    try:
        return int(open(CURSOR_FILE).read().strip())
    except Exception:
        return 0


def set_cursor(v):
    try:
        with open(CURSOR_FILE, 'w') as f:
            f.write(str(v))
    except Exception as e:
        log(f'cursor write warn: {e}')


def plan_id_for(title, event_time, source):
    return hashlib.sha256(f'{title}|{event_time}|{source}'.encode()).hexdigest()[:32]


def upsert_plan(conn, title, event_time, source, details):
    pid = plan_id_for(title, event_time, source)
    if conn.execute('SELECT 1 FROM plans WHERE plan_id=?', (pid,)).fetchone():
        return False
    now = datetime.datetime.now(IST).isoformat()
    conn.execute(
        'INSERT INTO plans (plan_id, title, event_time, source, status, conflict_with, details_json, reminded, created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?)',
        (pid, title, event_time, source, 'pending', '', json.dumps(details), 0, now))
    return True


def append_agenda(title, event_time, source):
    try:
        with open(AGENDA_MD, 'a') as f:
            f.write(f'- [{event_time}] {title} (source: {source})\n')
    except Exception as e:
        log(f'agenda.md append warn: {e}')


def parse_travel(text):
    items = []
    if re.search(r'redBus|PNR', text, re.I):
        pnr = re.search(r'PNR[\s:]*([0-9]{6,})', text, re.I)
        seat = re.search(r'Seat[\s:]*([0-9A-Z]+)', text, re.I)
        tm = re.search(r'(\d{1,2}:\d{2})', text)
        title = 'redBus booking' + (f' PNR {pnr.group(1)}' if pnr else '') + (f' Seat {seat.group(1)}' if seat else '')
        items.append((title, tm.group(1) if tm else '', 'redbus'))
    if re.search(r'FlixBus', text, re.I):
        route = re.search(r'([A-Za-z]+)\s*->\s*([A-Za-z]+)', text)
        tm = re.search(r'(\d{1,2}:\d{2})', text)
        title = 'FlixBus' + (f' {route.group(1)} -> {route.group(2)}' if route else '')
        items.append((title, tm.group(1) if tm else '', 'flixbus'))
    return items


def poll_once(conn):
    cursor = get_cursor()
    rows = conn.execute(
        'SELECT rowid, message_preview, sender, app, source, received_at_ist, received_epoch '
        'FROM chat_journal WHERE rowid > ? ORDER BY rowid ASC', (cursor,)).fetchall()
    max_row = cursor
    for rowid, preview, sender, app, source, received_at_ist, received_epoch in rows:
        max_row = max(max_row, rowid)
        text = preview or ''
        if GROUP_UNREAD_RE.search(text):
            continue
        for title, event_time, src in parse_travel(text):
            if upsert_plan(conn, title, event_time, src,
                           {'preview': text, 'sender': sender, 'app': app,
                            'received_at_ist': received_at_ist, 'received_epoch': received_epoch}):
                append_agenda(title, event_time, src)
                log(f'new plan: {title} @ {event_time} ({src})')
    conn.commit()
    if entity_linker is not None and max_row != cursor:
        try:
            res = entity_linker.link_new_rows(conn, cursor)
            if res.get('mentions') or res.get('links'):
                log(f"entity_linker: +{res.get('mentions',0)} mentions, +{res.get('links',0)} links")
        except Exception as e:
            log(f'entity_linker warn: {e}')
    if max_row != cursor:
        set_cursor(max_row)
    # place entities from new location_history rows
    if entity_linker is not None:
        try:
            lc = conn.execute("SELECT value FROM config_kv WHERE key='entity_linker_loc_cursor'").fetchone()
            lcur = int(lc[0]) if lc else 0
            mx = conn.execute('SELECT COALESCE(MAX(id),0) FROM location_history').fetchone()[0]
            if mx > lcur:
                pm, pl = entity_linker.link_location_places(conn)
                conn.commit()
                conn.execute("INSERT INTO config_kv(key,value,updated_at) VALUES('entity_linker_loc_cursor',?,datetime('now')) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at", (str(mx),))
                conn.commit()
                if pm or pl:
                    log(f'place_linker: +{pm} mentions, +{pl} place_visit links (loc up to {mx})')
        except Exception as e:
            log(f'place_linker warn: {e}')
    return max_row


def main():
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    ensure_memory_files()
    log(f'agenda_listener started (poll={POLL_SECONDS}s, cursor={get_cursor()})')
    conn = None
    while _running:
        try:
            if conn is None:
                conn = sqlite3.connect(DB, timeout=10)
            poll_once(conn)
        except sqlite3.Error as e:
            log(f'sqlite error: {e}')
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            conn = None
        except Exception as e:
            log(f'poll error: {e}')
        for _ in range(POLL_SECONDS):
            if not _running:
                break
            time.sleep(1)
    if conn:
        conn.close()
    log('agenda_listener stopped cleanly')


if __name__ == '__main__':
    main()
