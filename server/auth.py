from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import APIRouter, Cookie, Depends, HTTPException
from fastapi.responses import JSONResponse

from opslens import store
from opslens.config import load_config

COOKIE = "opslens_session"
DEMO_DOMAIN = "opslens.demo"
SESSION_HOURS = 12
MAX_FAILS = 5
FAIL_WINDOW_S = 60.0
SESSION_CACHE_S = 5.0
SESSION_CACHE_MAX = 2000
router = APIRouter(prefix="/api/v2")
hasher = PasswordHasher()
NO_USER_HASH = hasher.hash(secrets.token_urlsafe(16))
_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()
_sessions: dict[str, tuple[float, dict]] = {}
_sessions_lock = threading.Lock()
# Without Postgres (Docker down, or a host like Vercel) sign-in still works: teams, agents and the
# demo password come from the same files opslens.seed loads into the database, and the session is a
# signed cookie, so any server copy can check it without shared memory.
DB_CHECK_EVERY_S = 10.0
_db = {"at": -DB_CHECK_EVERY_S, "up": False}


def db_up() -> bool:
    now = time.monotonic()
    if now - _db["at"] >= DB_CHECK_EVERY_S:
        _db.update(at=now, up=store.available())
    return _db["up"]


@lru_cache(maxsize=1)
def offline_people() -> tuple[dict[str, str], list[dict]]:
    from opslens.seed import AGENTS_CSV, admin_list, demo_password

    teams = {code: team["name"] for code, team in load_config("roster")["teams"].items()}
    password_hash = hasher.hash(demo_password())
    users = [{"id": a["id"], "email": f"{a['id']}@{DEMO_DOMAIN}", "name": a["name"], "role": "admin", "team": None,
              "agent_code": None, "profile_name": a["name"], "password_hash": password_hash} for a in admin_list()]
    with open(AGENTS_CSV, newline="", encoding="utf-8") as f:
        for a in csv.DictReader(f):
            users.append({"id": a["agent_id"], "email": f"{a['agent_id'].lower()}@{DEMO_DOMAIN}", "name": a["name"],
                          "role": "agent", "team": a["team"], "agent_code": a["agent_id"], "profile_name": a["name"],
                          "password_hash": password_hash})
    return teams, users


@lru_cache(maxsize=1)
def offline_secret() -> bytes:
    from opslens.seed import demo_password

    return hashlib.sha256(f"opslens-offline:{os.environ.get('SESSION_SECRET', '')}:{demo_password()}".encode()).digest()


def offline_sign(body: str) -> str:
    return hmac.new(offline_secret(), body.encode(), hashlib.sha256).hexdigest()


def offline_token(user: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"u": user["id"], "e": int(time.time()) + SESSION_HOURS * 3600}).encode()).decode().rstrip("=")
    return f"o.{body}.{offline_sign(body)}"


def offline_user(opslens_session: str | None) -> dict | None:
    parts = (opslens_session or "").split(".")
    if len(parts) != 3 or parts[0] != "o" or not hmac.compare_digest(parts[2], offline_sign(parts[1])):
        return None
    try:
        claim = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    if claim.get("e", 0) < time.time():
        return None
    found = next((u for u in offline_people()[1] if u["id"] == claim.get("u")), None)
    return public(found) if found else None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def too_many_fails(email: str) -> bool:
    now = time.monotonic()
    with _fails_lock:
        recent = [t for t in _fails.get(email, []) if now - t < FAIL_WINDOW_S]
        _fails[email] = recent
        return len(recent) >= MAX_FAILS


def note_fail(email: str) -> None:
    with _fails_lock:
        _fails.setdefault(email, []).append(time.monotonic())


def public(user: dict) -> dict:
    return {k: user[k] for k in ("id", "email", "name", "role", "team", "agent_code")}


def current_user(opslens_session: str | None = Cookie(default=None)) -> dict:
    if not opslens_session:
        raise HTTPException(status_code=401, detail="log in first")
    if not db_up():
        user = offline_user(opslens_session)
        if user is None:
            raise HTTPException(status_code=401, detail="your session has ended, log in again")
        return user
    hashed = token_hash(opslens_session)
    now = time.monotonic()
    with _sessions_lock:
        cached = _sessions.get(hashed)
    if cached and cached[0] > now:
        return cached[1]
    with store.connection() as conn:
        user = conn.execute(
            "select u.* from sessions s join users u on u.id = s.user_id where s.token_hash = %s and s.expires_at > now()",
            (hashed,)).fetchone()
    if user is None:
        raise HTTPException(status_code=401, detail="your session has ended, log in again")
    found = public(user)
    with _sessions_lock:
        if len(_sessions) > SESSION_CACHE_MAX:
            _sessions.clear()
        _sessions[hashed] = (now + SESSION_CACHE_S, found)
    return found


