"""Measure memory_search over loopback HTTP against a fresh pgvector database."""

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import socket
import statistics
from contextlib import AsyncExitStack
from pathlib import Path
from time import perf_counter

import uvicorn
from mcp import Client

from open_memory.app import create_app
from open_memory.auth import ViewerAuth
from open_memory.db import open_database
from open_memory.embeddings import DIMS, MODEL, OpenAIEmbedder
from open_memory.store import GraphStore


def workload():
    fixture = Path(__file__).with_name("recall-cases.json").read_bytes()
    data = json.loads(fixture)
    notes = []
    queries = []
    for case in data["cases"]:
        notes.append(case["note"])
        queries.extend((case[k], len(notes) - 1, k) for k in ("direct", "paraphrase"))
    queries.extend((q, None, "unanswerable") for q in data["unanswerable"])
    if len(queries) != 100 or len({q.casefold() for q, _, _ in queries}) != 100:
        raise ValueError("Expected 100 distinct queries")
    projects = ["Atlas", "Birch", "Juniper", "Orchid", "Cedar"]
    tasks = ["reviewed the release checklist", "tested a restore", "updated the on-call roster", "audited access"]
    for i in range(1000 - len(notes)):
        notes.append(f"{projects[i % 5]} operations log {i + 1}: the team {tasks[(i // 5) % 4]} for ticket {8000 + i}.")
    random.Random(42).shuffle(queries)  # noqa: S311 -- reproducible order
    return notes, queries, hashlib.sha256(fixture).hexdigest()


class Meter(OpenAIEmbedder):
    def __init__(self, key):
        super().__init__(key)
        self.calls = 0
        self.fallbacks = 0

    async def _embed(self, texts):
        self.calls += 1
        return await super()._embed(texts)

    async def embed(self, texts, within=5.0):
        result = await super().embed(texts, within)
        self.fallbacks += result is None
        return result


async def phase(url, queries, ids, workers, meter):
    rows = []
    calls, fallbacks = (meter.calls, meter.fallbacks) if meter else (0, 0)
    async with AsyncExitStack() as stack:
        clients = [await stack.enter_async_context(Client(url)) for _ in range(workers)]
        queue = iter(queries)

        async def worker(client):
            for query, target, group in queue:
                start = perf_counter()
                error = None
                hits = []
                try:
                    async with asyncio.timeout(15):
                        response = await client.call_tool(
                            "memory_search", {"query": query, "kind": "memory", "limit": 5}
                        )
                    if response.is_error:
                        raise ValueError("tool error")
                    hits = [n["id"] for n in response.structured_content["nodes"]]
                except Exception as exc:
                    error = type(exc).__name__
                rows.append(
                    dict(
                        question=query,
                        group=group,
                        latency_ms=round((perf_counter() - start) * 1000, 3),
                        rank=hits.index(ids[target]) + 1 if target is not None and ids[target] in hits else None,
                        returned=len(hits),
                        error=error,
                    )
                )

        start = perf_counter()
        await asyncio.gather(*(worker(c) for c in clients))
        seconds = perf_counter() - start
    times = sorted(r["latency_ms"] for r in rows)
    positive = [r for r in rows if r["group"] != "unanswerable"]
    negative = [r for r in rows if r["group"] == "unanswerable"]
    return dict(
        queries=len(rows),
        workers=workers,
        errors=sum(bool(r["error"]) for r in rows),
        provider_batches=meter.calls - calls if meter else 0,
        embedding_fallbacks=meter.fallbacks - fallbacks if meter else 0,
        top1=sum(r["rank"] == 1 for r in positive),
        top5=sum(bool(r["rank"]) for r in positive),
        mrr5=round(statistics.mean(1 / r["rank"] if r["rank"] else 0 for r in positive), 3),
        empty_on_unanswerable=sum(not r["returned"] and not r["error"] for r in negative),
        p50_ms=statistics.median(times),
        p95_ms=times[math.ceil(0.95 * len(times)) - 1],
        queries_per_second=round(len(rows) / seconds, 2),
        samples=sorted(rows, key=lambda r: r["question"]),
    )


async def run():
    notes, queries, digest = workload()
    key = os.environ["OPENAI_API_KEY"]
    port = int(os.environ["BENCHMARK_PORT"])
    db = open_database(f"postgresql://postgres:{os.environ['POSTGRES_PASSWORD']}@127.0.0.1:{port}/benchmark")
    embedder, other = Meter(key), Meter(key)
    store = GraphStore(db, owner="benchmark", embedder=embedder)
    app = create_app(store, ViewerAuth(None, db))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    if serving.done():
                        raise RuntimeError("Server startup failed")
                    await asyncio.sleep(0.05)
            ids = []
            async with db.tx() as conn:
                if (await conn.one("SELECT count(*) AS n FROM nodes WHERE kind='memory'"))["n"]:
                    raise RuntimeError("Benchmark requires a fresh database")
            for i in range(0, len(notes), 20):
                saved = await store.remember(
                    [{"label": f"Note {j}", "content": notes[j], "force": True} for j in range(i, i + 20)]
                )
                ids.extend(r["id"] for r in saved["saved"])
            async with db.tx() as conn:
                count = await conn.one(
                    "SELECT count(*) AS n FROM memory_vectors WHERE owner=? AND model=? AND vector_dims(embedding)=?",
                    ("benchmark", embedder.model_id, DIMS),
                )
                versions = await conn.one(
                    "SELECT current_setting('server_version') AS postgres, extversion AS pgvector "
                    "FROM pg_extension WHERE extname='vector'"
                )
            if len(set(ids)) != 1000 or count["n"] != 1000:
                raise RuntimeError("Incomplete corpus or vectors")
            result = dict(fixture_sha256=digest, model=MODEL, dimensions=DIMS, notes=len(ids), versions=versions)
            for name, meter, workers in [
                ("words", None, 1),
                ("new", embedder, 1),
                ("cached", embedder, 1),
                ("concurrent_new", other, 4),
            ]:
                store.embedder = meter
                if meter is other:
                    await meter.warm_up()
                result[name] = await phase(url, queries, ids, workers, meter)
            return result
        finally:
            server.should_exit = True
            await serving
            for meter in [embedder, other]:
                if meter._client:
                    await meter._client.close()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    print(json.dumps(asyncio.run(run()), indent=2))
