import csv
import io
import os
import sqlite3
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

BASE = Path(__file__).parent

# Read settings from a .env file next to this file (kept out of Git by .gitignore)
_env = BASE / ".env"
if _env.exists():
    for line in _env.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

DATABASE_URL = os.environ.get("DATABASE_URL")  # postgresql://user:password@host:5432/dbname
PG = bool(DATABASE_URL)
DB = BASE / "business.db"  # used only when DATABASE_URL is not set

if PG:
    import psycopg2
    import psycopg2.extras

app = FastAPI(title="Captured Dreams by Unnati")


def _conn():
    if PG:
        return psycopg2.connect(DATABASE_URL)
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def _sql(sql):
    return sql.replace("?", "%s") if PG else sql


def query(sql, args=()):
    con = _conn()
    try:
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) if PG else con.cursor()
        cur.execute(_sql(sql), args)
        return [dict(r) for r in cur.fetchall()]
    finally:
        con.close()


def execute(sql, args=(), returning=False):
    """Run a write. With returning=True gives the new row id, otherwise the rows changed."""
    con = _conn()
    try:
        cur = con.cursor()
        if returning and PG:
            cur.execute(_sql(sql) + " RETURNING id", args)
            out = cur.fetchone()[0]
        else:
            cur.execute(_sql(sql), args)
            out = cur.lastrowid if returning else cur.rowcount
        con.commit()
        return out
    finally:
        con.close()


ID = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
REAL = "DOUBLE PRECISION" if PG else "REAL"

execute(f"""CREATE TABLE IF NOT EXISTS entries (
    id {ID},
    section TEXT NOT NULL,
    order_name TEXT NOT NULL,
    date TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount {REAL} NOT NULL,
    notes TEXT DEFAULT ''
)""")
execute(f"""CREATE TABLE IF NOT EXISTS stock_items (
    id {ID},
    name TEXT NOT NULL,
    qty INTEGER NOT NULL DEFAULT 0,
    unit_cost {REAL} NOT NULL DEFAULT 0,
    notes TEXT DEFAULT ''
)""")
# Add newer stock columns to an older table without touching existing rows
for col, ddl in (("category", "TEXT DEFAULT 'Other'"),
                 ("unit", "TEXT DEFAULT 'pcs'"),
                 ("selling_price", f"{REAL} DEFAULT 0")):
    if PG:
        execute(f"ALTER TABLE stock_items ADD COLUMN IF NOT EXISTS {col} {ddl}")
    elif col not in {r["name"] for r in query("PRAGMA table_info(stock_items)")}:
        execute(f"ALTER TABLE stock_items ADD COLUMN {col} {ddl}")


class Entry(BaseModel):
    section: Literal["mehendi", "craft"]
    order_name: str = Field(min_length=1, max_length=120)
    date: str
    kind: Literal["income", "expense"]
    amount: float = Field(gt=0)
    notes: str = Field(default="", max_length=300)


class Material(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    qty: int = Field(ge=0)
    unit_cost: float = Field(default=0, ge=0)
    category: str = Field(default="Other", max_length=60)
    unit: str = Field(default="pcs", max_length=20)
    selling_price: float = Field(default=0, ge=0)
    notes: str = Field(default="", max_length=300)


def fetch(section, q, start, end):
    sql, args = "SELECT * FROM entries WHERE 1=1", []
    if section:
        sql += " AND section = ?"
        args.append(section)
    if q:
        sql += " AND (LOWER(order_name) LIKE ? OR LOWER(COALESCE(notes, '')) LIKE ?)"
        args += [f"%{q.lower()}%", f"%{q.lower()}%"]
    if start:
        sql += " AND date >= ?"
        args.append(start)
    if end:
        sql += " AND date <= ?"
        args.append(end)
    sql += " ORDER BY date DESC, id DESC"
    return query(sql, args)


@app.get("/")
def home():
    return FileResponse(BASE / "index.html")


@app.get("/api/entries")
def list_entries(section: Optional[str] = None, q: Optional[str] = None,
                 start: Optional[str] = None, end: Optional[str] = None):
    return fetch(section, q, start, end)


@app.post("/api/entries")
def add_entry(e: Entry):
    new_id = execute(
        "INSERT INTO entries (section, order_name, date, kind, amount, notes) VALUES (?,?,?,?,?,?)",
        (e.section, e.order_name.strip(), e.date, e.kind, e.amount, e.notes.strip()),
        returning=True,
    )
    return {"id": new_id}


@app.put("/api/entries/{entry_id}")
def update_entry(entry_id: int, e: Entry):
    n = execute(
        "UPDATE entries SET section=?, order_name=?, date=?, kind=?, amount=?, notes=? WHERE id=?",
        (e.section, e.order_name.strip(), e.date, e.kind, e.amount, e.notes.strip(), entry_id),
    )
    if n == 0:
        raise HTTPException(404, "Entry not found")
    return {"updated": entry_id}


@app.delete("/api/entries/{entry_id}")
def delete_entry(entry_id: int):
    if execute("DELETE FROM entries WHERE id = ?", (entry_id,)) == 0:
        raise HTTPException(404, "Entry not found")
    return {"deleted": entry_id}


@app.get("/api/export")
def export(section: Optional[str] = None, q: Optional[str] = None,
           start: Optional[str] = None, end: Optional[str] = None):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Section", "Order", "Date", "Type", "Amount", "Notes"])
    for r in fetch(section, q, start, end):
        w.writerow([r["section"], r["order_name"], r["date"], r["kind"], r["amount"], r["notes"]])
    return Response(
        "\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=captured_dreams_entries.csv"},
    )


@app.get("/api/summary")
def summary():
    out = {s: {"income": 0, "expense": 0} for s in ("mehendi", "craft")}
    for r in query("SELECT section, kind, SUM(amount) AS total FROM entries GROUP BY section, kind"):
        out[r["section"]][r["kind"]] = float(r["total"])
    return out


@app.get("/api/materials")
def list_materials():
    return query("SELECT * FROM stock_items ORDER BY LOWER(name)")


@app.post("/api/materials")
def add_material(m: Material):
    new_id = execute(
        "INSERT INTO stock_items (name, qty, unit_cost, category, unit, selling_price, notes) VALUES (?,?,?,?,?,?,?)",
        (m.name.strip(), m.qty, m.unit_cost, m.category.strip(), m.unit.strip(), m.selling_price, m.notes.strip()),
        returning=True,
    )
    return {"id": new_id}


@app.put("/api/materials/{mid}")
def update_material(mid: int, m: Material):
    n = execute(
        "UPDATE stock_items SET name=?, qty=?, unit_cost=?, category=?, unit=?, selling_price=?, notes=? WHERE id=?",
        (m.name.strip(), m.qty, m.unit_cost, m.category.strip(), m.unit.strip(), m.selling_price, m.notes.strip(), mid),
    )
    if n == 0:
        raise HTTPException(404, "Material not found")
    return {"updated": mid}


@app.delete("/api/materials/{mid}")
def delete_material(mid: int):
    if execute("DELETE FROM stock_items WHERE id = ?", (mid,)) == 0:
        raise HTTPException(404, "Material not found")
    return {"deleted": mid}
