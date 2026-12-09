"""Authentication and role-based access. Passwords are stored as salted PBKDF2-SHA256 hashes; sessions are short-lived JWTs.
Roles: viewer (read only) < planner (re-plan, approve, commit, practice events) < admin (reset, clock, settings, users)."""
import hashlib
import hmac
import json
import os
import secrets
import time

import jwt
from fastapi import Depends, HTTPException, Request

from .config import settings

ROLES = {"viewer": 1, "planner": 2, "admin": 3}
JWT_SECRET = settings.JWT_SECRET or secrets.token_urlsafe(48)
_failures = {}


def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def load_users():
    path = settings.USERS_FILE
    if not os.path.exists(path):
        users = []
        for name, role, env in (("admin", "admin", "ADMIN_PASSWORD"), ("planner", "planner", "PLANNER_PASSWORD"), ("viewer", "viewer", "VIEWER_PASSWORD")):
            pw = os.getenv(env)
            if not pw:
                pw = secrets.token_urlsafe(9)
                print(f"[auth] generated password for '{name}': {pw}  (set {env} in .env to choose your own)")
            salt = secrets.token_hex(16)
            users.append(dict(username=name, role=role, salt=salt, hash=_hash(pw, salt), display=name.title()))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(users, f, indent=1)
        os.chmod(path, 0o600)
    with open(path) as f:
        return {u["username"]: u for u in json.load(f)}


USERS = load_users()


def login(username, password):
    now = time.time()
    fails = [t for t in _failures.get(username, []) if now - t < 300]
    if len(fails) >= 5:
        raise HTTPException(429, "too many failed attempts, try again in 5 minutes")
    u = USERS.get(username)
    if not u or not hmac.compare_digest(_hash(password, u["salt"]), u["hash"]):
        _failures[username] = fails + [now]
        raise HTTPException(401, "invalid username or password")
    _failures.pop(username, None)
    token = jwt.encode(dict(sub=username, role=u["role"], exp=int(now + settings.JWT_TTL_MIN * 60)), JWT_SECRET, algorithm="HS256")
    return dict(token=token, user=dict(username=username, role=u["role"], display=u.get("display", username)))


def current_user(request: Request):
    h = request.headers.get("authorization", "")
    token = h[7:] if h.lower().startswith("bearer ") else request.query_params.get("token")
    if not token:
        raise HTTPException(401, "not authenticated")
    try:
        d = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "session expired or invalid")
    return dict(username=d["sub"], role=d["role"])


def require(role):
    def dep(user=Depends(current_user)):
        if ROLES.get(user["role"], 0) < ROLES[role]:
            raise HTTPException(403, f"requires {role} role")
        return user
    return dep
