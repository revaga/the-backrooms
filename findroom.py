#!/usr/bin/env python3
"""
findroom.py — which classrooms in a building are free? Reads freerooms.db (no internet).

  python findroom.py "social sciences 1"                 # right now
  python findroom.py "soc sci 2" --time 2pm              # today at 2pm
  python findroom.py baskin --day Tu --time 10:30am      # any Tuesday at 10:30
  python findroom.py "thimann" --at "2026-10-27 13:00"   # a specific date and time
  python findroom.py "humanities 1" --buffer 10          # want 10 min of slack around classes
  python findroom.py --buildings                         # list every building in the database
  python findroom.py                                     # asks you for a building

Building names can be typed in full or abbreviated: "social sciences 1", "soc sci 1",
"Baskin Engineering", "stevenson", "rachel carson", "earth and marine" all work.
"""
import argparse, datetime as dt, re, sqlite3, sys
from collections import defaultdict

DB_PATH = "freerooms.db"
PY_DAY = ["M", "Tu", "W", "Th", "F", "Sa", "Su"]
DAY_NAMES = {"M": "Monday", "Tu": "Tuesday", "W": "Wednesday", "Th": "Thursday",
             "F": "Friday", "Sa": "Saturday", "Su": "Sunday"}
DAY_ALIASES = {"mon": "M", "tue": "Tu", "tues": "Tu", "wed": "W", "thu": "Th", "thur": "Th",
               "thurs": "Th", "fri": "F", "sat": "Sa", "sun": "Su", "r": "Th", "t": "Tu"}
NOT_ROOMS = {"TBD In Person"}
# abbreviations in PISA's building names that the matcher can't guess on its own
ALIASES = {"ta": ["theater", "arts"], "isb": ["interdisciplinary", "sciences", "building"],
           "opers": ["opers", "recreation"], "mtr": ["meter"]}
# room number = last token that has a digit and looks like 001 / 1302 / B206 / 230B
ROOM_RE = re.compile(r"^(.*?)\s+((?:[A-Z]?\d{2,4}[A-Z]?))(\s.*)?$")


# ---------------------------------------------------------------- names
def split_room(name):
    """'Soc Sci 1 145' -> ('Soc Sci 1', '145');  'Harbor' -> ('Harbor', '')"""
    m = ROOM_RE.match(name)
    if not m:
        return name, ""
    return m.group(1), (m.group(2) + (m.group(3) or "")).strip()


def tokens(s):
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)          # PhysSciences -> Phys Sciences
    s = s.replace("&", " and ").lower()
    out = []
    for t in re.findall(r"[a-z]+|\d+", s):
        out.extend(ALIASES.get(t, [t]))
    return out


def is_subseq(short, long):
    it = iter(long)
    return all(c in it for c in short)


def tok_match(q, b):
    """Does query word q fit building word b? Digits must be equal; words may be abbreviated
    either way ('engr' ~ 'engineering', 'bask' ~ 'baskin') as long as the first letter agrees."""
    if q.isdigit() or b.isdigit():
        return q == b
    if q in ("and", "of", "the") or b in ("and",):
        return q == b
    if q[0] != b[0]:
        return False
    return b.startswith(q) or q.startswith(b) or is_subseq(b, q) or is_subseq(q, b)


def building_matches(query, building):
    """Every meaningful query word must match a building word, in order."""
    q = [t for t in tokens(query) if t not in ("and", "of", "the")]
    if not q:
        return False
    b = tokens(building)
    i, hits = 0, []
    for qt in q:
        while i < len(b) and not tok_match(qt, b[i]):
            i += 1
        if i == len(b):
            return False
        hits.append(b[i])
        i += 1
    # "nonsense" shouldn't match "N. Sci Annex" just because of the lone "N"
    if all(len(h) == 1 and not h.isdigit() for h in hits):
        return False
    # a building number in the name (Soc Sci *1*) must be asked for if the user gave one
    qnums = [t for t in q if t.isdigit()]
    bnums = [t for t in b if t.isdigit()]
    return not qnums or qnums == bnums


