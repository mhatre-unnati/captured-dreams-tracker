import csv
import io
import sqlite3
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

BASE = Path(__file__).parent
DB = BASE / "business.db"
app = FastAPI(title="Captured Dreams by Unnati")


def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


with db() as con:
    con.execute(
        """CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section TEXT NOT NULL,
            order_name TEXT NOT NULL,
            date TEXT NOT NULL,
            kind TEXT NOT NULL,
            amount REAL NOT NULL,
            notes TEXT DEFAULT ''
        )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS stock_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 0,
            unit_cost REAL NOT NULL DEFAULT 0,
            notes TEXT DEFAULT ''
        )"""
    )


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
    notes: str = Field(default="", max_length=300)


def fetch(section, q, start, end):
    sql, args = "SELECT * FROM entries WHERE 1=1", []
    if section:
        sql += " AND section = ?"
        args.append(section)
    if q:
        sql += " AND (order_name LIKE ? OR notes LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    if start:
        sql += " AND date >= ?"
        args.append(start)
    if end:
        sql += " AND date <= ?"
        args.append(end)
    sql += " ORDER BY date DESC, id DESC"
    with db() as con:
        return [dict(r) for r in con.execute(sql, args)]


@app.get("/")
def home():
    return FileResponse(BASE / "index.html")


@app.get("/api/entries")
def list_entries(section: Optional[str] = None, q: Optional[str] = None,
                 start: Optional[str] = None, end: Optional[str] = None):
    return fetch(section, q, start, end)


@app.post("/api/entries")
def add_entry(e: Entry):
    with db() as con:
        cur = con.execute(
            "INSERT INTO entries (section, order_name, date, kind, amount, notes) VALUES (?,?,?,?,?,?)",
            (e.section, e.order_name.strip(), e.date, e.kind, e.amount, e.notes.strip()),
        )
        return {"id": cur.lastrowid}


@app.put("/api/entries/{entry_id}")
def update_entry(entry_id: int, e: Entry):
    with db() as con:
        cur = con.execute(
            "UPDATE entries SET section=?, order_name=?, date=?, kind=?, amount=?, notes=? WHERE id=?",
            (e.section, e.order_name.strip(), e.date, e.kind, e.amount, e.notes.strip(), entry_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Entry not found")
    return {"updated": entry_id}


@app.delete("/api/entries/{entry_id}")
def delete_entry(entry_id: int):
    with db() as con:
        cur = con.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        if cur.rowcount == 0:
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
    with db() as con:
        for r in con.execute(
            "SELECT section, kind, SUM(amount) AS total FROM entries GROUP BY section, kind"
        ):
            out[r["section"]][r["kind"]] = r["total"]
    return out


@app.get("/api/materials")
def list_materials():
    with db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM stock_items ORDER BY name COLLATE NOCASE")]


@app.post("/api/materials")
def add_material(m: Material):
    with db() as con:
        cur = con.execute(
            "INSERT INTO stock_items (name, qty, unit_cost, notes) VALUES (?,?,?,?)",
            (m.name.strip(), m.qty, m.unit_cost, m.notes.strip()),
        )
        return {"id": cur.lastrowid}


@app.put("/api/materials/{mid}")
def update_material(mid: int, m: Material):
    with db() as con:
        cur = con.execute(
            "UPDATE stock_items SET name=?, qty=?, unit_cost=?, notes=? WHERE id=?",
            (m.name.strip(), m.qty, m.unit_cost, m.notes.strip(), mid),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Material not found")
    return {"updated": mid}


@app.delete("/api/materials/{mid}")
def delete_material(mid: int):
    with db() as con:
        cur = con.execute("DELETE FROM stock_items WHERE id = ?", (mid,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Material not found")
    return {"deleted": mid}

