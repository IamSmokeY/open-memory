import asyncio

import pytest

from open_memory.db import open_database
from open_memory.store import (
    Conflict,
    GraphStore,
    InvalidInput,
    NotFound,
    writing_app,
)


@pytest.fixture
def store(database):
    return GraphStore(database, owner="tester")


async def node(store, **fields):
    # A bare node, without the filing and matching remember and add_entity do.
    async with store._tx() as db:
        return await store._insert_node(db, **fields)


async def entity(store, label, type="project", **kw):
    return await node(store, kind="entity", type=type, label=label, **kw)


async def memory(store, label, content="details", **kw):
    return await node(store, kind="memory", type="fact", label=label, content=content, **kw)


async def edge_count(store, to_id):
    async with store.db.tx(write=False) as db:
        return (await db.one("SELECT COUNT(*) AS n FROM edges WHERE owner = ? AND to_id = ?", (store.owner, to_id)))[
            "n"
        ]


# --- base structure


async def test_base_nodes_exist(store):
    out = await store.traverse(["root"], direction="out")
    assert {n["label"] for n in out["nodes"]} == {"Root", "Me"}
    assert out["seed_ids"] == ["root"]


async def test_base_nodes_are_idempotent(tmp_path):
    first = open_database(tmp_path / "m.db")
    await GraphStore(first).list_nodes()  # creates Root and Me
    await first.close()
    again = open_database(tmp_path / "m.db")
    await GraphStore(again).list_nodes()  # repeat initialization against the existing database
    async with again.tx(write=False) as conn:
        assert (await conn.one("SELECT COUNT(*) AS n FROM nodes WHERE kind = 'entity'"))["n"] == 2
    await again.close()


async def test_root_cannot_be_deleted(store):
    with pytest.raises(InvalidInput):
        await store.delete_node("root")


# --- nodes


async def test_root_carries_the_account_and_its_apps(store):
    await store.update_root(account={"user_id": "uidMe", "email": "me@example.com"})
    apps = [
        {"client_id": "c1", "name": "Claude", "connected_at": 1792900000.0},
        {"client_id": "c2", "name": "Stark Industries", "connected_at": 1792800000.0},
    ]
    await store.update_root(apps=apps)
    root = (await store.get_nodes(["root"]))["nodes"][0]
    assert "signed in with me@example.com (user ID uidMe)" in root["content"]
    assert "- Claude, connected 2026-10-25" in root["content"]
    assert "- Stark Industries, connected" in root["content"]
    assert root["properties"]["account"]["email"] == "me@example.com"

    await store.update_root(account={"user_id": "uidMe", "email": "me@example.com"})
    assert (await store.get_nodes(["root"]))["nodes"][0]["revision"] == root["revision"]

    seen = await store.overview(client_id="c1")
    assert seen["account"] == {"user_id": "uidMe", "email": "me@example.com"}
    assert [(a["name"], a.get("this_app", False)) for a in seen["connected_apps"]] == [
        ("Claude", True),
        ("Stark Industries", False),
    ]

    await store.update_root(apps=[])
    assert "No AI apps connected." in (await store.get_nodes(["root"]))["nodes"][0]["content"]


async def test_search_results_carry_the_memory_text(store):
    await store.remember([{"label": "Needs a passport", "content": "They haven't got a passport yet."}])
    long = " ".join(["word"] * 600)
    await store.remember([{"label": "Long notes", "content": long}])
    (hit,) = (await store.search("passport"))["nodes"]
    assert hit["content"] == "They haven't got a passport yet." and "truncated" not in hit
    (hit,) = [n for n in (await store.list_nodes(kind="memory"))["nodes"] if n["label"] == "Long notes"]
    assert hit["truncated"] is True and len(hit["content"].split(" ")) == 501  # 500 words + "…"
    assert not [n for n in (await store.list_nodes())["nodes"] if n["type"] in ("root", "space", "category")]
    await store.remember([{"label": "No spaces", "content": "x" * 9000}])
    (hit,) = [n for n in (await store.list_nodes(kind="memory"))["nodes"] if n["label"] == "No spaces"]
    assert hit["truncated"] is True and len(hit["content"]) == 4002


async def test_aliases_can_be_added_and_removed_without_resending(store):
    await store.edit("me", {"aliases": ["Alex", "me", "owner"]})
    await store.edit("me", {}, add_aliases=["Alex Morgan Lee", "alex"])  # "alex" is already there
    assert (await store.get_nodes(["me"]))["nodes"][0]["aliases"] == ["Alex", "me", "owner", "Alex Morgan Lee"]
    await store.edit("me", {}, remove_aliases=["ALEX"])
    assert (await store.get_nodes(["me"]))["nodes"][0]["aliases"] == ["me", "owner", "Alex Morgan Lee"]
    (hit,) = (await store.search("Alex Morgan Lee"))["nodes"]
    assert hit["id"] == "me"
    assert not [n for n in (await store.search("Alex"))["nodes"] if n["match"] == "exact"]


async def test_remember_keeps_dates_however_it_saves(store):
    first = (
        await store.remember(
            [
                {
                    "label": "Lived in Bangalore",
                    "content": "They lived in Bangalore.",
                    "valid_from": "2020-01-01",
                    "valid_to": "2024-06-30",
                }
            ]
        )
    )["saved"][0]
    moved = (
        await store.remember(
            [
                {
                    "label": "Lives in Chennai",
                    "content": "They moved to Chennai.",
                    "valid_from": "2024-07-01",
                    "valid_to": "2026-01-01",
                    "replaces": first["id"],
                }
            ]
        )
    )["saved"][0]
    flat = (
        await store.remember(
            [
                {
                    "label": "Rents a flat in Adyar",
                    "content": "They rent a flat in Adyar.",
                    "valid_from": "2024-08-01",
                    "extends": moved["id"],
                }
            ]
        )
    )["saved"][0]
    assert (first["valid_from"], first["valid_to"]) == ("2020-01-01", "2024-06-30")
    assert (moved["valid_from"], moved["valid_to"]) == ("2024-07-01", "2026-01-01")
    assert flat["valid_from"] == "2024-08-01" and "valid_to" not in flat
    stored = {n["id"]: n for n in (await store.get_nodes([first["id"], moved["id"], flat["id"]]))["nodes"]}
    assert stored[moved["id"]]["valid_to"] == "2026-01-01"
    assert stored[flat["id"]]["valid_from"] == "2024-08-01"


