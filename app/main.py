import asyncio
import base64
import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from datetime import date, timedelta
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

DB_PATH = os.getenv("DB_PATH", "/data/inventory.db")
# Pushover environment values are defaults; saved settings take precedence.
SETTING_DEFAULTS = {
    "pushover_token": os.getenv("PUSHOVER_APP_TOKEN", ""),
    "pushover_user": os.getenv("PUSHOVER_USER_KEY", ""),
    "restock_lead_days": "14",
    "expiry_warn_days": "30",
    "allow_registration": "1",
}
SESSION_DAYS = 30
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "3600"))
STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "static")

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY,
  barcode TEXT UNIQUE,
  name TEXT NOT NULL,
  category TEXT
);
CREATE TABLE IF NOT EXISTS units (
  id INTEGER PRIMARY KEY,
  product_id INTEGER NOT NULL REFERENCES products(id),
  added_on TEXT NOT NULL,
  expires_on TEXT,
  opened_on TEXT,
  finished_on TEXT
);
CREATE TABLE IF NOT EXISTS categories (name TEXT PRIMARY KEY COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS notified (key TEXT PRIMARY KEY, sent_on TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY COLLATE NOCASE, password_hash TEXT NOT NULL);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with closing(db()) as c:
        c.executescript(SCHEMA)
        if "opened_on" not in [r["name"] for r in c.execute("PRAGMA table_info(units)")]:
            c.execute("ALTER TABLE units ADD COLUMN opened_on TEXT")
        if "discarded" not in [r["name"] for r in c.execute("PRAGMA table_info(units)")]:
            c.execute("ALTER TABLE units ADD COLUMN discarded INTEGER NOT NULL DEFAULT 0")
        # Carry over the single account created before multi-user support existed.
        old = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings WHERE key IN ('auth_user','auth_hash')")}
        if old.get("auth_user") and old.get("auth_hash"):
            c.execute("INSERT OR IGNORE INTO users (username, password_hash) VALUES (?,?)", (old["auth_user"], old["auth_hash"]))
            c.execute("DELETE FROM settings WHERE key IN ('auth_user','auth_hash')")
        c.commit()


def get_setting(key: str, default: Optional[str] = None) -> str:
    with closing(db()) as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row:
        return row["value"]
    return SETTING_DEFAULTS.get(key, "") if default is None else default


def set_setting(key: str, value: str):
    with closing(db()) as c:
        c.execute("INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        c.commit()


def int_setting(key: str) -> int:
    fallback = {"restock_lead_days": 14, "expiry_warn_days": 30}[key]
    try:
        return int(get_setting(key))
    except ValueError:
        return fallback


# ---- auth (single local user, salted PBKDF2 hash, signed session cookie) ----
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return salt.hex() + "$" + digest.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
    return hmac.compare_digest(digest.hex(), digest_hex)


def secret_key() -> bytes:
    key = get_setting("session_secret", "")
    if not key:
        key = secrets.token_hex(32)
        set_setting("session_secret", key)
    return key.encode()


def get_user(username: str):
    with closing(db()) as c:
        return c.execute("SELECT username, password_hash FROM users WHERE username=?", (username,)).fetchone()


def make_session(username: str) -> str:
    # Tying the token to the password hash invalidates old sessions when the password changes.
    fp = get_user(username)["password_hash"][-12:]
    payload = f"{username}|{int(time.time()) + SESSION_DAYS * 86400}|{fp}"
    sig = hmac.new(secret_key(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + sig


def valid_session(token: Optional[str]) -> Optional[str]:
    """Returns the username for a valid session token, else None."""
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(b64.encode()).decode()
        name, exp, fp = payload.split("|")
        exp = int(exp)
    except Exception:
        return None
    good = hmac.new(secret_key(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, good) or exp <= time.time():
        return None
    user = get_user(name)
    if user and user["password_hash"][-12:] == fp:
        return user["username"]
    return None


def user_exists() -> bool:
    with closing(db()) as c:
        return c.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def registration_open() -> bool:
    """New accounts can be created if Settings allows it, or if nobody can log in yet."""
    return get_setting("allow_registration") != "0" or not user_exists()


# Failed logins are counted per username and client IP, so behind a reverse proxy (where every
# client shares the proxy's IP) one person's typos don't lock out the rest of the household.
# A looser per-IP limit still slows down guessing across many usernames.
USER_FAILURE_LIMIT = 5
IP_FAILURE_LIMIT = 20
LOCKOUT_SECONDS = 60
failures: dict = {}  # throttle key -> (count, locked_until)


def throttle_keys(ip: str, username: str = "") -> list:
    keys = [("ip", ip)]
    if username:
        keys.append(("user", ip, username.strip().lower()))
    return keys


def check_throttle(ip: str, username: str = ""):
    now = time.time()
    until = max(failures.get(k, (0, 0))[1] for k in throttle_keys(ip, username))
    if until > now:
        raise HTTPException(429, f"Too many attempts. Try again in {int(until - now) + 1}s")


def record_failure(ip: str, username: str = ""):
    for key in throttle_keys(ip, username):
        limit = IP_FAILURE_LIMIT if key[0] == "ip" else USER_FAILURE_LIMIT
        count = failures.get(key, (0, 0))[0] + 1
        failures[key] = (0, time.time() + LOCKOUT_SECONDS) if count >= limit else (count, 0)


def clear_failures(ip: str, username: str):
    failures.pop(("user", ip, username.strip().lower()), None)


def product_stats(c, product_id: int, today: date, lead_days: int = 14) -> dict:
    rows = c.execute(
        "SELECT added_on, expires_on, opened_on, finished_on, discarded FROM units WHERE product_id=? ORDER BY added_on, id",
        (product_id,),
    ).fetchall()
    finished = sorted(
        (
            (date.fromisoformat(r["finished_on"]), date.fromisoformat(r["added_on"]), r["opened_on"])
            for r in rows
            if r["finished_on"] and not r["discarded"]
        ),
        key=lambda unit: (unit[0], unit[1]),
    )
    # Use period starts at the opened date when logged; otherwise when it was added or
    # when the previous one ran out, whichever is later.
    durations, prev_finish = [], None
    for fin, added, opened in finished:
        if opened:
            start = date.fromisoformat(opened)
        else:
            start = max(added, prev_finish) if prev_finish else added
        durations.append(max((fin - start).days, 1))
        prev_finish = fin
    avg = sum(durations) / len(durations) if durations else None

    in_stock = [r for r in rows if not r["finished_on"]]
    in_use = sorted(r["opened_on"] for r in in_stock if r["opened_on"])
    runout = restock_on = None
    if avg and in_stock:
        if in_use:
            start = date.fromisoformat(in_use[0])
        else:
            first_added = date.fromisoformat(in_stock[0]["added_on"])
            start = max(first_added, prev_finish) if prev_finish else first_added
        runout = start + timedelta(days=round(avg * len(in_stock)))
        restock_on = runout - timedelta(days=lead_days)
    expiries = sorted(r["expires_on"] for r in in_stock if r["expires_on"])
    return {
        "in_stock": len(in_stock),
        "in_use": len(in_use),
        "in_use_since": in_use[0] if in_use else None,
        "avg_days_per_unit": round(avg, 1) if avg else None,
        "units_finished": len(finished),
        "predicted_runout": runout.isoformat() if runout else None,
        "restock_on": restock_on.isoformat() if restock_on else None,
        "needs_restock": bool(
            (restock_on and today >= restock_on) or (avg and not in_stock)
        ),
        "next_expiry": expiries[0] if expiries else None,
    }


def list_products(c, today: date):
    out = []
    lead = int_setting("restock_lead_days")
    for p in c.execute("SELECT * FROM products ORDER BY name").fetchall():
        out.append({**dict(p), **product_stats(c, p["id"], today, lead)})
    return out


class ProductIn(BaseModel):
    name: str
    barcode: Optional[str] = None
    category: Optional[str] = None


class StockIn(BaseModel):
    product_id: int
    quantity: int = 1
    expires_on: Optional[date] = None


class FinishIn(BaseModel):
    product_id: int
    finished_on: Optional[date] = None


async def lookup_barcode(code: str) -> Optional[str]:
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            r = await client.get(f"https://world.openfoodfacts.org/api/v2/product/{code}.json")
        if r.status_code == 200 and r.json().get("status") == 1:
            p = r.json()["product"]
            name = p.get("product_name") or ""
            brand = (p.get("brands") or "").split(",")[0]
            return f"{brand} {name}".strip() or None
    except Exception:
        pass
    return None


async def push_detailed(title: str, message: str):
    token, user = get_setting("pushover_token"), get_setting("pushover_user")
    if not (token and user):
        print(f"[notify-disabled] {title}: {message}")
        return False, "Pushover is not configured"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                "https://api.pushover.net/1/messages.json",
                data={"token": token, "user": user, "title": title, "message": message},
            )
    except httpx.HTTPError as e:
        return False, f"Could not reach Pushover: {e.__class__.__name__}"
    if r.status_code == 200:
        return True, "Sent"
    try:
        errors = ", ".join(r.json().get("errors", []))
    except ValueError:
        errors = ""
    return False, errors or f"Pushover returned {r.status_code}"


async def push(title: str, message: str) -> bool:
    return (await push_detailed(title, message))[0]


async def run_checks() -> int:
    today = date.today()
    alerts = []
    with closing(db()) as c:
        for p in list_products(c, today):
            if p["needs_restock"]:
                key = f"restock:{p['id']}:{p['predicted_runout']}:{p['in_stock']}"
                when = f"predicted run-out {p['predicted_runout']}" if p["predicted_runout"] else "out of stock"
                alerts.append((key, "Restock soon", f"{p['name']}: {when}"))
        soon = (today + timedelta(days=int_setting("expiry_warn_days"))).isoformat()
        for u in c.execute(
            "SELECT u.id, u.expires_on, p.name FROM units u JOIN products p ON p.id=u.product_id "
            "WHERE u.finished_on IS NULL AND u.expires_on IS NOT NULL AND u.expires_on <= ?",
            (soon,),
        ):
            state = "EXPIRED" if u["expires_on"] < today.isoformat() else "expires"
            alerts.append((f"expiry:{u['id']}", "Expiring", f"{u['name']} {state} {u['expires_on']}"))
        sent = 0
        for key, title, msg in alerts:
            if c.execute("SELECT 1 FROM notified WHERE key=?", (key,)).fetchone():
                continue
            if await push(title, msg):
                c.execute("INSERT INTO notified VALUES (?,?)", (key, today.isoformat()))
                c.commit()
                sent += 1
    return sent


async def checker_loop():
    while True:
        try:
            await run_checks()
        except Exception as e:
            print("check failed:", e)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app):
    init_db()
    task = asyncio.create_task(checker_loop())
    yield
    task.cancel()


app = FastAPI(title="Home Inventory", lifespan=lifespan)

# The login page and home-screen icons must load without a session (browsers fetch the
# manifest and its icons without cookies). Exact paths only, so "../" tricks can't widen it.
PUBLIC_PATHS = {
    "/login", "/api/auth/status", "/api/auth/login", "/api/auth/signup", "/static/login.html",
    "/manifest.webmanifest", "/static/icons/icon-180.png", "/static/icons/icon-192.png", "/static/icons/icon-512.png",
}


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path in PUBLIC_PATHS or valid_session(request.cookies.get("session")):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Not logged in"}, status_code=401)
    return RedirectResponse("/login")


class Credentials(BaseModel):
    username: str = ""
    password: str


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


def set_session_cookie(request: Request, response: JSONResponse, username: str):
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(
        "session", make_session(username), max_age=SESSION_DAYS * 86400,
        httponly=True, samesite="lax", secure=secure,
    )


@app.get("/login")
def login_page():
    return FileResponse(os.path.join(STATIC_DIR, "login.html"))


@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "setup_needed": not user_exists(),
        "registration_open": registration_open(),
        "logged_in": valid_session(request.cookies.get("session")) is not None,
    }


@app.post("/api/auth/signup")
def auth_signup(body: Credentials, request: Request):
    ip = request.client.host if request.client else "?"
    check_throttle(ip)
    if not registration_open():
        raise HTTPException(403, "New account registration is turned off")
    username = body.username.strip()
    if not 1 <= len(username) <= 40 or len(body.password) < 8:
        raise HTTPException(400, "Username required (max 40 chars) and password must be at least 8 characters")
    with closing(db()) as c:
        try:
            c.execute("INSERT INTO users (username, password_hash) VALUES (?,?)", (username, hash_password(body.password)))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "That username is taken")
        c.commit()
    resp = JSONResponse({"ok": True})
    set_session_cookie(request, resp, username)
    return resp


DUMMY_HASH = hash_password("dummy-password")


@app.post("/api/auth/login")
def auth_login(body: Credentials, request: Request):
    ip = request.client.host if request.client else "?"
    check_throttle(ip, body.username)
    user = get_user(body.username.strip())
    # Hash against a dummy when the user is unknown so response time doesn't reveal valid usernames.
    ok = verify_password(body.password, user["password_hash"] if user else DUMMY_HASH) and user is not None
    if not ok:
        record_failure(ip, body.username)
        raise HTTPException(401, "Wrong username or password")
    clear_failures(ip, body.username)
    resp = JSONResponse({"ok": True})
    set_session_cookie(request, resp, user["username"])
    return resp


@app.post("/api/auth/logout")
def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session")
    return resp


@app.post("/api/auth/password")
def auth_password(body: PasswordChange, request: Request):
    name = valid_session(request.cookies.get("session"))
    user = get_user(name) if name else None
    if not user or not verify_password(body.current_password, user["password_hash"]):
        raise HTTPException(400, "Current password is wrong")
    if len(body.new_password) < 8:
        raise HTTPException(400, "New password must be at least 8 characters")
    with closing(db()) as c:
        c.execute("UPDATE users SET password_hash=? WHERE username=?", (hash_password(body.new_password), user["username"]))
        c.commit()
    resp = JSONResponse({"ok": True})
    set_session_cookie(request, resp, user["username"])
    return resp


@app.get("/api/products")
def api_products():
    with closing(db()) as c:
        return list_products(c, date.today())


@app.get("/api/barcode/{code}")
async def api_barcode(code: str):
    with closing(db()) as c:
        p = c.execute("SELECT * FROM products WHERE barcode=?", (code,)).fetchone()
    if p:
        return {"known": True, "product": dict(p)}
    return {"known": False, "suggested_name": await lookup_barcode(code)}


@app.post("/api/products")
def api_add_product(body: ProductIn):
    if not body.name.strip():
        raise HTTPException(400, "name required")
    with closing(db()) as c:
        try:
            cur = c.execute(
                "INSERT INTO products (barcode, name, category) VALUES (?,?,?)",
                (body.barcode or None, body.name.strip(), body.category),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, "barcode already exists")
        c.commit()
        return {"id": cur.lastrowid}


def reset_restock_alerts(c, product_id: int):
    """Lets restock alerts fire again for the product's next run-out once it has stock again."""
    c.execute("DELETE FROM notified WHERE key LIKE ?", (f"restock:{product_id}:%",))


@app.post("/api/stock")
def api_stock_in(body: StockIn):
    if not 1 <= body.quantity <= 100:
        raise HTTPException(400, "quantity must be 1-100")
    with closing(db()) as c:
        if not c.execute("SELECT 1 FROM products WHERE id=?", (body.product_id,)).fetchone():
            raise HTTPException(404, "product not found")
        for _ in range(body.quantity):
            c.execute(
                "INSERT INTO units (product_id, added_on, expires_on) VALUES (?,?,?)",
                (body.product_id, date.today().isoformat(), body.expires_on.isoformat() if body.expires_on else None),
            )
        reset_restock_alerts(c, body.product_id)
        c.commit()
    return {"ok": True}


@app.post("/api/finish")
def api_finish(body: FinishIn):
    """Marks one unit finished: the one in use first, else the soonest-expiring."""
    with closing(db()) as c:
        u = c.execute(
            "SELECT id FROM units WHERE product_id=? AND finished_on IS NULL "
            "ORDER BY opened_on IS NULL, opened_on, expires_on IS NULL, expires_on, added_on, id LIMIT 1",
            (body.product_id,),
        ).fetchone()
        if not u:
            raise HTTPException(404, "no units in stock")
        c.execute(
            "UPDATE units SET finished_on=? WHERE id=?",
            ((body.finished_on or date.today()).isoformat(), u["id"]),
        )
        c.commit()
    return {"ok": True}


@app.post("/api/discard")
def api_discard(body: FinishIn):
    """Marks one unit as thrown away (waste). It leaves stock but is excluded from usage-rate stats."""
    with closing(db()) as c:
        u = c.execute(
            "SELECT id FROM units WHERE product_id=? AND finished_on IS NULL "
            "ORDER BY expires_on IS NULL, expires_on, opened_on IS NULL, added_on, id LIMIT 1",
            (body.product_id,),
        ).fetchone()
        if not u:
            raise HTTPException(404, "no units in stock")
        c.execute(
            "UPDATE units SET finished_on=?, discarded=1 WHERE id=?",
            ((body.finished_on or date.today()).isoformat(), u["id"]),
        )
        c.commit()
    return {"ok": True}


@app.get("/api/waste")
def api_waste():
    month_ago = (date.today() - timedelta(days=30)).isoformat()
    with closing(db()) as c:
        total = c.execute("SELECT COUNT(*) FROM units WHERE discarded=1").fetchone()[0]
        recent = c.execute("SELECT COUNT(*) FROM units WHERE discarded=1 AND finished_on>=?", (month_ago,)).fetchone()[0]
        top = c.execute(
            "SELECT p.name, COUNT(*) n FROM units u JOIN products p ON p.id=u.product_id "
            "WHERE u.discarded=1 GROUP BY p.id ORDER BY n DESC, p.name LIMIT 5"
        ).fetchall()
    return {"total": total, "last_30_days": recent, "top": [dict(r) for r in top]}


class OpenIn(BaseModel):
    product_id: int
    opened_on: Optional[date] = None


@app.post("/api/open")
def api_open(body: OpenIn):
    """Marks one sealed unit as in use, soonest-expiring first."""
    with closing(db()) as c:
        u = c.execute(
            "SELECT id FROM units WHERE product_id=? AND finished_on IS NULL AND opened_on IS NULL "
            "ORDER BY expires_on IS NULL, expires_on, added_on, id LIMIT 1",
            (body.product_id,),
        ).fetchone()
        if not u:
            raise HTTPException(404, "no unopened units in stock")
        c.execute("UPDATE units SET opened_on=? WHERE id=?", ((body.opened_on or date.today()).isoformat(), u["id"]))
        c.commit()
    return {"ok": True}


@app.post("/api/units/{unit_id}/unopen")
def api_unopen(unit_id: int):
    with closing(db()) as c:
        c.execute("UPDATE units SET opened_on=NULL WHERE id=? AND finished_on IS NULL", (unit_id,))
        c.commit()
    return {"ok": True}


@app.post("/api/check")
async def api_check():
    return {"notifications_sent": await run_checks()}


@app.get("/api/config")
def api_config(request: Request):
    return {
        "restock_lead_days": int_setting("restock_lead_days"),
        "expiry_warn_days": int_setting("expiry_warn_days"),
        "pushover_configured": bool(get_setting("pushover_token") and get_setting("pushover_user")),
        "pushover_user": get_setting("pushover_user"),
        "username": valid_session(request.cookies.get("session")),
        "allow_registration": get_setting("allow_registration") != "0",
    }


class SettingsIn(BaseModel):
    pushover_token: Optional[str] = None  # blank/omitted keeps the stored token
    pushover_user: Optional[str] = None
    restock_lead_days: Optional[int] = None
    expiry_warn_days: Optional[int] = None
    allow_registration: Optional[bool] = None


@app.put("/api/settings")
def api_save_settings(body: SettingsIn):
    for field in ("restock_lead_days", "expiry_warn_days"):
        v = getattr(body, field)
        if v is not None:
            if not 1 <= v <= 365:
                raise HTTPException(400, f"{field} must be 1-365")
            set_setting(field, str(v))
    if body.pushover_user is not None:
        set_setting("pushover_user", body.pushover_user.strip())
    if body.pushover_token:
        set_setting("pushover_token", body.pushover_token.strip())
    if body.allow_registration is not None:
        set_setting("allow_registration", "1" if body.allow_registration else "0")
    return {"ok": True}


@app.post("/api/settings/test-push")
async def api_test_push():
    ok, msg = await push_detailed("Home Inventory", "Test notification - Pushover is working.")
    return {"ok": ok, "message": msg}


class ProductPatch(BaseModel):
    name: Optional[str] = None
    category: Optional[str] = None


@app.patch("/api/products/{product_id}")
def api_edit_product(product_id: int, body: ProductPatch):
    with closing(db()) as c:
        p = c.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        if not p:
            raise HTTPException(404, "product not found")
        name = body.name.strip() if body.name is not None else p["name"]
        if not name:
            raise HTTPException(400, "name required")
        category = body.category.strip() or None if body.category is not None else p["category"]
        c.execute("UPDATE products SET name=?, category=? WHERE id=?", (name, category, product_id))
        c.commit()
    return {"ok": True}


@app.delete("/api/products/{product_id}")
def api_delete_product(product_id: int):
    with closing(db()) as c:
        c.execute("DELETE FROM units WHERE product_id=?", (product_id,))
        c.execute("DELETE FROM products WHERE id=?", (product_id,))
        c.commit()
    return {"ok": True}


@app.get("/api/history")
def api_history():
    with closing(db()) as c:
        rows = c.execute(
            "SELECT u.id, p.name, u.added_on, u.expires_on, u.opened_on, u.finished_on, u.discarded FROM units u "
            "JOIN products p ON p.id=u.product_id "
            # Most recent activity first, so a unit added long ago but used up today still shows.
            "ORDER BY MAX(u.added_on, COALESCE(u.opened_on, ''), COALESCE(u.finished_on, '')) DESC, u.id DESC LIMIT 200"
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/products/{product_id}/units")
def api_product_units(product_id: int):
    with closing(db()) as c:
        if not c.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
            raise HTTPException(404, "product not found")
        rows = c.execute(
            "SELECT id, added_on, expires_on, opened_on FROM units "
            "WHERE product_id=? AND finished_on IS NULL ORDER BY added_on, id",
            (product_id,),
        ).fetchall()
    return [dict(r) for r in rows]


class UnitExpiryPatch(BaseModel):
    expires_on: Optional[date]


@app.patch("/api/units/{unit_id}")
def api_edit_unit(unit_id: int, body: UnitExpiryPatch):
    expires_on = body.expires_on.isoformat() if body.expires_on else None
    with closing(db()) as c:
        unit = c.execute(
            "SELECT expires_on FROM units WHERE id=? AND finished_on IS NULL", (unit_id,)
        ).fetchone()
        if not unit:
            raise HTTPException(404, "unit not in stock")
        if unit["expires_on"] != expires_on:
            c.execute("UPDATE units SET expires_on=? WHERE id=?", (expires_on, unit_id))
            c.execute("DELETE FROM notified WHERE key=?", (f"expiry:{unit_id}",))
            c.commit()
    return {"ok": True}


@app.post("/api/units/{unit_id}/unfinish")
def api_unfinish(unit_id: int):
    with closing(db()) as c:
        unit = c.execute("SELECT product_id FROM units WHERE id=?", (unit_id,)).fetchone()
        c.execute("UPDATE units SET finished_on=NULL, discarded=0 WHERE id=?", (unit_id,))
        if unit:
            reset_restock_alerts(c, unit["product_id"])
        c.commit()
    return {"ok": True}


@app.delete("/api/units/{unit_id}")
def api_delete_unit(unit_id: int):
    with closing(db()) as c:
        c.execute("DELETE FROM units WHERE id=?", (unit_id,))
        c.commit()
    return {"ok": True}


class CategoryIn(BaseModel):
    name: str


def clean_category(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= 40 or "/" in name:
        raise HTTPException(400, "Category name must be 1-40 characters and can't contain /")
    return name


@app.get("/api/categories")
def api_categories():
    with closing(db()) as c:
        counts = {r["category"]: r["n"] for r in c.execute(
            "SELECT category, COUNT(*) n FROM products WHERE category IS NOT NULL GROUP BY category")}
        names = {r["name"] for r in c.execute("SELECT name FROM categories")} | set(counts)
    return [{"name": n, "products": counts.get(n, 0)} for n in sorted(names, key=str.lower)]


@app.post("/api/categories")
def api_add_category(body: CategoryIn):
    name = clean_category(body.name)
    with closing(db()) as c:
        c.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))
        c.commit()
    return {"ok": True}


@app.put("/api/categories/{old}")
def api_rename_category(old: str, body: CategoryIn):
    """Renames a category on all its products; renaming onto an existing name merges them."""
    name = clean_category(body.name)
    with closing(db()) as c:
        c.execute("UPDATE products SET category=? WHERE category=?", (name, old))
        c.execute("DELETE FROM categories WHERE name=?", (old,))
        c.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))
        c.commit()
    return {"ok": True}


@app.delete("/api/categories/{name}")
def api_delete_category(name: str):
    """Removes the category; its products become uncategorized."""
    with closing(db()) as c:
        c.execute("UPDATE products SET category=NULL WHERE category=?", (name,))
        c.execute("DELETE FROM categories WHERE name=?", (name,))
        c.commit()
    return {"ok": True}


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.webmanifest"), media_type="application/manifest+json")


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
