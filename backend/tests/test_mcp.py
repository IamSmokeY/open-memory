"""End-to-end through a real MCP client, in-process."""

import json
import logging
from contextlib import asynccontextmanager

import pytest
from mcp import Client

from open_memory.db import open_database
from open_memory.server import INSTRUCTIONS, build_server
from open_memory.store import GraphStore


# Not a fixture: the client's task group must open and close in one task.
@asynccontextmanager
async def connect(database):
    async with Client(build_server(GraphStore(database, owner="tester"))) as c:
        yield c


async def call(client, tool, **args):
    result = await client.call_tool(tool, args)
    assert not result.is_error, result.content
    return result.structured_content


async def test_lists_the_tools(database):
    async with connect(database) as client:
        tools = (await client.list_tools()).tools
        assert {t.name for t in tools} == {
            "memory_overview",
            "memory_search",
            "memory_explore",
            "memory_fetch",
            "remember",
            "add_entity",
            "memory_link",
            "memory_unlink",
            "memory_edit",
            "merge_entities",
            "forget",
        }
        loaded = {t.name for t in tools if (t.meta or {}).get("anthropic/alwaysLoad") is True}
        assert loaded == {"memory_overview", "memory_search", "remember"}


async def test_agent_flow(database):
    async with connect(database) as client:
        out = await call(
            client,
            "remember",
            space="Personal",
            source={"label": "Chat 24 Oct", "content": "we talked plans"},
            items=[
                {
                    "label": "Building Open Memory",
                    "content": "They're building a graph memory service for AI apps.",
                    "about": [{"name": "Open Memory", "type": "project"}],
                },
                {
                    "label": "Graph before vectors",
                    "type": "decision",
                    "content": "Graph tools come first; vector search (e.g. Qdrant) comes later.",
                    "about": [{"name": "Open Memory", "type": "project"}],
                },
            ],
        )
        assert [s["created"] for s in out["saved"]] == [True, True] and out["source_id"]
        project = out["saved"][0]["about"][0]
        assert project["status"] == "created"
        assert out["saved"][1]["about"][0]["id"] == project["id"]  # the same new project, not a duplicate

        overview = await call(client, "memory_overview")
        assert list(overview["spaces"]) == ["Personal"] and overview["entity_types"] == {"project": 1}
        assert {m["label"] for m in overview["recent_memories"]} == {"Building Open Memory", "Graph before vectors"}

        hit = (await call(client, "memory_search", query="open memory"))["nodes"][0]
        assert hit["id"] == project["id"]
        walk = await call(client, "memory_explore", ids=[project["id"]], direction="in", link_types=["about"])
        decision = next(n for n in walk["nodes"] if n["type"] == "decision")
        assert "Qdrant" in (await call(client, "memory_fetch", ids=[decision["id"]]))["nodes"][0]["content"]

        out = await call(
            client,
            "remember",
            items=[
                {
                    "label": "Vectors in Postgres",
                    "type": "decision",
                    "replaces": decision["id"],
                    "content": "Vector search will use pgvector in the same Postgres instead of Qdrant.",
                }
            ],
        )
        assert out["saved"][0]["replaced"] == decision["id"]
        assert (await call(client, "memory_fetch", ids=[decision["id"]]))["nodes"][0]["status"] == "superseded"

        assert (await call(client, "memory_edit", id=project["id"], aliases=["OM"]))["aliases"] == ["OM"]
        assert (await call(client, "memory_search", query="om"))["nodes"][0]["id"] == project["id"]


async def test_errors_come_back_as_tool_errors(database):
    async with connect(database) as client:
        result = await client.call_tool("memory_edit", {"id": "me", "content": "x"})
        assert result.is_error and "expected_revision" in result.content[0].text
        result = await client.call_tool("memory_link", {"from_id": "me", "to_id": "ghost", "type": "knows"})
        assert result.is_error and "does not exist" in result.content[0].text
        result = await client.call_tool("forget", {"id": "me"})
        assert result.is_error and "can't be forgotten" in result.content[0].text


async def test_tools_refuse_arguments_they_dont_take(database):
    store = GraphStore(database, owner="u1")
    mcp = build_server(store)
    a = (await store.remember([{"label": "One note", "content": "A note."}]))["saved"][0]["id"]
    b = (await store.remember([{"label": "Two note", "content": "Another note."}]))["saved"][0]["id"]
    tool = mcp._tool_manager.get_tool("memory_link")
    assert tool.parameters["additionalProperties"] is False
    with pytest.raises(Exception, match="expected_revision"):
        await mcp.call_tool("memory_link", {"from_id": a, "to_id": b, "type": "relates_to", "expected_revision": 1})
    await mcp.call_tool("memory_link", {"from_id": a, "to_id": b, "type": "relates_to"})


def test_tool_descriptions_fit_the_common_limit(tmp_path):
    # OpenAI-style apps (Grok among them) cut tool descriptions at 1024 characters.
    for tool in build_server(GraphStore(open_database(tmp_path / "unused.db")))._tool_manager.list_tools():
        assert len(tool.description) <= 1024, tool.name
    assert len(INSTRUCTIONS) <= 1024


