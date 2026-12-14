#!/usr/bin/env python3
"""
freerooms.py — find unoccupied UCSC classrooms at a given time.

Crawl a term ONCE into a local SQLite database, then query it as often as you like
without touching pisa.ucsc.edu again.

  python freerooms.py terms                          # list term codes
  python freerooms.py crawl --term 2270              # one-time download into freerooms.db
  python freerooms.py query --term 2270              # free rooms right now
  python freerooms.py query --term 2270 --at "2026-10-22 14:00"
  python freerooms.py query --term 2270 --day Tu --time 2pm --building Baskin
  python freerooms.py room  --term 2270 "Thimann Lab 003"   # a room's weekly schedule
  python freerooms.py stats                          # what's in the database

The crawl is resumable: if it stops partway, run it again and it picks up where it
left off. `crawl --refresh` wipes that term and downloads it again.

Requires: pip install requests beautifulsoup4
"""
import argparse, base64, datetime as dt, re, sqlite3, sys, time
from urllib.parse import urljoin, urlparse, parse_qs, unquote

BASE = "https://pisa.ucsc.edu/cs9/prd/sr9_2013/index.php"
DB_PATH = "freerooms.db"
DELAY = 1.0  # seconds between requests — be polite
PAGE_SIZE = 100

DAY_TOKENS = re.compile(r"Tu|Th|Sa|Su|M|W|F")
DAYS_RE = r"(?:Tu|Th|Sa|Su|M|W|F)+"
TIME_RE = r"\d{1,2}:\d{2}\s*[AP]M"
MEETING_RE = re.compile(rf"\b({DAYS_RE})\s+({TIME_RE})\s*-\s*({TIME_RE})")
DATES_RE = re.compile(r"(\d{2}/\d{2}/\d{2,4})\s*-\s*(\d{2}/\d{2}/\d{2,4})")
NOT_A_ROOM = re.compile(r"online|remote|asynch|synch|tba|n/a|^\s*$|cancel|zoom|off campus|field",
                        re.I)