async def test_links_only_land_on_current_memories(store):
    v1 = (await store.remember([{"label": "Version one", "content": "The first version."}]))["saved"][0]["id"]
    v2 = (await store.remember([{"label": "Version two", "content": "The second version.", "replaces": v1}]))["saved"][
        0
    ]["id"]
    v3 = (await store.remember([{"label": "Version three", "content": "The third version.", "replaces": v2}]))["saved"][
        0
    ]["id"]
    note = (await store.remember([{"label": "Another note", "content": "Something else."}]))["saved"][0]["id"]
    with pytest.raises(InvalidInput, match=f"replaced by '{v3}'"):
        await store.create_edge(note, v1, "relates_to")
    await store.edit(note, {"status": "archived"})
    with pytest.raises(InvalidInput, match="archived"):
        await store.create_edge(v3, note, "relates_to")
    await store.edit(note, {"status": "active"})
    assert (await store.create_edge(note, v3, "relates_to"))["created"] is True


async def test_stale_reads_cant_delete_or_overwrite(store):
    mid = (await store.remember([{"label": "Gym plan", "content": "They go to the gym on Mondays."}]))["saved"][0]["id"]
    read = (await store.get_nodes([mid]))["nodes"][0]["revision"]
    await store.edit(mid, {"summary": "Mondays and Thursdays now"})  # another writer, in between
    with pytest.raises(Conflict, match="nothing was deleted"):
        await store.forget(mid, expected_revision=read)
    with pytest.raises(Conflict):
        await store.edit(mid, {"label": "Gym on Mondays"}, expected_revision=read)
    current = (await store.get_nodes([mid]))["nodes"][0]["revision"]
    await store.forget(mid, expected_revision=current)
    assert (await store.get_nodes([mid]))["missing"] == [mid]


async def test_link_hints_never_lead_to_a_dead_end(store):
    note = (await store.remember([{"label": "Some note", "content": "Something else."}]))["saved"][0]["id"]
    v1 = (await store.remember([{"label": "First take", "content": "The first take."}]))["saved"][0]["id"]
    v2 = (await store.remember([{"label": "Second take", "content": "The second take.", "replaces": v1}]))["saved"][0][
        "id"
    ]
    await store.edit(v2, {"status": "archived"})
    with pytest.raises(InvalidInput, match="is archived, so restore that one"):
        await store.create_edge(note, v1, "relates_to")
    await store.forget(v2)
    with pytest.raises(InvalidInput, match="no newer version exists, so restore it"):
        await store.create_edge(note, v1, "relates_to")


async def test_agents_cant_edit_root(store):
    with pytest.raises(InvalidInput, match="kept by the server"):
        await store.edit("root", {"summary": "mine now"})


async def test_create_and_read_node(store):
    n = await entity(store, "Nimbus", aliases=["nimbus app"], summary="Personal agent")
    assert n["revision"] == 1 and n["kind"] == "entity" and n["status"] == "active"
    got = await store.get_nodes([n["id"], "nope"])
    assert got["nodes"][0]["label"] == "Nimbus"
    assert got["missing"] == ["nope"]


async def test_type_is_normalized(store):
    n = await entity(store, "Stark Industries", type="Organization Unit")
    assert n["type"] == "organization_unit"


@pytest.mark.parametrize(
    "kw",
    [
        {"kind": "entity", "type": "x", "label": "  "},
        {"kind": "entity", "type": "9bad", "label": "a"},
        {"kind": "memory", "type": "fact", "label": "a"},  # no content
        {"kind": "entity", "type": "x", "label": "a", "properties": [1]},
    ],
)
async def test_node_validation(store, kw):
    with pytest.raises(InvalidInput):
        await node(store, **kw)


async def test_update_needs_current_revision(store):
    n = await entity(store, "Nimbus")
    updated = await store.edit(n["id"], {"summary": "Agent app"}, expected_revision=1)
    assert updated["revision"] == 2 and updated["summary"] == "Agent app"
    with pytest.raises(Conflict) as err:
        await store.edit(n["id"], {"summary": "stale write"}, expected_revision=1)
    assert err.value.current_revision == 2
    assert (await store.get_nodes([n["id"]]))["nodes"][0]["summary"] == "Agent app"


async def test_delete_node_removes_its_edges(store):
    f = await entity(store, "Nimbus")
    m = await memory(store, "Nimbus uses Firestore")
    e = (await store.create_edge(m["id"], f["id"], "about"))["edge"]
    out = await store.delete_node(f["id"])
    assert out["deleted_edge_ids"] == [e["id"]]
    assert (await store.traverse([m["id"]]))["edges"] == []
    with pytest.raises(NotFound):
        await store.delete_edge(e["id"])


# --- edges


async def test_edge_is_unique_and_idempotent(store):
    f = await entity(store, "Nimbus")
    first = await store.create_edge("me", f["id"], "builds")
    again = await store.create_edge("me", f["id"], "builds")
    assert first["created"] and not again["created"]
    assert first["edge"]["id"] == again["edge"]["id"]


async def test_edge_validation(store):
    with pytest.raises(NotFound):
        await store.create_edge("me", "missing", "knows")
    with pytest.raises(InvalidInput):
        await store.create_edge("me", "me", "knows")


# --- updates / extends / derives


async def about(store, mem, *targets):
    for t in targets:
        await store.create_edge(mem["id"], t, "about")


async def test_replace_memory(store):
    org = await entity(store, "Stark Industries", type="organization")
    old = await memory(store, "Lives in Bangalore", "The user lives in Bangalore.")
    await about(store, old, "me")
    out = await store.replace_memory(old["id"], label="Lives in Pune", content="The user moved to Pune.")
    assert out["old_node"]["status"] == "superseded"
    assert out["edge"]["type"] == "updates" and out["edge"]["from_id"] == out["new_node"]["id"]
    assert [e["to_id"] for e in out["about_edges"]] == ["me"]
    assert (await store.search("Bangalore"))["nodes"] == []
    assert (await store.search("Bangalore", include_inactive=True))["nodes"][0]["id"] == old["id"]
    with pytest.raises(InvalidInput):
        await store.replace_memory(old["id"], label="x", content="y")
    with pytest.raises(InvalidInput):
        await store.replace_memory(org["id"], label="x", content="y")


async def insight(store, label, content, from_ids, confidence, **extra):
    item = {"label": label, "content": content, "type": "insight", "from": from_ids, "confidence": confidence}
    return (await store.remember([item | extra]))["saved"][0]


async def links(store, node_id, type):
    async with store.db.tx(write=False) as db:
        rows = await db.all(
            "SELECT to_id FROM edges WHERE owner = ? AND from_id = ? AND type = ?", (store.owner, node_id, type)
        )
    return {r["to_id"] for r in rows}


