"""One owner's memory graph: nodes and edges as separate rows.

Each edge is stored once and indexed at both ends; nothing loads the whole
graph. Every query carries `owner = ?`. Stale revisions raise `Conflict`,
repeating a link is a no-op, and deleting a node deletes its edges.
"""

import asyncio
import json
import logging
import random
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime
from typing import Any

from .db import Conn, Database
from .embeddings import Embedder, cosine, from_blob, memory_text, to_blob, to_pg
from .summaries import (
    MAX_MEMORIES,
    RANGES,
    Summarizer,
    SummaryError,
    day_start,
    fingerprint,
    range_heading,
    subject_heading,
)

log = logging.getLogger("open_memory")
_FILLING: dict[tuple[int, str], asyncio.Task] = {}  # (database, owner) -> its vector fill
_FILL_AGAIN: set[tuple[int, str]] = set()  # asked for while running, which may have looked already
_FILL_PAUSED: dict[int, float] = {}  # embedder -> until when: it failed every memory on its last fill
FILL_PAUSE_SECONDS = 300

STATUSES = ("active", "superseded", "archived", "done", "dropped")
# Closed plans remain searchable history, but are not open or duplicate candidates.
CLOSED = ("done", "dropped")
CURRENT = ("active", *CLOSED)  # true now: links and insights may land on these
SHOWN = "n.status IN ('active', 'done', 'dropped')"  # what reads return unless asked for more
# Links only the server makes; memory_link refuses them ("about" stays open for re-pointing).
OVERVIEW_RECENT = 5  # newest memories in the overview; memory_search lists more
SERVER_LINKS = ("updates", "extends", "derived_from", "supported_by", "is_a", "has")
MEMORY_TYPES = ("fact", "preference", "decision", "plan", "event", "insight")
DIRECTIONS = ("out", "in", "both")

CONTENT_REQUIRED_KINDS = ("memory", "source")

MAX_LABEL = 200
MAX_TITLE = 80
MAX_SUMMARY = 1_000
MAX_CONTENT = 100_000
MAX_PROPERTIES_BYTES = 16_000
MAX_ALIASES = 20
MAX_REMEMBER = 20  # memories per remember call
SEARCH_FILL = 20  # memories without a vector that one search embeds on the way
MAX_QUERY = 500  # characters in a search
MAX_QUERY_WORDS = 32  # distinct words a search matches on
MAX_EXPORT_EDGES = 20_000  # links the viewer's graph draws at most
MAX_DATE = 40  # valid_from / valid_to: an ISO date or timestamp
MAX_ABOUT = 10  # things one memory is about, as named in remember
MAX_ABOUT_IDS = 20  # ...and in total, including what a replacement inherits

DEFAULT_DEPTH = 1
MAX_DEPTH = 3
DEFAULT_MAX_NODES = 50
MAX_EDGES = 100
MAX_EXAMINED_EDGES = 1_000
HARD_MAX_NODES = 200

MAX_PAGE = 200

# Change log kept for viewers catching up; further behind, they reload.
CHANGES_KEEP_SECONDS = 3 * 86400
MAX_CHANGES = 1_000

# The AI app behind the current request (set per MCP call), saved as created_by.
writing_app: ContextVar[str | None] = ContextVar("open_memory_writing_app", default=None)

ROOT_ID = "root"
ME_ID = "me"

# Only Root and Me are fixed; spaces and hubs are created when needed.
SPACE_TYPE = "space"

_HUB_NAMES = {
    "person": "People",
    "organization": "Organizations",
    "company": "Organizations",
    "project": "Projects",
    "app": "Apps",
    "account": "Accounts",
    "place": "Places",
    "product": "Tools",
    "tool": "Tools",
    "device": "Devices",
    "machine": "Devices",
}

_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_UPDATABLE_NODE_FIELDS = (
    "type",
    "label",
    "aliases",
    "summary",
    "content",
    "properties",
    "status",
    "valid_from",
    "valid_to",
)


class GraphError(Exception):
    """Base for errors a caller can act on; the message says how."""


class NotFound(GraphError):
    pass


class InvalidInput(GraphError):
    pass


class Conflict(GraphError):
    def __init__(self, message: str, current_revision: int):
        super().__init__(message)
        self.current_revision = current_revision


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _new_id() -> str:
    # UUIDv7 provides stable creation-order pagination.
    return uuid.uuid7().hex


def _norm_name(name: str) -> str:
    return " ".join(name.casefold().split())


def _norm_type(value: str, field: str = "type") -> str:
    norm = re.sub(r"[\s\-]+", "_", (value or "").strip().lower())
    if not _TYPE_RE.match(norm):
        raise InvalidInput(
            f"{field} {value!r} must be a short name of letters, digits and "
            "underscores, starting with a letter (e.g. 'person', 'works_at')."
        )
    return norm


def _check_properties(props: Any) -> str:
    if props is None:
        props = {}
    if not isinstance(props, dict):
        raise InvalidInput("properties must be a JSON object.")
    encoded = json.dumps(props, ensure_ascii=False, sort_keys=True)
    if len(encoded.encode()) > MAX_PROPERTIES_BYTES:
        raise InvalidInput(
            f"properties is over {MAX_PROPERTIES_BYTES} bytes; put long text in content or in a separate node."
        )
    return encoded


def _check_text(value: str | None, field: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidInput(f"{field} must be text.")
    if len(value) > limit:
        raise InvalidInput(f"{field} is over {limit} characters.")
    return value


def _check_title(label: str, content: str | None) -> None:
    if len(label) > MAX_TITLE:
        raise InvalidInput(
            f"label is {len(label)} characters; make it a short title of at most {MAX_TITLE} "
            '(e.g. "Friday\'s backend stack") and put the detail in content.'
        )
    if content is not None and " ".join(content.split()).casefold() == " ".join(label.split()).casefold():
        raise InvalidInput("content repeats the label; the label is a title, content says the memory in full.")


_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?Z)?$")


def _check_utc(value: Any, field: str) -> str:
    """A UTC date or time, the only kind agents send: 2026-10-24 or
    2026-10-24T18:00Z. Returned as given, once it's known to be real."""
    if not isinstance(value, str) or not _UTC_RE.match(value):
        raise InvalidInput(f"{field} is a UTC date or time, e.g. 2026-10-24 or 2026-10-24T18:00Z (ending in Z).")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00") if "T" in value else value)
    except ValueError:
        raise InvalidInput(f"{field}: {value!r} is not a real date.") from None
    return value


def _stored_time(value: str) -> str:
    """A UTC date or time in the form created_at is stored in, for comparing."""
    when = datetime.fromisoformat(value.replace("Z", "+00:00")) if "T" in value else datetime.fromisoformat(value)
    return when.replace(tzinfo=UTC).isoformat(timespec="milliseconds")


def _utc(stored: str | None) -> str | None:
    """A stored time as agents see it: 2026-10-25T11:04:58Z."""
    return stored[:19] + "Z" if stored else None


def _check_date(value: Any, field: str) -> str | None:
    if value in (None, ""):
        return None
    return _check_utc(value, field)


def _check_aliases(aliases: Any) -> list[str]:
    if aliases is None:
        return []
    if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
        raise InvalidInput("aliases must be a list of strings.")
    cleaned = list(dict.fromkeys(a.strip() for a in aliases if a.strip()))
    if len(cleaned) > MAX_ALIASES:
        raise InvalidInput(f"at most {MAX_ALIASES} aliases.")
    return cleaned


def _clamp(value: int | None, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    return max(low, min(int(value), high))


def _node_row(row, include_content: bool = True) -> dict:
    node = {
        "id": row["id"],
        "kind": row["kind"],
        "type": row["type"],
        "label": row["label"],
        "aliases": json.loads(row["aliases"]),
        "summary": row["summary"],
        "properties": json.loads(row["properties"]),
        "status": row["status"],
        "valid_from": row["valid_from"],
        "valid_to": row["valid_to"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_by": row["created_by"],
        "revision": row["revision"],
    }
    if include_content:
        node["content"] = row["content"]
    return node


def _preview(row) -> dict:
    """What lists and traversals return: enough to decide what to open."""
    out = {
        "id": row["id"],
        "kind": row["kind"],
        "type": row["type"],
        "label": row["label"],
        "status": row["status"],
        "revision": row["revision"],
        "created_at": _utc(row["created_at"]),
    }
    for key in ("summary", "valid_from", "valid_to"):
        if row[key]:
            out[key] = row[key]
    if row["type"] == "insight" and json.loads(row["properties"]).get("stale"):
        out["stale"] = True  # drawn from a memory since replaced
    return out


REVIEW_STALE = (
    "These insights were drawn from the memory you replaced and are now marked stale. "
    "Check each against the new fact. If it still holds, remember it again as an insight "
    "drawn from current memories: with the same wording it's re-confirmed in place (same id); "
    "reworded, it's a new insight, so then forget the stale one. If it no longer holds, forget it."
)

# Duplicate threshold: observed restatements scored 0.80-0.88, replacements around 0.90.
DUPLICATE_FLOOR = 0.80
DUPLICATE_LIMIT = 3
NOT_SAVED_DUPLICATE = (
    "Some memories weren't saved: each is close to memories already saved about the same thing "
    "(duplicate_of). If yours is a newer version of one, remember it again with replaces=<id>; if it "
    "adds detail, with extends=<id>; if it's already covered, leave it. If it's really a different "
    "thing, remember it again with force=true."
)

# Decay events with age; facts, preferences, and decisions retain their weight.
EVENT_HALF_LIFE = 30
EVENT_FLOOR = 0.25
CLOSED_WEIGHT = 0.3  # a done or dropped plan
OVERDUE_HINT = (
    "Some open plans are past their due date (overdue). When it fits the conversation, ask the user "
    'whether each is done: memory_edit status "done" or "dropped", or a new valid_to.'
)

RELATED_LIMIT = 5  # related memories listed per saved memory
RELATED_CANDIDATES = 8
RELATED_FLOOR = 0.45  # similarity below which a memory isn't worth listing
RELATED_CHARS = 280  # of each related memory's text
OPEN_PLANS = 6  # open plans listed per saved memory, beside the related ones
SEARCH_FLOOR = 0.30  # weakest meaning match a search returns
RRF_K = 60  # reciprocal rank fusion's usual constant
FIND_DEPTH = 60  # candidates taken from each list before merging
MAX_KEYWORDS = 5
MAX_KEYWORD = 40
STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "but",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "s",
        "she",
        "so",
        "that",
        "the",
        "their",
        "them",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "you",
        "your",
        "user",
        "users",
        "about",
        "into",
        "there",
    ]
)

FOUND_WORDS = 500  # of a memory's text in search and list results
FOUND_CHARS = 4000  # and at most this much, for text with few spaces


def _found(row) -> dict:
    """A search or list result: the preview, plus a memory's text (up to
    FOUND_WORDS words) so it can be used without a second call."""
    hit = _preview(row)
    text = row["content"] if row["kind"] == "memory" else None
    if text:
        words = text.split()
        short = " ".join(words[:FOUND_WORDS]) if len(words) > FOUND_WORDS else text
        short = short[:FOUND_CHARS]
        if short != text:
            hit["content"] = short.rstrip() + " …"
            hit["truncated"] = True
        else:
            hit["content"] = text
    return hit


def _related_entry(row, similarity: float | None) -> dict:
    text = row["content"] or ""
    entry = {
        "id": row["id"],
        "label": row["label"],
        "content": text if len(text) <= RELATED_CHARS else text[:RELATED_CHARS].rstrip() + " …",
    }
    if similarity is not None:
        entry["similarity"] = round(similarity, 2)
    return entry


def _fade(row, today: date) -> float:
    """How much a memory still weighs in search: old events and closed plans less."""
    if row["kind"] != "memory":
        return 1.0
    if row["status"] in CLOSED:
        return CLOSED_WEIGHT
    if row["type"] == "event":
        try:
            when = date.fromisoformat((row["valid_from"] or row["created_at"])[:10])
        except ValueError:  # a date saved before dates were checked: left at full weight
            return 1.0
        return min(1.0, max(EVENT_FLOOR, 0.5 ** ((today - when).days / EVENT_HALF_LIFE)))
    return 1.0


def _fused(lists: list[tuple[list, float, str]], seen: set, similarity: dict) -> list[dict]:
    """Reciprocal rank fusion: a node found by several lists rises; each
    keeps the label of the first list (strongest) that found it. Old events
    and closed plans count for less (_fade)."""
    today = datetime.now(UTC).date()
    scores: dict[str, float] = {}
    rows: dict[str, Any] = {}
    match: dict[str, str] = {}
    for ranked, weight, label in lists:
        for rank, row in enumerate(ranked, 1):
            if row["id"] in seen:
                continue
            scores[row["id"]] = scores.get(row["id"], 0.0) + weight * _fade(row, today) / (RRF_K + rank)
            rows.setdefault(row["id"], row)
            match.setdefault(row["id"], label)
    out = []
    for node_id in sorted(scores, key=lambda i: (scores[i], i), reverse=True):
        hit = {**_found(rows[node_id]), "match": match[node_id]}
        if node_id in similarity:
            hit["similarity"] = round(similarity[node_id], 2)
        out.append(hit)
    return out


def _filters(kind: str | None, type: str | None, include_inactive: bool) -> tuple[str, list]:
    filters, args = [], []
    if kind:
        filters.append("n.kind = ?")
        args.append(kind)
    if type:
        filters.append("n.type = ?")
        args.append(_norm_type(type))
    if not include_inactive:
        filters.append(SHOWN)
    return "".join(f" AND {f}" for f in filters), args


def _check_keywords(keywords: Any) -> list[str]:
    if keywords is None:
        return []
    if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
        raise InvalidInput("keywords is a list of words or names.")
    cleaned = list(dict.fromkeys(k.strip() for k in keywords if k.strip()))
    if len(cleaned) > MAX_KEYWORDS:
        raise InvalidInput(f"at most {MAX_KEYWORDS} keywords.")
    if any(len(k) > MAX_KEYWORD for k in cleaned):
        raise InvalidInput(f"a keyword is at most {MAX_KEYWORD} characters; put sentences in query.")
    return cleaned


