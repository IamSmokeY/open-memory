"""Viewer sign-in with Firebase (Google).

The page signs in with Firebase and posts the ID token; we check it with
Google's keys and hand back a session cookie. Sessions live in the shared
database. Sign-in is off unless a Firebase web config is set.
"""

import hashlib
import re
import secrets
import time
from collections.abc import Callable

import anyio

from .db import Database

SESSION_DAYS = 30
# Firebase Hosting forwards only a cookie with this exact name to Cloud Run.
COOKIE = "__session"
UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class SignInError(Exception):
    """The message is safe to show on the sign-in screen."""


def firebase_verifier(project_id: str) -> Callable[[str], dict]:
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    request = google_requests.Request()

    def verify(token: str) -> dict:
        try:
            return id_token.verify_firebase_token(token, request, audience=project_id)
        except ValueError as exc:
            raise SignInError(f"Couldn't confirm that sign-in ({exc}).") from exc

    return verify


class ViewerAuth:
    def __init__(
        self,
        firebase_config: dict | None,
        db: Database,
        verify: Callable[[str], dict] | None = None,
    ):
        # Firebase web config is public; projectId sets the token audience.
        self.firebase_config = firebase_config or None
        project_id = (firebase_config or {}).get("projectId")
        if firebase_config and not project_id:
            raise ValueError("The Firebase config has no projectId.")
        self._verify = verify or (firebase_verifier(project_id) if project_id else None)
        self.db = db

    @property
    def enabled(self) -> bool:
        return self.firebase_config is not None

    async def sign_in(self, token: str) -> tuple[str, dict]:
        """Check a Firebase ID token; return (session token, profile)."""
        if not self.enabled:
            raise SignInError("Sign-in isn't set up on this server.")
        if not token:
            raise SignInError("No sign-in token was sent.")
        claims = await anyio.to_thread.run_sync(self._verify, token)
        uid = claims.get("sub") or claims.get("user_id") or ""
        if not UID_RE.match(uid):
            raise SignInError("That sign-in has no usable account ID.")
        email = (claims.get("email") or "").lower()
        if not email or not claims.get("email_verified"):
            raise SignInError("That account has no verified email.")
        profile = {"uid": uid, "email": email, "name": claims.get("name") or email, "picture": claims.get("picture")}
        session = secrets.token_urlsafe(32)
        now = time.time()
        async with self.db.tx() as db:
            await db.run(
                "INSERT INTO sessions (token, uid, email, name, picture, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    hash_secret(session),
                    uid,
                    email,
                    profile["name"],
                    profile["picture"],
                    now,
                    now + SESSION_DAYS * 86400,
                ),
            )
        return session, profile

    async def profile(self, session: str | None) -> dict | None:
        if not session:
            return None
        async with self.db.tx(write=False) as db:
            row = await db.one(
                "SELECT uid, email, name, picture, expires_at FROM sessions WHERE token = ?", (hash_secret(session),)
            )
        if not row or row["expires_at"] < time.time():
            return None
        return {k: row[k] for k in ("uid", "email", "name", "picture")}

    async def sign_out(self, session: str | None) -> None:
        if session:
            async with self.db.tx() as db:
                await db.run("DELETE FROM sessions WHERE token = ?", (hash_secret(session),))

    async def cleanup(self) -> None:
        async with self.db.tx() as db:
            await db.run("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