# ---------------------------------------------------------------- time
def parse_clock(s):
    s = s.strip().upper().replace(" ", "").replace(".", "")
    m = re.fullmatch(r"(\d{1,2})(?::?(\d{2}))?(AM|PM|A|P)?", s)
    if not m:
        sys.exit(f"Can't read time '{s}'. Try 14:00, 2pm or 10:30am.")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "")[:1]
    if ap == "P" and h != 12:
        h += 12
    if ap == "A" and h == 12:
        h = 0
    if not ap and 1 <= h <= 7:       # "3" almost certainly means 3pm on campus
        h += 12
    return h * 60 + mi


def parse_day(s):
    k = s.strip().lower()
    for code in PY_DAY:
        if k == code.lower() or DAY_NAMES[code].lower().startswith(k) and len(k) >= 3:
            return code
    if k in DAY_ALIASES:
        return DAY_ALIASES[k]
    sys.exit(f"Can't read day '{s}'. Use M, Tu, W, Th, F (or Monday, Tuesday...).")


def course_name(course, nbr):
    # crawls before the title fix stored the page heading "Class Detail" for every class
    if not course or course.strip() == "Class Detail":
        return f"class #{nbr}"
    return re.sub(r"\s+", " ", course)


def fmt(mins):
    h, m = divmod(mins, 60)
    return f"{(h - 1) % 12 + 1}:{m:02d}{'am' if h < 12 else 'pm'}"


