#!/usr/bin/env python3
"""
readdb.py — peek inside freerooms.db (opened read-only).

  python readdb.py                                   # tables, row counts, terms
  python readdb.py meetings                          # first 20 rows of a table
  python readdb.py meetings --limit 0                # every row
  python readdb.py meetings --where "room LIKE '%Baskin%' AND day = 'Tu'"
  python readdb.py --sql "SELECT room, COUNT(*) FROM meetings GROUP BY room ORDER BY 2 DESC"
"""
import argparse, sqlite3, sys

DB_PATH = "freerooms.db"
TIME_COLS = {"start_min", "end_min"}  # minutes after midnight -> HH:MM


def fmt(col, val):
    if val is None:
        return ""
    if col in TIME_COLS and isinstance(val, int):
        return f"{val // 60:02d}:{val % 60:02d}"
    return str(val)


def show(cur):
    cols = [d[0] for d in cur.description]
    rows = [[fmt(c, v) for c, v in zip(cols, r)] for r in cur.fetchall()]
    widths = [max([len(c)] + [len(r[i]) for r in rows]) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))
    print(f"({len(rows)} row{'s' if len(rows) != 1 else ''})")


def summary(con):
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    for t in tables:
        n = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
        print(f"{t:<10} {n:>7} rows   {', '.join(cols)}")
    if "terms" in tables:
        print()
        show(con.execute("SELECT * FROM terms ORDER BY term"))


def main():
    p = argparse.ArgumentParser(description="Read freerooms.db")
    p.add_argument("table", nargs="?", help="table to print (omit for a summary)")
    p.add_argument("--where", help="SQL condition to filter rows")
    p.add_argument("--limit", type=int, default=20, help="max rows, 0 for all (default: 20)")
    p.add_argument("--sql", help="run an arbitrary SELECT instead")
    p.add_argument("--db", default=DB_PATH, help="database file (default: freerooms.db)")
    args = p.parse_args()

    try:
        con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    except sqlite3.OperationalError as e:
        sys.exit(f"can't open {args.db}: {e}")

    try:
        if args.sql:
            show(con.execute(args.sql))
        elif args.table:
            q = f'SELECT * FROM "{args.table}"'
            if args.where:
                q += f" WHERE {args.where}"
            if args.limit:
                q += f" LIMIT {args.limit}"
            show(con.execute(q))
        else:
            summary(con)
    except sqlite3.Error as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
