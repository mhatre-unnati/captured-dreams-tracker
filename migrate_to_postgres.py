"""One-time copy of your old SQLite data (business.db) into PostgreSQL.
Run it once, after DATABASE_URL is set:  python migrate_to_postgres.py"""
import sqlite3
import sys
from pathlib import Path

import main  # connects using DATABASE_URL and creates the tables

if not main.PG:
    sys.exit("DATABASE_URL is not set. Put it in .env first.")
src_path = Path(__file__).parent / "business.db"
if not src_path.exists():
    sys.exit("No business.db found, nothing to copy.")
if main.query("SELECT 1 FROM entries LIMIT 1") or main.query("SELECT 1 FROM stock_items LIMIT 1"):
    sys.exit("The PostgreSQL tables already have data. Stopping so nothing is copied twice.")

src = sqlite3.connect(src_path)
src.row_factory = sqlite3.Row
n = 0
for r in src.execute("SELECT * FROM entries ORDER BY id"):
    main.execute("INSERT INTO entries (section, order_name, date, kind, amount, notes) VALUES (?,?,?,?,?,?)",
                 (r["section"], r["order_name"], r["date"], r["kind"], r["amount"], r["notes"] or ""))
    n += 1
print("entries copied:", n)
try:
    m = 0
    for r in src.execute("SELECT * FROM stock_items ORDER BY id"):
        d = dict(r)
        main.execute("INSERT INTO stock_items (name, qty, unit_cost, category, unit, selling_price, notes) VALUES (?,?,?,?,?,?,?)",
                     (d["name"], d["qty"], d["unit_cost"], d.get("category") or "Other",
                      d.get("unit") or "pcs", d.get("selling_price") or 0, d.get("notes") or ""))
        m += 1
    print("stock items copied:", m)
except sqlite3.OperationalError:
    print("no stock items in the old database")