def dur(mins):
    h, m = divmod(mins, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description="Find free classrooms in a building.")
    p.add_argument("building", nargs="*", help='e.g. "social sciences 1"')
    p.add_argument("--time", help="time of day, e.g. 2pm or 14:00 (default: now)")
    p.add_argument("--day", help="weekday, e.g. Tu or Tuesday (default: today)")
    p.add_argument("--at", help='exact date and time, e.g. "2026-10-27 13:00"')
    p.add_argument("--buffer", type=int, default=0, help="minutes of slack before/after classes")
    p.add_argument("--term", help="term code (default: the current or next term that isn't deprecated)")
    p.add_argument("--buildings", action="store_true", help="list all buildings and exit")
    p.add_argument("--db", default=DB_PATH)
    args = p.parse_args()

    try:
        con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        cols = [r[1] for r in con.execute("PRAGMA table_info(terms)")]
        dep = "t.deprecated" if "deprecated" in cols else "NULL"
        terms = con.execute(f"""
            SELECT t.term, COALESCE(t.name, 'term ' || t.term), MIN(m.start_date), MAX(m.end_date),
                   {dep}
            FROM terms t JOIN meetings m ON m.term = t.term
            WHERE t.complete = 1 GROUP BY t.term ORDER BY MAX(m.end_date) DESC""").fetchall()
    except sqlite3.Error:
        sys.exit(f"Can't read {args.db}. Run this from the freeroomsfinder folder, "
                 "after `python freerooms.py crawl --term <code>`.")
    if not terms:
        sys.exit(f"No finished crawl in {args.db} yet.")
    today = dt.date.today().isoformat()
    if args.term:
        pick = [x for x in terms if x[0] == args.term]
        if not pick:
            sys.exit(f"Term {args.term} isn't in {args.db}. Saved terms: {', '.join(x[0] for x in terms)}")
        if pick[0][4]:
            print(f"*** {pick[0][1]} is deprecated ({pick[0][4]}) — showing it because you asked.\n")
    else:
        # skip deprecated terms; prefer the one happening today, then the next one
        # to start, then the most recent
        live = [x for x in terms if not x[4]]
        if not live:
            sys.exit("Every term in the database is deprecated. Crawl the current quarter:\n"
                     "  python freerooms.py crawl --term <code>   (see `python freerooms.py terms`)")
        pick = ([x for x in live if x[2] and x[2] <= today <= x[3]]
                or sorted([x for x in live if x[2] and x[2] > today], key=lambda x: x[2])
                or live)
    term, term_name, term_start, term_end, _ = pick[0]

    rooms = [r[0] for r in con.execute(
        "SELECT DISTINCT room FROM meetings WHERE term=? ORDER BY room", (term,))
        if r[0] not in NOT_ROOMS]
    by_building = defaultdict(list)
    for r in rooms:
        by_building[split_room(r)[0]].append(r)

    if args.buildings:
        for b in sorted(by_building, key=str.lower):
            print(f"  {b:<28} {len(by_building[b])} room{'s' if len(by_building[b]) > 1 else ''}")
        return

    query = " ".join(args.building).strip()
    if not query:
        query = input("Which building? ").strip()
        if not query:
            return

    matched = [b for b in by_building if building_matches(query, b)]
    if not matched:   # retry without generic words like "building" / "hall"
        loose = re.sub(r"\b(building|bldg|hall|room)s?\b", " ", query, flags=re.I)
        matched = [b for b in by_building if building_matches(loose, b)]
    if not matched:
        print(f"No building matches '{query}'. Buildings in the database:\n")
        for b in sorted(by_building, key=str.lower):
            print(f"  {b}")
        sys.exit(1)

    # when is "now"?
    now = dt.datetime.now()
    if args.at:
        when = dt.datetime.fromisoformat(args.at)
        day, t, date = PY_DAY[when.weekday()], when.hour * 60 + when.minute, when.date().isoformat()
    else:
        day = parse_day(args.day) if args.day else PY_DAY[now.weekday()]
        t = parse_clock(args.time) if args.time else now.hour * 60 + now.minute
        date = now.date().isoformat() if not args.day else None   # a weekday = any week of the term

    b = args.buffer
    if date and term_start and not (term_start <= date <= term_end):
        if args.at:
            print(f"Note: {date} is outside {term_name} ({term_start} to {term_end}), "
                  "so every room shows free.\n")
        else:
            when_rel = "starts" if date < term_start else "ended"
            print(f"Note: no classes today — {term_name} {when_rel} "
                  f"{term_start if date < term_start else term_end}.\n"
                  f"      Showing a typical {DAY_NAMES[day]} of {term_name} instead.\n")
            date = None
    when_txt = f"{DAY_NAMES[day]} {fmt(t)}" + (f" ({date})" if date else f", {term_name}")

    for bld in sorted(matched, key=str.lower):
        free, busy = [], []
        for room in sorted(by_building[bld], key=lambda r: split_room(r)[1]):
            ms = con.execute("""
                SELECT m.start_min, m.end_min, c.course, m.class_nbr
                FROM meetings m LEFT JOIN classes c ON c.term=m.term AND c.class_nbr=m.class_nbr
                WHERE m.term=? AND m.room=? AND m.day=?
                  AND (? IS NULL OR m.start_date IS NULL OR ? BETWEEN m.start_date AND m.end_date)
                ORDER BY m.start_min""", (term, room, day, date, date)).fetchall()
            blocks = sorted((s - b, e + b, course_name(c, n), n) for s, e, c, n in ms)
            now_in = [x for x in blocks if x[0] <= t < x[1]]
            num = split_room(room)[1] or room
            if now_in:
                # free again once back-to-back classes are over
                end = max(x[1] for x in now_in)
                for s, e, _, _ in blocks:
                    if s <= end and e > end:
                        end = e
                course = now_in[0][2]
                busy.append((num, end, course))
            else:
                nxt = min((s for s, *_ in blocks if s > t), default=None)
                free.append((num, nxt))

        print(f"{bld} — {when_txt}: {len(free)} of {len(free) + len(busy)} rooms free")
        print("-" * 60)
        # longest-free first
        for num, nxt in sorted(free, key=lambda x: (x[1] is not None, -(x[1] or 0))):
            if nxt is None:
                print(f"  FREE  {num:<16} no more classes today")
            else:
                print(f"  FREE  {num:<16} until {fmt(nxt):<8} ({dur(nxt - t)})")
        for num, end, course in sorted(busy, key=lambda x: x[1]):
            print(f"  busy  {num:<16} until {fmt(end):<8} {course[:34]}")
        print()

    if len(matched) > 1:
        print(f"('{query}' matched {len(matched)} buildings — be more specific to narrow it down.)")
    print("Rooms only appear if a class meets there this term; free = no class scheduled, "
          "not a guarantee it's unlocked.")


if __name__ == "__main__":
    main()
