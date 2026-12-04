"""Local SQLite timings using disposable, fictional data and no external APIs."""

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from open_memory import store as store_module
from open_memory.db import open_database
from open_memory.store import GraphStore


def check(condition):
    if not condition:
        raise RuntimeError("Unexpected benchmark response")


async def measure(operation, samples, warmups):
    timings = []
    for i in range(warmups + samples):
        start = time.perf_counter_ns()
        result = await operation(i)
        elapsed = (time.perf_counter_ns() - start) / 1_000_000
        if i >= warmups:
            timings.append(elapsed)
    return timings, result


async def run_case(size, samples, warmups):
    with tempfile.TemporaryDirectory(prefix=".open-memory-bench-", dir=Path.cwd()) as temporary:
        db = open_database(Path(temporary) / "benchmark.db")
        store = GraphStore(db, owner="benchmark")
        try:
            projects = []
            for i in range(20):
                project = (await store.add_entity(f"Atlas project {i:02}", "project", space="Demo"))["entity"]
                projects.append(project)
            ids = set()
            notes = []
            for start in range(0, size, 20):
                items = [
                    {
                        "label": f"Fictional note {i:05}",
                        "content": (f"Tony recorded detail {i} for Atlas project {i % 20:02}; SQLite record{i:05}."),
                        "about": [{"id": projects[i % 20]["id"]}],
                    }
                    for i in range(start, min(start + 20, size))
                ]
                saved = (await store.remember(items))["saved"]
                ids.update(item["id"] for item in saved)
                notes.extend(saved)
            check(len(ids) == size)
            initial = await store.export_graph()

            async def recall(i):
                p = projects[i % 20]
                out = await store.find(keywords=[p["label"]], limit=5)
                check(out["nodes"][0]["id"] == p["id"])
                check(any(n["id"] in ids for n in out["nodes"]))
                return out

            async def search(i):
                out = await store.search(f"Fictional note {i % size:05}", limit=20)
                check(out["nodes"][0]["id"] == notes[i % size]["id"])
                return out

            async def content_search(i):
                out = await store.search(f"record{i % size:05}", limit=20)
                check([n["id"] for n in out["nodes"]] == [notes[i % size]["id"]])
                return out

            async def walk(i):
                out = await store.traverse(
                    [projects[i % 20]["id"]], depth=1, direction="in", edge_types=["about"], max_nodes=200
                )
                check(len(out["nodes"]) == size // 20 + 1 and not out["truncated"])
                return out

            async def feed(_):
                out = await store.feed(limit=20)
                check(len(out["items"]) == 20 and out["total"] == size)
                return out

            async def overview(_):
                out = await store.overview()
                check(len(out["recent_memories"]) == 5)
                return out

            async def export(_):
                out = await store.export_graph()
                check({n["id"] for n in out["nodes"] if n["kind"] == "memory"} == ids)
                check(not out["truncated"])
                return out

            async def save(i):
                out = await store.remember(
                    [{"label": f"New detail {i:05}", "content": f"Tony added fictional benchmark detail {i}."}]
                )
                check(out["saved"][0]["created"])
                return out

            timings = {}
            for name, operation in (
                ("keyword_recall", recall),
                ("exact_title_search", search),
                ("content_search", content_search),
                ("one_hop_walk", walk),
                ("feed_20", feed),
                ("overview", overview),
                ("graph_export", export),
                ("save_one", save),
            ):
                timings[name], _ = await measure(operation, samples, warmups)
            return {
                "memories": size,
                "nodes": len(initial["nodes"]),
                "edges": len(initial["edges"]),
                "timings": timings,
            }
        finally:
            await db.close()


def summary(values):
    ordered = sorted(values)
    return {
        "samples": len(values),
        "p50_ms": round(statistics.median(values), 3),
        "p95_ms": round(ordered[math.ceil(0.95 * len(values)) - 1], 3),
    }


async def benchmark(args):
    warmups = 20
    results = []
    for size in (100, 1_000):
        combined = defaultdict(list)
        for number in range(args.runs):
            print(f"{size} memories: run {number + 1}/{args.runs}", file=sys.stderr)
            run = await run_case(size, args.samples, warmups)
            for name, values in run["timings"].items():
                combined[name].extend(values)
        results.append(
            {k: run[k] for k in ("memories", "nodes", "edges")}
            | {"operations": {k: summary(v) for k, v in combined.items()}}
        )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.samples < 1 or args.runs < 1:
        parser.error("samples and runs must be positive")
    results = asyncio.run(benchmark(args))
    warmups = 20
    cpu = platform.processor()
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        cpu = next(
            (
                line.split(":", 1)[1].strip()
                for line in cpuinfo.read_text().splitlines()
                if line.startswith("model name")
            ),
            cpu,
        )
    output = {
        "store_source_sha256": hashlib.sha256(Path(store_module.__file__).read_bytes()).hexdigest(),
        "backend": "SQLite, file-backed, one owner, sequential requests",
        "database_location": "disposable directories under the current working directory",
        "embeddings": "disabled; no provider calls",
        "environment": {
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "os": platform.system(),
            "architecture": platform.machine(),
            "cpu": cpu,
            "logical_cpus_visible": os.cpu_count(),
        },
        "runs_per_size": args.runs,
        "warmups_per_operation_per_run": warmups,
        "timing_includes": (
            "GraphStore call plus response validation; excludes process startup, "
            "seeding, HTTP/MCP, JSON serialization, and external services"
        ),
        "results": results,
    }
    text = json.dumps(output, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
