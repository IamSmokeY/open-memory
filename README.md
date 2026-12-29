<p align="center">
  <img src="frontend/logo.svg" width="64" height="64" alt="Open Memory logo">
</p>

<h1 align="center">Open Memory</h1>

<p align="center">
  <a href="https://github.com/IamSmokeY/open-memory/actions/workflows/ci.yml"><img src="https://github.com/IamSmokeY/open-memory/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI status"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-3DA639" alt="License: MIT"></a>
  <a href="#quickstart"><img src="https://img.shields.io/badge/Python-3.14%2B-3776AB?logo=python&amp;logoColor=white" alt="Python: 3.14+"></a>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-HTTP_%2B_stdio-7C3AED" alt="MCP: HTTP and stdio"></a>
</p>

<p align="center"><strong>One memory for all your AI assistants.</strong></p>
<p align="center">Shared context across AI apps, accounts, and profiles.</p>

<p align="center">
  <a href="https://open-memory-project.web.app/">Hosted webpage</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#connect-your-assistant">Connect an assistant</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="docs/deployment.md">Deployment</a>
</p>

![An AI app saves two memories over MCP; they appear in the Open Memory feed and graph as they are saved, then a search finds one of them](docs/images/open-memory-demo.gif)

*The actual viewer, running locally with fictional example data. Memories are saved over MCP while it records.*

## Why I built it

Context gets split across AI apps, accounts, and profiles. Even two Claude
accounts—one for work and one personal—can leave you repeating the same
background. I built Open Memory so the context I save can travel with me.