async def test_a_replacement_takes_over_the_old_versions_links(store):
    out = await store.remember([{"label": "A", "content": "A is true."}], source={"label": "Chat", "content": "On A."})
    a, source = out["saved"][0], out["source_id"]
    b, c = await memory(store, "B"), await memory(store, "C")
    ins = await insight(store, "I", "A and B imply I.", [a["id"], b["id"]], 0.7)
    detail = (await store.remember([{"label": "More on A", "content": "A, in detail.", "extends": a["id"]}]))["saved"][
        0
    ]
    await store.create_edge(c["id"], a["id"], "contrasts_with")
    await store.create_edge(a["id"], c["id"], "leads_to")

    replaced = await store.replace_memory(a["id"], label="A2", content="A changed.")
    new = replaced["new_node"]["id"]
    assert replaced["insights_to_review"] == [ins["id"]]
    # What pointed at the old version also points at the new one, except an
    # insight's basis: the new fact may contradict it, so it's marked stale.
    assert await links(store, ins["id"], "derived_from") == {a["id"], b["id"]}
    assert (await store.get_nodes([ins["id"]]))["nodes"][0]["properties"]["stale"] is True
    assert await links(store, detail["id"], "extends") == {a["id"], new}
    assert await links(store, c["id"], "contrasts_with") == {a["id"], new}
    for node_id in (new, a["id"]):
        assert await links(store, node_id, "supported_by") == {source}
        assert await links(store, node_id, "leads_to") == {c["id"]}
    assert await links(store, new, "updates") == {a["id"]}
    feed = (await store.feed())["items"]
    assert next(i for i in feed if i["id"] == ins["id"])["basis"] == 1


async def test_a_replace_that_leaves_insights_stale_says_what_to_do(store):
    a, b = await memory(store, "A"), await memory(store, "B")
    ins = await insight(store, "I", "A and B imply I.", [a["id"], b["id"]], 0.7)
    saved = (await store.remember([{"label": "A2", "content": "A changed.", "replaces": a["id"]}]))["saved"][0]
    assert saved["insights_to_review"] == [ins["id"]] and "stale" in saved["review"]
    hit = next(n for n in (await store.find(keywords=["imply"]))["nodes"] if n["id"] == ins["id"])
    assert hit["stale"] is True  # apps reading it see it may no longer hold
    overview = await store.overview()
    assert overview["insights_to_review"] == [{"id": ins["id"], "label": "I"}]
    assert overview["insights_to_review_count"] == 1
    await insight(store, "I again", "A2 and B still imply I.", [saved["id"], b["id"]], 0.6)
    await store.forget(ins["id"])
    assert "insights_to_review" not in await store.overview()
    plain = (await store.remember([{"label": "C", "content": "Unrelated."}]))["saved"][0]
    assert "review" not in plain


async def test_a_stale_insight_saved_again_unchanged_is_reconfirmed_not_lost(store):
    a, b = await memory(store, "A"), await memory(store, "B")
    ins = await insight(store, "I", "A and B imply I.", [a["id"], b["id"]], 0.7)
    a2 = (await store.remember([{"label": "A2", "content": "A changed.", "replaces": a["id"]}]))["saved"][0]
    again = await insight(store, "I", "A and B imply I.", [a2["id"], b["id"]], 0.7)
    assert again["id"] == ins["id"] and again["reconfirmed"] is True and not again["created"]
    assert await links(store, ins["id"], "derived_from") == {a2["id"], b["id"]}
    assert "stale" not in (await store.get_nodes([ins["id"]]))["nodes"][0]["properties"]
    assert "insights_to_review" not in await store.overview()
    retry = await insight(store, "I", "A and B imply I.", [a2["id"], b["id"]], 0.7)
    assert retry["id"] == ins["id"] and "reconfirmed" not in retry


async def test_an_insight_stays_stale_while_any_of_its_memories_is_replaced(store):
    c, e = await memory(store, "C"), await memory(store, "E")
    ins = await insight(store, "J", "C and E imply J.", [c["id"], e["id"]], 0.7)
    await store.replace_memory(c["id"], label="C2", content="C changed.")
    e2 = (await store.replace_memory(e["id"], label="E2", content="E changed."))["new_node"]
    # Undo the second replace only: C is still replaced, so J stays stale.
    await store.forget(e2["id"])
    await store.edit(e["id"], {"status": "active"})
    assert (await store.get_nodes([ins["id"]]))["nodes"][0]["properties"]["stale"] is True
    assert [i["id"] for i in (await store.overview())["insights_to_review"]] == [ins["id"]]


async def test_undoing_a_replace_keeps_the_old_versions_links(store):
    a, b = await memory(store, "A"), await memory(store, "B")
    ins = await insight(store, "I", "A and B imply I.", [a["id"], b["id"]], 0.7)
    new = (await store.replace_memory(a["id"], label="A2", content="A changed."))["new_node"]
    await store.forget(new["id"])
    await store.edit(a["id"], {"status": "active"})
    assert await links(store, ins["id"], "derived_from") == {a["id"], b["id"]}
    assert "stale" not in (await store.get_nodes([ins["id"]]))["nodes"][0]["properties"]
    assert "insights_to_review" not in await store.overview()


async def test_extend_memory(store):
    om = await entity(store, "Open Memory")
    base = await memory(store, "Building Open Memory")
    await about(store, base, om["id"], "me")
    out = await store.extend_memory(
        base["id"], label="Inspired by Supermemory", content="Open Memory is inspired by Supermemory."
    )
    assert out["edge"]["type"] == "extends" and out["edge"]["to_id"] == base["id"]
    assert (await store.get_nodes([base["id"]]))["nodes"][0]["status"] == "active"
    assert {e["to_id"] for e in out["about_edges"]} == {om["id"], "me"}


async def test_an_insight_is_remembered_from_its_sources(store):
    nimbus, om = await entity(store, "Nimbus"), (await entity(store, "Open Memory"))
    m1, m2 = await memory(store, "Builds Nimbus"), (await memory(store, "Builds Open Memory"))
    await about(store, m1, nimbus["id"], "me")
    await about(store, m2, om["id"], "me")
    saved = await insight(
        store, "Building an AI memory stack", "Open Memory will likely back Nimbus's memory.", [m1["id"], m2["id"]], 0.8
    )
    ins = (await store.get_nodes([saved["id"]]))["nodes"][0]
    assert ins["kind"] == "memory" and ins["type"] == "insight"
    assert ins["properties"] == {"inferred": True, "confidence": 0.8}
    assert await links(store, ins["id"], "derived_from") == {m1["id"], m2["id"]}
    assert await links(store, ins["id"], "about") == {nimbus["id"], om["id"], "me"}  # what its sources are about


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"from": "one"}, "drawn from 2 to 20"),  # one memory alone isn't an insight
        ({"from": "me"}, "not a memory|is a"),
        ({"from": "ghost"}, "does not exist|not found"),
        ({"confidence": 1.5}, "from 0 to 1"),
        ({"type": "fact"}, 'for type "insight"'),
        ({"replaces": "first"}, "neither replaces nor extends"),
    ],
)
async def test_insight_items_are_checked(store, change, error):
    first, second = await memory(store, "First", "One thing."), await memory(store, "Second", "Another thing.")
    ids = {"one": [first["id"]], "me": [first["id"], "me"], "ghost": [first["id"], "ghost"]}
    item = {"label": "I", "content": "c", "type": "insight", "from": [first["id"], second["id"]], "confidence": 0.5}
    item |= {k: ids.get(v, v) if k == "from" else (first["id"] if v == "first" else v) for k, v in change.items()}
    with pytest.raises((InvalidInput, NotFound), match=error):
        await store.remember([item])
    assert len((await store.list_nodes(kind="memory"))["nodes"]) == 2  # nothing saved


