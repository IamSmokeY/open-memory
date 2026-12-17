"""Shared fixtures. Store and MCP tests run on SQLite, and on Postgres too
when OPEN_MEMORY_TEST_DATABASE_URL points at a throwaway database:

    docker run -d --name om-pg -e POSTGRES_PASSWORD=dev -e POSTGRES_DB=openmemory \\
        -p 127.0.0.1:55432:5432 pgvector/pgvector:pg17
    OPEN_MEMORY_TEST_DATABASE_URL=postgresql://postgres:dev@127.0.0.1:55432/openmemory uv run pytest

Every Postgres test starts from empty tables, so never point this at real data.
"""

import hashlib
import os
import re
from typing import ClassVar

import pytest
import pytest_asyncio

from open_memory.db import PostgresDatabase, open_database
from open_memory.embeddings import Embedder, normalise

PG_URL = os.environ.get("OPEN_MEMORY_TEST_DATABASE_URL")
TABLES = (
    "nodes, node_names, edges, sessions, "
    "oauth_clients, oauth_requests, oauth_codes, oauth_tokens, oauth_grants, oauth_grant_names, changes, "
    "memory_vectors, summaries, summary_sources"
)


_pg: PostgresDatabase | None = None


@pytest.fixture(scope="session")
def pg_db():
    # Connects on first use, inside the test event loop.
    global _pg
    if not PG_URL:
        pytest.skip("set OPEN_MEMORY_TEST_DATABASE_URL to run against Postgres")
    _pg = _pg or PostgresDatabase(PG_URL)
    return _pg


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _close_postgres():
    yield
    if _pg is not None:
        await _pg.close()


@pytest_asyncio.fixture(params=["sqlite", "postgres"])
async def database(request, tmp_path):
    if request.param == "sqlite":
        db = open_database(tmp_path / "test.db")
        yield db
        await db.close()
        return
    db = request.getfixturevalue("pg_db")
    async with db.tx() as conn:
        await conn.run(f"TRUNCATE {TABLES}")
    yield db


class FakeEmbedder(Embedder):
    """Deterministic stand-in for OpenAI: words (and a few synonyms) map to
    fixed directions, so texts that share concepts are close."""

    model_id = "fake/512"
    SYNONYMS: ClassVar[dict[str, str]] = {
        "passport": "travel_document",
        "visa": "travel_document",
        "travel": "travel_document",
        "documents": "travel_document",
        "document": "travel_document",
        "job": "work",
        "works": "work",
        "employed": "work",
        "sde": "work",
        "engineer": "work",
    }
    STOP: ClassVar[set[str]] = {
        "a",
        "an",
        "the",
        "to",
        "of",
        "at",
        "is",
        "they",
        "their",
        "and",
        "get",
        "needs",
        "need",
        "for",
        "my",
    }

    def __init__(self, fail: bool = False):
        super().__init__()
        self.fail = fail
        self.calls = 0

    def vector(self, text: str) -> list[float]:
        v = [0.0] * 512
        for word in re.findall(r"[a-z]+", text.lower()):
            if word in self.STOP:
                continue
            concept = self.SYNONYMS.get(word, word)
            h = hashlib.blake2b(concept.encode(), digest_size=8).digest()
            v[int.from_bytes(h[:2]) % 512] += 1.0 if h[2] % 2 else -1.0
        return normalise(v) if any(v) else [1.0] + [0.0] * 511

    async def _embed(self, texts):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider down")
        return [self.vector(t) for t in texts]