async def test_a_stale_forget_comes_back_as_a_conflict(database):
    store = GraphStore(database, owner="u1")
    mcp = build_server(store)
    mid = (await store.remember([{"label": "Gym plan", "content": "Mondays."}]))["saved"][0]["id"]
    await store.edit(mid, {"summary": "Mondays and Thursdays"})
    with pytest.raises(Exception, match=r"conflict: .*nothing was deleted"):
        await mcp.call_tool("forget", {"id": mid, "expected_revision": 1})


async def test_listing_options_dont_mix_with_a_search(database):
    mcp = build_server(GraphStore(database, owner="u1"))
    with pytest.raises(Exception, match="leave out keywords and query"):
        await mcp.call_tool("memory_search", {"keywords": ["passport"], "since": "2026-10-24"})


async def test_remember_refuses_unknown_fields_and_types(database):
    mcp = build_server(GraphStore(database, owner="u1"))
    with pytest.raises(Exception, match="replace"):
        await mcp.call_tool("remember", {"items": [{"label": "Gym", "content": "Mondays.", "replace": "x"}]})
    with pytest.raises(Exception, match="type"):
        await mcp.call_tool("remember", {"items": [{"label": "Gym", "content": "Mondays.", "type": "todo"}]})
    with pytest.raises(Exception, match="nam"):
        await mcp.call_tool("remember", {"items": [{"label": "Gym", "content": "Mondays.", "about": [{"nam": "X"}]}]})


async def test_remember_takes_insights_through_the_from_field(database):
    store = GraphStore(database, owner="u1")
    mcp = build_server(store)
    a = (await store.remember([{"label": "Runs daily", "content": "They run every morning."}]))["saved"][0]["id"]
    b = (await store.remember([{"label": "Signed up for a race", "content": "A 10k in May."}]))["saved"][0]["id"]
    item = {"label": "Training for the 10k", "content": "Daily runs are for the race.", "type": "insight"}
    await mcp.call_tool("remember", {"items": [item | {"from": [a, b], "confidence": 0.8}]})
    hits = (await store.find(keywords=["Training for the 10k"]))["nodes"]
    assert hits and hits[0]["type"] == "insight"


async def test_a_replacement_keeps_the_old_type(database):
    store = GraphStore(database, owner="u1")
    mcp = build_server(store)
    old = (await store.remember([{"label": "Likes tea", "content": "Green tea.", "type": "preference"}]))["saved"][0]
    await mcp.call_tool(
        "remember", {"items": [{"label": "Likes coffee", "content": "Now coffee.", "replaces": old["id"]}]}
    )
    await mcp.call_tool("remember", {"items": [{"label": "Gym", "content": "Mondays."}]})
    types = {h["label"]: h["type"] for h in (await store.list_nodes(kind="memory"))["nodes"]}
    assert types["Likes coffee"] == "preference" and types["Gym"] == "fact"


async def test_results_are_compact_json(database):
    async with connect(database) as client:
        saved = await call(client, "remember", items=[{"label": "Café plans", "content": "Tea, coffee\nand cake."}])
        result = await client.call_tool("memory_fetch", {"ids": [saved["saved"][0]["id"]]})
        assert not result.is_error
        text = result.content[0].text
        assert text == json.dumps(result.structured_content, ensure_ascii=False, separators=(",", ":"))
        assert json.loads(text)["nodes"][0]["content"] == "Tea, coffee\nand cake."


async def test_each_tool_call_is_logged_without_what_it_says(database, caplog):
    caplog.set_level(logging.INFO, logger="open_memory")
    async with connect(database) as client:
        await call(client, "remember", items=[{"label": "Secret plan", "content": "Alex plans a surprise."}])
        failed = await client.call_tool("forget", {"id": "nope"})
        await client.call_tool("memory_fetch", {"ids": ["x"], "my secret key name": 1})
        await client.call_tool("remember", {"items": "Secret diagnosis as a string"})
        await client.call_tool("memory_search", {"keywords": ["Secretname"], "type": "person"})
    calls = [r.fields for r in caplog.records if getattr(r, "fields", {}).get("event") == "tool_call"]
    saved, fetched, odd, wrong_shape, _ = calls
    assert saved["tool"] == "remember" and saved["outcome"] == "success" and saved["args"] == ["items"]
    assert saved["counts"]["saved"] == 1 and saved["duration_ms"] >= 0
    assert fetched["tool"] == "forget" and fetched["outcome"] == "error" and failed.is_error
    # A key the tool doesn't take is counted, not named: the caller picks keys.
    assert odd["args"] == ["ids"] and odd["unknown_args"] == 1 and odd["invalid"] == ["<extra>"]
    # Failures say what kind and where, never the text that was sent.
    assert fetched["error_type"] == "NotFound" and wrong_shape["error_type"] == "ValidationError"
    assert wrong_shape["invalid"] == ["items:list_type"]
    assert not any(word in json.dumps(calls).lower() for word in ("secret", "surprise", "diagnosis"))
