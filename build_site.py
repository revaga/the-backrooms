#!/usr/bin/env python3
"""
build_site.py — turn freerooms.db into the website's data file.

  python build_site.py            # writes site/data.js from freerooms.db

Run it after each new crawl. The website is site/index.html + site/data.js: open
index.html in a browser, or put the site folder on any static host.

It exports every term that isn't deprecated and hasn't ended yet (or, if all have
ended, the most recent one). The page picks the term running today, else the next
one to start.
"""
import argparse, datetime as dt, json, os, re, sqlite3, sys

DAY_BIT = {"M": 1, "Tu": 2, "W": 4, "Th": 8, "F": 16, "Sa": 32, "Su": 64}

# Not classrooms: sports facilities, placeholders, off-campus sites
SKIP = re.compile(r"Pool|Gym|Court|Tennis|OPERS|TBD|Silicon ?Valley|^Harbor", re.I)   # Harbor = sailing classes

# PISA's abbreviated building names -> names people actually say
NAMES = {
    "Soc Sci 1": "Social Sciences 1", "Soc Sci 2": "Social Sciences 2",
    "Hum & Soc Sci": "Humanities & Social Sciences", "Humanities 1": "Humanities 1",
    "Humn Lecture Hall": "Humanities Lecture Hall",
    "Thim Lecture": "Thimann Lecture", "Thimann Lab": "Thimann Labs",
    "PhysSciences": "Physical Sciences", "ISB": "Interdisciplinary Sciences (ISB)",
    "Earth&Marine": "Earth & Marine Sciences", "Nat Sci 2": "Natural Sciences 2",
    "N. Sci Annex": "Natural Sciences Annex", "Sci & Engr Library": "Science & Engineering Library",
    "J Baskin Engr": "Baskin Engineering", "J Bask Aud": "Baskin Auditorium",
    "Engineer 2": "Engineering 2",
    "Cowell Acad": "Cowell Academic", "Cowell Clrm": "Cowell Classroom",
    "Steven Acad": "Stevenson Academic", "Steven Event Ctr": "Stevenson Event Center",
    "Steven Lib": "Stevenson Library", "Crown Clrm": "Crown Classroom",
    "Merrill Acad": "Merrill Academic", "Porter Acad": "Porter Academic",
    "Porter Din": "Porter Dining", "Kresge Acad": "Kresge Academic",
    "Oakes Acad": "Oakes Academic", "R Carson Acad": "Rachel Carson Academic",
    "McHenry Clrm": "McHenry Classroom", "McHenry Lib": "McHenry Library",
    "Commun Bldg": "Communications", "BiomedSci": "Biomedical Sciences",
    "CoastBio": "Coastal Biology", "ClassroomUnit": "Classroom Unit",
    "Gamelan Stu": "Gamelan Studio", "Elena Baskin Arts": "Elena Baskin Visual Arts",
    "TA 2nd Stage": "Theater Arts Second Stage", "TA Exp Theater": "Theater Arts Experimental Theater",
}

# "I'm near" areas. Each entry: (area, buildings that live there, buildings that
# are close enough to count as nearby). A building's first home area is the one the
# page starts on when you search for it. Prefixes match PISA's short names.
# Sources: UCSC campus map, college pages (Nine/Lewis sit next to Social Sciences 1
# and 2), the paired college dining halls (Cowell/Stevenson, Crown/Merrill,
# Porter/Kresge, Rachel Carson/Oakes, Nine/Lewis), and Communications sitting
# next to Baskin Engineering and Engineering 2.
ARTS = ["Elena Baskin", "Digital Arts", "Music Center", "TA ", "Media Theater", "Gamelan"]
AREAS = [
    ("socsci",      ["Soc Sci"], []),
    ("nine",        [], ["Soc Sci"]),
    ("jrl",         [], ["Soc Sci"]),
    ("science",     ["Thim", "PhysSciences", "ISB", "Earth&Marine", "Nat Sci", "N. Sci", "Sci & Engr"],
                    ["ClassroomUnit", "BiomedSci", "Commun Bldg"]),
    ("engineering", ["J Baskin", "J Bask", "Engineer 2", "Commun Bldg", "BiomedSci"], []),
    ("central",     ["McHenry", "Humanities", "Humn", "Hum & Soc"], []),
    ("cowell",      ["Cowell", "ClassroomUnit"], ["Steven"]),
    ("stevenson",   ["Steven"], ["Cowell"]),
    ("crown",       ["Crown"], ["Merrill"]),
    ("merrill",     ["Merrill"], ["Crown"]),
    ("porter",      ["Porter"], ["Kresge"] + ARTS),
    ("kresge",      ["Kresge"], ["Porter"]),
    ("arts",        ARTS, ["Porter"]),
    ("oakes",       ["Oakes"], ["R Carson"]),
    ("carson",      ["R Carson"], ["Oakes"]),
    ("coastal",     ["CoastBio", "Ocean Health"], []),
]