def require(*roles: str):
    def check(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in roles:
            raise HTTPException(status_code=403, detail="your role cannot open this")
        return user
    return check


def start_session(user: dict) -> JSONResponse:
    token = secrets.token_urlsafe(32) if db_up() else offline_token(user)
    expires = datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)
    if db_up():
        with store.connection() as conn:
            conn.execute("insert into sessions (token_hash, user_id, expires_at) values (%s, %s, %s)",
                         (token_hash(token), user["id"], expires))
            conn.execute("delete from sessions where expires_at < now()")
    out = JSONResponse({"user": public(user), "home": "/app/" if user["role"] == "admin" else "/app/#agent"})
    out.set_cookie(COOKIE, token, max_age=SESSION_HOURS * 3600, httponly=True, samesite="lax", path="/")
    return out


def checked(user: dict | None, password: str) -> bool:
    try:
        hasher.verify(user["password_hash"] if user else NO_USER_HASH, password)
        return user is not None
    except (VerifyMismatchError, InvalidHashError):
        return False


def plain(name: str) -> str:
    return " ".join(name.replace(".", " ").lower().split())


def find_agent(conn, name: str, team: str) -> dict | None:
    if not plain(name) or not team:
        return None
    if conn is None:
        people = [u for u in offline_people()[1] if u["role"] == "agent" and u["team"] == team.upper()]
    else:
        people = conn.execute("select u.*, p.name as profile_name from users u join agent_profiles p on p.agent_code = u.agent_code "
                              "where u.role = 'agent' and p.team = %s", (team.upper(),)).fetchall()
    wanted = plain(name)
    exact = [u for u in people if plain(u["profile_name"]) == wanted or u["agent_code"].lower() == wanted]
    if exact:
        return exact[0]
    first = [u for u in people if plain(u["profile_name"]).split()[0] == wanted]
    return first[0] if len(first) == 1 else None


def find_user(as_agent: bool, name: str, team: str) -> dict | None:
    email = name.lower() if "@" in name else f"{name.lower()}@{DEMO_DOMAIN}"
    if not db_up():
        return find_agent(None, name, team) if as_agent else next((u for u in offline_people()[1] if u["email"] == email), None)
    with store.connection() as conn:
        if as_agent:
            return find_agent(conn, name, team)
        return conn.execute("select * from users where email = %s", (email,)).fetchone()


@router.get("/login/teams")
def teams() -> JSONResponse:
    if not db_up():
        return JSONResponse({"teams": [{"code": c, "name": n} for c, n in sorted(offline_people()[0].items())]})
    with store.connection() as conn:
        return JSONResponse({"teams": conn.execute("select code, name from teams order by code").fetchall()})


@router.get("/login/admins")
def admins() -> JSONResponse:
    if not db_up():
        found = [{"code": u["id"], "name": u["name"]} for u in offline_people()[1] if u["role"] == "admin"]
    else:
        with store.connection() as conn:
            rows = conn.execute("select email, name from users where role = 'admin' order by id").fetchall()
        found = [{"code": r["email"].split("@")[0], "name": r["name"]} for r in rows]
    return JSONResponse({"admins": found})


@router.get("/login/agents")
def agents() -> JSONResponse:
    if not db_up():
        people = sorted((u for u in offline_people()[1] if u["role"] == "agent"), key=lambda u: (u["team"], u["agent_code"]))
        return JSONResponse({"agents": [{"code": u["agent_code"], "name": u["name"], "team": u["team"]} for u in people]})
    with store.connection() as conn:
        return JSONResponse({"agents": conn.execute(
            "select p.agent_code as code, p.name, p.team from agent_profiles p join users u on u.agent_code = p.agent_code "
            "where u.role = 'agent' order by p.team, p.agent_code").fetchall()})


@router.post("/login")
def login(request: dict) -> JSONResponse:
    password = str(request.get("password", ""))
    team = str(request.get("team", "")).strip().upper()
    as_agent = request.get("role") == "agent" or bool(team)
    name = str(request.get("name") or request.get("username") or request.get("email") or "").strip()
    key = f"agent:{team}:{plain(name)}" if as_agent else name.lower()
    if not name or not password or (as_agent and not team):
        return JSONResponse({"error": "your name, team and password are needed" if as_agent else "username and password are needed"},
                            status_code=400)
    if too_many_fails(key):
        return JSONResponse({"error": "too many tries, wait a minute"}, status_code=429)
    user = find_user(as_agent, name, team)
    if not checked(user, password):
        note_fail(key)
        return JSONResponse({"error": "wrong name, team or password" if as_agent else "wrong username or password"}, status_code=401)
    return start_session(user)


@router.post("/logout")
def logout(opslens_session: str | None = Cookie(default=None)) -> JSONResponse:
    if opslens_session:
        with _sessions_lock:
            _sessions.pop(token_hash(opslens_session), None)
    if opslens_session and db_up():
        with store.connection() as conn:
            conn.execute("delete from sessions where token_hash = %s", (token_hash(opslens_session),))
    out = JSONResponse({"ok": True})
    out.delete_cookie(COOKIE, path="/")
    return out


@router.get("/me")
def me(opslens_session: str | None = Cookie(default=None)) -> JSONResponse:
    return JSONResponse({"user": current_user(opslens_session)})
