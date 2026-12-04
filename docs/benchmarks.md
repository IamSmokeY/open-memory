# Benchmarks and limitations

[Back to the README](../README.md)

## Local SQLite benchmark

Measured on December 3, 2026. These are warm, sequential GraphStore calls on
one machine, with embeddings disabled. They measure local storage behavior;
HTTP, MCP transport, JSON serialization, browser rendering, and external API
latency are excluded. Small response checks are included in each timing.

| Operation | 100 memories p50 | p95 | 1,000 memories p50 | p95 |
|---|---:|---:|---:|---:|
| Keyword recall (named project, up to 5 results) | 0.57 | 0.81 | 1.63 | 1.70 |
| Viewer exact-title search (limit 20) | 0.64 | 0.78 | 2.67 | 2.78 |
| Viewer full-text search (unique content token) | 0.41 | 0.53 | 0.65 | 0.72 |
| One-hop traversal (5 or 50 memory links) | 0.34 | 0.47 | 0.79 | 0.82 |
| Latest 20 memories | 0.46 | 0.69 | 0.73 | 0.75 |
| Memory overview | 1.36 | 2.04 | 1.81 | 2.44 |
| Full graph export | 1.97 | 2.10 | 53.37 | 58.07 |
| Save one new memory | 1.65 | 1.94 | 2.46 | 2.76 |

All values are milliseconds. p50 is the median; p95 is the nearest-rank 95th
percentile of the pooled samples. These measurements are not a latency guarantee.

### Method

- Linux x86_64, AMD EPYC 9454P, 8 logical CPUs visible; shared execution environment.
- Python 3.14.4, SQLite 3.46.1, file-backed databases on ext4 with WAL enabled.
- Each size has 20 fictional projects and 100 or 1,000 short memories, evenly
  linked to those projects: 124/1,024 total nodes and 123/1,023 links.
- Three independent runs per size, each with a fresh database. Each operation
  gets 20 warm-ups, then 100 timed calls: 300 measured calls per table cell.
- Reads run before writes. The save benchmark then appends 120 memories per
  run, including warm-ups, so its corpus grows during measurement.
- Exact-title and content-token searches check the expected memory ID.
  Recall checks the named project and a related memory; traversal checks its
  expected node count, and export checks that all seeded memories are present.

The full graph export is much more expensive at 1,000 memories than the small
read operations. Normal viewer refreshes use incremental changes, but initial
loads still need an export. Larger or denser graphs need further measurement.

This synthetic workload checks known lookup behavior. It does not evaluate
natural-language relevance, semantic recall, duplicate-detection quality, or
whether an assistant chooses the right tool.

### Reproduce

From the repository root:

```bash
uv run --locked --project backend python benchmarks/sqlite.py --output benchmarks/sqlite-results.json
```

The script creates and removes temporary databases under the working directory.
It does not load personal configuration, accept a database URL, or call external
APIs. The JSON records the environment, settings, source hash, and percentiles.
Hardware, filesystem, caches, and other running processes will affect results.

[Benchmark script](../benchmarks/sqlite.py) ·
[Measured results](../benchmarks/sqlite-results.json)

## Live embedding benchmark

On December 3, 2026, I asked Open Memory **100 distinct questions** over HTTP
using the MCP client and the real `memory_search` tool. All 1,000 fictional
memories were indexed in PostgreSQL 17.11 with pgvector 0.8.7 and the live
OpenAI embedding model described below.

| Mode | Expected note first | In top 5 | MRR@5 | Median | p95 | Queries/s |
|---|---:|---:|---:|---:|---:|---:|
| Words only | 57/90 | 80/90 | 0.728 | 47 ms | 51 ms | 20.74 |
| Words + embeddings, new queries | 86/90 | 89/90 | 0.970 | 194 ms | 229 ms | 5.04 |
| Same queries, embeddings cached | 86/90 | 89/90 | 0.970 | 50 ms | 53 ms | 19.75 |
| Four clients, new query embeddings | 86/90 | 89/90 | 0.970 | 193 ms | 260 ms | 19.73 |

