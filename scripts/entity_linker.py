#!/usr/bin/env python3
"""BRO Entity Linker (Layer 1+2).

Creates entities / entity_mentions / links tables in bro_state.db and links
chat_journal messages, plans, transactions and location_history rows.

Link types:
  - entity_mention : entity <-> source row (chat_journal / plans / transactions)
  - location_time  : source row <-> nearest location_history row (±60 min)
  - entity_shared  : two rows of different tables sharing the same entity

Safe to run repeatedly (idempotent). Importable: `from entity_linker import link_new_rows`.
"""
import os, re, json, sqlite3, datetime

DB = '/home/tony/bro-pi/bro_state.db'
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
LOC_WINDOW_SEC = 3600  # ±60 min

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  entity_type TEXT NOT NULL,
  canonical TEXT,
  created_at TEXT,
  UNIQUE(name, entity_type)
);
CREATE TABLE IF NOT EXISTS entity_mentions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  entity_id INTEGER NOT NULL,
  source_table TEXT NOT NULL,
  source_id TEXT NOT NULL,
  snippet TEXT,
  mentioned_at_ist TEXT,
  created_at TEXT,
  UNIQUE(entity_id, source_table, source_id)
);
CREATE TABLE IF NOT EXISTS links (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  link_type TEXT NOT NULL,
  src_table TEXT NOT NULL,
  src_id TEXT NOT NULL,
  dst_table TEXT NOT NULL,
  dst_id TEXT NOT NULL,
  confidence REAL DEFAULT 1.0,
  meta_json TEXT,
  created_at TEXT,
  UNIQUE(link_type, src_table, src_id, dst_table, dst_id)
);
CREATE INDEX IF NOT EXISTS idx_em_source ON entity_mentions(source_table, source_id);
CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_table, src_id);
CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst_table, dst_id);
"""

# Known names (seed) — matched case-insensitively as whole words
SEED_NAMES = [
    'Karishya', 'Soundarya', 'Krithvi', 'Rajasekar', 'Siddharth', 'SLB',
    'Swiggy', 'Zomato', 'Amazon', 'Flipkart', 'PhonePe', 'Google Pay', 'Paytm',
    'redBus', 'FlixBus', 'Agoda', 'IRCTC', 'Airtel', 'Jio', 'Netflix',
]

# Known places (locality / city) — extracted as entity_type='place'
PLACE_KNOWN = [
    'West Saidapet', 'Saidapet', 'Kodambakkam', 'Mambalam', 'T Nagar', 'T. Nagar',
    'Velachery', 'Guindy', 'Tambaram', 'Adyar', 'Anna Nagar', 'Egmore',
    'Nungambakkam', 'Chromepet', 'Pallavaram', 'Porur', 'Ramapuram', 'Ashok Nagar',
    'K K Nagar', 'Vadapalani', 'Perambur', 'Ambattur', 'Sholinganallur', 'Perungudi',
    'Thoraipakkam', 'Medavakkam', 'Selaiyur', 'Besant Nagar', 'Thiruvanmiyur',
    'Kotturpuram', 'Royapettah', 'Triplicane', 'Mylapore', 'Poonamallee', 'Avadi',
    'Maduravoyal', 'Mogappair', 'Koyambedu', 'Shenoy Nagar', 'Chetpet', 'Kilpauk',
    'Purasaiwakkam', 'Villivakkam', 'Chennai',
    'Electronic City', 'Whitefield', 'Koramangala', 'Indiranagar', 'HSR Layout',
    'Marathahalli', 'BTM Layout', 'Jayanagar', 'Malleshwaram', 'Rajajinagar',
    'Hebbal', 'Yelahanka', 'Banashankari', 'JP Nagar', 'Bellandur', 'Domlur',
    'Ulsoor', 'K R Puram', 'Kadugodi', 'Brookefield', 'Bommanahalli',
    'Bannerghatta', 'Sarjapur', 'Bengaluru', 'Bangalore',
]

RE_AMOUNT = re.compile(r'(?:₹|Rs\.?|INR)\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)', re.I)
RE_PNR = re.compile(r'\bPNR[\s:#-]*([0-9]{6,12})\b', re.I)
RE_EMAIL = re.compile(r'\b[\w.+-]+@[\w-]+\.[\w.]+\b')
RE_PHONE = re.compile(r'(?<!\d)(?:\+91[\s-]?)?([6-9]\d{9})(?!\d)')
RE_DATE = re.compile(r'\b(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}\b|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b|\b(?:today|tomorrow|yesterday)\b', re.I)
RE_TIME = re.compile(r'\b\d{1,2}(?::\d{2})?\s?(?:AM|PM|am|pm)\b|\b\d{1,2}:\d{2}\b')
RE_UPI = re.compile(r'\bUPI[\s:#-]*([A-Za-z0-9@._-]{4,})', re.I)


def now_ist():
    return datetime.datetime.now(IST).isoformat()


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def _parse_ist(s):
    """Parse ISO-ish IST timestamp -> epoch seconds (float) or None."""
    if not s:
        return None
    s = str(s).strip()
    try:
        if s.endswith('Z'):
            s = s[:-1] + '+00:00'
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(s[:19], fmt).replace(tzinfo=IST).timestamp()
        except Exception:
            continue
    return None


def get_or_create_entity(conn, name, etype, canonical=None):
    row = conn.execute('SELECT id FROM entities WHERE name=? AND entity_type=?', (name, etype)).fetchone()
    if row:
        return row[0]
    cur = conn.execute(
        'INSERT INTO entities (name, entity_type, canonical, created_at) VALUES (?,?,?,?)',
        (name, etype, canonical or name, now_ist()))
    return cur.lastrowid


def add_mention(conn, entity_id, source_table, source_id, snippet, mentioned_at_ist):
    cur = conn.execute(
        'INSERT OR IGNORE INTO entity_mentions (entity_id, source_table, source_id, snippet, mentioned_at_ist, created_at) '
        'VALUES (?,?,?,?,?,?)',
        (entity_id, source_table, str(source_id), (snippet or '')[:300], mentioned_at_ist, now_ist()))
    return cur.rowcount > 0


def add_link(conn, link_type, src_table, src_id, dst_table, dst_id, confidence=1.0, meta=None):
    cur = conn.execute(
        'INSERT OR IGNORE INTO links (link_type, src_table, src_id, dst_table, dst_id, confidence, meta_json, created_at) '
        'VALUES (?,?,?,?,?,?,?,?)',
        (link_type, src_table, str(src_id), dst_table, str(dst_id), confidence,
         json.dumps(meta or {}, ensure_ascii=False), now_ist()))
    return cur.rowcount > 0


def extract_entities(text):
    """Return list of (name, entity_type, snippet)."""
    out = []
    if not text:
        return out
    low = text.lower()
    for nm in SEED_NAMES:
        if re.search(r'(?<![A-Za-z])' + re.escape(nm.lower()) + r'(?![A-Za-z])', low):
            out.append((nm, 'name', nm))
    for m in RE_AMOUNT.finditer(text):
        out.append((f'₹{m.group(1)}', 'amount', m.group(0)))
    for m in RE_PNR.finditer(text):
        out.append((m.group(1), 'pnr', m.group(0)))
    for m in RE_EMAIL.finditer(text):
        out.append((m.group(0).lower(), 'email', m.group(0)))
    for m in RE_PHONE.finditer(text):
        out.append((m.group(1), 'phone', m.group(0)))
    for m in RE_DATE.finditer(text):
        out.append((m.group(0).strip().lower(), 'date', m.group(0)))
    for m in RE_TIME.finditer(text):
        out.append((m.group(0).strip().lower(), 'time', m.group(0)))
    for m in RE_UPI.finditer(text):
        out.append((m.group(1), 'upi_ref', m.group(0)))
    for nm, et, sn in extract_places(text):
        if et == 'place':  # pincodes only from location addresses
            out.append((nm, et, sn))
    # dedupe
    seen, res = set(), []
    for nm, et, sn in out:
        k = (nm.lower(), et)
        if k in seen:
            continue
        seen.add(k)
        res.append((nm, et, sn))
    return res


def _nearest_location(conn, epoch):
    if epoch is None:
        return None
    best, best_d = None, None
    for lid, ts in conn.execute('SELECT id, ts_ist FROM location_history ORDER BY id DESC LIMIT 400'):
        e = _parse_ist(ts)
        if e is None:
            continue
        d = abs(e - epoch)
        if best_d is None or d < best_d:
            best, best_d = lid, d
    if best is not None and best_d is not None and best_d <= LOC_WINDOW_SEC:
        return best, best_d
    return None


def link_message(conn, rowid, preview, sender, conv, received_at_ist, received_epoch):
    """Link one chat_journal row. Returns (mentions_added, links_added)."""
    m_add = l_add = 0
    text = ' '.join(x for x in (conv, sender, preview) if x)
    for nm, et, sn in extract_entities(text):
        eid = get_or_create_entity(conn, nm, et)
        if add_mention(conn, eid, 'chat_journal', rowid, sn, received_at_ist):
            m_add += 1
    ep = received_epoch or _parse_ist(received_at_ist)
    loc = _nearest_location(conn, ep)
    if loc:
        lid, d = loc
        if add_link(conn, 'location_time', 'chat_journal', rowid, 'location_history', lid,
                    confidence=round(max(0.1, 1 - d / LOC_WINDOW_SEC), 2),
                    meta={'delta_sec': int(d)}):
            l_add += 1
    return m_add, l_add


def link_plan(conn, plan_id, title, event_time, details_json):
    m_add = l_add = 0
    text = ' '.join(x for x in (title, details_json or '') if x)
    for nm, et, sn in extract_entities(text):
        eid = get_or_create_entity(conn, nm, et)
        if add_mention(conn, eid, 'plans', plan_id, sn, event_time):
            m_add += 1
    ep = _parse_ist(event_time)
    loc = _nearest_location(conn, ep)
    if loc:
        lid, d = loc
        if add_link(conn, 'location_time', 'plans', plan_id, 'location_history', lid,
                    confidence=round(max(0.1, 1 - d / LOC_WINDOW_SEC), 2),
                    meta={'delta_sec': int(d)}):
            l_add += 1
    return m_add, l_add


def link_transaction(conn, tx_id, merchant, raw_snippet, timestamp):
    m_add = l_add = 0
    text = ' '.join(x for x in (merchant, raw_snippet) if x)
    for nm, et, sn in extract_entities(text):
        eid = get_or_create_entity(conn, nm, et)
        if add_mention(conn, eid, 'transactions', tx_id, sn, timestamp):
            m_add += 1
    ep = _parse_ist(timestamp)
    loc = _nearest_location(conn, ep)
    if loc:
        lid, d = loc
        if add_link(conn, 'location_time', 'transactions', tx_id, 'location_history', lid,
                    confidence=round(max(0.1, 1 - d / LOC_WINDOW_SEC), 2),
                    meta={'delta_sec': int(d)}):
            l_add += 1
    return m_add, l_add


def extract_places(address):
    """Extract place / pincode entities from a location address string."""
    out = []
    if not address:
        return out
    low = address.lower()
    spans = []
    for nm in sorted(PLACE_KNOWN, key=len, reverse=True):
        for m in re.finditer(r'(?<![A-Za-z])' + re.escape(nm.lower()) + r'(?![A-Za-z])', low):
            s0, e0 = m.span()
            if any(not (e0 <= a or s0 >= b) for a, b in spans):
                continue
            spans.append((s0, e0))
            out.append((nm, 'place', address[s0:e0]))
    for m in re.finditer(r'\b(\d{6})\b', address):
        out.append((m.group(1), 'pincode', m.group(0)))
    seen, res = set(), []
    for nm, et, sn in out:
        k = (nm.lower(), et)
        if k in seen:
            continue
        seen.add(k)
        res.append((nm, et, sn))
    return res


def link_location_places(conn):
    """Create place/pincode entities from location_history addresses and link
    them to every row that has a location_time link to that location."""
    m = l = 0
    for lid, ts, addr in conn.execute(
            'SELECT id, ts_ist, address FROM location_history WHERE address IS NOT NULL'):
        for nm, et, sn in extract_places(addr):
            eid = get_or_create_entity(conn, nm, et)
            if add_mention(conn, eid, 'location_history', lid, sn, ts):
                m += 1
            for st, sid in conn.execute(
                    "SELECT src_table, src_id FROM links WHERE link_type='location_time' "
                    "AND dst_table='location_history' AND dst_id=?", (str(lid),)).fetchall():
                if add_link(conn, 'place_visit', 'entities', eid, st, sid, 0.8,
                            {'location_id': lid, 'ts_ist': ts, 'place': nm}):
                    l += 1
    return m, l


def link_shared_entities(conn):
    """Create entity_shared links between rows of different tables sharing an entity."""
    added = 0
    rows = conn.execute(
        'SELECT entity_id, source_table, source_id FROM entity_mentions ORDER BY entity_id').fetchall()
    by_ent = {}
    for eid, st, sid in rows:
        by_ent.setdefault(eid, []).append((st, sid))
    for eid, items in by_ent.items():
        # group by table
        tables = {}
        for st, sid in items:
            tables.setdefault(st, []).append(sid)
        tlist = list(tables.keys())
        for i in range(len(tlist)):
            for j in range(i + 1, len(tlist)):
                a, b = tlist[i], tlist[j]
                for sa in tables[a][:20]:
                    for sb in tables[b][:20]:
                        if add_link(conn, 'entity_shared', a, sa, b, sb, 0.9, {'entity_id': eid}):
                            added += 1
    return added


def backfill(conn):
    """Link all existing rows (idempotent)."""
    ensure_schema(conn)
    m = l = 0
    for rowid, preview, sender, conv, ra, re_ in conn.execute(
            'SELECT rowid, message_preview, sender, conversation_title, received_at_ist, received_epoch '
            'FROM chat_journal ORDER BY rowid'):
        a, b = link_message(conn, rowid, preview, sender, conv, ra, re_)
        m += a; l += b
    for pid, title, et, dj in conn.execute('SELECT plan_id, title, event_time, details_json FROM plans'):
        a, b = link_plan(conn, pid, title, et, dj)
        m += a; l += b
    for tx, merch, raw, ts in conn.execute('SELECT tx_id, merchant, raw_snippet, timestamp FROM transactions'):
        a, b = link_transaction(conn, tx, merch, raw, ts)
        m += a; l += b
    sh = link_shared_entities(conn)
    pm, pl = link_location_places(conn)
    conn.commit()
    return {'mentions': m + pm, 'links': l + pl, 'shared': sh}


def link_new_rows(conn, after_rowid):
    """Incremental hook for agenda_listener: link chat_journal rows with rowid > after_rowid."""
    ensure_schema(conn)
    m = l = 0
    for rowid, preview, sender, conv, ra, re_ in conn.execute(
            'SELECT rowid, message_preview, sender, conversation_title, received_at_ist, received_epoch '
            'FROM chat_journal WHERE rowid > ? ORDER BY rowid', (after_rowid,)):
        a, b = link_message(conn, rowid, preview, sender, conv, ra, re_)
        m += a; l += b
    if m or l:
        link_shared_entities(conn)
    pm, pl = link_location_places(conn)
    conn.commit()
    return {'mentions': m + pm, 'links': l + pl}


def related_for(conn, table, sid):
    """Return related entities / locations / cross-table links for one row."""
    sid = str(sid)
    ents = [dict(r) for r in conn.execute(
        "SELECT e.name, e.entity_type, m.snippet FROM entity_mentions m JOIN entities e ON e.id=m.entity_id "
        "WHERE m.source_table=? AND m.source_id=?", (table, sid))]
    locs = [dict(r) for r in conn.execute(
        "SELECT l.dst_id AS location_id, l.confidence, l.meta_json, h.ts_ist, h.address "
        "FROM links l LEFT JOIN location_history h ON h.id=CAST(l.dst_id AS INTEGER) "
        "WHERE l.link_type='location_time' AND l.src_table=? AND l.src_id=?", (table, sid))]
    shared = [dict(r) for r in conn.execute(
        "SELECT link_type, src_table, src_id, dst_table, dst_id, confidence, meta_json FROM links "
        "WHERE (src_table=? AND src_id=?) OR (dst_table=? AND dst_id=?)", (table, sid, table, sid))]
    return {'entities': ents, 'locations': locs, 'links': shared}


def entity_timeline(conn, name):
    """All mentions of an entity name across tables, chronological."""
    return [dict(r) for r in conn.execute(
        "SELECT m.source_table, m.source_id, m.snippet, m.mentioned_at_ist FROM entity_mentions m "
        "JOIN entities e ON e.id=m.entity_id WHERE lower(e.name)=lower(?) ORDER BY m.mentioned_at_ist", (name,))]


def _cli():
    import sys
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    args = sys.argv[1:]
    if args and args[0] == '--related' and len(args) >= 3:
        print(json.dumps(related_for(c, args[1], args[2]), ensure_ascii=False, indent=1))
    elif args and args[0] == '--entity' and len(args) >= 2:
        for r in entity_timeline(c, args[1]):
            print(r['mentioned_at_ist'], '|', r['source_table'], r['source_id'], '|', (r['snippet'] or '')[:80])
    else:
        print('usage: entity_linker.py [--related TABLE ID | --entity NAME]')
    c.close()


if __name__ == '__main__':
    import sys
    if len(sys.argv) > 1:
        _cli()
        sys.exit(0)
    c = sqlite3.connect(DB, timeout=15)
    res = backfill(c)
    print('backfill:', res)
    for t in ('entities', 'entity_mentions', 'links'):
        print(t, c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0])
    print('--- links by type ---')
    for r in c.execute('SELECT link_type, COUNT(*) FROM links GROUP BY link_type'):
        print(r)
    print('--- top entities ---')
    for r in c.execute('SELECT e.name, e.entity_type, COUNT(*) c FROM entity_mentions m JOIN entities e ON e.id=m.entity_id GROUP BY e.id ORDER BY c DESC LIMIT 15'):
        print(r)
    c.close()
