"""Each user's own memory: the same database, their Firebase user ID as owner."""

import asyncio
import time
from collections.abc import Awaitable, Callable

from mcp.server.auth.middleware.auth_context import get_access_token

from .auth import UID_RE
from .db import Database
from .embeddings import Embedder
from .store import GraphError, GraphStore, writing_app
from .summaries import Summarizer
from .telemetry import app_family, note


class UserStores:
    def __init__(self, db: Database, embedder: Embedder | None = None, summarizer: Summarizer | None = None):
        self.db = db
        self.embedder = embedder
        self.summarizer = summarizer
        self._open: dict[str, GraphStore] = {}

    def for_user(self, uid: str) -> GraphStore:
        if not UID_RE.match(uid or ""):
            raise ValueError("not a usable user ID")
        store = self._open.get(uid)
        if store is None:
            store = self._open[uid] = GraphStore(self.db, owner=uid, embedder=self.embedder, summarizer=self.summarizer)
        return store


NAME_SECONDS = 3600  # how long an app's name is remembered between lookups


class SignedInAgentStore:
    """Stands in for a GraphStore in the MCP server: each call opens the
    memory of the user whose token came with the request (oauth.py), and
    what it saves is marked with the app's name."""

    MAX_AT_ONCE = 8  # one person's AI requests running together

    def __init__(self, users: UserStores, app_name: Callable[[str], Awaitable[str | None]] | None = None):
        self._users = users
        self._app_name = app_name
        self._names: dict[str, tuple[float, str | None]] = {}
        self._running: dict[str, asyncio.Semaphore] = {}

    async def _name_of(self, client_id: str) -> str | None:
        cached = self._names.get(client_id)
        if cached is None or cached[0] < time.monotonic() - NAME_SECONDS:
            if len(self._names) > 1000:
                self._names.clear()
            cached = self._names[client_id] = (
                time.monotonic(),
                await self._app_name(client_id) if self._app_name else None,
            )
        return cached[1]

    def __getattr__(self, name: str):
        async def call(*args, **kwargs):
            token = get_access_token()
            if token is None or not token.subject:
                raise GraphError("Not signed in.")
            app_name = await self._name_of(token.client_id)
            note(user=token.subject, app=app_name, app_family=app_family(app_name), client_id=token.client_id)
            app = writing_app.set(app_name)
            try:
                # So one account's AI can't take every connection.
                gate = self._running.setdefault(token.subject, asyncio.Semaphore(self.MAX_AT_ONCE))
                async with gate:
                    return await getattr(self._users.for_user(token.subject), name)(*args, **kwargs)
            finally:
                writing_app.reset(app)

        return call