async def test_an_insight_from_a_replaced_memory_is_refused(store):
    m = await memory(store, "Old")
    other = await memory(store, "Other")
    await store.replace_memory(m["id"], label="New", content="the newer fact")
    with pytest.raises(InvalidInput, match="replacement"):
        await insight(store, "I", "c", [m["id"], other["id"]], 0.5)


async def test_memory_label_is_a_title(store):
    with pytest.raises(InvalidInput, match="short title"):
        await memory(
            store, "The user's plan is for Nimbus to become one client of Open Memory instead of its own store"
        )
    with pytest.raises(InvalidInput, match="repeats the label"):
        await memory(store, "Nimbus uses Open Memory", content="Nimbus uses  open memory")
    m = await memory(store, "Nimbus's memory plan", content="Nimbus will drop its own store and use Open Memory.")
    with pytest.raises(InvalidInput, match="short title"):
        await store.edit(m["id"], {"label": "x" * 81})
    await entity(store, "An entity name may be longer than a memory title, up to two hundred characters total")


# --- search


async def test_search_exact_alias_first(store):
    gh = await entity(store, "GitHub account", type="account", aliases=["octocat"])
    await memory(store, "Repo note", "The octocat account hosts Nimbus.")
    hits = (await store.search("octocat"))["nodes"]
    assert hits[0]["id"] == gh["id"] and hits[0]["match"] == "exact"
    assert hits[1]["match"] == "text"


async def test_search_handles_fts_syntax(store):
    await entity(store, "Nimbus")
    # Quotes and brackets must not reach FTS as syntax.
    assert (await store.search('Fri"day ('))["nodes"] == []
    assert (await store.search("nimbus"))["nodes"][0]["label"] == "Nimbus"


async def test_search_updates_after_edit(store):
    n = await entity(store, "Nimbus")
    await store.edit(n["id"], {"label": "Nimbus Agent"})
    assert (await store.search("nimbus agent"))["nodes"][0]["match"] == "exact"


# --- traversal


async def build_chain(store, length):
    ids = ["me"]
    for i in range(length):
        n = await entity(store, f"N{i}")
        await store.create_edge(ids[-1], n["id"], "next")
        ids.append(n["id"])
    return ids


async def test_traverse_depth_and_direction(store):
    ids = await build_chain(store, 3)
    out = await store.traverse(["me"], depth=2, direction="out", edge_types=["next"])
    assert [n["depth"] for n in out["nodes"]] == [0, 1, 2]
    back = await store.traverse([ids[-1]], depth=3, direction="in", edge_types=["next"])
    assert back["nodes"][-1]["id"] == "me"


async def test_a_walk_asks_the_database_once_per_hop_and_direction(store, monkeypatch):
    from open_memory.db import Conn

    hub = await entity(store, "Hub")
    spokes = [await entity(store, f"Spoke {i}") for i in range(6)]
    for spoke in spokes:
        await store.create_edge(hub["id"], spoke["id"], "has_part")
    leaves = {}
    for spoke in reversed(spokes):  # newest links first, so link order isn't walk order
        leaves[spoke["id"]] = [await entity(store, f"{spoke['label']} leaf {j}") for j in range(2)]
        for leaf in leaves[spoke["id"]]:
            await store.create_edge(spoke["id"], leaf["id"], "has_part")
    walks, real = [], Conn.all

    async def counted(self, sql, args=()):
        if "WITH f (id, pos)" in sql:
            walks.append(sql)
        return await real(self, sql, args)

    monkeypatch.setattr(Conn, "all", counted)
    out = await store.traverse([hub["id"]], depth=2, direction="out", edge_types=["has_part"])
    assert len(walks) == 2  # one per hop, however many nodes and directions
    expected = [hub["id"], *(s["id"] for s in spokes), *(leaf["id"] for s in spokes for leaf in leaves[s["id"]])]
    assert [n["id"] for n in out["nodes"]] == expected  # breadth-first, in the order each hop was reached


async def test_a_walk_cut_short_keeps_the_walk_order(store, monkeypatch):
    from open_memory import store as store_module

    a, b, x, y = [await entity(store, n) for n in ("A", "B", "X", "Y")]
    await store.create_edge(b["id"], x["id"], "knows")  # older than A's links
    await store.create_edge(a["id"], y["id"], "knows")
    await store.create_edge(x["id"], a["id"], "knows")
    monkeypatch.setattr(store_module, "MAX_EXAMINED_EDGES", 2)
    out = await store.traverse([a["id"], b["id"]], direction="both")
    # The first seed's links first, out then in, though B's link is the oldest.
    assert [(e["from_id"], e["to_id"]) for e in out["edges"]] == [(a["id"], y["id"]), (x["id"], a["id"])]
    assert out["truncation_reason"] == "max_examined_edges"


async def test_traverse_depth_is_capped(store):
    await build_chain(store, 6)
    out = await store.traverse(["me"], depth=99, direction="out", edge_types=["next"])
    assert out["budgets_used"]["depth"] == 3
    assert max(n["depth"] for n in out["nodes"]) == 3


async def test_traverse_filters_before_expanding(store):
    f = await entity(store, "Nimbus")
    m = await memory(store, "Nimbus fact")
    await store.create_edge(m["id"], f["id"], "about")
    excluded = await entity(store, "Other project")
    behind_excluded = await memory(store, "Only reachable through an entity")
    await store.create_edge(f["id"], excluded["id"], "relates_to")
    await store.create_edge(excluded["id"], behind_excluded["id"], "relates_to")
    out = await store.traverse([f["id"]], depth=2, node_kinds=["memory"])
    assert {n["id"] for n in out["nodes"]} == {f["id"], m["id"]}


