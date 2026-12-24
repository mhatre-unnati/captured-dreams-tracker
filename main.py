import csv
import io
import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
import sqlite3
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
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

app = FastAPI(title="Captured Dreams by Unnati", docs_url=None, redoc_url=None, openapi_url=None)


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


# ---------- Users, sessions and orders ----------
for ddl in (
    f"CREATE TABLE IF NOT EXISTS users (id {ID}, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', full_name TEXT NOT NULL DEFAULT '', phone TEXT DEFAULT '', created_at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires TEXT NOT NULL)",
    f"CREATE TABLE IF NOT EXISTS orders (id {ID}, user_id INTEGER NOT NULL, section TEXT NOT NULL, item TEXT NOT NULL, qty INTEGER NOT NULL DEFAULT 1, needed_on TEXT NOT NULL, location TEXT DEFAULT '', notes TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'New', created_at TEXT NOT NULL)",
):
    execute(ddl)

execute(f"CREATE TABLE IF NOT EXISTS resets (id {ID}, user_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'Requested', token_hash TEXT DEFAULT '', expires TEXT DEFAULT '', created_at TEXT NOT NULL)")

# Add the WhatsApp and reply columns to an existing orders table without touching old rows
for col in ("whatsapp", "admin_reply", "replied_at"):
    if PG:
        execute(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {col} TEXT DEFAULT ''")
    elif col not in {r["name"] for r in query("PRAGMA table_info(orders)")}:
        execute(f"ALTER TABLE orders ADD COLUMN {col} TEXT DEFAULT ''")

# Price and payment for each order, and a link from an income entry back to its order
for tbl, col, ddl in (("orders", "amount", f"{REAL} DEFAULT 0"),
                      ("orders", "payment_status", "TEXT DEFAULT 'Pending'"),
                      ("orders", "paid_on", "TEXT DEFAULT ''"),
                      ("entries", "order_id", "INTEGER")):
    if PG:
        execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {ddl}")
    elif col not in {r["name"] for r in query(f"PRAGMA table_info({tbl})")}:
        execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")

if PG:  # Supabase also exposes public tables over its own web API. With row security on and no policies, only this server can read them.
    for t in ("entries", "stock_items", "users", "sessions", "orders", "resets"):
        execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")

COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"  # set to 1 once the site runs on HTTPS
SESSION_HOURS = 8
FAILS = {}


def now(offset_hours=0):
    return (datetime.now(timezone.utc) + timedelta(hours=offset_hours)).strftime("%Y-%m-%dT%H:%M:%S")


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def check_pw(pw, stored):
    return hmac.compare_digest(hash_pw(pw, stored.split("$", 1)[0]), stored)


def _th(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(request):
    token = request.cookies.get("session")
    if not token:
        return None
    rows = query(
        "SELECT u.id, u.username, u.role, u.full_name, u.phone FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.expires > ?", (_th(token), now()))
    return rows[0] if rows else None


OPEN_API = ("/api/login", "/api/register", "/api/forgot", "/api/reset")
ADMIN_ONLY = ("/api/entries", "/api/materials", "/api/summary", "/api/export", "/api/admin")


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in OPEN_API:  # every API route is locked unless listed as open
        user = current_user(request)
        if not user:
            return JSONResponse({"detail": "Please sign in"}, status_code=401)
        if path.startswith(ADMIN_ONLY) and user["role"] != "admin":
            return JSONResponse({"detail": "Admins only"}, status_code=403)
        request.state.user = user
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "public, max-age=86400" if path.startswith("/gallery/") else "no-store"
    return resp


class Cred(BaseModel):
    username: str = Field(min_length=3, max_length=30, pattern=r"^[A-Za-z0-9_]+$")
    password: str = Field(min_length=8, max_length=128)


class Reg(Cred):
    whatsapp: str = Field(min_length=8, max_length=20)


@app.post("/api/register")
def register(r: Reg):
    wa = wa_digits(r.whatsapp)
    if not wa:
        raise HTTPException(422, "Enter a valid WhatsApp number (with country code if it is not Indian)")
    if query("SELECT 1 FROM users WHERE LOWER(username) = ?", (r.username.lower(),)):
        raise HTTPException(409, "That username is taken")
    execute("INSERT INTO users (username, password_hash, role, full_name, phone, created_at) VALUES (?,?,?,?,?,?)",
            (r.username, hash_pw(r.password), "user", r.username, wa, now()))
    return {"ok": True}


@app.post("/api/login")
def login(c: Cred, request: Request):
    key = f"{request.client.host if request.client else '-'}:{c.username.lower()}"
    t, n = FAILS.get(key, (time.time(), 0))
    if time.time() - t > 600:
        FAILS.pop(key, None); n = 0
    if n >= 5:
        raise HTTPException(429, "Too many attempts. Try again in 10 minutes.")
    rows = query("SELECT * FROM users WHERE LOWER(username) = ?", (c.username.lower(),))
    if not rows or not check_pw(c.password, rows[0]["password_hash"]):
        FAILS[key] = (t, n + 1)
        raise HTTPException(401, "Wrong username or password")
    FAILS.pop(key, None)
    token = secrets.token_urlsafe(32)
    execute("DELETE FROM sessions WHERE expires < ?", (now(),))
    execute("INSERT INTO sessions (token_hash, user_id, expires) VALUES (?,?,?)",
            (_th(token), rows[0]["id"], now(SESSION_HOURS)))
    resp = JSONResponse({"role": rows[0]["role"]})
    resp.set_cookie("session", token, httponly=True, samesite="lax", secure=COOKIE_SECURE,
                    max_age=SESSION_HOURS * 3600, path="/")
    return resp


@app.post("/api/logout")
def logout(request: Request):
    t = request.cookies.get("session")
    if t:
        execute("DELETE FROM sessions WHERE token_hash = ?", (_th(t),))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session", path="/")
    return resp


@app.get("/api/me")
def me(request: Request):
    return request.state.user


class OrderIn(BaseModel):
    section: Literal["mehendi", "craft"]
    item: str = Field(min_length=1, max_length=120)
    qty: int = Field(ge=1, le=1000)
    needed_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    location: str = Field(min_length=1, max_length=200)
    notes: str = Field(min_length=1, max_length=500)
    whatsapp: str = Field(min_length=8, max_length=20)


class Status(BaseModel):
    status: Literal["New", "Confirmed", "Completed", "Cancelled"]


def wa_digits(s):
    """Digits only, with country code. A plain 10-digit number is treated as Indian (+91)."""
    d = re.sub(r"\D", "", s)
    if len(d) == 10:
        d = "91" + d
    elif len(d) == 11 and d.startswith("0"):
        d = "91" + d[1:]
    return d if 10 <= len(d) <= 15 else None


@app.post("/api/orders")
def place_order(o: OrderIn, request: Request):
    if not (o.item.strip() and o.location.strip() and o.notes.strip()):
        raise HTTPException(422, "Please fill in every field")
    wa = wa_digits(o.whatsapp)
    if not wa:
        raise HTTPException(422, "Enter a valid WhatsApp number (with country code if it is not Indian)")
    new_id = execute(
        "INSERT INTO orders (user_id, section, item, qty, needed_on, location, notes, status, created_at, whatsapp) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (request.state.user["id"], o.section, o.item.strip(), o.qty, o.needed_on, o.location.strip(), o.notes.strip(), "New", now(), wa),
        returning=True)
    return {"id": new_id}


@app.get("/api/my-orders")
def my_orders(request: Request):
    return query("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (request.state.user["id"],))


@app.get("/api/admin/orders")
def all_orders():
    return query("SELECT o.*, u.full_name, u.username, u.phone FROM orders o JOIN users u ON u.id = o.user_id ORDER BY o.id DESC")


class Reply(BaseModel):
    reply: str = Field(min_length=1, max_length=1000)


@app.put("/api/admin/orders/{oid}/reply")
def save_reply(oid: int, r: Reply):
    if execute("UPDATE orders SET admin_reply = ?, replied_at = ? WHERE id = ?", (r.reply.strip(), now(), oid)) == 0:
        raise HTTPException(404, "Order not found")
    return {"updated": oid}


class Forgot(BaseModel):
    username: str = Field(min_length=3, max_length=30)
    whatsapp: str = Field(min_length=8, max_length=20)


@app.post("/api/forgot")
def forgot(f: Forgot, request: Request):
    key = "forgot:" + (request.client.host if request.client else "-")
    t, n = FAILS.get(key, (time.time(), 0))
    if time.time() - t > 600:
        t, n = time.time(), 0
    if n >= 5:
        raise HTTPException(429, "Too many requests. Try again in 10 minutes.")
    FAILS[key] = (t, n + 1)
    wa = wa_digits(f.whatsapp)
    rows = query("SELECT id, phone FROM users WHERE LOWER(username) = ? AND role = ?", (f.username.lower(), "user"))
    if rows and wa and rows[0]["phone"] == wa:  # same answer either way, so nobody can test which usernames exist
        uid = rows[0]["id"]
        execute("UPDATE resets SET status = ?, token_hash = ? WHERE user_id = ? AND status IN ('Requested', 'Sent')", ("Replaced", "", uid))
        execute("INSERT INTO resets (user_id, status, created_at) VALUES (?,?,?)", (uid, "Requested", now()))
    return {"ok": True}


@app.get("/api/admin/resets")
def list_resets():
    return query("SELECT r.id, r.status, r.created_at, u.username, u.phone FROM resets r JOIN users u ON u.id = r.user_id "
                 "WHERE r.status IN ('Requested', 'Sent') ORDER BY r.id DESC")


@app.post("/api/admin/resets/{rid}/link")
def make_reset_link(rid: int):
    rows = query("SELECT r.id, u.phone, u.username FROM resets r JOIN users u ON u.id = r.user_id "
                 "WHERE r.id = ? AND r.status IN ('Requested', 'Sent')", (rid,))
    if not rows:
        raise HTTPException(404, "Request not found")
    token = secrets.token_urlsafe(32)
    execute("UPDATE resets SET token_hash = ?, expires = ?, status = ? WHERE id = ?", (_th(token), now(1), "Sent", rid))
    return {"token": token, "phone": rows[0]["phone"], "username": rows[0]["username"]}


class ResetIn(BaseModel):
    token: str = Field(min_length=20, max_length=100)
    password: str = Field(min_length=8, max_length=128)


@app.post("/api/reset")
def reset_password(r: ResetIn):
    rows = query("SELECT id, user_id FROM resets WHERE token_hash = ? AND status = ? AND expires > ?", (_th(r.token), "Sent", now()))
    if not rows:
        raise HTTPException(400, "This link has expired or was already used. Ask Unnati for a new one.")
    uid = rows[0]["user_id"]
    execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_pw(r.password), uid))
    execute("DELETE FROM sessions WHERE user_id = ?", (uid,))  # signs the account out everywhere
    execute("UPDATE resets SET status = ?, token_hash = ? WHERE id = ?", ("Done", "", rows[0]["id"]))
    return {"ok": True}


@app.post("/api/orders/{oid}/cancel")
def cancel_order(oid: int, request: Request):
    rows = query("SELECT status FROM orders WHERE id = ? AND user_id = ?", (oid, request.state.user["id"]))
    if not rows:
        raise HTTPException(404, "Order not found")
    if rows[0]["status"] != "New":
        raise HTTPException(409, "This order is already being handled. Please message Unnati on WhatsApp to change or cancel it.")
    execute("UPDATE orders SET status = ? WHERE id = ?", ("Cancelled", oid))
    return {"cancelled": oid}


class Payment(BaseModel):
    amount: float = Field(ge=0, le=10_000_000)
    payment_status: Literal["Pending", "Paid"]


def sync_order_entry(oid):
    """A Confirmed or Completed order that is Paid and has an amount becomes an income entry.
    Any other state removes that entry again, so the income figures always match the orders."""
    rows = query("SELECT * FROM orders WHERE id = ?", (oid,))
    if not rows:
        return
    o = rows[0]
    linked = query("SELECT id FROM entries WHERE order_id = ?", (oid,))
    counts = o["status"] in ("Confirmed", "Completed") and o["payment_status"] == "Paid" and (o["amount"] or 0) > 0
    name = f"Order #{oid}: {o['item']}"[:120]
    if counts and linked:
        execute("UPDATE entries SET section = ?, order_name = ?, amount = ?, kind = ? WHERE id = ?",
                (o["section"], name, o["amount"], "income", linked[0]["id"]))
    elif counts:
        execute("INSERT INTO entries (section, order_name, date, kind, amount, notes, order_id) VALUES (?,?,?,?,?,?,?)",
                (o["section"], name, o["paid_on"] or now()[:10], "income", o["amount"], "Added automatically from a paid order", oid))
    elif linked:
        execute("DELETE FROM entries WHERE order_id = ?", (oid,))


@app.put("/api/admin/orders/{oid}/status")
def set_status(oid: int, s: Status):
    if execute("UPDATE orders SET status = ? WHERE id = ?", (s.status, oid)) == 0:
        raise HTTPException(404, "Order not found")
    sync_order_entry(oid)
    return {"updated": oid}


@app.put("/api/admin/orders/{oid}/payment")
def set_payment(oid: int, p: Payment):
    rows = query("SELECT paid_on FROM orders WHERE id = ?", (oid,))
    if not rows:
        raise HTTPException(404, "Order not found")
    paid_on = (rows[0]["paid_on"] or now()[:10]) if p.payment_status == "Paid" else ""
    execute("UPDATE orders SET amount = ?, payment_status = ?, paid_on = ? WHERE id = ?",
            (p.amount, p.payment_status, paid_on, oid))
    sync_order_entry(oid)
    return {"updated": oid}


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


app.mount("/gallery", StaticFiles(directory=BASE / "gallery", check_dir=False), name="gallery")


def render_home():
    html = (BASE / "home.html").read_text(encoding="utf-8")
    wa = re.sub(r"\D", "", os.environ.get("BUSINESS_WHATSAPP", ""))  # optional: your own WhatsApp number
    if wa:
        html = html.replace("{{WA_LINK}}", "https://wa.me/" + wa)
    else:
        html = re.sub(r"<!--WA-->.*?<!--/WA-->", "", html, flags=re.S)
    return HTMLResponse(html)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login")
def login_page():
    return FileResponse(BASE / "login.html")


@app.get("/reset")
def reset_page():
    return FileResponse(BASE / "reset.html")


@app.get("/")
def home(request: Request):
    u = current_user(request)
    if not u:
        return render_home()
    return FileResponse(BASE / ("index.html" if u["role"] == "admin" else "shop.html"))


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