PY_DAY = {0: "M", 1: "Tu", 2: "W", 3: "Th", 4: "F", 5: "Sa", 6: "Su"}
DAY_ORDER = ["M", "Tu", "W", "Th", "F", "Sa", "Su"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS terms (
    term        TEXT PRIMARY KEY,
    name        TEXT,
    complete    INTEGER DEFAULT 0,   -- 1 once every class page has been read
    crawled_at  TEXT
);
CREATE TABLE IF NOT EXISTS classes (
    term        TEXT,
    class_nbr   TEXT,
    course      TEXT,
    url         TEXT,
    fetched     INTEGER DEFAULT 0,   -- 1 once its detail page has been parsed
    PRIMARY KEY (term, class_nbr)
);
-- one row per room, per weekday, per meeting
CREATE TABLE IF NOT EXISTS meetings (
    term        TEXT,
    class_nbr   TEXT,
    label       TEXT,                -- 'class' for the lecture, else e.g. '#30123 DI 01A'
    room        TEXT,
    day         TEXT,                -- M Tu W Th F Sa Su
    start_min   INTEGER,             -- minutes after midnight
    end_min     INTEGER,
    start_date  TEXT,                -- ISO date, may be NULL
    end_date    TEXT
);
CREATE INDEX IF NOT EXISTS meetings_lookup ON meetings (term, day, start_min, end_min);
CREATE INDEX IF NOT EXISTS meetings_room   ON meetings (term, room);
"""


def db():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    # older databases: add the per-term "deprecated" note (NULL = current)
    if "deprecated" not in [r[1] for r in con.execute("PRAGMA table_info(terms)")]:
        con.execute("ALTER TABLE terms ADD COLUMN deprecated TEXT")
    return con


# ---------------------------------------------------------------- fetching
_session = None


def fetch(method, url, data=None):
    global _session
    import requests
    if _session is None:
        _session = requests.Session()
        _session.headers["User-Agent"] = "freerooms (personal empty-classroom finder)"
    time.sleep(DELAY)
    for attempt in range(3):
        try:
            r = _session.request(method, url, data=data, timeout=30)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            short = type(e).__name__
            if isinstance(e, requests.HTTPError):
                short = f"HTTP {e.response.status_code}"
            if attempt == 2:
                sys.exit(f"\nCouldn't reach {url} ({short}).\n"
                         "Check that the page opens in your browser, then run the same command "
                         "again — the crawl resumes where it stopped.")
            print(f"  {short}, retrying...", file=sys.stderr)
            time.sleep(5 * (attempt + 1))


def search_form(term, rec_start=0, action="results"):
    return {
        "action": action,
        "binds[:term]": term,
        "binds[:reg_status]": "all",   # include full/closed classes — they still occupy rooms
        "binds[:subject]": "", "binds[:catalog_nbr_op]": "=", "binds[:catalog_nbr]": "",
        "binds[:title]": "", "binds[:instr_name_op]": "=", "binds[:instructor]": "",
        "binds[:ge]": "", "binds[:crse_units_op]": "=", "binds[:crse_units_from]": "",
        "binds[:crse_units_to]": "", "binds[:crse_units_exact]": "", "binds[:days]": "",
        "binds[:times]": "", "binds[:acad_career]": "",
        "binds[:asynch]": "A", "binds[:hybrid]": "H", "binds[:synch]": "S", "binds[:person]": "P",
        "rec_start": str(rec_start), "rec_dur": str(PAGE_SIZE),
    }


def detail_links(html):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out = {}
    for a in soup.find_all("a", href=True):
        if "action=detail" in a["href"] and "class_data" in a["href"]:
            url = urljoin(BASE, a["href"])
            out[class_nbr_from_url(url) or url] = (url, a.get_text(" ", strip=True))
    return out


def class_nbr_from_url(url):
    """class_data is base64 of a PHP-serialized array holding :STRM and :CLASS_NBR."""
    try:
        raw = parse_qs(urlparse(url).query)["class_data"][0]
        while "%" in raw:                      # some links encode the "=" twice (%253D)
            raw = unquote(raw)
        decoded = base64.b64decode(raw + "==").decode("utf-8", "ignore")
        m = re.search(r'CLASS_NBR";s:\d+:"(\d+)"', decoded)
        return m.group(1) if m else None
    except Exception:
        return None


# ---------------------------------------------------------------- parsing
def to_minutes(t):
    t = t.replace(" ", "").upper()
    h, m = map(int, t[:-2].split(":"))
    if t.endswith("PM") and h != 12:
        h += 12
    if t.endswith("AM") and h == 12:
        h = 0
    return h * 60 + m


def parse_date(s):
    for f in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return dt.datetime.strptime(s, f).date().isoformat()
        except ValueError:
            pass
    return None


def clean_room(s):
    s = re.sub(r"^\s*Room:\s*", "", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip(" ,;")


def make_meeting(label, room, m, dates):
    return {
        "label": label,
        "room": clean_room(room),
        "days": DAY_TOKENS.findall(m.group(1)),
        "start": to_minutes(m.group(2)),
        "end": to_minutes(m.group(3)),
        "start_date": parse_date(dates.group(1)) if dates else None,
        "end_date": parse_date(dates.group(2)) if dates else None,
    }


def parse_detail(html):
    """Return (course title, list of in-person meetings) from a class detail page."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    title_el = soup.find("h2")   # h1 is just "Class Detail"; h2 is "POLI 103 - 01  Feminist ..."
    title = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)) if title_el else None
    meetings = []

    # 1) "Meeting Information" table: Days & Times | Room | Instructor | Meeting Dates
    for table in soup.find_all("table"):
        headers = [th.get_text(" ", strip=True).lower() for th in table.find_all("th")]
        if not any("room" in h for h in headers):
            continue
        idx = {k: next((i for i, h in enumerate(headers) if k in h), None)
               for k in ("day", "room", "date")}
        for tr in table.find_all("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if not cells or idx["room"] is None or idx["room"] >= len(cells):
                continue
            dtxt = cells[idx["day"]] if idx["day"] is not None and idx["day"] < len(cells) else " ".join(cells)
            m = MEETING_RE.search(dtxt)
            if not m:
                continue
            dates = (DATES_RE.search(cells[idx["date"]])
                     if idx["date"] is not None and idx["date"] < len(cells) else None)
            meetings.append(make_meeting("class", cells[idx["room"]], m, dates))

    # 2) Discussion sections / labs — text blocks containing "Room:"
    for el in soup.find_all(string=re.compile(r"Room:", re.I)):
        # walk up until the block also holds the days/times, but stop before it
        # swallows a neighbouring section (more than one "Room:")
        block, text, m = el.parent, "", None
        while block is not None and block.name not in ("body", "html", "[document]"):
            text = block.get_text(" ", strip=True)
            if len(re.findall(r"Room:", text, re.I)) > 1:
                break
            m = MEETING_RE.search(text)
            if m:
                break
            block = block.parent
        room = re.search(r"Room:\s*(.+?)(?:\s+(?:Instructor|Enrl|Wait|Status|Enrolled)\b|$)", text, re.I)
        if m and room:
            label = re.search(r"#?\d{5}\s+\w{2,4}\s+\w+", text)
            meetings.append(make_meeting(label.group(0) if label else "section",
                                         room.group(1), m, DATES_RE.search(text)))

    # sections usually list no dates of their own — they run when the lecture does
    lec = next((m for m in meetings if m["label"] == "class" and m["start_date"]), None)
    if lec:
        for mt in meetings:
            if not mt["start_date"]:
                mt["start_date"], mt["end_date"] = lec["start_date"], lec["end_date"]

    seen, out = set(), []
    for mt in meetings:
        k = (mt["room"], tuple(mt["days"]), mt["start"], mt["end"], mt["start_date"])
        if mt["room"] and not NOT_A_ROOM.search(mt["room"]) and k not in seen:
            seen.add(k)
            out.append(mt)
    return title, out


# ---------------------------------------------------------------- commands
def cmd_terms(_):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(fetch("GET", BASE), "html.parser")
    sel = soup.find("select", attrs={"name": "binds[:term]"})
    if not sel:
        sys.exit("Couldn't find the term dropdown — the page layout may have changed.")
    for opt in sel.find_all("option"):
        print(f"{opt.get('value')}\t{opt.get_text(strip=True)}")


def cmd_crawl(args):
    global DELAY
    DELAY = args.delay
    con = db()
    t = args.term

    if args.refresh:
        for tbl in ("meetings", "classes", "terms"):
            con.execute(f"DELETE FROM {tbl} WHERE term=?", (t,))
        con.commit()

    row = con.execute("SELECT complete FROM terms WHERE term=?", (t,)).fetchone()
    if row and row[0]:
        sys.exit(f"Term {t} is already in {DB_PATH}. Use --refresh to download it again.")
    con.execute("INSERT OR IGNORE INTO terms (term) VALUES (?)", (t,))

    # Step 1: list every class in the term (skipped if we already have the list)
    have = con.execute("SELECT COUNT(*) FROM classes WHERE term=?", (t,)).fetchone()[0]
    if not have:
        links, rec_start = {}, 0
        html = fetch("POST", BASE, search_form(t))
        if args.debug:
            open("debug_results.html", "w", encoding="utf-8").write(html)
        while True:
            page = detail_links(html)
            new = {k: v for k, v in page.items() if k not in links}
            print(f"search results from {rec_start}: {len(new)} new classes")
            if not new:
                break
            links.update(new)
            rec_start += PAGE_SIZE
            html = fetch("POST", BASE, search_form(t, rec_start, action="next"))
        if not links:
            sys.exit("No classes found. Re-run with --debug and inspect debug_results.html.")
        con.executemany("INSERT OR IGNORE INTO classes (term, class_nbr, course, url) VALUES (?,?,?,?)",
                        [(t, nbr, name, url) for nbr, (url, name) in links.items()])
        con.commit()

    # Step 2: read each class page not yet fetched (resumable)
    todo = con.execute("SELECT class_nbr, url FROM classes WHERE term=? AND fetched=0 ORDER BY class_nbr",
                       (t,)).fetchall()
    total = con.execute("SELECT COUNT(*) FROM classes WHERE term=?", (t,)).fetchone()[0]
    print(f"{total} classes in term {t}; {len(todo)} pages left to read")
    for i, (nbr, url) in enumerate(todo, 1):
        html = fetch("GET", url)
        if args.debug and i == 1:
            open("debug_detail.html", "w", encoding="utf-8").write(html)
        title, found = parse_detail(html)
        tname = re.search(r"\b(\d{4} (?:Fall|Winter|Spring|Summer)[A-Za-z ]*Quarter|\d{4} Summer[A-Za-z ]*)", html)
        if tname:
            con.execute("UPDATE terms SET name=? WHERE term=? AND name IS NULL", (tname.group(1).strip(), t))
        con.execute("DELETE FROM meetings WHERE term=? AND class_nbr=?", (t, nbr))
        con.executemany(
            "INSERT INTO meetings VALUES (?,?,?,?,?,?,?,?,?)",
            [(t, nbr, m["label"], m["room"], d, m["start"], m["end"], m["start_date"], m["end_date"])
             for m in found for d in m["days"]])
        con.execute("UPDATE classes SET fetched=1, course=COALESCE(?, course) WHERE term=? AND class_nbr=?",
                    (title, t, nbr))
        con.commit()   # commit per class so an interrupted crawl loses nothing
        if i % 50 == 0 or i == len(todo):
            print(f"  {i}/{len(todo)} pages read")

    con.execute("UPDATE terms SET complete=1, crawled_at=? WHERE term=?",
                (dt.datetime.now().isoformat(timespec="seconds"), t))
    con.commit()
    n_rooms, n_rows = con.execute(
        "SELECT COUNT(DISTINCT room), COUNT(*) FROM meetings WHERE term=?", (t,)).fetchone()
    print(f"\nDone: {n_rows} weekly room bookings across {n_rooms} rooms saved to {DB_PATH}")


def parse_clock(s):
    s = s.strip().upper().replace(" ", "")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(AM|PM)?", s)
    if not m:
        sys.exit(f"Can't read time '{s}'. Try 14:00 or 2pm.")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "PM" and h != 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    return h * 60 + mi


def fmt(mins):
    h, m = divmod(mins, 60)
    return f"{(h - 1) % 12 + 1}:{m:02d}{'am' if h < 12 else 'pm'}"


def require_term(con, term):
    row = con.execute("SELECT complete, deprecated FROM terms WHERE term=?", (term,)).fetchone()
    if not row:
        sys.exit(f"Term {term} isn't in {DB_PATH} yet — run: python freerooms.py crawl --term {term}")
    if row[1]:
        print(f"(note: term {term} is deprecated — {row[1]})\n")
    if not row[0]:
        print(f"(note: the crawl for {term} didn't finish — results may be incomplete)\n")


def cmd_query(args):
    con = db()
    require_term(con, args.term)

    if args.day or args.time:
        now = dt.datetime.now()
        day = args.day or PY_DAY[now.weekday()]
        t = parse_clock(args.time) if args.time else now.hour * 60 + now.minute
        date = None   # weekday query: ignore the quarter's start/end dates
    else:
        when = dt.datetime.fromisoformat(args.at) if args.at else dt.datetime.now()
        day, t, date = PY_DAY[when.weekday()], when.hour * 60 + when.minute, when.date().isoformat()

    b = args.buffer
    # meetings in session on this weekday (and date, if one was given)
    active = """FROM meetings WHERE term=:term AND day=:day
                AND (:date IS NULL OR start_date IS NULL OR :date BETWEEN start_date AND end_date)"""
    p = {"term": args.term, "day": day, "date": date, "t": t, "b": b,
         "bld": f"%{args.building}%" if args.building else "%"}

    busy = con.execute(f"""
        SELECT m.room, COALESCE(c.course, m.class_nbr), m.start_min, m.end_min
        FROM (SELECT * {active}) m
        LEFT JOIN classes c ON c.term=m.term AND c.class_nbr=m.class_nbr
        WHERE m.start_min - :b <= :t AND :t < m.end_min + :b AND m.room LIKE :bld
        GROUP BY m.room ORDER BY m.room""", p).fetchall()

    free = con.execute(f"""
        SELECT r.room,
               (SELECT MIN(start_min) {active} AND room=r.room AND start_min > :t) AS next_start
        FROM (SELECT DISTINCT room FROM meetings WHERE term=:term AND room LIKE :bld) r
        WHERE r.room NOT IN (SELECT room {active}
                             AND start_min - :b <= :t AND :t < end_min + :b)
        ORDER BY next_start IS NOT NULL, next_start DESC, r.room""", p).fetchall()

    print(f"{day} {fmt(t)}{' on ' + date if date else ''}: {len(free)} free, {len(busy)} in use\n")
    for room, nxt in free:
        until = f"free until {fmt(nxt - b)}" if nxt else "free for the rest of the day"
        print(f"  {room:<40} {until}")
    if args.show_busy:
        print("\nIn use:")
        for room, course, s, e in busy:
            print(f"  {room:<40} {course[:40]} ({fmt(s)}-{fmt(e)})")


def cmd_room(args):
    con = db()
    require_term(con, args.term)
    rows = con.execute("""
        SELECT m.day, m.start_min, m.end_min, COALESCE(c.course, m.class_nbr), m.label
        FROM meetings m LEFT JOIN classes c ON c.term=m.term AND c.class_nbr=m.class_nbr
        WHERE m.term=? AND m.room LIKE ?""", (args.term, f"%{args.room}%")).fetchall()
    if not rows:
        sys.exit(f"No room matching '{args.room}'.")
    rows.sort(key=lambda r: (DAY_ORDER.index(r[0]), r[1]))
    cur = None
    for d, s, e, course, label in rows:
        if d != cur:
            print(f"\n{d}")
            cur = d
        extra = "" if label == "class" else f"  [{label}]"
        print(f"  {fmt(s):>7}-{fmt(e):<7} {course}{extra}")


def cmd_deprecate(args):
    con = db()
    if not con.execute("SELECT 1 FROM terms WHERE term=?", (args.term,)).fetchone():
        sys.exit(f"Term {args.term} isn't in {DB_PATH}.")
    note = None if args.undo else (" ".join(args.reason) or "old quarter")
    con.execute("UPDATE terms SET deprecated=? WHERE term=?", (note, args.term))
    con.commit()
    print(f"Term {args.term} is {'current again' if args.undo else 'deprecated: ' + note}")


def cmd_stats(_):
    con = db()
    rows = con.execute("""
        SELECT t.term, COALESCE(t.name, ''), t.deprecated, t.complete, t.crawled_at,
               (SELECT COUNT(*) FROM classes c WHERE c.term=t.term),
               (SELECT COUNT(DISTINCT room) FROM meetings m WHERE m.term=t.term)
        FROM terms t ORDER BY t.term""").fetchall()
    if not rows:
        print(f"{DB_PATH} is empty — run a crawl first.")
    for term, name, dep, done, at, n_cls, n_rooms in rows:
        state = f"crawled {at}" if done else "incomplete — re-run crawl to finish"
        flag = f"  [DEPRECATED: {dep}]" if dep else ""
        print(f"term {term} {name}: {n_cls} classes, {n_rooms} rooms ({state}){flag}")


def main():
    global DB_PATH
    p = argparse.ArgumentParser(description="Find empty UCSC classrooms.")
    p.add_argument("--db", default=DB_PATH, help="database file (default: freerooms.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("terms", help="list term codes from the site").set_defaults(fn=cmd_terms)
    sub.add_parser("stats", help="show what's in the database").set_defaults(fn=cmd_stats)

    d = sub.add_parser("deprecate", help="mark a term as old so findroom skips it")
    d.add_argument("--term", required=True)
    d.add_argument("--undo", action="store_true", help="make the term current again")
    d.add_argument("reason", nargs="*", help="optional note, e.g. 'replaced by winter 2027'")
    d.set_defaults(fn=cmd_deprecate)

    c = sub.add_parser("crawl", help="download a term into the database (once)")
    c.add_argument("--term", required=True)
    c.add_argument("--delay", type=float, default=DELAY, help="seconds between requests")
    c.add_argument("--refresh", action="store_true", help="delete this term and download it again")
    c.add_argument("--debug", action="store_true", help="save sample pages for inspection")
    c.set_defaults(fn=cmd_crawl)

    q = sub.add_parser("query", help="list free rooms")
    q.add_argument("--term", required=True)
    q.add_argument("--at", help='date and time, e.g. "2026-10-22 14:00" (default: now)')
    q.add_argument("--day", help="weekday instead of a date: M Tu W Th F Sa Su")
    q.add_argument("--time", help="time with --day, e.g. 14:00 or 2pm")
    q.add_argument("--building", help="filter rooms by name, e.g. Baskin")
    q.add_argument("--buffer", type=int, default=0, help="minutes of padding around classes")
    q.add_argument("--show-busy", action="store_true")
    q.set_defaults(fn=cmd_query)

    r = sub.add_parser("room", help="show one room's weekly schedule")
    r.add_argument("--term", required=True)
    r.add_argument("room")
    r.set_defaults(fn=cmd_room)

    args = p.parse_args()
    DB_PATH = args.db
    args.fn(args)


if __name__ == "__main__":
    main()