async def test_traverse_marks_truncation(store):
    hub = await entity(store, "Big hub", type="category")
    for i in range(30):
        await store.create_edge((await entity(store, f"P{i}", type="person"))["id"], hub["id"], "knows")
    out = await store.traverse([hub["id"]], max_nodes=10)
    assert len(out["nodes"]) == 10
    assert out["truncated"] and out["truncation_reason"] == "max_nodes"


async def test_traverse_stops_at_the_examined_edge_budget(store, monkeypatch):
    from open_memory import store as store_module

    monkeypatch.setattr(store_module, "MAX_EXAMINED_EDGES", 5)
    hub = await entity(store, "Hub")
    spokes = [await entity(store, f"P{i}", type="person") for i in range(8)]
    for spoke in spokes:
        await store.create_edge(hub["id"], spoke["id"], "knows")
    out = await store.traverse([hub["id"]], depth=1, direction="out", max_nodes=200)
    assert out["budgets_used"]["examined_edges"] == 5
    assert out["truncated"] and out["truncation_reason"] == "max_examined_edges"
    assert [n["id"] for n in out["nodes"]] == [hub["id"], *(s["id"] for s in spokes[:5])]
    assert len(out["edges"]) == 5


async def test_traverse_cycle_terminates(store):
    a, b = await entity(store, "A"), (await entity(store, "B"))
    await store.create_edge(a["id"], b["id"], "links")
    await store.create_edge(b["id"], a["id"], "links")
    out = await store.traverse([a["id"]], depth=3)
    assert len(out["nodes"]) == 2 and len(out["edges"]) == 2


# --- listing


async def test_list_nodes_pagination(store):
    for i in range(7):
        await entity(store, f"P{i}")
    for order, expected in (("newest", [f"P{i}" for i in reversed(range(7))]), ("oldest", [f"P{i}" for i in range(7)])):
        seen, cursor = [], None
        while True:
            page = await store.list_nodes(type="project", limit=3, cursor=cursor, order=order)
            seen += [n["label"] for n in page["nodes"]]
            if not (cursor := page["next_cursor"]):
                break
        assert seen == expected


# --- persistence and concurrency


async def test_parallel_writers_one_store(store):
    hub = await entity(store, "Hub", type="category")

    async def worker(i):
        for j in range(20):
            n = await entity(store, f"W{i}-{j}")
            await store.create_edge(n["id"], hub["id"], "knows")

    await asyncio.gather(*(worker(i) for i in range(8)))
    assert await edge_count(store, hub["id"]) == 160


async def test_export_cap_keeps_base_nodes(store):
    for i in range(12):
        await memory(store, f"M{i}")
    out = await store.export_graph(max_nodes=8)
    ids = {n["id"] for n in out["nodes"]}
    assert {"root", "me"} <= ids
    assert out["truncated"]


# --- spaces


async def test_spaces_do_not_isolate(store):
    a = (await store.add_entity("Laptop", "device", space="Home"))["entity"]
    b = (await store.add_entity("Office", "place", space="Work"))["entity"]
    assert (await store.create_edge(a["id"], b["id"], "used_at"))["created"]
    assert {n["label"] for n in (await store.search("laptop OR office"))["nodes"]} >= {"Laptop", "Office"}


async def test_search_snippets_mark_matches(store):
    await memory(store, "Nimbus backend", "Nimbus keeps its memory in Firestore and recalls by spreading activation.")
    hit = (await store.search("firestore", snippets=True))["nodes"][0]
    assert "\x02Firestore\x03" in hit["snippet"]
    assert "snippet" not in (await store.search("firestore"))["nodes"][0]


async def test_search_prefix_for_typing(store):
    await memory(store, "Nimbus backend", "Nimbus keeps its memory in Firestore.")
    assert (await store.search("fires"))["nodes"] == []
    hit = (await store.search("fires", prefix=True, snippets=True))["nodes"][0]
    assert "\x02Firestore\x03" in hit["snippet"]


# --- change log: what the viewer fetches instead of the whole graph


async def test_changes_since_a_cursor(store):
    start = (await store.export_graph())["cursor"]
    a = await entity(store, "Alpha")
    b = await memory(store, "Beta fact")
    link = (await store.create_edge(b["id"], a["id"], "about"))["edge"]
    await store.edit(a["id"], {"summary": "now with a summary"})

    out = await store.changes_since(start)
    assert {n["id"] for n in out["nodes"]} == {a["id"], b["id"]}
    assert [e["id"] for e in out["edges"]] == [link["id"]]
    assert next(n for n in out["nodes"] if n["id"] == a["id"])["summary"] == "now with a summary"
    assert next(n for n in out["nodes"] if n["id"] == b["id"])["excerpt"] == "details"
    assert out["removed_nodes"] == out["removed_edges"] == []

    again = await store.changes_since(out["cursor"])
    assert again["cursor"] == out["cursor"] and not again["nodes"] and not again["edges"]

    await store.delete_node(a["id"])
    gone = await store.changes_since(out["cursor"])
    assert gone["removed_nodes"] == [a["id"]] and gone["removed_edges"] == [link["id"]]
    assert gone["nodes"] == []


async def test_changes_report_links_moved_between_spaces(store):
    laptop = (await store.add_entity("Laptop", "device"))["entity"]
    graph = await store.export_graph()
    [filed] = [e for e in graph["edges"] if e["from_id"] == laptop["id"] and e["type"] == "is_a"]
    cursor = graph["cursor"]
    await store.edit(laptop["id"], {}, space="Work")
    out = await store.changes_since(cursor)
    assert out["removed_edges"] == [filed["id"]]
    [refiled] = [e for e in out["edges"] if e["from_id"] == laptop["id"] and e["type"] == "is_a"]
    assert refiled["id"] != filed["id"]
    [work] = [space for space in (await store.list_spaces())["spaces"] if space["label"] == "Work"]
    [devices] = [hub for hub in work["hubs"] if hub["label"] == "Devices"]
    assert refiled["to_id"] == devices["id"]
    assert refiled["to_id"] != filed["to_id"]


async def test_changes_say_reset_when_too_far_behind(store, monkeypatch):
    import open_memory.store as store_module

    monkeypatch.setattr(store_module, "MAX_CHANGES", 3)
    cursor = (await store.export_graph())["cursor"]
    for i in range(4):
        await entity(store, f"E{i}")
    assert await store.changes_since(cursor) == {"reset": True}


# --- feed: newest memories, a page at a time, filtered on the server