def _when(at: float | str, with_time: bool = False) -> str:
    if isinstance(at, str):  # a node's ISO timestamp
        return at[:10]
    return time.strftime("%Y-%m-%d %H:%M UTC" if with_time else "%Y-%m-%d", time.gmtime(at))


def _root_text(props: dict, created_at: str) -> str:
    """Root's content: the account and its apps, as an agent reads it."""
    lines = []
    if account := props.get("account"):
        lines.append(
            f"Account: signed in with {account['email']} (user ID {account['user_id']}), since {_when(created_at)}."
        )
    apps = props.get("connected_apps") or []
    lines.append("Connected AI apps:" if apps else "No AI apps connected.")
    for app in apps:
        named = f"{app['name']} ({app['label']})" if app.get("label") else app["name"]
        lines.append(f"- {named}, connected {_when(app['connected_at'], with_time=True)}")
    return "\n".join(lines)


def _viewer_node(row) -> dict:
    """A node as the viewer draws it: the preview plus what the feed shows."""
    node = _preview(row) | {"created_at": row["created_at"], "created_by": row["created_by"]}
    if row["kind"] == "memory":
        node["excerpt"] = (row["content"] or "")[:280]
    if row["type"] == "insight":
        node["confidence"] = json.loads(row["properties"]).get("confidence")
    return node


def _edge_row(row) -> dict:
    return {
        "id": row["id"],
        "from_id": row["from_id"],
        "to_id": row["to_id"],
        "type": row["type"],
        "properties": json.loads(row["properties"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_by": row["created_by"],
        "revision": row["revision"],
    }


def _search_words(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"\w+", text)))[:MAX_QUERY_WORDS]


def _fts_query(text: str, prefix: bool = False) -> str:
    # Quoted, so user text is never FTS syntax; prefix matches as you type.
    words = _search_words(text)
    terms = [f'"{w}"' for w in words]
    if prefix and terms:
        terms[-1] += "*"
    return " OR ".join(terms)


# Snippet match marks: control characters, never in real text.
SNIPPET_OPEN, SNIPPET_CLOSE = "\x02", "\x03"