ROOM_RE = re.compile(r"^(.*?)\s+((?:[A-Z]?\d{2,4}[A-Z]?))(\s.*)?$")


def split_room(name):
    m = ROOM_RE.match(name)
    if not m:
        return name, ""
    return m.group(1), (m.group(2) + (m.group(3) or "")).strip()


def display_name(short):
    if short in NAMES:
        return NAMES[short]
    if short.startswith("TA "):
        return "Theater Arts " + short[3:]
    return short


def areas_of(short):
    hit = lambda prefixes: any(short.startswith(p) for p in prefixes)
    home = [a for a, own, _ in AREAS if hit(own)]
    near = [a for a, own, close in AREAS if hit(close) and a not in home]
    return home + near


def course_label(course, nbr):
    if not course or course.strip() == "Class Detail":
        return f"Class #{nbr}"
    course = re.sub(r"\s+", " ", course)
    return re.sub(r"^(\S+ \S+) - \S+ ", r"\1 ", course)   # "CSE 101 - 01 Intro" -> "CSE 101 Intro"


def main():
    p = argparse.ArgumentParser(description="Build the website's data file from freerooms.db")
    p.add_argument("--db", default="freerooms.db")
    p.add_argument("--out", default=os.path.join("site", "data.js"))
    args = p.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    cols = [r[1] for r in con.execute("PRAGMA table_info(terms)")]
    dep = "t.deprecated" if "deprecated" in cols else "NULL"
    terms = con.execute(f"""
        SELECT t.term, COALESCE(t.name, 'Term ' || t.term), MIN(m.start_date), MAX(m.end_date)
        FROM terms t JOIN meetings m ON m.term = t.term
        WHERE t.complete = 1 AND {dep} IS NULL
        GROUP BY t.term ORDER BY MIN(m.start_date)""").fetchall()
    if not terms:
        sys.exit("No current terms in the database. Crawl one first: python freerooms.py crawl --term <code>")
    today = dt.date.today().isoformat()
    keep = [t for t in terms if t[3] and t[3] >= today] or [terms[-1]]

    out_terms = []
    for code, name, start, end in keep:
        rows = con.execute("""
            SELECT m.room, m.day, m.start_min, m.end_min, c.course, m.class_nbr
            FROM meetings m LEFT JOIN classes c ON c.term = m.term AND c.class_nbr = m.class_nbr
            WHERE m.term = ?""", (code,)).fetchall()
        buildings, courses, course_ix, grouped = {}, [], {}, {}
        for room, day, s, e, course, nbr in rows:
            if SKIP.search(room):
                continue
            short, num = split_room(room)
            b = buildings.setdefault(short, {"short": short, "name": display_name(short),
                                             "areas": areas_of(short), "rooms": []})
            if (num or room) not in b["rooms"]:
                b["rooms"].append(num or room)
            label = course_label(course, nbr)
            if label not in course_ix:
                course_ix[label] = len(courses)
                courses.append(label)
            key = (short, num or room, s, e, course_ix[label])
            grouped[key] = grouped.get(key, 0) | DAY_BIT.get(day, 0)

        blist = sorted(buildings.values(), key=lambda b: b["name"].lower())
        bix = {b["short"]: i for i, b in enumerate(blist)}
        for b in blist:
            b["rooms"].sort()
        meetings = sorted([bix[short], blist[bix[short]]["rooms"].index(num), days, s, e, c]
                          for (short, num, s, e, c), days in grouped.items())
        out_terms.append({"code": code, "name": name, "start": start, "end": end,
                          "buildings": blist, "courses": courses, "meetings": meetings})
        print(f"{name}: {len(blist)} buildings, "
              f"{sum(len(b['rooms']) for b in blist)} rooms, {len(meetings)} weekly meetings")

    data = {"built": dt.datetime.now().isoformat(timespec="minutes"), "terms": out_terms}
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write("// Built by build_site.py from freerooms.db. Re-run it after each crawl.\n")
        f.write("window.FREEROOMS = ")
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False)
        f.write(";\n")
    print(f"Wrote {args.out} ({os.path.getsize(args.out) // 1024} KB)")


if __name__ == "__main__":
    main()
