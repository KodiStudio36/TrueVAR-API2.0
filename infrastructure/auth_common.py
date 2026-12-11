import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from dotenv import load_dotenv
from fastapi import Request

from infrastructure.firebase_client import init_firestore

# Also loaded here (main.py loads it first) so scripts that import this
# module directly get .env too.
load_dotenv()

db = init_firestore()

# No fallback: with a default secret anyone who has read the code could
# forge a session cookie (club ADMIN roles included). Refuse to start.
JWT_SECRET = os.getenv("JWT_SECRET", "")
if len(JWT_SECRET) < 32:
    raise RuntimeError(
        "JWT_SECRET is missing or shorter than 32 characters. Set it in the "
        "environment or .env, e.g.: python -c \"import secrets; print(secrets.token_urlsafe(48))\""
    )
JWT_ALGORITHM = "HS256"
SESSION_COOKIE_NAME = "session"
EXPIRES_IN = timedelta(days=5)


def create_session_jwt(user_data: dict, expires_delta: timedelta) -> str:
    to_encode = user_data.copy()
    expire = datetime.now(timezone.utc) + expires_delta
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_session_jwt(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    except Exception:
        return None


_NO_RETURN_PATHS = ("/login", "/register", "/logout")


def safe_next(value: Optional[str], default: str = "/") -> str:
    """Where to send someone after logging in: only a path on this site
    ("/tournaments/abc#documents"), never another host ("//evil.com",
    "https://…", "/\\evil.com") and never back to the login pages."""
    value = (value or "").strip()
    if (not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(c) < 32 for c in value) or len(value) > 2000):
        return default
    path = value.split("?", 1)[0].split("#", 1)[0].rstrip("/") or "/"
    if path in _NO_RETURN_PATHS:
        return default
    return value


def login_url(request: Request) -> str:
    """/login?next=<this page> — for server-side "log in first" redirects."""
    from urllib.parse import quote
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return "/login?next=" + quote(here, safe="")


async def get_current_user(request: Request) -> Optional[dict]:
    session_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_cookie:
        return None
    return decode_session_jwt(session_cookie)


def get_admin_club_id(user: Optional[dict]) -> Optional[str]:
    roles = (user or {}).get("roles", {})
    for club_id, role in roles.items():
        if role == "ADMIN":
            return club_id
    return None


def get_user_roles(uid: str) -> dict:
    perms_docs = db.collection("user_permissions").where("uid", "==", uid).stream()
    roles = {}
    for doc in perms_docs:
        data = doc.to_dict()
        roles[data.get("clubId")] = data.get("role", "COACH")
    return roles