async def test_feed_pages_newest_first_with_filters(store):
    nimbus = await entity(store, "Nimbus")
    made = []
    for i in range(7):
        m = await node(
            store,
            kind="memory",
            type="decision" if i % 2 else "fact",
            label=f"Memory {i}",
            content=f"Detail number {i}.",
        )
        if i < 3:
            await store.create_edge(m["id"], nimbus["id"], "about")
        made.append(m["id"])
    old = await memory(store, "Old one")
    await store.replace_memory(old["id"], label="New one", content="Replaces the old one.")

    first = await store.feed(limit=3)
    assert first["total"] == 8 and len(first["items"]) == 3 and first["next"]
    assert [i["label"] for i in first["items"]] == ["New one", "Memory 6", "Memory 5"]
    seen = [i["id"] for i in first["items"]]
    page = first
    while page["next"]:
        page = await store.feed(before=page["next"], limit=3)
        seen += [i["id"] for i in page["items"]]
    assert len(seen) == len(set(seen)) == 8 and old["id"] not in seen  # replaced ones drop out

    decisions = await store.feed(type="decision")
    assert {i["type"] for i in decisions["items"]} == {"decision"} and decisions["total"] == 3
    about_nimbus = await store.feed(about=nimbus["id"])
    assert about_nimbus["total"] == 3
    assert all(
        i["about"] == [{"id": nimbus["id"], "label": "Nimbus", "type": "project"}] for i in about_nimbus["items"]
    )


async def test_feed_by_an_app_lists_what_it_saved(store):
    app = await entity(store, "Claude Code", type="assistant")
    for who, label in [("Claude Code", "A"), ("Claude Code (open-memory)", "B"), ("Claude", "C"), ("ChatGPT", "D")]:
        token = writing_app.set(who)
        try:
            await memory(store, label)
        finally:
            writing_app.reset(token)
    by = await store.feed(by=app["id"])
    assert by["total"] == 2 and {i["label"] for i in by["items"]} == {"A", "B"}
    # A name is matched as written, not as a pattern; an app that's gone has saved nothing.
    odd = await entity(store, "My_App", type="assistant")
    token = writing_app.set("MyXApp (y)")
    try:
        await memory(store, "E")
    finally:
        writing_app.reset(token)
    assert (await store.feed(by=odd["id"]))["total"] == 0
    assert (await store.feed(by="gone"))["items"] == []


async def test_feed_counts_what_an_insight_rests_on(store):
    a, b = await memory(store, "A fact", "First."), await memory(store, "B fact", "Second.")
    await insight(store, "Together", "Both together mean more.", [a["id"], b["id"]], 0.7)
    [top] = (await store.feed(limit=1))["items"]
    assert top["type"] == "insight" and top["basis"] == 2 and top["confidence"] == 0.7


# --- the agent's tools: remember, add_entity, merge, forget, edit


async def test_remember_matches_names_and_files_new_things(store):
    out = await store.remember(
        space="Work",
        items=[
            {
                "label": "Priya joins the Kyoto leg",
                "content": "Their friend Priya joins for Kyoto.",
                "about": [{"name": "Priya", "type": "person"}, {"name": "Kyoto", "type": "place"}],
            },
            {
                "label": "Priya is vegetarian",
                "type": "preference",
                "content": "Priya doesn't eat meat or fish.",
                "about": [{"name": "priya", "type": "person"}],
            },
        ],
    )
    priya = out["saved"][0]["about"][0]
    assert priya["status"] == "created" and out["saved"][1]["about"][0]["id"] == priya["id"]
    spaces = await store.list_spaces()
    work = next(s for s in spaces["spaces"] if s["label"] == "Work")
    assert {"People", "Places"} <= {h["label"] for h in work["hubs"]}
    again = await store.remember(
        items=[
            {
                "label": "Priya likes temples",
                "content": "Priya wants to see Fushimi Inari.",
                "about": [{"id": priya["id"]}],
            }
        ]
    )
    assert {r["label"] for r in again["saved"][0]["related"]} == {"Priya joins the Kyoto leg", "Priya is vegetarian"}


async def test_remember_never_guesses_between_two_things(store):
    await entity(store, "Alex", type="person")
    await entity(store, "Alex", type="person")
    before = len((await store.list_nodes(kind="memory"))["nodes"])
    out = await store.remember(
        items=[
            {"label": "Alex moved", "content": "Alex moved to Berlin.", "about": [{"name": "Alex", "type": "person"}]}
        ]
    )
    assert out["saved"] == [] and len(out["ambiguous"][0]["candidates"]) == 2
    assert len((await store.list_nodes(kind="memory"))["nodes"]) == before  # nothing written
    with pytest.raises(InvalidInput, match="type"):  # a new name needs a type
        await store.remember(items=[{"label": "Zed", "content": "Zed is new.", "about": [{"name": "Zed"}]}])


async def test_remember_saying_the_same_thing_twice_keeps_one(store):
    item = {"label": "Likes tea", "content": "They like green tea.", "type": "preference"}
    first = (await store.remember(items=[item]))["saved"][0]
    second = (await store.remember(items=[item]))["saved"][0]
    assert second["id"] == first["id"] and second["created"] is False


async def test_add_entity_then_merge_duplicates(store):
    robert = (await store.add_entity("Robert", "person"))["entity"]
    assert (await store.add_entity("robert", "person"))["created"] is False
    bob = (await store.add_entity("Bob", "person"))["entity"]
    await store.remember(
        items=[{"label": "Bob runs", "content": "Bob runs every morning.", "about": [{"id": bob["id"]}]}]
    )
    out = await store.merge_entities(robert["id"], [bob["id"]])
    assert "Bob" in out["kept"]["aliases"]
    assert (await store.get_nodes([bob["id"]]))["missing"] == [bob["id"]]
    walk = await store.traverse([robert["id"]], direction="in", edge_types=["about"])
    assert any(n["label"] == "Bob runs" for n in walk["nodes"])
    assert (await store.search("bob"))["nodes"][0]["id"] == robert["id"]


async def test_forget_is_guarded(store):
    for protected in ("root", "me"):
        with pytest.raises(InvalidInput, match="can't be forgotten"):
            await store.forget(protected)
    await store.add_entity("Stark Industries", "organization", space="Work")
    [space] = (await store.list_spaces())["spaces"]
    with pytest.raises(InvalidInput, match="can't be forgotten"):
        await store.forget(space["id"])
    out = await store.remember(
        items=[
            {"label": "Uses Neon", "content": "The project uses Neon.", "about": [{"name": "Neon", "type": "product"}]}
        ]
    )
    neon = out["saved"][0]["about"][0]["id"]
    with pytest.raises(InvalidInput, match="force"):
        await store.forget(neon)
    await store.forget(neon, force=True)
    await store.forget(out["saved"][0]["id"])