Connect each app, account, or profile to the same Open Memory account. Each
connection can access the same saved people, projects, preferences, decisions,
and plans. Assistants read and write through
[Model Context Protocol (MCP)](https://modelcontextprotocol.io/), while a
browser viewer lets you explore what was saved and how it connects.

## What it does

- **Shares context across apps and accounts.** Connect MCP clients to the same memory over HTTP or stdio.
- **Makes memory visible.** Explore a 3D graph, search your notes, and browse a feed of what each app saved.
- **Searches by words and meaning.** Keyword search works out of the box; an OpenAI key enables semantic search.
- **Keeps history when facts change.** Replace or extend memories, and flag insights whose supporting facts changed.
- **Handles ambiguous names.** Returns candidates instead of guessing which person or project you meant.
- **Runs locally or with sign-in.** Start with SQLite; use PostgreSQL and Firebase Authentication for a hosted setup.

For example, tell one assistant that you're building a reading tracker called
Atlas and chose SQLite for the prototype. Another connected app or account
can find that decision and continue from there. The viewer shows the project,
the decision, and the link between them.

![Open Memory in dark mode, showing the complete graph of connected people, projects, and memories alongside the feed](docs/images/open-memory.png)

## Quickstart

Requires **Python 3.14** and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/IamSmokeY/open-memory.git
cd open-memory/backend
uv sync --locked
uv run open-memory-server
```

Open **[localhost:8766](http://127.0.0.1:8766)**. No API key, database service,
or sign-in setup is needed for local use. An assistant saves memories through
MCP; the viewer displays them.

Local data is stored in `~/.open-memory/open-memory.db`.
Without sign-in, connected local clients share that memory. Keep the default
loopback binding for this mode.

### Or use Docker Compose

From the repository root, with Docker and Compose installed:

```bash
docker compose up --build
```

Open [localhost:8080](http://127.0.0.1:8080). The app uses SQLite in a persistent
Docker volume and is exposed only on localhost. No sign-in or API key is needed.
The container allows unauthenticated access internally so Docker can forward
local requests to it.

Stop it with `Ctrl+C`, or use `docker compose down`. Saved memories remain in
the volume. Connect assistants through the HTTP endpoint below; this database
is separate from a Python installation's local database.

## Connect your assistant

### Local MCP over stdio

For Claude Code:

```bash
claude mcp add open-memory -- uv run --project /absolute/path/to/open-memory/backend open-memory
```

The viewer and stdio server use the same database by default. Keep the viewer
running to watch memories appear as an assistant saves them.

### MCP over HTTP

For clients that support local HTTP servers, the endpoint is
`http://127.0.0.1:8766/mcp` with Python or `http://127.0.0.1:8080/mcp` with
Docker Compose. Remote connectors need a reachable deployment.

With Firebase sign-in enabled, apps connect to `https://YOUR_DOMAIN/mcp`
through OAuth. Each user gets their own memory, and **Connected apps** in the
viewer lets them inspect and revoke access.

See the [deployment guide](docs/deployment.md) for sign-in and hosting setup.

Client-specific examples for **Claude, ChatGPT, Cursor, and Codex**, including
Claude's tool approvals, are in the [connection guide](docs/clients.md).

## How it works

```mermaid
flowchart LR
    A[AI assistants] -->|MCP over HTTP| B[FastAPI]
    V[Browser viewer] -->|JSON API| B
    B --> G[GraphStore]
    L[Local MCP over stdio] --> G
    G --> D[(SQLite or PostgreSQL)]
    G -. Optional semantic search .-> E[OpenAI embeddings]
```

Memories and entities are nodes; typed links describe how they relate.
The graph, text search, and optional vectors live in the same database.
SQLite keeps local setup small, while PostgreSQL uses pgvector for semantic
search. In hosted mode, owner-scoped rows separate users' data.

The frontend uses Three.js and 3d-force-graph. It fetches incremental changes
so a new memory can update the graph and feed without reloading the page.

### MCP tools

| Task | Tools |
|---|---|
| Orient and recall | `memory_overview`, `memory_search`, `memory_explore`, `memory_fetch` |
| Save context | `remember`, `add_entity` |
| Connect and correct | `memory_link`, `memory_unlink`, `memory_edit`, `merge_entities` |
| Remove a memory | `forget` |

Edits can check revisions to avoid overwriting newer changes. Destructive
operations protect the base nodes and support revision checks too.

## Configuration

Defaults work without a configuration file. For optional settings, copy
[.env.example](.env.example) from the repository root:

```bash
mkdir -p ~/.open-memory
cp -n .env.example ~/.open-memory/server.env
chmod 600 ~/.open-memory/server.env
```

Edit that file and uncomment the settings you need. Existing environment
variables take precedence. A `.env` file in the checkout is not loaded
automatically.

| Setting | Purpose |
|---|---|
| `OPEN_MEMORY_DB` | SQLite file path |
| `OPEN_MEMORY_DATABASE_URL` | PostgreSQL connection string; overrides SQLite |
| `OPENAI_API_KEY` | Enable semantic search with OpenAI embeddings |
| `ANTHROPIC_API_KEY` | Enable written summaries in the viewer, by Claude |
| `OPEN_MEMORY_FIREBASE_CONFIG` | Firebase web config JSON or its file path |
| `OPEN_MEMORY_PUBLIC_URL` | Public URL for a hosted instance |
| `OPEN_MEMORY_HOST`, `OPEN_MEMORY_PORT` | Listen address; defaults to `127.0.0.1:8766` |
| `OPEN_MEMORY_ALLOW_OPEN` | Set to `1` to listen beyond localhost without sign-in |
| `OPEN_MEMORY_FRONTEND_DIR` | Viewer files, when not served from the checkout |
| `OPEN_MEMORY_LOG_LEVEL`, `OPEN_MEMORY_LOG_FORMAT` | Log verbosity; `json` for structured logs |

Search falls back to words when embeddings are unavailable. Enabling
embeddings sends memory text and semantic queries to OpenAI. Summaries are
written when someone opens a summary or a project page in the viewer, kept
until the memories they read change, and send the memories being summarised
to Anthropic.

## Benchmarks and limitations

At 1,000 synthetic memories, the local SQLite benchmark measured a 1.63 ms
median keyword recall and a 53.37 ms median full graph export. These are warm,
sequential storage calls with embeddings disabled, excluding network and UI time.

A separate MCP benchmark used 100 purpose-written questions and 1,000 synthetic
memories in PostgreSQL. With live OpenAI embedding calls, the expected memory
ranked first on 86 of 90 answerable questions, up from 57 with word search. The other 10 questions tested what happens when the answer is missing.

See the [full results, reproduction steps, and current limits](docs/benchmarks.md).

## Development

From `backend/`:

```bash
uv run --locked pytest
uv run --locked ruff check --config pyproject.toml src tests ../benchmarks
uv run --locked ruff format --check --config pyproject.toml src tests ../benchmarks
```

PostgreSQL cases are skipped unless `OPEN_MEMORY_TEST_DATABASE_URL` points to
a disposable pgvector database. Setup instructions are in
[tests/conftest.py](backend/tests/conftest.py); tests clear that database.

From the repository root:

```bash
(cd frontend && npx --yes @biomejs/biome@2.5.15 check .)
sh frontend/vendor/build.sh
```

Rebuilding vendor bundles requires Node.js 24. CI runs both database backends,
lint, formatting, vendor reproducibility checks, and a Docker build. Embedding
and sign-in tests use stand-ins; they do not verify live OpenAI or Firebase.

```text
backend/src/open_memory/  API, MCP tools, graph storage, search, auth
backend/tests/            Storage, search, protocol, and security tests
frontend/                Graph viewer and memory feed
benchmarks/              Benchmark scripts, questions, and measured results
ops/                     Firebase Hosting deploy script and config
docs/                    Client, deployment, and benchmark guides
```

Small fixes and focused contributions are welcome. Include the relevant
checks with your change, and use fictional data in examples and tests.

## License and credit

Built by **M S Darshan Kirthic**. Licensed under [MIT](LICENSE).
See [third-party notices](docs/THIRD_PARTY_NOTICES.md) for bundled libraries and icons.

If you use Open Memory, a credit and link back would be appreciated. This is optional.