class GraphStore:
    """One owner's memory, in a database shared by every owner."""

    def __init__(
        self,
        db: Database,
        owner: str = "local",
        embedder: Embedder | None = None,
        summarizer: Summarizer | None = None,
    ):
        self.db = db
        self.owner = owner
        self.embedder = embedder
        self.summarizer = summarizer
        self._summary_locks: dict[str, asyncio.Lock] = {}
        self._ready = False
        self._ready_lock = asyncio.Lock()

    async def _ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._ready_lock:
            if self._ready:
                return
            self._ready = True
            try:
                await self.ensure_base_nodes()
            except BaseException:
                self._ready = False
                raise

    @asynccontextmanager
    async def _tx(self) -> AsyncIterator[Conn]:
        """A write: viewers of this memory hear about it once it commits."""
        await self._ensure_ready()
        # Queue before taking a connection, so one person can't hold the pool.
        async with self.db.owner_turn(self.owner), self.db.tx() as db:
            if db.kind == "postgres":
                # Across servers too, so change numbers follow commit order.
                await db.one("SELECT pg_advisory_xact_lock(hashtext(?))", (self.owner,))
            yield db
            if random.random() < 0.02:  # noqa: S311 - now and then, drop old log entries (not security)
                await db.run(
                    "DELETE FROM changes WHERE owner = ? AND at < ?",
                    (self.owner, time.time() - CHANGES_KEEP_SECONDS),
                )

    async def _changed(self, db: Conn, kind: str, item_id: str, op: str = "upsert") -> None:
        await db.run(
            "INSERT INTO changes (owner, kind, item_id, op, at) VALUES (?, ?, ?, ?, ?)",
            (self.owner, kind, item_id, op, time.time()),
        )

    @asynccontextmanager
    async def _read(self) -> AsyncIterator[Conn]:
        await self._ensure_ready()
        async with self.db.tx(write=False) as db:
            yield db

    #  Base structure

    async def ensure_base_nodes(self) -> None:
        """Create Root and Me if missing. Idempotent."""
        async with self._tx() as db:
            if await db.one("SELECT 1 FROM nodes WHERE owner = ? AND id = ?", (self.owner, ROOT_ID)):
                return
            await self._insert_node(
                db,
                kind="entity",
                type="root",
                label="Root",
                summary="Entry point. Walk out from here to find base entities.",
                created_by="system",
                node_id=ROOT_ID,
            )
            await self._insert_node(
                db,
                kind="entity",
                type="person",
                label="Me",
                aliases=["me", "owner"],
                summary="The owner of this memory.",
                created_by="system",
                node_id=ME_ID,
            )
            await self._insert_edge(db, ROOT_ID, ME_ID, "has", created_by="system")

    async def update_root(self, account: dict | None = None, apps: list[dict] | None = None) -> None:
        """Root carries the account (user ID, email) and the AI apps connected
        to it, kept by the server on sign-in, connect and disconnect."""
        async with self._tx() as db:
            row = await self._get_node_row(db, ROOT_ID)
            before = json.loads(row["properties"])
            props = dict(before)
            if account is not None:
                props["account"] = account
            if apps is not None:
                props["connected_apps"] = apps
            content = _root_text(props, row["created_at"])
            if props != before or content != row["content"]:
                await self._update_node(db, ROOT_ID, row["revision"], {"properties": props, "content": content})

    async def list_spaces(self) -> dict:
        """Every space with the hubs directly inside it."""
        async with self._read() as db:
            spaces = await db.all(
                "SELECT * FROM nodes WHERE owner = ? AND type = ? ORDER BY label",
                (self.owner, SPACE_TYPE),
            )
            out = []
            for sp in spaces:
                hubs = await db.all(
                    "SELECT n.* FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.to_id "
                    "WHERE e.owner = ? AND e.from_id = ? AND e.type = 'has' ORDER BY n.label",
                    (self.owner, sp["id"]),
                )
                out.append({**_preview(sp), "hubs": [_preview(h) for h in hubs]})
            loose = await db.all(
                "SELECT n.* FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.to_id "
                "WHERE e.owner = ? AND e.from_id = ? AND e.type = 'has' AND n.type = 'category' "
                "ORDER BY n.label",
                (self.owner, ROOT_ID),
            )
        return {"spaces": out, "hubs_outside_spaces": [_preview(h) for h in loose]}

    #  Nodes

    async def _get_node_row(self, db: Conn, node_id: str) -> dict:
        row = await db.one("SELECT * FROM nodes WHERE owner = ? AND id = ?", (self.owner, node_id))
        if row is None:
            raise NotFound(f"node {node_id!r} does not exist.")
        return row

    async def _index_names(self, db, node_id: str, label: str, aliases: list[str]) -> None:
        await db.run("DELETE FROM node_names WHERE owner = ? AND node_id = ?", (self.owner, node_id))
        names = {_norm_name(n) for n in [label, *aliases] if n.strip()}
        await db.many(
            "INSERT INTO node_names (owner, name, node_id) VALUES (?, ?, ?)",
            [(self.owner, n, node_id) for n in names],
        )

    async def _index_text(self, db, row) -> None:
        # Postgres indexes the row itself; SQLite keeps a separate table.
        if db.kind != "sqlite":
            return
        await db.run("DELETE FROM node_text WHERE owner = ? AND node_id = ?", (self.owner, row["id"]))
        await db.run(
            "INSERT INTO node_text (owner, node_id, label, aliases, summary, content) VALUES (?, ?, ?, ?, ?, ?)",
            (
                self.owner,
                row["id"],
                row["label"],
                " ".join(json.loads(row["aliases"])),
                row["summary"] or "",
                row["content"] or "",
            ),
        )

    #  Vectors (search by meaning)

    async def _embed(self, texts: list[str]) -> list[list[float]] | None:
        if self.embedder is None or not texts:
            return None
        return await self.embedder.embed(texts)

    async def _save_vector(self, db: Conn, node_id: str, vector: list[float], revision: int | None = None) -> None:
        """Store a memory's vector; with revision, only if it is still that
        version (a vector made for older text is never kept)."""
        pg = db.kind == "postgres"
        await db.run(
            "INSERT INTO memory_vectors (owner, node_id, model, embedding, updated_at) "
            f"SELECT owner, id, ?, {'?::halfvec' if pg else '?'}, ? FROM nodes WHERE owner = ? AND id = ?"
            + (" AND revision = ?" if revision is not None else "")
            + " ON CONFLICT (owner, node_id) DO UPDATE SET model = excluded.model, "
            "embedding = excluded.embedding, updated_at = excluded.updated_at",
            [
                self.embedder.model_id,
                to_pg(vector) if pg else to_blob(vector),
                _now(),
                self.owner,
                node_id,
                *([revision] if revision is not None else []),
            ],
        )

    async def _unembedded(self, db: Conn, limit: int) -> list[dict]:
        """Up to limit of this owner's memories with no vector from this model."""
        return await db.all(
            "SELECT n.id, n.label, n.content, n.revision FROM nodes n "
            "LEFT JOIN memory_vectors v ON v.owner = n.owner AND v.node_id = n.id AND v.model = ? "
            "WHERE n.owner = ? AND n.kind = 'memory' AND v.node_id IS NULL ORDER BY n.created_at DESC LIMIT ?",
            (self.embedder.model_id, self.owner, limit),
        )

    def _fill_vectors_later(self) -> None:
        """A save went without its vector (the provider failed or was slow):
        fill this owner's missing ones in the background, once it commits. A
        slow call is still finishing, and this picks its answer up."""
        key = (id(self.db), self.owner)
        if self.embedder is None or _FILL_PAUSED.get(id(self.embedder), 0) > time.monotonic():
            return
        if key in _FILLING:
            _FILL_AGAIN.add(key)
        else:
            _FILLING[key] = asyncio.create_task(self._fill_vectors(key))

    async def _fill_vectors(self, key: tuple[int, str]) -> None:
        from .backfill import backfill  # it builds stores, so imported here

        try:
            result = await backfill(self.db, self.embedder, owner=self.owner)
            if result["failed"]:
                log.warning("%d memories still have no vector; a later search or save tries again", result["failed"])
            if result["failed"] and not result["embedded"]:  # the provider is down: don't retry on every call
                _FILL_PAUSED[id(self.embedder)] = time.monotonic() + FILL_PAUSE_SECONDS
        except Exception:
            log.exception("filling missing vectors failed")
        finally:
            _FILLING.pop(key, None)
            if key in _FILL_AGAIN:
                _FILL_AGAIN.discard(key)
                self._fill_vectors_later()

    async def _nearest(
        self, db: Conn, vectors: list[list[float]], limit: int, floor: float, extra: str = "", args: list | None = None
    ) -> list[list[tuple[dict, float]]]:
        """For each vector, this owner's closest memories as (row, similarity),
        best first, at or above floor. extra filters on n. (kind, type, status)."""
        if not vectors or self.embedder is None:
            return [[] for _ in vectors]
        args = args or []
        model = self.embedder.model_id
        if db.kind == "postgres":
            out = []
            for vector in vectors:
                rows = await db.all(
                    "WITH q AS MATERIALIZED (SELECT ?::halfvec AS e) "
                    "SELECT n.*, 1 - (v.embedding <=> q.e) AS similarity "
                    "FROM q, memory_vectors v JOIN nodes n ON n.owner = v.owner AND n.id = v.node_id "
                    f"WHERE v.owner = ? AND v.model = ? AND n.kind = 'memory'{extra} "
                    "ORDER BY v.embedding <=> q.e LIMIT ?",
                    [to_pg(vector), self.owner, model, *args, limit],
                )
                out.append([(r, float(r["similarity"])) for r in rows if r["similarity"] >= floor])
            return out
        rows = await db.all(
            "SELECT n.*, v.embedding FROM memory_vectors v JOIN nodes n ON n.owner = v.owner AND n.id = v.node_id "
            f"WHERE v.owner = ? AND v.model = ? AND n.kind = 'memory'{extra}",
            [self.owner, model, *args],
        )
        stored = [(r, from_blob(r["embedding"])) for r in rows]
        out = []
        for vector in vectors:
            scored = sorted(((r, cosine(vector, e)) for r, e in stored), key=lambda x: x[1], reverse=True)
            out.append([(r, sim) for r, sim in scored[:limit] if sim >= floor])
        return out

    async def _insert_node(
        self,
        db: Conn,
        *,
        kind: str,
        type: str,
        label: str,
        content: str | None = None,
        summary: str | None = None,
        aliases: list[str] | None = None,
        properties: dict | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        created_by: str | None = None,
        node_id: str | None = None,
        vector: list[float] | None = None,
    ) -> dict:
        type = _norm_type(type)
        label = (_check_text(label, "label", MAX_LABEL) or "").strip()
        if not label:
            raise InvalidInput("label is required.")
        summary = _check_text(summary, "summary", MAX_SUMMARY)
        content = _check_text(content, "content", MAX_CONTENT)
        if kind in CONTENT_REQUIRED_KINDS and not (content or "").strip():
            raise InvalidInput(f"{kind} nodes need content.")
        if kind in CONTENT_REQUIRED_KINDS:
            _check_title(label, content)
        aliases = _check_aliases(aliases)
        props = _check_properties(properties)
        valid_from, valid_to = _check_date(valid_from, "valid_from"), _check_date(valid_to, "valid_to")
        now = _now()
        node_id = node_id or _new_id()
        await db.run(
            "INSERT INTO nodes (owner, id, kind, type, label, aliases, summary, content, "
            "properties, status, valid_from, valid_to, created_at, updated_at, "
            "created_by, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, 1)",
            (
                self.owner,
                node_id,
                kind,
                type,
                label,
                json.dumps(aliases, ensure_ascii=False),
                summary,
                content,
                props,
                valid_from or None,
                valid_to or None,
                now,
                now,
                created_by or writing_app.get() or "agent",
            ),
        )
        row = await self._get_node_row(db, node_id)
        await self._index_names(db, node_id, label, aliases)
        await self._index_text(db, row)
        if vector is not None and self.embedder is not None:
            await self._save_vector(db, node_id, vector)
        await self._changed(db, "node", node_id)
        return _node_row(row)

    async def get_nodes(self, ids: list[str], include_content: bool = True) -> dict:
        if not ids:
            raise InvalidInput("give at least one node id.")
        if len(ids) > MAX_PAGE:
            raise InvalidInput(f"at most {MAX_PAGE} ids per call.")
        async with self._read() as db:
            marks = ",".join("?" * len(ids))
            rows = await db.all(f"SELECT * FROM nodes WHERE owner = ? AND id IN ({marks})", [self.owner, *ids])
        found = {r["id"]: _node_row(r, include_content) for r in rows}
        return {
            "nodes": [found[i] for i in dict.fromkeys(ids) if i in found],
            "missing": [i for i in dict.fromkeys(ids) if i not in found],
        }

    async def _update_node(
        self, db, node_id: str, expected_revision: int, changes: dict, vector: tuple[str, list[float]] | None = None
    ) -> dict:
        """vector: (the text it was made from, the vector), kept only if that is
        still the memory's text after this change."""
        row = await self._get_node_row(db, node_id)
        old_text = memory_text(row["label"], row["content"])
        if row["revision"] != expected_revision:
            raise Conflict(
                f"node {node_id!r} is at revision {row['revision']}, not {expected_revision}. Re-read it and retry.",
                row["revision"],
            )
        unknown = set(changes) - set(_UPDATABLE_NODE_FIELDS)
        if unknown:
            raise InvalidInput(f"cannot update {', '.join(sorted(unknown))}.")
        if not changes:
            raise InvalidInput("nothing to update.")

        new = {k: row[k] for k in _UPDATABLE_NODE_FIELDS}
        new["aliases"] = json.loads(row["aliases"])
        for key, value in changes.items():
            match key:
                case "type":
                    new[key] = _norm_type(value)
                case "label":
                    new[key] = (_check_text(value, key, MAX_LABEL) or "").strip()
                    if not new[key]:
                        raise InvalidInput("label cannot be empty.")
                case "summary":
                    new[key] = _check_text(value, key, MAX_SUMMARY) or None
                case "content":
                    new[key] = _check_text(value, key, MAX_CONTENT) or None
                case "aliases":
                    new[key] = _check_aliases(value)
                case "properties":
                    _check_properties(value)
                    new[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
                case "status":
                    if value not in STATUSES:
                        raise InvalidInput(f"status must be one of {', '.join(STATUSES)}.")
                    if value in CLOSED and row["status"] not in ("active", *CLOSED):
                        raise InvalidInput("only a current plan can be marked done or dropped.")
                    new[key] = value
                case "valid_from" | "valid_to":
                    new[key] = _check_date(value, key)
        if new["status"] in CLOSED and (row["kind"] != "memory" or new["type"] != "plan"):
            raise InvalidInput("only plans are done or dropped; archive anything else.")
        if row["kind"] in CONTENT_REQUIRED_KINDS and not (new["content"] or "").strip():
            raise InvalidInput(f"{row['kind']} nodes need content.")
        if row["kind"] in CONTENT_REQUIRED_KINDS and {"label", "content"} & set(changes):
            _check_title(new["label"], new["content"])

        changed = await db.run(
            "UPDATE nodes SET type = ?, label = ?, aliases = ?, summary = ?, "
            "content = ?, properties = ?, status = ?, valid_from = ?, valid_to = ?, "
            "updated_at = ?, revision = revision + 1 "
            "WHERE owner = ? AND id = ? AND revision = ?",
            (
                new["type"],
                new["label"],
                json.dumps(new["aliases"], ensure_ascii=False),
                new["summary"],
                new["content"],
                new["properties"],
                new["status"],
                new["valid_from"],
                new["valid_to"],
                _now(),
                self.owner,
                node_id,
                expected_revision,
            ),
        )
        if changed != 1:
            current = (await self._get_node_row(db, node_id))["revision"]
            raise Conflict(f"node {node_id!r} just changed (now revision {current}). Re-read it and retry.", current)
        row = await self._get_node_row(db, node_id)
        await self._index_names(db, node_id, row["label"], json.loads(row["aliases"]))
        await self._index_text(db, row)
        text = memory_text(row["label"], row["content"])
        if row["kind"] == "memory" and text != old_text:
            await db.run("DELETE FROM memory_vectors WHERE owner = ? AND node_id = ?", (self.owner, node_id))
            if vector is not None and self.embedder is not None and vector[0] == text:
                await self._save_vector(db, node_id, vector[1])
        await self._changed(db, "node", node_id)
        return _node_row(row)

    async def delete_node(self, node_id: str) -> dict:
        if node_id == ROOT_ID:
            raise InvalidInput("the root node cannot be deleted.")
        async with self._tx() as db:
            await self._get_node_row(db, node_id)
            edge_ids = [
                r["id"]
                for r in await db.all(
                    "SELECT id FROM edges WHERE owner = ? AND (from_id = ? OR to_id = ?)",
                    (self.owner, node_id, node_id),
                )
            ]
            if db.kind == "sqlite":
                await db.run("DELETE FROM node_text WHERE owner = ? AND node_id = ?", (self.owner, node_id))
            await db.run(
                "DELETE FROM summaries WHERE owner = ? AND key IN "
                "(SELECT key FROM summary_sources WHERE owner = ? AND node_id = ?)",
                (self.owner, self.owner, node_id),
            )
            await db.run("DELETE FROM nodes WHERE owner = ? AND id = ?", (self.owner, node_id))
            await self._changed(db, "node", node_id, "delete")
            for edge_id in edge_ids:
                await self._changed(db, "edge", edge_id, "delete")
            return {"deleted_node_id": node_id, "deleted_edge_ids": edge_ids}

    #  How memories relate: updates (replaces), extends, derived_from

    async def _memory_row(self, db, node_id: str, role: str) -> dict:
        row = await self._get_node_row(db, node_id)
        if row["kind"] != "memory":
            raise InvalidInput(f"{role} {node_id!r} is a {row['kind']}, not a memory.")
        return row

    async def _about_targets(self, db, node_ids: list[str]) -> list[str]:
        marks = ",".join("?" * len(node_ids))
        rows = await db.all(
            f"SELECT DISTINCT to_id FROM edges WHERE owner = ? AND type = 'about' AND from_id IN ({marks})",
            [self.owner, *node_ids],
        )
        return [r["to_id"] for r in rows]

    async def _link_about(self, db, node_id: str, about_ids: list[str]) -> list[dict]:
        if len(set(about_ids)) > MAX_ABOUT_IDS:
            raise InvalidInput(f"a memory is about at most {MAX_ABOUT_IDS} things.")
        return [(await self._insert_edge(db, node_id, t, "about"))["edge"] for t in dict.fromkeys(about_ids)]

    async def replace_memory(
        self,
        old_id: str,
        *,
        label: str,
        content: str,
        type: str | None = None,
        summary: str | None = None,
        properties: dict | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        about_ids: list[str] | None = None,
        vector: list[float] | None = None,
    ) -> dict:
        """New memory --updates--> old; old marked superseded.

        Without about_ids the new memory inherits the old one's `about`
        links, so it lands where the old one was. It takes over the old
        one's other links too (see _carry_links).
        """
        async with self._tx() as db:
            old = await self._memory_row(db, old_id, "old_id")
            if old["status"] == "superseded":
                raise InvalidInput(f"memory {old_id!r} was already replaced.")
            about = about_ids if about_ids is not None else await self._about_targets(db, [old_id])
            new = await self._insert_node(
                db,
                kind="memory",
                type=type or old["type"],
                label=label,
                content=content,
                summary=summary,
                properties=properties,
                valid_from=valid_from,
                valid_to=valid_to,
                vector=vector,
            )
            old_node = await self._update_node(db, old_id, old["revision"], {"status": "superseded"})
            affected = [
                r["from_id"]
                for r in await db.all(
                    "SELECT e.from_id FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
                    "WHERE e.owner = ? AND e.type = 'derived_from' AND e.to_id = ? AND n.status = 'active'",
                    (self.owner, old_id),
                )
            ]
            edge = (await self._insert_edge(db, new["id"], old_id, "updates"))["edge"]
            about_edges = await self._link_about(db, new["id"], about)
            await self._carry_links(db, old_id, new["id"], new["type"])
            await self._mark_stale(db, affected)
            return {
                "new_node": new,
                "old_node": old_node,
                "edge": edge,
                "about_edges": about_edges,
                "insights_to_review": affected,
            }

    async def _mark_stale(self, db: Conn, insight_ids: list[str]) -> None:
        """An insight is stale while any memory it was drawn from has been
        replaced; set or clear the mark on these to match."""
        for insight_id in dict.fromkeys(insight_ids):
            ins = await self._get_node_row(db, insight_id)
            if ins["type"] != "insight" or ins["status"] != "active":
                continue
            replaced = await db.one(
                "SELECT 1 FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.to_id "
                "WHERE e.owner = ? AND e.from_id = ? AND e.type = 'derived_from' AND n.status = 'superseded'",
                (self.owner, insight_id),
            )
            props = json.loads(ins["properties"])
            if bool(replaced) == bool(props.get("stale")):
                continue
            if replaced:
                props["stale"] = True
            else:
                props.pop("stale", None)
            await self._update_node(db, insight_id, ins["revision"], {"properties": props})

    async def _carry_links(self, db: Conn, old_id: str, new_id: str, new_type: str) -> None:
        """A replacement takes over its old version's links: what pointed at
        the old one (memories adding detail, links apps made) also points at
        the new one, and what the old one pointed at, apart from its topics
        and replacement chain, is copied over. Insights drawn from it keep
        their basis: the new fact may contradict them, so they're marked
        stale instead. The old version keeps its own links, as history and so
        undoing the replace loses nothing."""
        links = await db.all(
            "SELECT from_id, to_id, type, properties, created_by FROM edges WHERE owner = ? AND type <> 'updates' "
            "AND ((to_id = ? AND from_id <> ? AND type <> 'derived_from') "
            "OR (from_id = ? AND type NOT IN ('about', 'is_a', 'has')))",
            (self.owner, old_id, new_id, old_id),
        )
        for e in links:
            if e["from_id"] == old_id and e["type"] == "derived_from" and new_type != "insight":
                continue  # an insight's basis doesn't pass to a plain memory
            ends = (e["from_id"], new_id) if e["to_id"] == old_id else (new_id, e["to_id"])
            await self._insert_edge(db, *ends, e["type"], json.loads(e["properties"]), created_by=e["created_by"])

    async def extend_memory(
        self,
        base_id: str,
        *,
        label: str,
        content: str,
        type: str | None = None,
        summary: str | None = None,
        properties: dict | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        about_ids: list[str] | None = None,
        vector: list[float] | None = None,
    ) -> dict:
        """New memory --extends--> base. Both stay active."""
        async with self._tx() as db:
            base = await self._memory_row(db, base_id, "base_id")
            if base["status"] in CLOSED and (type or base["type"]) == "plan":
                raise InvalidInput(
                    f"memory {base_id!r} is a {base['status']} plan; give the detail a type (a fact or an "
                    "event), or reopen the plan (memory_edit status=active) first."
                )
            if base["status"] not in CURRENT:
                raise InvalidInput(f"memory {base_id!r} is {base['status']}; extend its replacement instead.")
            about = about_ids if about_ids is not None else await self._about_targets(db, [base_id])
            new = await self._insert_node(
                db,
                kind="memory",
                type=type or base["type"],
                label=label,
                content=content,
                summary=summary,
                properties=properties,
                valid_from=valid_from,
                valid_to=valid_to,
                vector=vector,
            )
            edge = (await self._insert_edge(db, new["id"], base_id, "extends"))["edge"]
            return {
                "new_node": new,
                "edge": edge,
                "about_edges": await self._link_about(db, new["id"], about),
            }

    async def _check_insight(self, db: Conn, item: dict, i: int) -> tuple[list[str], float]:
        """An insight item: from (2-20 current memories it's concluded from) and
        a confidence from 0 to 1. Returns (from_ids, confidence)."""
        if item.get("type") != "insight":
            raise InvalidInput(f'item {i}: from and confidence are for type "insight".')
        if item.get("replaces") or item.get("extends"):
            raise InvalidInput(f"item {i}: an insight neither replaces nor extends; it is drawn from memories.")
        from_ids = item.get("from")
        if not isinstance(from_ids, list) or not all(isinstance(m, str) for m in from_ids):
            raise InvalidInput(f"item {i}: an insight needs from, the ids of the memories it is drawn from.")
        from_ids = list(dict.fromkeys(from_ids))
        if not 2 <= len(from_ids) <= 20:
            raise InvalidInput(f"item {i}: an insight is drawn from 2 to 20 memories.")
        confidence = item.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
            raise InvalidInput(f"item {i}: confidence must be a number from 0 to 1.")
        for mid in from_ids:
            row = await self._memory_row(db, mid, "from")
            if row["status"] not in CURRENT:
                raise InvalidInput(f"item {i}: memory {mid!r} is {row['status']}; draw from its replacement.")
        return from_ids, round(float(confidence), 2)

    #  Edges

    async def _get_edge_row(self, db, edge_id: str) -> dict:
        row = await db.one("SELECT * FROM edges WHERE owner = ? AND id = ?", (self.owner, edge_id))
        if row is None:
            raise NotFound(f"edge {edge_id!r} does not exist.")
        return row

    async def _insert_edge(
        self,
        db,
        from_id: str,
        to_id: str,
        type: str,
        properties: dict | None = None,
        created_by: str | None = None,
    ) -> dict:
        type = _norm_type(type, "relationship type")
        if from_id == to_id:
            raise InvalidInput("a node cannot link to itself.")
        await self._get_node_row(db, from_id)
        await self._get_node_row(db, to_id)
        props = _check_properties(properties)
        now = _now()
        changed = await db.run(
            "INSERT INTO edges (owner, id, from_id, to_id, type, properties, created_at, "
            "updated_at, created_by, revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
            "ON CONFLICT (owner, from_id, type, to_id) DO NOTHING",
            (self.owner, _new_id(), from_id, to_id, type, props, now, now, created_by or writing_app.get() or "agent"),
        )
        row = await db.one(
            "SELECT * FROM edges WHERE owner = ? AND from_id = ? AND type = ? AND to_id = ?",
            (self.owner, from_id, type, to_id),
        )
        if changed == 1:
            await self._changed(db, "edge", row["id"])
        return {"edge": _edge_row(row), "created": changed == 1}

    async def create_edge(self, from_id: str, to_id: str, type: str, properties: dict | None = None) -> dict:
        if _norm_type(type, "relationship type") in SERVER_LINKS:
            raise InvalidInput(
                f"{type!r} links are made by the server (remember's about, replaces, extends and from; "
                "spaces); use a type of your own, e.g. relates_to."
            )
        async with self._tx() as db:
            for node_id in (from_id, to_id):
                await self._check_current(db, await self._get_node_row(db, node_id))
            return await self._insert_edge(db, from_id, to_id, type, properties)

    async def _check_current(self, db, row) -> None:
        """A new link must land on the current version of a memory, not one
        that was replaced or archived (checked inside the same write)."""
        if row["kind"] != "memory" or row["status"] in CURRENT:
            return
        if row["status"] == "archived":
            raise InvalidInput(
                f"memory {row['id']!r} ({row['label']}) is archived; restore it with memory_edit status=active first."
            )
        newer = await self._newest_version(db, row["id"])
        if newer is None:  # its replacement was deleted
            hint = "; no newer version exists, so restore it with memory_edit status=active to link it"
        elif newer["status"] == "active":
            hint = f" by {newer['id']!r} ({newer['label']}); link to that one instead"
        else:
            hint = (
                f"; its newest version {newer['id']!r} ({newer['label']}) is {newer['status']}, "
                "so restore that one with memory_edit status=active first"
            )
        raise InvalidInput(f"memory {row['id']!r} ({row['label']}) was replaced{hint}.")

    async def _newest_version(self, db, node_id: str):
        """Follow replacements to the current version (None if never replaced)."""
        newer, at = None, node_id
        for _ in range(20):
            step = await db.one(
                "SELECT n.id, n.label, n.status FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
                "WHERE e.owner = ? AND e.to_id = ? AND e.type = 'updates' ORDER BY n.created_at DESC LIMIT 1",
                (self.owner, at),
            )
            if step is None:
                break
            newer, at = step, step["id"]
            if step["status"] == "active":
                break
        return newer

    async def delete_edge(self, edge_id: str) -> dict:
        async with self._tx() as db:
            await self._get_edge_row(db, edge_id)
            await db.run("DELETE FROM edges WHERE owner = ? AND id = ?", (self.owner, edge_id))
            await self._changed(db, "edge", edge_id, "delete")
            return {"deleted_edge_id": edge_id}

    #  Reading

    async def list_nodes(
        self,
        kind: str | None = None,
        type: str | None = None,
        status: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        since: str | None = None,
        order: str = "newest",
    ) -> dict:
        """Everything, newest (or oldest) first; since keeps what was saved at
        or after a UTC time. cursor (an id) continues where a page ended: ids
        grow with time, so new saves never shift the pages already read."""
        if order not in ("newest", "oldest"):
            raise InvalidInput('order is "newest" or "oldest".')
        where, args = ["owner = ?"], [self.owner]
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if type:
            where.append("type = ?")
            args.append(_norm_type(type))
        if status == "current":
            where.append(SHOWN.replace("n.", ""))
        elif status:
            where.append("status = ?")
            args.append(status)
        if not kind and not type:  # the scaffolding isn't worth paging through
            where.append("type NOT IN ('root', ?, 'category')")
            args.append(SPACE_TYPE)
        # Exclude Me from pagination: its fixed ID breaks creation ordering.
        where.append(f"id <> '{ME_ID}'")
        if since:
            where.append("created_at >= ?")
            args.append(_stored_time(_check_utc(since, "since")))
        if cursor:
            where.append("id < ?" if order == "newest" else "id > ?")
            args.append(cursor)
        limit = _clamp(limit, 50, 1, MAX_PAGE)
        sql = "SELECT * FROM nodes WHERE " + " AND ".join(where)
        sql += f" ORDER BY id {'DESC' if order == 'newest' else 'ASC'} LIMIT ?"
        async with self._read() as db:
            rows = await db.all(sql, [*args, limit + 1])
        page = rows[:limit]
        return {
            "nodes": [_found(r) for r in page],
            "next_cursor": page[-1]["id"] if len(rows) > limit else None,
        }

    async def search(
        self,
        query: str,
        kind: str | None = None,
        type: str | None = None,
        include_inactive: bool = False,
        limit: int = 20,
        snippets: bool = False,
        prefix: bool = False,
    ) -> dict:
        """The viewer's search box: exact label/alias matches first, then
        full-text matches. With snippets, text matches carry the passage that
        matched, with the matched words wrapped in SNIPPET_OPEN / SNIPPET_CLOSE."""
        if not (query or "").strip():
            raise InvalidInput("query is empty.")
        if len(query) > MAX_QUERY:
            raise InvalidInput(f"a search is at most {MAX_QUERY} characters.")
        limit = _clamp(limit, 20, 1, MAX_PAGE)
        extra, args = _filters(kind, type, include_inactive)
        results: list[dict] = []
        seen: set[str] = set()
        async with self._read() as db:
            exact = await db.all(
                "SELECT n.* FROM node_names nn JOIN nodes n ON n.owner = nn.owner AND n.id = nn.node_id "
                f"WHERE nn.owner = ? AND nn.name = ?{extra} ORDER BY n.id LIMIT ?",
                [self.owner, _norm_name(query), *args, limit],
            )
            for row in exact:
                seen.add(row["id"])
                results.append({**_found(row), "match": "exact"})
            if len(results) < limit:
                rows = await self._word_rows(db, query, prefix, snippets, extra, args, limit + len(seen))
                for row in rows:
                    if row["id"] in seen or len(results) >= limit:
                        continue
                    seen.add(row["id"])
                    hit = {**_found(row), "match": "text"}
                    if snippets:
                        hit["snippet"] = row["snip"]
                    results.append(hit)
        return {"nodes": results}

    async def _word_rows(self, db: Conn, text: str, prefix: bool, snippets: bool, extra: str, args: list, limit: int):
        """Nodes whose words match any of text's words, best first."""
        words = _search_words(text)
        if not words:
            return []
        if db.kind == "postgres":
            return await self._pg_text_search(db, words, prefix, snippets, extra, args, limit)
        snip = f", snippet(node_text, -1, '{SNIPPET_OPEN}', '{SNIPPET_CLOSE}', '…', 14) AS snip" if snippets else ""
        return await db.all(
            f"SELECT n.*{snip} FROM node_text t JOIN nodes n ON n.owner = t.owner AND n.id = t.node_id "
            f"WHERE node_text MATCH ? AND t.owner = ?{extra} ORDER BY bm25(node_text) LIMIT ?",
            [_fts_query(text, prefix), self.owner, *args, limit],
        )

    async def _keyword_rows(self, db: Conn, keywords: list[str], extra: str, args: list, limit: int) -> list:
        """Nodes matching any keyword, each keyword as a whole phrase ("AI
        Drive" means both words, together), best first."""
        phrases = [ws for ws in (_search_words(k) for k in keywords) if ws]
        if not phrases:
            return []
        if db.kind == "postgres":
            # Match index tokenization; bind keywords so they cannot become tsquery syntax.
            kept = [k for k in keywords if _search_words(k)]
            q = " || ".join(["phraseto_tsquery('english', ?)"] * len(kept))
            return await db.all(
                f"SELECT n.* FROM nodes n, (SELECT {q} AS q) w "
                f"WHERE n.owner = ? AND n.tsv @@ w.q{extra} ORDER BY ts_rank_cd(n.tsv, w.q) DESC, n.id LIMIT ?",
                [*kept, self.owner, *args, limit],
            )
        q = " OR ".join('"' + " ".join(ws) + '"' for ws in phrases)
        return await db.all(
            "SELECT n.* FROM node_text t JOIN nodes n ON n.owner = t.owner AND n.id = t.node_id "
            f"WHERE node_text MATCH ? AND t.owner = ?{extra} ORDER BY bm25(node_text) LIMIT ?",
            [q, self.owner, *args, limit],
        )

    async def find(
        self,
        keywords: list[str] | None = None,
        query: str | None = None,
        kind: str | None = None,
        type: str | None = None,
        include_inactive: bool = False,
        limit: int = 5,
    ) -> dict:
        """memory_search for AI apps. keywords match people's and things'
        names, memory titles and text, and memories about the named things;
        query is matched by meaning. One ranked list, names first."""
        keywords = _check_keywords(keywords)
        query = (query or "").strip() or None
        if query and len(query) > MAX_QUERY:
            raise InvalidInput(f"query is at most {MAX_QUERY} characters.")
        if not keywords and not query:
            raise InvalidInput("give keywords, a query, or both.")
        sentence_only = not keywords
        if sentence_only:  # an older call: the query's telling words are also the keywords
            keywords = [w for w in _search_words(query) if w.casefold() not in STOPWORDS] or [query]
        limit = _clamp(limit, 5, 1, MAX_PAGE)
        extra, args = _filters(kind, type, include_inactive)
        meaning = query is not None and self.embedder is not None and kind in (None, "memory")
        embedding = asyncio.create_task(self.embedder.embed([query], within=2.5)) if meaning else None
        async with self._read() as db:
            # Include missing vectors in this search unless a background fill already owns them.
            filling_now = (id(self.db), self.owner) in _FILLING
            unembedded = await self._unembedded(db, SEARCH_FILL + 1) if meaning and not filling_now else []
            names = []
            if kind in (None, "entity"):
                if sentence_only:  # any run of 1-4 of its words may be a name
                    words = _search_words(query)
                    runs = (words[i : i + k] for k in range(1, 5) for i in range(len(words) - k + 1))
                    wanted = sorted(
                        {_norm_name(" ".join(r)) for r in runs if not all(w.casefold() in STOPWORDS for w in r)}
                    )
                else:
                    wanted = sorted({_norm_name(k) for k in keywords})
                marks = ",".join("?" * len(wanted))
                names = wanted and await db.all(
                    "SELECT DISTINCT n.* FROM node_names nn JOIN nodes n ON n.owner = nn.owner AND n.id = nn.node_id "
                    f"WHERE nn.owner = ? AND nn.name IN ({marks}) AND n.kind = 'entity' "
                    f"AND n.id <> '{ROOT_ID}' AND n.type NOT IN ('{SPACE_TYPE}', 'category'){extra} ORDER BY n.id",
                    [self.owner, *wanted, *args],
                )
            rows = [
                r
                for r in await self._keyword_rows(db, keywords, extra, args, FIND_DEPTH)
                if r["id"] != ROOT_ID and r["type"] not in (SPACE_TYPE, "category")
            ]
            about = []
            if kind in (None, "memory"):
                if sentence_only:
                    about = await self._about_named(db, _search_words(query), extra, args, FIND_DEPTH)
                elif names:
                    about = await self._about_ids(db, [n["id"] for n in names], extra, args, FIND_DEPTH)
        filling = None
        if unembedded:
            texts = [memory_text(r["label"], r["content"]) for r in unembedded[:SEARCH_FILL]]
            filling = asyncio.create_task(self.embedder.embed(texts, within=2.5))
        vectors = await embedding if embedding else None  # None: the provider failed or was slow
        if filling:
            # Bound the extra wait; finish slow fills in the background.
            await asyncio.wait([filling], timeout=0.3)
            if fill := filling.result() if filling.done() else None:
                async with self._tx() as db:
                    for row, vector in zip(unembedded, fill, strict=False):  # only if still that text
                        await self._save_vector(db, row["id"], vector, row["revision"])
            if fill is None or len(unembedded) > SEARCH_FILL:
                self._fill_vectors_later()
        close = []
        if vectors:
            async with self._read() as db:
                close = (await self._nearest(db, vectors, FIND_DEPTH, SEARCH_FLOOR, extra, args))[0]
        phrases = [{w.casefold() for w in _search_words(k)} - STOPWORDS for k in keywords]
        title, text = [], []
        for row in rows:
            words = {w.casefold() for w in _search_words(row["label"])}
            in_title = any(
                p and all(any(t.startswith(w) or w.startswith(t) for t in words) for w in p) for p in phrases
            )
            (title if in_title else text).append(row)
        out = [{**_found(n), "match": "name"} for n in names[:limit]]
        ranked = _fused(
            [
                (title, 0.6 if sentence_only else 1.2, "title"),  # a sentence's words count half
                (text, 0.5 if sentence_only else 1.0, "text"),
                ([r for r, _ in close], 1.0, "meaning"),
                (about, 0.5, "about"),
            ],
            {n["id"] for n in names},
            dict((r["id"], sim) for r, sim in close),
        )
        out += ranked[: max(limit - len(out), 0)]
        more = len(names) + len(ranked) - len(out)
        result = {"nodes": out}
        if more > 0:
            result["more"] = more if more <= 50 else "50+"
        return result

    async def _about_ids(self, db: Conn, entity_ids: list[str], extra: str, args: list, limit: int) -> list:
        """Newest memories linked as about these people or things."""
        marks = ",".join("?" * len(entity_ids))
        return await db.all(
            "SELECT DISTINCT n.* FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
            f"WHERE e.owner = ? AND e.type = 'about' AND e.to_id IN ({marks}) AND n.kind = 'memory'{extra} "
            "ORDER BY n.created_at DESC LIMIT ?",
            [self.owner, *entity_ids, *args, limit],
        )

    async def _about_named(self, db: Conn, words: list[str], extra: str, args: list, limit: int) -> list:
        """Newest memories about the people and things the query names (any
        run of 1-4 of its words), leaving out Me, Root and filing."""
        names = {_norm_name(" ".join(words[i : i + k])) for k in range(1, 5) for i in range(len(words) - k + 1)}
        if not names:
            return []
        marks = ",".join("?" * len(names))
        entity_status = " AND t.status = 'active'" if "n.status" in extra else ""
        return await db.all(
            "SELECT DISTINCT n.* FROM node_names nn "
            "JOIN nodes t ON t.owner = nn.owner AND t.id = nn.node_id "
            "JOIN edges e ON e.owner = t.owner AND e.to_id = t.id AND e.type = 'about' "
            "JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
            f"WHERE nn.owner = ? AND nn.name IN ({marks}) AND t.kind = 'entity' "
            f"AND t.id NOT IN ('{ROOT_ID}', '{ME_ID}') AND t.type NOT IN ('{SPACE_TYPE}', 'category') "
            f"AND n.kind = 'memory'{entity_status}{extra} ORDER BY n.created_at DESC LIMIT ?",
            [self.owner, *names, *args, limit],
        )

    async def _pg_text_search(self, db, words, prefix, snippets, extra, args, limit) -> list:
        # Any word matches (OR); words are \w+ only, so quoting keeps them out of tsquery syntax.
        terms = [f"'{w}'" for w in words]
        if prefix:
            terms[-1] += ":*"
        snip, snip_args = "", []
        if snippets:
            snip = ", ts_headline('english', concat_ws(' ', n.label, n.summary, n.content), q, ?) AS snip"
            snip_args = [
                f'StartSel="{SNIPPET_OPEN}", StopSel="{SNIPPET_CLOSE}", '
                "MaxWords=24, MinWords=10, ShortWord=2, MaxFragments=1"
            ]
        return await db.all(
            f"SELECT n.*{snip} FROM nodes n, to_tsquery('english', ?) q "
            f"WHERE n.owner = ? AND n.tsv @@ q{extra} ORDER BY ts_rank_cd(n.tsv, q) DESC, n.id LIMIT ?",
            [*snip_args, " | ".join(terms), self.owner, *args, limit],
        )

    async def traverse(
        self,
        seed_ids: list[str],
        depth: int | None = None,
        direction: str = "both",
        edge_types: list[str] | None = None,
        node_kinds: list[str] | None = None,
        include_inactive: bool = False,
        max_nodes: int | None = None,
    ) -> dict:
        """Bounded breadth-first walk from seed nodes.

        Filters apply in SQL before a neighbour is counted, and each hop is
        LIMITed, so a hub with thousands of links costs at most the budget.
        """
        if not seed_ids:
            raise InvalidInput("give at least one seed id.")
        if direction not in DIRECTIONS:
            raise InvalidInput(f"direction must be one of {', '.join(DIRECTIONS)}.")
        depth = _clamp(depth, DEFAULT_DEPTH, 0, MAX_DEPTH)
        max_nodes = _clamp(max_nodes, DEFAULT_MAX_NODES, 1, HARD_MAX_NODES)
        edge_types = [_norm_type(t, "relationship type") for t in edge_types or []]
        node_kinds = list(node_kinds or [])

        filters, filter_args = [], []
        if edge_types:
            filters.append(f"e.type IN ({','.join('?' * len(edge_types))})")
            filter_args += edge_types
        else:
            # Skip category filing links unless explicitly requested.
            filters.append("NOT (e.type IN ('is_a', 'has') AND n.type = 'category')")
        if node_kinds:
            filters.append(f"n.kind IN ({','.join('?' * len(node_kinds))})")
            filter_args += node_kinds
        if not include_inactive:
            filters.append(SHOWN)
        extra = "".join(f" AND {f}" for f in filters)

        sides = []
        if direction in ("out", "both"):
            sides.append(("from_id", "to_id"))
        if direction in ("in", "both"):
            sides.append(("to_id", "from_id"))

        nodes: dict[str, dict] = {}
        edges: dict[str, dict] = {}
        examined = 0
        truncated_reason: str | None = None

        async with self._read() as db:
            seeds = await self.get_nodes(list(dict.fromkeys(seed_ids)), include_content=False)
            for node in seeds["nodes"]:
                if len(nodes) >= max_nodes:
                    truncated_reason = "max_nodes"
                    break
                nodes[node["id"]] = {
                    **{k: node[k] for k in ("id", "kind", "type", "label", "summary", "status", "revision")},
                    "depth": 0,
                }
            frontier = list(nodes)

            for level in range(1, depth + 1):
                next_frontier: list[str] = []
                # Query each hop in frontier order, outgoing before incoming, so truncation is stable.
                budget = MAX_EXAMINED_EDGES - examined
                if budget <= 0:
                    truncated_reason = truncated_reason or "max_examined_edges"
                    break
                frontier_rows = ", ".join(f"(?, {i})" for i in range(len(frontier)))
                cols = (
                    "e.*, n.kind AS n_kind, n.type AS n_type, n.label AS n_label, n.summary AS n_summary, "
                    "n.status AS n_status, n.revision AS n_revision"
                )
                parts = [
                    f"SELECT {cols}, f.pos, {side} AS side, e.{there} AS other FROM f "
                    f"JOIN edges e ON e.owner = ? AND e.{here} = f.id "
                    f"JOIN nodes n ON n.owner = e.owner AND n.id = e.{there} WHERE 1 = 1{extra}"
                    for side, (here, there) in enumerate(sides)
                ]
                rows = await db.all(
                    f"WITH f (id, pos) AS (VALUES {frontier_rows}) "
                    f"SELECT * FROM ({' UNION ALL '.join(parts)}) hop ORDER BY pos, side, id LIMIT ?",
                    [*frontier, *([self.owner, *filter_args] * len(sides)), budget + 1],
                )
                if len(rows) > budget:
                    rows = rows[:budget]
                    truncated_reason = truncated_reason or "max_examined_edges"
                examined += len(rows)
                for row in rows:
                    other = row["other"]
                    if other not in nodes:
                        if len(nodes) >= max_nodes:
                            truncated_reason = truncated_reason or "max_nodes"
                            continue
                        nodes[other] = {
                            "id": other,
                            "kind": row["n_kind"],
                            "type": row["n_type"],
                            "label": row["n_label"],
                            "summary": row["n_summary"],
                            "status": row["n_status"],
                            "revision": row["n_revision"],
                            "depth": level,
                        }
                        next_frontier.append(other)
                    if row["id"] not in edges:
                        if len(edges) >= MAX_EDGES:
                            truncated_reason = truncated_reason or "max_edges"
                            continue
                        edges[row["id"]] = {k: row[k] for k in ("from_id", "type", "to_id")}
                frontier = next_frontier
                if not frontier:
                    break

        return {
            "seed_ids": [n["id"] for n in seeds["nodes"]],
            "missing": seeds["missing"],
            "nodes": list(nodes.values()),
            "edges": list(edges.values()),
            "truncated": truncated_reason is not None,
            "truncation_reason": truncated_reason,
            "budgets_used": {
                "depth": depth,
                "nodes": len(nodes),
                "edges": len(edges),
                "examined_edges": examined,
            },
        }

    async def export_graph(self, max_nodes: int = 2_000) -> dict:
        """Everything, as previews, for the viewer. Not an agent tool:
        agents walk with traverse instead of pulling the whole graph."""
        async with self._read() as db:
            # Read the cursor first so concurrent writes are replayed rather than lost.
            cursor = await self._cursor(db)
            order = (
                "ORDER BY created_by = 'system' DESC, "
                "CASE kind WHEN 'entity' THEN 0 WHEN 'memory' THEN 1 ELSE 2 END, created_at DESC, id LIMIT ?"
            )
            rows = await db.all(f"SELECT * FROM nodes WHERE owner = ? {order}", (self.owner, max_nodes + 1))
            nodes = [_viewer_node(r) for r in rows[:max_nodes]]
            picked = f"SELECT id FROM nodes WHERE owner = ? {order}"
            edges = [
                _edge_row(r)
                for r in await db.all(
                    f"WITH picked AS ({picked}) SELECT e.* FROM edges e "
                    "JOIN picked a ON a.id = e.from_id JOIN picked b ON b.id = e.to_id "
                    "WHERE e.owner = ? ORDER BY e.id LIMIT ?",
                    (self.owner, max_nodes, self.owner, MAX_EXPORT_EDGES),
                )
            ]
        return {"nodes": nodes, "edges": edges, "truncated": len(rows) > max_nodes, "cursor": cursor}

    async def _cursor(self, db: Conn) -> int:
        row = await db.one("SELECT COALESCE(MAX(seq), 0) AS seq FROM changes WHERE owner = ?", (self.owner,))
        return int(row["seq"])

    async def feed(
        self,
        before: str | None = None,
        type: str | None = None,
        about: str | None = None,
        by: str | None = None,
        limit: int = 30,
    ) -> dict:
        """Current memories, newest first, a page at a time, for the viewer's
        feed. `before` is the `next` value of the previous page; `type`,
        `about` (an entity id) and `by` (an app's entity id: what that app
        saved) narrow it. Each item carries what it's about (minus Me) and,
        for insights, how many memories it rests on."""
        limit = _clamp(limit, 30, 1, MAX_PAGE)
        where = ["n.owner = ?", "n.kind = 'memory'", SHOWN]
        args: list = [self.owner]
        if by:
            async with self._read() as db:
                try:
                    app = await self._get_node_row(db, by)
                except NotFound:  # merged or forgotten since the filter was set: nothing saved by it
                    return {"items": [], "next": None, "total": 0}
            names = {n.strip().lower() for n in [app["label"], *json.loads(app["aliases"])] if n.strip()}
            where.append(
                "("
                + " OR ".join(["LOWER(n.created_by) = ? OR LOWER(n.created_by) LIKE ? ESCAPE '\\'"] * len(names))
                + ")"
            )
            for n in names:
                literal = n.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")  # names aren't patterns
                args += [n, f"{literal} (%"]
        if type:
            where.append("n.type = ?")
            args.append(_norm_type(type))
        if about:
            where.append(
                "EXISTS (SELECT 1 FROM edges a WHERE a.owner = n.owner AND a.from_id = n.id "
                "AND a.type = 'about' AND a.to_id = ?)"
            )
            args.append(about)
        filtered = " AND ".join(where)
        page_where, page_args = filtered, list(args)
        if before:
            created_at, _, node_id = before.partition("|")
            page_where += " AND (n.created_at < ? OR (n.created_at = ? AND n.id < ?))"
            page_args += [created_at, created_at, node_id]
        async with self._read() as db:
            rows = await db.all(
                f"SELECT n.* FROM nodes n WHERE {page_where} ORDER BY n.created_at DESC, n.id DESC LIMIT ?",
                [*page_args, limit + 1],
            )
            page = rows[:limit]
            ids = [r["id"] for r in page]
            about_of: dict[str, list] = {i: [] for i in ids}
            basis: dict[str, int] = {}
            if ids:
                marks = ",".join("?" * len(ids))
                for r in await db.all(
                    "SELECT e.from_id, e.type, t.id, t.label, t.type AS t_type, t.status FROM edges e "
                    "JOIN nodes t ON t.owner = e.owner AND t.id = e.to_id "
                    f"WHERE e.owner = ? AND e.from_id IN ({marks}) AND e.type IN ('about', 'derived_from') "
                    "ORDER BY t.label",
                    [self.owner, *ids],
                ):
                    if r["type"] == "about" and r["id"] != ME_ID:
                        about_of[r["from_id"]].append({"id": r["id"], "label": r["label"], "type": r["t_type"]})
                    elif r["type"] == "derived_from" and r["status"] in CURRENT:  # not replaced versions
                        basis[r["from_id"]] = basis.get(r["from_id"], 0) + 1
            total = (await db.one(f"SELECT COUNT(*) AS n FROM nodes n WHERE {filtered}", args))["n"]
        items = [_viewer_node(r) | {"about": about_of[r["id"]], "basis": basis.get(r["id"], 0)} for r in page]
        last = page[-1] if page else None
        return {
            "items": items,
            "next": f"{last['created_at']}|{last['id']}" if last and len(rows) > limit else None,
            "total": total,
        }

    #  Summaries (summaries.py)

    async def _summary_memories(self, db: Conn, where: str, args: list) -> tuple[list[dict], dict[str, str]]:
        """The memories a summary reads, newest first, and the state of every
        node whose text it reads (those memories and the entities they're about)."""
        rows = await db.all(
            f"SELECT n.id, n.revision, n.type, n.status, n.label, n.content, n.created_at FROM nodes n "
            f"WHERE n.owner = ? AND n.kind = 'memory' AND {SHOWN} AND {where} "
            "ORDER BY n.created_at DESC, n.id DESC LIMIT ?",
            [self.owner, *args, MAX_MEMORIES],
        )
        about: dict[str, list[str]] = {r["id"]: [] for r in rows}
        linked: dict[str, list[str]] = {r["id"]: [] for r in rows}
        read: dict[str, str] = {}
        if rows:
            marks = ",".join("?" * len(rows))
            for r in await db.all(
                "SELECT e.from_id, t.id, t.revision, t.label FROM edges e "
                "JOIN nodes t ON t.owner = e.owner AND t.id = e.to_id "
                f"WHERE e.owner = ? AND e.type = 'about' AND t.kind = 'entity' AND t.id != ? "
                f"AND e.from_id IN ({marks}) ORDER BY t.label",
                [self.owner, ME_ID, *about],
            ):
                about[r["from_id"]].append(r["label"])
                linked[r["from_id"]].append(r["id"])
                read[r["id"]] = str(r["revision"])
        for r in rows:  # which things a memory is about is part of what was read
            read[r["id"]] = f"{r['revision']}>{','.join(sorted(linked[r['id']]))}"
        return [dict(r) | {"about": about[r["id"]]} for r in rows], read

    async def _summary_inputs(self, db: Conn, subject: str | None, range_name: str | None, tz: str | None):
        """A summary's key, fingerprint, heading for the model, and memories."""
        if subject is not None:
            row = await self._get_node_row(db, subject)
            if row["kind"] != "entity":
                raise InvalidInput("only a person or thing has a summary, not a single memory.")
            memories, read = await self._summary_memories(
                db,
                "EXISTS (SELECT 1 FROM edges a WHERE a.owner = n.owner AND a.from_id = n.id "
                "AND a.type = 'about' AND a.to_id = ?)",
                [subject],
            )
            name = "the person themselves" if subject == ME_ID else f"{row['label']} ({row['type']})"
            heading = subject_heading(name, tz)
            read[subject] = str(row["revision"])
        else:
            first, since = day_start(range_name, tz)
            memories, read = await self._summary_memories(db, "n.created_at >= ?", [since])
            heading = range_heading(range_name, first, tz)
        key = f"subject:{subject}" if subject is not None else f"range:{range_name}"
        return key, fingerprint(read), heading, memories, read

    async def summary(
        self,
        subject: str | None = None,
        range_name: str | None = None,
        tz: str | None = None,
        write: bool = False,
    ) -> dict:
        """The stored summary of one subject (an entity id) or one range
        (today, week, 7d, 30d, in the time zone `tz`), and whether it's
        `stale`: what it was written from changed since. With `write`, a
        missing or stale one is written first."""
        if (subject is None) == (range_name is None):
            raise InvalidInput("ask for a subject or a range, one of them.")
        if range_name is not None and range_name != "week" and range_name not in RANGES:
            raise InvalidInput("range is one of today, week, 7d, 30d.")

        async def look(db: Conn) -> tuple[dict, str, str, str, list[dict], dict[str, str]]:
            key, mark, heading, memories, read = await self._summary_inputs(db, subject, range_name, tz)
            stored = await db.one("SELECT * FROM summaries WHERE owner = ? AND key = ?", (self.owner, key))
            out = {"text": None, "stale": False, "written_at": None}
            if stored is not None and memories and self.summarizer is not None:
                out = {
                    "text": stored["body"],
                    "stale": stored["fingerprint"] != mark,
                    "written_at": _utc(stored["created_at"]),
                }
            out |= {"memories": len(memories), "available": self.summarizer is not None}
            return out, key, mark, heading, memories, read

        async with self._read() as db:
            out, key, mark, heading, memories, read = await look(db)
        if not write or (out["text"] is not None and not out["stale"]):
            return out
        if self.summarizer is None:
            raise SummaryError("Summaries aren't set up on this server.")
        async with self._summary_locks.setdefault(key, asyncio.Lock()):
            async with self._tx() as db:
                out, key, mark, heading, memories, read = await look(db)
                if not memories:
                    await db.run("DELETE FROM summaries WHERE owner = ? AND key = ?", (self.owner, key))
                    return out
                if out["text"] is not None and not out["stale"]:
                    return out  # written while this call waited
            started = time.monotonic()
            text = await self.summarizer.write(heading, memories, tz)
            async with self._tx() as db:
                out, _, now_mark, _, _, _ = await look(db)
                if now_mark != mark:
                    return out  # something it read changed or was forgotten meanwhile: not kept
                now = _now()
                await db.run("DELETE FROM summaries WHERE owner = ? AND key = ?", (self.owner, key))
                await db.run(
                    "INSERT INTO summaries (owner, key, body, fingerprint, model, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (self.owner, key, text, mark, self.summarizer.model_id, now),
                )
                await db.many(
                    "INSERT INTO summary_sources (owner, key, node_id) VALUES (?, ?, ?)",
                    [(self.owner, key, node_id) for node_id in read],
                )
            fields = {"event": "summary_written", "user": self.owner, "memories": len(memories)}
            fields["duration_ms"] = round((time.monotonic() - started) * 1000)
            log.info("summary written", extra={"fields": fields})
            return out | {"text": text, "stale": False, "written_at": _utc(now)}

    async def changes_since(self, since: int) -> dict:
        """What changed after change number `since`, for the viewer: the
        nodes and links to add or refresh, and the ids that are gone. Says
        `reset` when it's simpler to reload everything."""
        async with self._read() as db:
            rows = await db.all(
                "SELECT seq, kind, item_id, op FROM changes WHERE owner = ? AND seq > ? ORDER BY seq LIMIT ?",
                (self.owner, since, MAX_CHANGES + 1),
            )
            if len(rows) > MAX_CHANGES:
                return {"reset": True}
            if since and not rows:
                return {"cursor": since, "nodes": [], "edges": [], "removed_nodes": [], "removed_edges": []}
            last = {}  # the latest op per item wins
            for r in rows:
                last[(r["kind"], r["item_id"])] = r["op"]
            ids = {
                kind: [i for (k, i), op in last.items() if k == kind and op == "upsert"] for kind in ("node", "edge")
            }
            nodes = await self._rows(db, "nodes", ids["node"])
            edges = await self._rows(db, "edges", ids["edge"])
        return {
            "cursor": rows[-1]["seq"] if rows else since,
            "nodes": [_viewer_node(r) for r in nodes],
            "edges": [_edge_row(r) for r in edges],
            "removed_nodes": [i for (k, i), op in last.items() if k == "node" and op == "delete"],
            "removed_edges": [i for (k, i), op in last.items() if k == "edge" and op == "delete"],
        }

    async def _rows(self, db: Conn, table: str, ids: list[str]) -> list:
        out = []
        for start in range(0, len(ids), MAX_PAGE):
            chunk = ids[start : start + MAX_PAGE]
            out += await db.all(
                f"SELECT * FROM {table} WHERE owner = ? AND id IN ({','.join('?' * len(chunk))})",
                [self.owner, *chunk],
            )
        return out

    async def list_types(self) -> dict:
        """What kinds of node and link exist, with counts."""
        async with self._read() as db:
            node_types = await db.all(
                "SELECT kind, type, COUNT(*) AS count FROM nodes WHERE owner = ? "
                "GROUP BY kind, type ORDER BY kind, type",
                (self.owner,),
            )
            edge_types = await db.all(
                "SELECT type, COUNT(*) AS count FROM edges WHERE owner = ? GROUP BY type ORDER BY type",
                (self.owner,),
            )
        return {
            "node_types": [dict(r) for r in node_types],
            "edge_types": [dict(r) for r in edge_types],
        }

    #  The agent's tools (server.py)
    # Names match exactly, never fuzzily: an ambiguous name writes nothing and
    # returns candidates. Agents never handle hubs; the server files entities.

    async def _entities_named(self, db: Conn, name: str) -> list:
        return await db.all(
            "SELECT DISTINCT n.* FROM node_names nn JOIN nodes n ON n.owner = nn.owner AND n.id = nn.node_id "
            "WHERE nn.owner = ? AND nn.name = ? AND n.kind = 'entity' AND n.status = 'active' "
            "AND n.type NOT IN ('root', 'space', 'category') ORDER BY n.id",
            (self.owner, _norm_name(name)),
        )

    async def _resolve(self, db: Conn, ref: dict) -> dict:
        """One `about` entry → {"id"} | {"create": {...}} | {"ambiguous": {...}}."""
        if not isinstance(ref, dict):
            raise InvalidInput('each "about" entry is {"id": ...} or {"name": ..., "type": ...}.')
        if ref.get("id"):
            row = await self._get_node_row(db, ref["id"])
            return {"id": row["id"], "name": row["label"], "status": "matched"}
        name = (_check_text(ref.get("name"), "name", MAX_LABEL) or "").strip()
        if not name:
            raise InvalidInput('an "about" entry needs an id or a name.')
        if _norm_name(name) in ("me", "myself", "the user", "user"):
            return {"id": ME_ID, "name": "Me", "status": "matched"}
        type = _norm_type(ref["type"]) if ref.get("type") else None
        if ref.get("new"):  # someone or something else with a name already taken
            if type is None:
                raise InvalidInput(f'a new {name!r} needs its "type" (person, project...).')
            hits = []
        else:
            hits = await self._entities_named(db, name)
        same = [h for h in hits if type is None or h["type"] == type]
        if len(same) == 1 and (type is not None or len(hits) == 1):
            return {"id": same[0]["id"], "name": same[0]["label"], "status": "matched"}
        if hits:
            return {
                "ambiguous": {
                    "name": name,
                    "type": type,
                    "candidates": [
                        {"id": h["id"], "label": h["label"], "type": h["type"], "summary": h["summary"]} for h in hits
                    ],
                }
            }
        if type is None:
            raise InvalidInput(f'nothing called {name!r} yet: give its "type" (person, project...) to create it.')
        return {
            "create": {
                "name": name,
                "type": type,
                "aliases": _check_aliases(ref.get("aliases")),
                "summary": _check_text(ref.get("summary"), "summary", MAX_SUMMARY),
            }
        }

    async def _space(self, db: Conn, name: str) -> str:
        found = await db.one(
            "SELECT n.id FROM node_names nn JOIN nodes n ON n.owner = nn.owner AND n.id = nn.node_id "
            "WHERE nn.owner = ? AND nn.name = ? AND n.type = ? LIMIT 1",
            (self.owner, _norm_name(name), SPACE_TYPE),
        )
        if found:
            return found["id"]
        space = await self._insert_node(db, kind="entity", type=SPACE_TYPE, label=name.strip())
        await self._insert_edge(db, ROOT_ID, space["id"], "has")
        return space["id"]

    async def _hub_for(self, db: Conn, type: str, space: str | None) -> str:
        """The hub an entity of this type belongs in: inside `space` when one
        is named, else wherever others of its type are filed, else a hub of
        the usual name, else a new one."""
        hub_name = _HUB_NAMES.get(type) or (type.replace("_", " ").title() + ("" if type.endswith("s") else "s"))
        if space:
            space_id = await self._space(db, space)
            hub = await db.one(
                "SELECT h.id FROM edges e JOIN nodes h ON h.owner = e.owner AND h.id = e.to_id "
                "WHERE e.owner = ? AND e.from_id = ? AND e.type = 'has' AND h.type = 'category' "
                "AND lower(h.label) = lower(?)",
                (self.owner, space_id, hub_name),
            )
            if hub:
                return hub["id"]
            hub_id = (await self._insert_node(db, kind="entity", type="category", label=hub_name))["id"]
            await self._insert_edge(db, space_id, hub_id, "has")
            return hub_id
        counts: dict[str, int] = {}
        for sql in (
            "SELECT x.to_id AS hub FROM nodes e "
            "JOIN edges x ON x.owner = e.owner AND x.from_id = e.id AND x.type = 'is_a' "
            "JOIN nodes h ON h.owner = x.owner AND h.id = x.to_id AND h.type = 'category' "
            "WHERE e.owner = ? AND e.kind = 'entity' AND e.type = ?",
            "SELECT x.from_id AS hub FROM nodes e "
            "JOIN edges x ON x.owner = e.owner AND x.to_id = e.id AND x.type = 'has' "
            "JOIN nodes h ON h.owner = x.owner AND h.id = x.from_id AND h.type = 'category' "
            "WHERE e.owner = ? AND e.kind = 'entity' AND e.type = ?",
        ):
            for r in await db.all(sql, (self.owner, type)):
                counts[r["hub"]] = counts.get(r["hub"], 0) + 1
        if counts:
            return max(counts, key=counts.get)
        named = await db.one(
            "SELECT id FROM nodes WHERE owner = ? AND type = 'category' AND lower(label) = lower(?) LIMIT 1",
            (self.owner, hub_name),
        )
        if named:
            return named["id"]
        hub_id = (await self._insert_node(db, kind="entity", type="category", label=hub_name))["id"]
        await self._insert_edge(db, ROOT_ID, hub_id, "has")
        return hub_id

    async def _create_entity(self, db: Conn, spec: dict, space: str | None) -> dict:
        node = await self._insert_node(
            db,
            kind="entity",
            type=spec["type"],
            label=spec["name"],
            aliases=spec.get("aliases"),
            summary=spec.get("summary"),
        )
        await self._insert_edge(db, node["id"], await self._hub_for(db, node["type"], space), "is_a")
        return node

    async def _related_rows(self, db: Conn, about_ids: list[str], exclude: set, limit: int = 5) -> list:
        ids = [i for i in dict.fromkeys(about_ids) if i not in (ROOT_ID, ME_ID)] or [ME_ID]
        marks = ",".join("?" * len(ids))
        rows = await db.all(
            "SELECT DISTINCT n.* FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
            f"WHERE e.owner = ? AND e.type = 'about' AND e.to_id IN ({marks}) AND n.kind = 'memory' "
            "AND n.status = 'active' ORDER BY n.created_at DESC LIMIT ?",
            [self.owner, *ids, limit + len(exclude)],
        )
        return [r for r in rows if r["id"] not in exclude][:limit]

    async def _add_related(self, db: Conn, saved: list[tuple[dict, list[float] | None, list[str]]]) -> None:
        """Give each saved memory its closest memories by meaning ({id, label,
        content, similarity}); without a vector, the newest about the same
        things. The agent decides what each one is to it."""
        with_vectors = [(entry, vector) for entry, vector, _ in saved if vector is not None and self.embedder]
        nearest = await self._nearest(
            db, [v for _, v in with_vectors], RELATED_CANDIDATES, RELATED_FLOOR, " AND n.status = 'active'"
        )
        found = {id(entry): hits for (entry, _), hits in zip(with_vectors, nearest, strict=True)}
        for entry, _, about_ids in saved:
            skip = {entry["id"], entry.get("extends"), entry.get("replaced")}
            if id(entry) in found:
                hits = [(r, sim) for r, sim in found[id(entry)] if r["id"] not in skip][:RELATED_LIMIT]
            else:
                hits = [(r, None) for r in await self._related_rows(db, about_ids, skip)]
            entry["related"] = [_related_entry(r, sim) for r, sim in hits]
        await self._add_open_plans(db, saved, with_vectors)

    async def _add_open_plans(self, db: Conn, saved: list, with_vectors: list) -> None:
        """Give each saved memory the plans still open that it may have finished or changed: the
        closest plans by meaning, then the newest about the same things. They get a list of their
        own because among everything saved a plan is rarely one of the few closest, so the memory
        that finishes it would otherwise never be shown it."""
        open_plan = " AND n.status = 'active' AND n.type = 'plan'"
        nearest = await self._nearest(db, [v for _, v in with_vectors], OPEN_PLANS, RELATED_FLOOR, open_plan)
        found = {id(entry): hits for (entry, _), hits in zip(with_vectors, nearest, strict=True)}
        for entry, _, about_ids in saved:
            skip = {entry["id"], entry.get("extends"), entry.get("replaced")}
            hits = [(r, sim) for r, sim in found.get(id(entry), []) if r["id"] not in skip]
            things = [i for i in dict.fromkeys(about_ids) if i not in (ROOT_ID, ME_ID)]
            if things and len(hits) < OPEN_PLANS:
                have = skip | {r["id"] for r, _ in hits}
                marks = ",".join("?" * len(things))
                rows = await db.all(
                    "SELECT DISTINCT n.* FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
                    f"WHERE e.owner = ? AND e.type = 'about' AND e.to_id IN ({marks}) AND n.kind = 'memory'"
                    f"{open_plan} ORDER BY n.created_at DESC LIMIT ?",
                    [self.owner, *things, OPEN_PLANS + len(have)],
                )
                hits += [(r, None) for r in rows if r["id"] not in have]
            plans = []
            for r, sim in hits[:OPEN_PLANS]:
                plan = _related_entry(r, sim)
                if r["valid_to"]:
                    plan["due"] = r["valid_to"]
                plans.append(plan)
            if plans:
                entry["open_plans"] = plans

    async def _duplicates_of(
        self, db: Conn, item: dict, vector: list[float] | None, about_ids: list[str]
    ) -> list[tuple[dict, float]]:
        """Current memories a new one would repeat: the same type, about any of
        the same things, at least DUPLICATE_FLOOR close in meaning, and not
        dated another day. None for a retry of the very same text, which keeps
        the first quietly (even one saved while embedding was down)."""
        if vector is None or not about_ids or item.get("force"):
            return []
        label, content = (item.get("label") or "").strip(), item.get("content")
        if await db.one(
            "SELECT 1 FROM nodes WHERE owner = ? AND kind = 'memory' AND status = 'active' "
            "AND label = ? AND content = ?",
            (self.owner, label, content),
        ):
            return []
        marks = ",".join("?" * len(about_ids))
        (hits,) = await self._nearest(
            db,
            [vector],
            DUPLICATE_LIMIT,
            DUPLICATE_FLOOR,
            " AND n.status = 'active' AND n.type = ? AND EXISTS (SELECT 1 FROM edges e WHERE e.owner = n.owner "
            f"AND e.from_id = n.id AND e.type = 'about' AND e.to_id IN ({marks}))",
            [item.get("type") or "fact", *about_ids],
        )
        day = (item.get("valid_from") or "")[:10]
        return [(r, sim) for r, sim in hits if not (day and r["valid_from"] and r["valid_from"][:10] != day)]

    async def remember(self, items: list[dict], space: str | None = None, source: dict | None = None) -> dict:
        """Save 1-20 memories in one go, each with what it's about (names or
        ids), optionally replacing or extending an earlier memory, all from
        one optional source. Atomic: either everything is saved or, when a
        name is ambiguous, nothing is and the candidates come back. A new
        memory that repeats a saved one isn't saved; its matches come back in
        duplicate_of, and force=true saves it anyway."""
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_REMEMBER:
            raise InvalidInput(f"give 1 to {MAX_REMEMBER} items to remember.")
        # Embed before locking so a slow provider does not block writes.
        texts = [
            memory_text(str(item.get("label") or "").strip(), item.get("content")) if isinstance(item, dict) else ""
            for item in items
        ]
        vectors = await self._embed(texts)
        async with self._tx() as db:
            # Resolve all names before writing to preserve atomicity on ambiguity.
            plans, ambiguous, creating, insights, duplicates = [], [], {}, {}, {}
            for i, item in enumerate(items):
                if not isinstance(item, dict):
                    raise InvalidInput(f"item {i}: each item is an object with label and content.")
                about = item.get("about") or []
                if not isinstance(about, list) or len(about) > MAX_ABOUT:
                    raise InvalidInput(f"item {i}: about is a list of at most {MAX_ABOUT} things.")
                if item.get("replaces") and item.get("extends"):
                    raise InvalidInput(f"item {i}: a memory either replaces or extends another, not both.")
                if item.get("type") and item["type"] not in MEMORY_TYPES:
                    raise InvalidInput(f"item {i}: type is one of {', '.join(MEMORY_TYPES)}.")
                if item.get("type") == "insight" or "from" in item or "confidence" in item:
                    insights[i] = await self._check_insight(db, item, i)
                resolved, creates = [], {}
                for ref in about:
                    r = await self._resolve(db, ref)
                    if "ambiguous" in r:
                        ambiguous.append(r["ambiguous"] | {"item": i})
                    elif "create" in r:
                        key = (_norm_name(r["create"]["name"]), r["create"]["type"])
                        creates.setdefault(key, r["create"])
                        resolved.append({"create": key, "name": r["create"]["name"]})
                    else:
                        resolved.append(r)
                plans.append(resolved)
                if i not in insights and not creates and not item.get("replaces") and not item.get("extends"):
                    known = [r["id"] for r in resolved if "id" in r] if about else [ME_ID]
                    vector = vectors[i] if vectors else None
                    if hits := await self._duplicates_of(db, item, vector, list(dict.fromkeys(known))):
                        duplicates[i] = hits
                        continue  # what it would have created isn't
                for key, spec in creates.items():
                    creating.setdefault(key, spec)
            if ambiguous:
                return {
                    "saved": [],
                    "ambiguous": ambiguous,
                    "hint": 'Nothing was saved. Pick a candidate and pass {"id": ...} in about, '
                    "then call remember again.",
                }

            created = {key: await self._create_entity(db, spec, space) for key, spec in creating.items()}
            source_id = None
            if source and len(duplicates) < len(items):
                if not isinstance(source, dict):
                    raise InvalidInput("source is an object with label and content.")
                source_id = (
                    await self._insert_node(
                        db,
                        kind="source",
                        type=source.get("type") or "message",
                        label=source.get("label") or "",
                        content=source.get("content"),
                    )
                )["id"]

            saved, entries = [], []
            for i, (item, resolved) in enumerate(zip(items, plans, strict=True)):
                if i in duplicates:
                    entries.append(
                        {
                            "label": (item.get("label") or "").strip(),
                            "created": False,
                            "duplicate_of": [_related_entry(r, sim) for r, sim in duplicates[i]],
                        }
                    )
                    continue
                vector = vectors[i] if vectors else None
                about_ids, about_out = [], []
                for r in resolved:
                    if "create" in r:
                        node = created[r["create"]]
                        about_ids.append(node["id"])
                        about_out.append({"name": node["label"], "id": node["id"], "status": "created"})
                    else:
                        about_ids.append(r["id"])
                        about_out.append({"name": r["name"], "id": r["id"], "status": "matched"})
                about_ids = list(dict.fromkeys(about_ids))
                fields = {k: item.get(k) for k in ("type", "summary", "valid_from", "valid_to") if item.get(k)}
                entry: dict = {"about": about_out}
                # Active only: saving a done plan's words again plans it anew.
                same = await db.one(
                    "SELECT * FROM nodes WHERE owner = ? AND kind = 'memory' AND status = 'active' "
                    "AND label = ? AND content = ?",
                    (self.owner, (item.get("label") or "").strip(), item.get("content")),
                )
                if i in insights and not same:
                    from_ids, confidence = insights[i]
                    fields.pop("type", None)
                    node = await self._insert_node(
                        db,
                        kind="memory",
                        type="insight",
                        label=item.get("label"),
                        content=item.get("content"),
                        properties={"inferred": True, "confidence": confidence},
                        vector=vector,
                        **fields,
                    )
                    for mid in from_ids:
                        await self._insert_edge(db, node["id"], mid, "derived_from")
                    await self._link_about(db, node["id"], about_ids or await self._about_targets(db, from_ids))
                    entry["created"] = True
                elif (
                    i in insights
                    and same["type"] == "insight"
                    and json.loads(same["properties"]).get("stale")
                    and not item.get("replaces")
                    and not item.get("extends")
                ):
                    # Reconfirm stale insights in place using the current source memories.
                    from_ids, _ = insights[i]
                    for e in await db.all(
                        "SELECT e.id FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.to_id "
                        "WHERE e.owner = ? AND e.from_id = ? AND e.type = 'derived_from' AND n.status = 'superseded'",
                        (self.owner, same["id"]),
                    ):
                        await self.delete_edge(e["id"])
                    for mid in from_ids:
                        await self._insert_edge(db, same["id"], mid, "derived_from")
                    await self._mark_stale(db, [same["id"]])
                    node = _node_row(await self._get_node_row(db, same["id"]), include_content=False)
                    entry["created"], entry["reconfirmed"] = False, True
                elif same and not item.get("replaces") and not item.get("extends"):
                    node = _node_row(same, include_content=False)
                    entry["created"] = False
                    if vector is not None:  # the first try may have been saved while embedding was down
                        await self._save_vector(db, same["id"], vector, same["revision"])
                elif item.get("replaces"):
                    out = await self.replace_memory(
                        item["replaces"],
                        label=item.get("label"),
                        content=item.get("content"),
                        about_ids=about_ids or None,
                        vector=vector,
                        **fields,
                    )
                    node, entry["replaced"] = out["new_node"], item["replaces"]
                    if out["insights_to_review"]:
                        entry["insights_to_review"] = out["insights_to_review"]
                        entry["review"] = REVIEW_STALE
                    entry["created"] = True
                elif item.get("extends"):
                    out = await self.extend_memory(
                        item["extends"],
                        label=item.get("label"),
                        content=item.get("content"),
                        about_ids=about_ids or None,
                        vector=vector,
                        **fields,
                    )
                    node, entry["extends"], entry["created"] = out["new_node"], item["extends"], True
                else:
                    node = await self._insert_node(
                        db,
                        kind="memory",
                        type=fields.pop("type", "fact"),
                        label=item.get("label"),
                        content=item.get("content"),
                        vector=vector,
                        **fields,
                    )
                    await self._link_about(db, node["id"], about_ids or [ME_ID])
                    entry["created"] = True
                if source_id and entry["created"]:
                    await self._insert_edge(db, node["id"], source_id, "supported_by")
                entry |= {"id": node["id"], "label": node["label"], "revision": node["revision"]}
                entry |= {k: node[k] for k in ("valid_from", "valid_to") if node.get(k)}
                saved.append((entry, vector, about_ids))
                entries.append(entry)
        if vectors is None:
            self._fill_vectors_later()
        # After commit, so memories saved together count as related too.
        async with self._read() as db:
            await self._add_related(db, saved)
        possible_duplicates = []
        for node in created.values():
            near = await self.search(node["label"], kind="entity", limit=4, prefix=True)
            others = [
                n for n in near["nodes"] if n["id"] != node["id"] and n["type"] not in ("root", "space", "category")
            ]
            if others:
                possible_duplicates.append(
                    {"created": {"id": node["id"], "label": node["label"]}, "similar": others[:3]}
                )
        out = {"saved": entries, "source_id": source_id, "possible_duplicates": possible_duplicates}
        return out | ({"hint": NOT_SAVED_DUPLICATE} if duplicates else {})

    async def add_entity(
        self,
        name: str,
        type: str,
        aliases: list[str] | None = None,
        summary: str | None = None,
        space: str | None = None,
        new: bool = False,
    ) -> dict:
        """Find or create one named thing (a person, project...) with no memory
        attached; new makes a separate one even if the name is taken. Aliases
        given for one that exists are added to it."""
        async with self._tx() as db:
            ref = {"name": name, "type": type, "aliases": aliases, "summary": summary, "new": new}
            r = await self._resolve(db, ref)
            if "ambiguous" in r:
                return {"entity": None, "ambiguous": r["ambiguous"]}
            if "create" in r:
                return {"entity": await self._create_entity(db, r["create"], space), "created": True}
            row = await self._get_node_row(db, r["id"])
            have = json.loads(row["aliases"])
            extra = [
                a
                for a in _check_aliases(aliases)
                if _norm_name(a) not in {_norm_name(h) for h in [row["label"], *have]}
            ]
            if extra:
                return {
                    "entity": await self._update_node(db, row["id"], row["revision"], {"aliases": have + extra}),
                    "created": False,
                }
            return {"entity": _node_row(row), "created": False}

    async def merge_entities(self, keep_id: str, duplicate_ids: list[str]) -> dict:
        """Fold duplicates into one entity: their links move over, their
        names become aliases, and the duplicates are deleted."""
        duplicate_ids = [d for d in dict.fromkeys(duplicate_ids or []) if d != keep_id]
        if not duplicate_ids:
            raise InvalidInput("name at least one duplicate to merge in.")
        async with self._tx() as db:
            keep = await self._get_node_row(db, keep_id)
            if keep["kind"] != "entity":
                raise InvalidInput(f"{keep_id!r} is a {keep['kind']}; only entities merge.")
            aliases = json.loads(keep["aliases"])
            moved = 0
            for dup_id in duplicate_ids:
                dup = await self._get_node_row(db, dup_id)
                if dup["kind"] != "entity" or dup_id in (ROOT_ID, ME_ID) or dup["type"] in (SPACE_TYPE, "category"):
                    raise InvalidInput(f"{dup_id!r} can't be merged away.")
                for e in await db.all(
                    "SELECT * FROM edges WHERE owner = ? AND (from_id = ? OR to_id = ?)", (self.owner, dup_id, dup_id)
                ):
                    src = keep_id if e["from_id"] == dup_id else e["from_id"]
                    dst = keep_id if e["to_id"] == dup_id else e["to_id"]
                    if src != dst:
                        moved += (await self._insert_edge(db, src, dst, e["type"], json.loads(e["properties"])))[
                            "created"
                        ]
                aliases += [dup["label"], *json.loads(dup["aliases"])]
                await self.delete_node(dup_id)
            aliases = [a for a in dict.fromkeys(aliases) if _norm_name(a) != _norm_name(keep["label"])][:MAX_ALIASES]
            kept = await self._update_node(db, keep_id, keep["revision"], {"aliases": aliases})
        return {"kept": kept, "merged": duplicate_ids, "links_moved": moved}

    async def unlink(self, from_id: str, to_id: str, type: str) -> dict:
        """Remove the link from_id --type--> to_id."""
        async with self._tx() as db:
            e = await db.one(
                "SELECT id FROM edges WHERE owner = ? AND from_id = ? AND to_id = ? AND type = ?",
                (self.owner, from_id, to_id, _norm_type(type, "relationship type")),
            )
            if not e:
                raise NotFound(f"there's no {type!r} link from {from_id!r} to {to_id!r}.")
            return await self.delete_edge(e["id"])

    async def supersede(self, old_id: str, new_id: str) -> dict:
        """Record that one saved memory is the newer version of another, both already there:
        new --updates--> old, and old is marked superseded. Returns what old's status was."""
        if old_id == new_id:
            raise InvalidInput("a memory can't replace itself.")
        async with self._tx() as db:
            old = await self._memory_row(db, old_id, "old_id")
            new = await self._memory_row(db, new_id, "new_id")
            if old["status"] not in ("active", "done", "dropped"):
                raise InvalidInput(f"memory {old_id!r} was already replaced or removed.")
            if new["status"] not in ("active", "done", "dropped"):
                raise InvalidInput(f"memory {new_id!r} is not current, so it can't be the newer version.")
            await self._update_node(db, old_id, old["revision"], {"status": "superseded"})
            affected = [
                r["from_id"]
                for r in await db.all(
                    "SELECT e.from_id FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.from_id "
                    "WHERE e.owner = ? AND e.type = 'derived_from' AND e.to_id = ? AND n.status = 'active'",
                    (self.owner, old_id),
                )
            ]
            await self._insert_edge(db, new_id, old_id, "updates")
            await self._carry_links(db, old_id, new_id, new["type"])  # its sources and links stay with what is current
            await self._mark_stale(db, affected)
            return {"old": old_id, "new": new_id, "was": old["status"]}

    async def unsupersede(self, old_id: str, new_id: str, status: str = "active") -> None:
        """Take a supersede back: the link goes and old is current again, as it was."""
        if status not in ("active", "done", "dropped"):
            raise InvalidInput("status is active, done or dropped.")
        async with self._tx() as db:
            edge = await db.one(
                "SELECT id FROM edges WHERE owner = ? AND from_id = ? AND to_id = ? AND type = 'updates'",
                (self.owner, new_id, old_id),
            )
            old = await self._memory_row(db, old_id, "old_id")
            if not edge or old["status"] != "superseded":
                raise InvalidInput("that is not the memory it replaced.")
            await db.run("DELETE FROM edges WHERE owner = ? AND id = ?", (self.owner, edge["id"]))
            await self._changed(db, "edge", edge["id"], "delete")
            await self._update_node(db, old_id, old["revision"], {"status": "active"})
            if status != "active":  # a replaced memory can't go straight back to done or dropped
                row = await self._memory_row(db, old_id, "old_id")
                await self._update_node(db, old_id, row["revision"], {"status": status})
            drawn = await db.all(
                "SELECT from_id FROM edges WHERE owner = ? AND type = 'derived_from' AND to_id = ?",
                (self.owner, old_id),
            )
            await self._mark_stale(db, [r["from_id"] for r in drawn])

    async def forget(
        self, node_id: str, force: bool = False, expected_revision: int | None = None, with_history: bool = False
    ) -> dict:
        """Delete a node for good. Root, Me and spaces stay; an entity that
        memories are about is kept unless `force`, since those memories would
        lose that link. With expected_revision, nothing is deleted if it
        changed since it was read. with_history also deletes the earlier
        versions a memory replaced."""
        async with self._tx() as db:
            row = await self._get_node_row(db, node_id)
            if node_id in (ROOT_ID, ME_ID) or row["type"] == SPACE_TYPE:
                raise InvalidInput("Root, Me and spaces can't be forgotten.")
            if expected_revision is not None and row["revision"] != expected_revision:
                raise Conflict(
                    f"{row['label']!r} changed since it was read (revision {row['revision']}, not "
                    f"{expected_revision}); nothing was deleted. Re-read it and decide again.",
                    row["revision"],
                )
            if not force:
                about = (
                    await db.one(
                        "SELECT COUNT(*) AS n FROM edges WHERE owner = ? AND to_id = ? AND type = 'about'",
                        (self.owner, node_id),
                    )
                )["n"]
                if row["kind"] == "entity" and about:
                    raise InvalidInput(
                        f"{about} memories are about {row['label']!r}. Pass force=true to delete it anyway "
                        "(they stay, without that link), or merge it into another entity instead."
                    )
            older, at = [], [node_id]
            while with_history and at and len(older) < 100:
                rows = await db.all(
                    # Only versions still marked replaced: one restored since is current again.
                    f"SELECT e.to_id FROM edges e JOIN nodes n ON n.owner = e.owner AND n.id = e.to_id "
                    f"WHERE e.owner = ? AND e.type = 'updates' AND n.status = 'superseded' "
                    f"AND e.from_id IN ({','.join('?' * len(at))})",
                    (self.owner, *at),
                )
                at = [r["to_id"] for r in rows if r["to_id"] not in older and r["to_id"] != node_id]
                older += at
            out = await self.delete_node(node_id)
            for old_id in older:
                await self.delete_node(old_id)
            return out | ({"history_deleted": older} if with_history else {})

    async def edit(
        self,
        node_id: str,
        changes: dict,
        expected_revision: int | None = None,
        space: str | None = None,
        add_aliases: list[str] | None = None,
        remove_aliases: list[str] | None = None,
    ) -> dict:
        """Fix a node's fields; `space` re-files an entity. add_aliases and
        remove_aliases change the list without resending it. Rewriting a
        memory's content needs its revision, so an edit made on stale
        reading can't silently overwrite someone else's."""
        changes = {k: v for k, v in changes.items() if v is not None}
        if node_id == ROOT_ID:
            raise InvalidInput("Root is kept by the server; save things about the user on Me.")
        vector = None
        if self.embedder is not None and {"label", "content"} & set(changes):
            # Embed the new text before the write (as remember does); it's kept
            # only if that is still the text once the edit lands.
            current = (await self.get_nodes([node_id]))["nodes"]
            if current and current[0]["kind"] == "memory":
                text = memory_text(
                    str(changes.get("label", current[0]["label"])).strip(),
                    changes.get("content", current[0].get("content")),
                )
                vectors = await self._embed([text])
                vector = (text, vectors[0]) if vectors else None
        async with self._tx() as db:
            row = await self._get_node_row(db, node_id)
            if "content" in changes and expected_revision is None:
                raise InvalidInput("pass expected_revision to change content (or remember a new memory with replaces).")
            if changes.get("status") == "active" and row["status"] == "superseded":
                newer = await self._newest_version(db, node_id)
                if newer is not None and newer["status"] == "active":
                    raise InvalidInput(
                        f"{row['label']!r} was replaced by {newer['id']!r} ({newer['label']}), which is current; "
                        "edit that one, or remember a new memory that replaces it."
                    )
            if row["kind"] == "memory" and "type" in changes and changes["type"] != row["type"]:
                if changes["type"] not in MEMORY_TYPES:
                    raise InvalidInput(f"a memory's type is one of {', '.join(MEMORY_TYPES)}.")
                if "insight" in (changes["type"], row["type"]):
                    raise InvalidInput(
                        "insights are made with remember (type insight, from, confidence), not edited into."
                    )
            if add_aliases or remove_aliases:
                drop = {_norm_name(a) for a in _check_aliases(remove_aliases)}
                kept = [a for a in changes.get("aliases", json.loads(row["aliases"])) if _norm_name(a) not in drop]
                have = {_norm_name(a) for a in kept}
                changes["aliases"] = kept + [a for a in _check_aliases(add_aliases) if _norm_name(a) not in have]
            node = _node_row(row)
            if changes:
                node = await self._update_node(
                    db, node_id, row["revision"] if expected_revision is None else expected_revision, changes, vector
                )
            if changes.get("status") == "active" and row["status"] == "superseded":
                # The replace is undone: insights drawn from it are current again,
                # unless another of their memories is still replaced.
                drawn = await db.all(
                    "SELECT from_id FROM edges WHERE owner = ? AND type = 'derived_from' AND to_id = ?",
                    (self.owner, node_id),
                )
                await self._mark_stale(db, [r["from_id"] for r in drawn])
            if space:
                if row["kind"] != "entity" or row["type"] in (SPACE_TYPE, "category", "root"):
                    raise InvalidInput("only people, projects and other entities move between spaces.")
                for e in await db.all(
                    "SELECT e.id FROM edges e JOIN nodes h ON h.owner = e.owner AND h.type = 'category' "
                    "AND ((e.type = 'is_a' AND e.from_id = ? AND h.id = e.to_id) "
                    "OR (e.type = 'has' AND e.to_id = ? AND h.id = e.from_id)) "
                    "WHERE e.owner = ?",
                    (node_id, node_id, self.owner),
                ):
                    await self.delete_edge(e["id"])
                await self._insert_edge(db, node_id, await self._hub_for(db, node["type"], space), "is_a")
        text = memory_text(node["label"], node.get("content"))
        if row["kind"] == "memory" and text != memory_text(row["label"], row["content"]):
            if not (vector and vector[0] == text):
                self._fill_vectors_later()
            entry = {"id": node_id}
            async with self._read() as db:
                about = await self._about_targets(db, [node_id])
                await self._add_related(db, [(entry, vector[1] if vector and vector[0] == text else None, about)])
            node["related"] = entry["related"]
        return node

    async def overview(self, client_id: str | None = None) -> dict:
        """Where to start, kept small: the account and its connected apps
        (marking the one asking, `client_id`), Me, what's filed in each space,
        the kinds of things stored, and the newest memories. Ids only where an
        app acts on them next (the recent memories); the rest is found by name."""
        spaces = await self.list_spaces()
        async with self._read() as db:
            root = json.loads((await self._get_node_row(db, ROOT_ID))["properties"])
            me = await self._get_node_row(db, ME_ID)
            counts = {}
            for sql in (
                "SELECT to_id AS hub, COUNT(*) AS n FROM edges WHERE owner = ? AND type = 'is_a' GROUP BY to_id",
                "SELECT e.from_id AS hub, COUNT(*) AS n FROM edges e "
                "JOIN nodes t ON t.owner = e.owner AND t.id = e.to_id "
                "WHERE e.owner = ? AND e.type = 'has' AND t.kind = 'entity' AND t.type NOT IN ('space', 'category') "
                "GROUP BY e.from_id",
            ):
                for r in await db.all(sql, (self.owner,)):
                    counts[r["hub"]] = counts.get(r["hub"], 0) + r["n"]
            entity_types = await db.all(
                "SELECT type, COUNT(*) AS n FROM nodes WHERE owner = ? AND kind = 'entity' AND status = 'active' "
                "AND type NOT IN ('root', ?, 'category') AND id <> ? GROUP BY type ORDER BY COUNT(*) DESC, type",
                (self.owner, SPACE_TYPE, ME_ID),
            )
            stale = await db.all(
                "SELECT id, label FROM nodes WHERE owner = ? AND kind = 'memory' AND type = 'insight' "
                "AND status = 'active' AND properties LIKE '%\"stale\": true%' ORDER BY created_at DESC",
                (self.owner,),
            )
            plans = await db.all(
                "SELECT id, label, valid_to, created_at FROM nodes WHERE owner = ? AND kind = 'memory' "
                "AND type = 'plan' AND status = 'active' ORDER BY created_at DESC",
                (self.owner,),
            )
        # Overdue first, then due soonest, then the newest of those with no due date.
        today = datetime.now(UTC).date().isoformat()
        due = sorted((p for p in plans if p["valid_to"]), key=lambda p: p["valid_to"])
        plans = due + [p for p in plans if not p["valid_to"]]
        overdue = {p["id"] for p in due if p["valid_to"][:10] < today}

        def filed(hubs):
            return {h["label"]: counts[h["id"]] for h in hubs if counts.get(h["id"])}

        recent = (await self.feed(limit=OVERVIEW_RECENT))["items"]
        apps = [
            {"name": a["name"], "connected_at": _when(a["connected_at"], with_time=True)}
            | ({"label": a["label"]} if a.get("label") else {})
            | ({"this_app": True} if client_id and a.get("client_id") == client_id else {})
            for a in root.get("connected_apps", [])
        ]
        names = [a for a in json.loads(me["aliases"]) if a not in ("me", "owner")]
        out = {
            "account": {k: v for k, v in root.get("account", {}).items() if k in ("email", "user_id")},
            "connected_apps": apps,
            "me": {k: v for k, v in (("summary", me["summary"]), ("names", names)) if v},
            "spaces": {sp["label"]: filed(sp["hubs"]) for sp in spaces["spaces"]},
            "outside_spaces": filed(spaces["hubs_outside_spaces"]),
            "entity_types": {r["type"]: r["n"] for r in entity_types},
            "recent_memories": [
                {"id": m["id"], "type": m["type"], "label": m["label"], "date": m["created_at"][:10]} for m in recent
            ],
            "insights_to_review": [{"id": r["id"], "label": r["label"]} for r in stale[:OVERVIEW_RECENT]],
            "insights_to_review_count": len(stale),
            "open_plans": [
                {"id": p["id"], "label": p["label"]}
                | ({"due": p["valid_to"]} if p["valid_to"] else {})
                | ({"overdue": True} if p["id"] in overdue else {})
                for p in plans[:OVERVIEW_RECENT]
            ],
            "open_plans_count": len(plans),
            "overdue_plans_count": len(overdue),
            "hint": OVERDUE_HINT if overdue else None,
        }
        return {k: v for k, v in out.items() if v}
