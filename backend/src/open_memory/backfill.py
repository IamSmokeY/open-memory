"""Give every memory a vector: run once after turning embeddings on, and again
whenever saves happened while the provider was down.

    OPENAI_API_KEY=... OPEN_MEMORY_DATABASE_URL=... open-memory-backfill
"""

import argparse
import asyncio

from .config import database_target, load_env_file
from .db import Database, open_database
from .embeddings import Embedder, embedder_from_env, memory_text
from .store import GraphStore

BATCH = 100
TOKENS_PER_MINUTE = 50_000  # half the project's limit, leaving room for live saves and searches


async def backfill(db: Database, embedder: Embedder, batch: int = BATCH, owner: str | None = None) -> dict:
    """Embed memories that have no vector from this model: one owner's, or everyone's."""
    embedded, failed, skip = 0, 0, set()
    stores: dict[str, GraphStore] = {}
    while True:
        async with db.tx(write=False) as conn:
            rows = await conn.all(
                "SELECT n.owner, n.id, n.label, n.content, n.revision FROM nodes n "
                "LEFT JOIN memory_vectors v ON v.owner = n.owner AND v.node_id = n.id AND v.model = ? "
                f"WHERE n.kind = 'memory' AND v.node_id IS NULL{' AND n.owner = ?' if owner else ''} "
                "ORDER BY n.owner, n.id LIMIT ?",
                (embedder.model_id, *([owner] if owner else []), batch + len(skip)),
            )
        rows = [r for r in rows if (r["owner"], r["id"]) not in skip][:batch]
        if not rows:
            return {"embedded": embedded, "failed": failed}
        texts = [memory_text(r["label"], r["content"]) for r in rows]
        vectors = await embedder.embed(texts, within=60)
        if vectors is None:
            # One bad memory shouldn't stop the rest: try them one by one.
            vectors = [((await embedder.embed([t], within=30)) or [None])[0] for t in texts]
        for row, vector in zip(rows, vectors, strict=True):
            if vector is None:
                failed += 1
                skip.add((row["owner"], row["id"]))
                continue
            store = stores.setdefault(row["owner"], GraphStore(db, row["owner"], embedder))
            # Under the owner's lock, and only if it's still the text we embedded.
            async with store._tx() as conn:
                await store._save_vector(conn, row["id"], vector, row["revision"])
            embedded += 1
        await asyncio.sleep(sum(len(t) for t in texts) / 3 / TOKENS_PER_MINUTE * 60)


def main() -> None:
    load_env_file()
    parser = argparse.ArgumentParser(description="Embed every memory that has no vector yet")
    parser.add_argument("--db", help="SQLite file or postgresql:// URL")
    parser.add_argument("--owner", help="only this user ID (default: everyone)")
    args = parser.parse_args()
    embedder = embedder_from_env()
    if embedder is None:
        raise SystemExit("Set OPENAI_API_KEY first.")

    async def run() -> dict:
        db = open_database(database_target(args.db))
        try:
            return await backfill(db, embedder, owner=args.owner)
        finally:
            await db.close()

    result = asyncio.run(run())
    print(f"embedded {result['embedded']} memories, {result['failed']} failed")


if __name__ == "__main__":
    main()