async def test_edit_needs_a_revision_only_for_content(store):
    m = (await store.remember(items=[{"label": "Old title", "content": "Some detail here."}]))["saved"][0]
    assert (await store.edit(m["id"], {"label": "New title"}))["label"] == "New title"
    with pytest.raises(InvalidInput, match="expected_revision"):
        await store.edit(m["id"], {"content": "Rewritten."})
    assert (await store.edit(m["id"], {"content": "Rewritten detail."}, expected_revision=2))["revision"] == 3


async def test_unlink_by_ends_and_type(store):
    a, b = await entity(store, "A"), await entity(store, "B")
    await store.create_edge(a["id"], b["id"], "part_of")
    await store.unlink(a["id"], b["id"], "part_of")
    with pytest.raises(NotFound):
        await store.unlink(a["id"], b["id"], "part_of")


# --- security: input limits


async def test_search_is_bounded(store):
    with pytest.raises(InvalidInput, match="at most"):
        await store.search("word " * 200)
    # Many distinct words still answer quickly: only the first few count.
    await store.search(" ".join(f"w{i}" for i in range(90)))


async def test_dates_are_bounded(store):
    with pytest.raises(InvalidInput, match="date"):
        await store.remember(items=[{"label": "Dated", "content": "Some detail.", "valid_from": "2026-10-24" * 100}])


async def test_graph_sends_only_links_between_its_nodes(store):
    a, b = await entity(store, "A"), await entity(store, "B")
    link = (await store.create_edge(a["id"], b["id"], "part_of"))["edge"]
    assert [e["id"] for e in (await store.export_graph())["edges"] if e["type"] == "part_of"] == [link["id"]]
    out = await store.export_graph(max_nodes=3)  # Root, Me and one entity
    ids = {n["id"] for n in out["nodes"]}
    assert len(ids) == 3 and out["truncated"]
    assert link["id"] not in {e["id"] for e in out["edges"]}
    assert all(e["from_id"] in ids and e["to_id"] in ids for e in out["edges"])


async def test_whats_new_since_a_utc_time(store):
    first = await memory(store, "First note", "One.")
    async with store.db.tx() as db:  # pretend it was saved last week
        await db.run("UPDATE nodes SET created_at = '2026-10-17T09:00:00.000+00:00' WHERE id = ?", (first["id"],))
    second = await memory(store, "Second note", "Two.")
    page = await store.list_nodes(kind="memory", since="2026-10-20")
    assert [n["id"] for n in page["nodes"]] == [second["id"]]
    assert page["nodes"][0]["created_at"].endswith("Z")
    both = await store.list_nodes(kind="memory", since="2026-10-17T08:59Z", order="oldest")
    assert [n["id"] for n in both["nodes"]] == [first["id"], second["id"]]


@pytest.mark.parametrize("since", ["2026-10-24T18:00", "2026-10-24T18:00+05:30", "yesterday", "2026-02-30"])
async def test_times_must_be_utc(store, since):
    with pytest.raises(InvalidInput, match=r"UTC|real date"):
        await store.list_nodes(since=since)


async def test_new_makes_a_second_person_with_a_taken_name(store):
    first = (await store.add_entity("Priya", "person"))["entity"]
    out = await store.remember(
        [
            {
                "label": "Priya from the gym",
                "content": "Another Priya.",
                "about": [{"name": "Priya", "type": "person", "new": True}],
            }
        ]
    )
    second = out["saved"][0]["about"][0]
    assert second["status"] == "created" and second["id"] != first["id"]
    assert (await store.add_entity("Priya", "person"))["ambiguous"]


async def test_add_entity_adds_new_aliases_to_one_that_exists(store):
    made = await store.add_entity("Priya", "person")
    assert made["created"]
    again = await store.add_entity("Priya", "person", aliases=["Pri"])
    assert not again["created"] and again["entity"]["id"] == made["entity"]["id"]
    assert again["entity"]["aliases"] == ["Pri"]


async def test_a_memory_type_must_be_a_known_one(store):
    m = (await store.remember([{"label": "Gym", "content": "Mondays."}]))["saved"][0]
    with pytest.raises(InvalidInput, match="one of"):
        await store.edit(m["id"], {"type": "todo"})
    with pytest.raises(InvalidInput, match="one of"):
        await store.remember([{"label": "Gym", "content": "Mondays.", "type": "todo"}])
    assert (await store.edit(m["id"], {"type": "plan"}))["type"] == "plan"


async def test_a_walk_skips_filing_links_unless_asked(store):
    laptop = (await store.add_entity("Laptop", "device"))["entity"]
    m = await store.remember([{"label": "Laptop is slow", "content": "It lags.", "about": [{"id": laptop["id"]}]}])
    out = await store.traverse([laptop["id"]])
    assert out["edges"] == [{"from_id": m["saved"][0]["id"], "type": "about", "to_id": laptop["id"]}]
    assert out["missing"] == []
    assert (await store.traverse([laptop["id"]], edge_types=["is_a"]))["edges"][0]["type"] == "is_a"


async def test_server_made_links_are_refused(store):
    a = (await store.remember([{"label": "One note", "content": "A note."}]))["saved"][0]["id"]
    b = (await store.remember([{"label": "Two note", "content": "Another."}]))["saved"][0]["id"]
    for t in ("updates", "derived_from", "is_a"):
        with pytest.raises(InvalidInput, match="made by the server"):
            await store.create_edge(a, b, t)
    await store.create_edge(a, b, "relates_to")


async def test_a_replaced_memory_cant_be_restored_over_its_replacement(store):
    old = (await store.remember([{"label": "Gym on Mondays", "content": "Mondays."}]))["saved"][0]
    new = await store.remember([{"label": "Gym on Fridays", "content": "Fridays.", "replaces": old["id"]}])
    with pytest.raises(InvalidInput, match=new["saved"][0]["id"]):
        await store.edit(old["id"], {"status": "active"})
    await store.forget(new["saved"][0]["id"])
    assert (await store.edit(old["id"], {"status": "active"}))["status"] == "active"


async def test_forget_with_history_deletes_earlier_versions(store):
    one = (await store.remember([{"label": "Gym on Mondays", "content": "Mondays."}]))["saved"][0]["id"]
    two = await store.remember([{"label": "Gym on Tuesdays", "content": "Tuesdays.", "replaces": one}])
    two = two["saved"][0]["id"]
    three = await store.remember([{"label": "Gym on Fridays", "content": "Fridays.", "replaces": two}])
    out = await store.forget(three["saved"][0]["id"], with_history=True)
    assert set(out["history_deleted"]) == {one, two}
    assert (await store.get_nodes([one, two]))["missing"] == [one, two]