**Where embeddings helped.** On the 45 direct questions, first-place matches
rose from 42 to 44. On the 45 paraphrases, they rose from 15 to 42. There
were still misses. “When does Birch test its backups?” failed to retrieve the
Birch restore-drill note in the first five. The library computer return policy
ranked second when the question mentioned the book-return slot.

**When the answer is missing.** Ten additional questions asked about related
but undocumented details, such as the museum wheelchair deposit. All four
modes returned candidates for all ten. A related memory can help an assistant
continue a conversation, but its contents still need to support the answer.

### Method and scope

- The fixture pairs 45 fictional facts with one direct question and one
  paraphrase each. Similar facts share names, projects, and topics. Another
  955 templated project log entries act as distractors. Questions and expected
  targets were fixed before measurement. No personal memories were used.
- Each mode runs the same 100 questions in seeded order. Quality uses the 90
  answerable questions. MRR@5 averages the reciprocal of the expected note's
  rank, scoring zero when absent. Latency and throughput cover all 100 calls.
- Timings include MCP over loopback HTTP, tool execution, PostgreSQL and any
  live query embedding request. They exclude indexing, service startup and
  client initialization. Both uncached modes used warm provider connections.
  The four-client run used a fresh embedding cache, with at most four requests
  in flight for one owner.
- There were zero tool errors across 400 calls. Each uncached pass made 100
  provider batches with zero embedding fallbacks. The cached pass made none.
- This is one run on Linux x86_64, Python 3.14.4, AMD EPYC 9454P, with eight
  logical CPUs visible. It does not measure Cloud Run routing, Firebase auth,
  hosted database latency, sustained multi-user capacity, or assistant answer
  accuracy. The authored questions and repetitive log entries limit how well
  the quality scores generalize.

### Reproduce

With Docker, uv, OpenSSL and an exported `OPENAI_API_KEY`, run this from the
repository root. It starts a disposable loopback-only pgvector container, sends
the fictional inputs to OpenAI (billable), and prints per-question results.

```bash
bash benchmarks/run-live.sh > live-results.json
```

[Questions and expected notes](../benchmarks/recall-cases.json) ·
[Benchmark script](../benchmarks/live_embeddings.py) ·
[Results for every question](../benchmarks/live-embeddings-results.json)

## Semantic search configuration

Optional semantic search uses OpenAI's `text-embedding-3-small` at 512 dimensions.
Memory text and semantic queries are sent to OpenAI when enabled. Memory embedding
input uses the first 6,000 characters, capped at 8,000 UTF-8 bytes. Word search
works without an API key and remains available if embeddings fail.

## Current limitations

- **Bounded graph reads.** Traversal supports up to 3 hops, 200 nodes, 100 returned
  links, and 1,000 examined links. Check `truncated` in the response. The viewer's
  default full export includes at most 2,000 nodes and 20,000 links.
- **SQLite scaling.** Operations share a serialized database connection. With
  embeddings enabled, SQLite compares vectors in Python. PostgreSQL uses
  pgvector, but the schema currently creates no approximate-nearest-neighbor
  vector index. Neither backend's semantic-search scaling is measured here.
- **Shared account access.** Connections to the same Open Memory account share
  its saved graph. There is no separate per-app or per-profile memory partition.
  Without sign-in, local clients share the local memory.
- **Storage privacy.** Memory text is stored in the database without application-level
  encryption. Deployment access, storage encryption, and backups are the operator's responsibility.
- **Hosted performance.** The HTTP benchmark exercises PostgreSQL with up to
  four clients on one host. Cloud Run cold starts, remote database round trips,
  live Firebase sign-in, and simultaneous traffic from different owners remain unmeasured.

There is no published, independently judged search-quality benchmark yet.