async def test_forget_with_history_keeps_a_version_restored_since(store):
    a = (await store.remember([{"label": "Gym on Mondays", "content": "Mondays."}]))["saved"][0]["id"]
    b = (await store.remember([{"label": "Gym on Fridays", "content": "Fridays.", "replaces": a}]))["saved"][0]["id"]
    await store.edit(b, {"status": "archived"})
    await store.edit(a, {"status": "active"})
    assert (await store.forget(b, with_history=True))["history_deleted"] == []
    assert (await store.get_nodes([a]))["nodes"][0]["status"] == "active"


async def test_other_edits_work_on_a_memory_with_an_old_free_form_type(store):
    m = await node(store, kind="memory", type="todo", label="Old style", content="Saved before types were checked.")
    assert (await store.edit(m["id"], {"summary": "still editable"}))["type"] == "todo"


def days_ago(n: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC).date() - timedelta(days=n)).isoformat()


async def plan(store, label, content="To do.", **kw):
    return (await store.remember([{"label": label, "content": content, "type": "plan", **kw}]))["saved"][0]


async def test_a_plan_closes_stays_findable_and_reopens(store):
    p = await plan(store, "Get the badge reprint", "Order a reprint of the club badge.")
    done = await store.edit(p["id"], {"status": "done"})
    assert done["status"] == "done"
    hits = (await store.find(keywords=["badge reprint"]))["nodes"]
    assert [h["id"] for h in hits] == [p["id"]] and hits[0]["status"] == "done"  # true history, still found
    assert p["id"] in [n["id"] for n in (await store.list_nodes(type="plan", status="current"))["nodes"]]
    assert "open_plans" not in await store.overview()
    await store.edit(p["id"], {"status": "active"})
    assert [x["id"] for x in (await store.overview())["open_plans"]] == [p["id"]]


async def test_only_current_plans_are_done_or_dropped(store):
    f = (await store.remember([{"label": "Has a club badge", "content": "Alex has a club badge."}]))["saved"][0]
    with pytest.raises(InvalidInput, match="only plans"):
        await store.edit(f["id"], {"status": "done"})
    old = await plan(store, "Get a passport", "Apply for a passport.")
    await plan(store, "Finish the passport form", "Fill in the passport form.", replaces=old["id"])
    with pytest.raises(InvalidInput, match="current plan"):
        await store.edit(old["id"], {"status": "dropped"})
    # A closed plan can't quietly become another type while closed.
    p = await plan(store, "Buy a mug", "Get a ceramic mug.")
    await store.edit(p["id"], {"status": "done"})
    with pytest.raises(InvalidInput, match="only plans"):
        await store.edit(p["id"], {"type": "fact"})


async def test_open_plans_are_overdue_first_then_due_soonest_then_newest(store):
    later = await plan(store, "Book the hotel", "Book a hotel for the trip.", valid_to=days_ago(-10))
    undated_old = await plan(store, "Learn chess openings", "Study two openings.")
    late = await plan(store, "Return the book", "Drop it at the library.", valid_to=days_ago(2))
    soon = await plan(store, "Pack for camp", "Pack the bag.", valid_to=days_ago(-3))
    undated_new = await plan(store, "Reserve a court", "After practice.")
    out = await store.overview()
    assert [p["id"] for p in out["open_plans"]] == [
        late["id"],
        soon["id"],
        later["id"],
        undated_new["id"],
        undated_old["id"],
    ]
    assert out["open_plans"][0] == {"id": late["id"], "label": late["label"], "due": days_ago(2), "overdue": True}
    assert out["open_plans_count"] == 5 and out["overdue_plans_count"] == 1
    assert "overdue" in out["hint"]
    await store.edit(late["id"], {"status": "done"})
    out = await store.overview()
    assert "hint" not in out and "overdue_plans_count" not in out and out["open_plans_count"] == 4


async def test_old_events_and_closed_plans_rank_lower(store):
    # Saved newest-dated first, so on an even match the older one would win the tie.
    new = (
        await store.remember(
            [
                {
                    "label": "Leaderboard check",
                    "content": "Checked the arcade leaderboard this morning.",
                    "type": "event",
                    "valid_from": days_ago(1),
                }
            ]
        )
    )["saved"][0]
    old = (
        await store.remember(
            [
                {
                    "label": "Leaderboard check",
                    "content": "Checked the arcade leaderboard that evening.",
                    "type": "event",
                    "valid_from": days_ago(60),
                }
            ]
        )
    )["saved"][0]
    assert [h["id"] for h in (await store.find(keywords=["leaderboard"]))["nodes"]] == [new["id"], old["id"]]
    # Facts don't fade, however old: an equally old event about chess ranks below one.
    fact = await store.remember(
        [{"label": "Chess club", "content": "Plays chess at the club on Sundays.", "valid_from": days_ago(90)}]
    )
    event = await store.remember(
        [
            {
                "label": "Chess club",
                "content": "Played chess at the club on Sunday.",
                "type": "event",
                "valid_from": days_ago(90),
            }
        ]
    )
    hits = [h["id"] for h in (await store.find(keywords=["chess club"]))["nodes"]]
    assert hits == [fact["saved"][0]["id"], event["saved"][0]["id"]]
    # A done plan ranks below an open one that matches as well (saved first, so it would lose a tie).
    open_one = await plan(store, "Renew the gym pass", "Renew the gym pass this month.")
    done_one = await plan(store, "Renew the gym pass", "Renew the gym pass next month.")
    await store.edit(done_one["id"], {"status": "done"})
    hits = [h["id"] for h in (await store.find(keywords=["gym pass"]))["nodes"]]
    assert hits == [open_one["id"], done_one["id"]]


async def test_a_done_plan_is_history_links_and_insights_may_use(store):
    p = await plan(store, "Get the badge reprint", "Order a reprint of the club badge.")
    f = (await store.remember([{"label": "Badge linked to account", "content": "The badge is linked."}]))["saved"][0]
    await store.edit(p["id"], {"status": "done"})
    assert (await store.create_edge(f["id"], p["id"], "relates_to"))["edge"]["to_id"] == p["id"]
    ins = await store.remember(
        [
            {
                "label": "Badge sorted",
                "content": "Badge admin is finished.",
                "type": "insight",
                "from": [p["id"], f["id"]],
                "confidence": 0.8,
            }
        ]
    )
    assert ins["saved"][0]["created"] is True
    # Extending would save the detail as an open plan, so it's refused with what to do instead.
    with pytest.raises(InvalidInput, match="done plan"):
        await store.remember([{"label": "Badge cost", "content": "The reprint cost 50.", "extends": p["id"]}])
    cost = await store.remember(
        [{"label": "Badge cost", "content": "The reprint cost 50.", "extends": p["id"], "type": "fact"}]
    )
    assert cost["saved"][0]["created"] is True and "open_plans" not in await store.overview()
