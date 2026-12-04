"""Search by meaning: vectors saved with memories, kept true, and searched."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from conftest import FakeEmbedder

from open_memory.backfill import backfill
from open_memory.embeddings import OpenAIEmbedder, to_blob, to_pg
from open_memory.store import SEARCH_FILL, GraphStore, InvalidInput


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def store(database, embedder):
    return GraphStore(database, owner="u1", embedder=embedder)


async def vectors(db, owner="u1") -> dict:
    async with db.tx(write=False) as conn:
        rows = await conn.all("SELECT node_id, model FROM memory_vectors WHERE owner = ?", (owner,))
    return {r["node_id"]: r["model"] for r in rows}


async def save(store, label, content, **extra):
    return (await store.remember([{"label": label, "content": content, **extra}]))["saved"][0]


async def test_saving_a_memory_stores_its_vector(store, database):
    m = await save(store, "Needs a passport", "They haven't got a passport yet.")
    assert (await vectors(database)) == {m["id"]: "fake/512"}


async def test_search_finds_by_meaning_and_drops_weak_matches(store):
    passport = await save(store, "Needs a passport", "They haven't got a passport yet.")
    await save(store, "Likes green tea", "They drink green tea every morning.")
    hits = (await store.find(query="travel documents"))["nodes"]
    assert [h["id"] for h in hits] == [passport["id"]]
    assert hits[0]["match"] == "meaning" and hits[0]["similarity"] > 0.3
    # The viewer's search box stays word-only.
    assert (await store.search("travel documents"))["nodes"] == []


async def test_named_things_lift_the_memories_about_them(store):
    await store.add_entity("Stark Industries", "organization")
    job = await save(store, "Builds the backend", "They write the server code.", about=[{"name": "Stark Industries"}])
    await save(store, "Likes green tea", "They drink green tea every morning.")
    hits = {h["label"]: h["match"] for h in (await store.find(keywords=["Stark Industries"]))["nodes"]}
    assert hits == {"Stark Industries": "name", job["label"]: "about"}


async def test_replaced_memories_are_hidden_unless_asked(store):
    old = await save(store, "Needs a passport", "They haven't got a passport yet.")
    new = await save(store, "Has a passport now", "They got their passport in May.", replaces=old["id"])
    ids = [h["id"] for h in (await store.find(query="travel documents"))["nodes"]]
    assert new["id"] in ids and old["id"] not in ids
    ids = [h["id"] for h in (await store.find(query="travel documents", include_inactive=True))["nodes"]]
    assert old["id"] in ids


async def test_new_text_gets_a_new_vector_and_other_edits_keep_it(store, database, embedder):
    async def stored_vector(node_id):
        async with database.tx(write=False) as conn:
            row = await conn.one(
                "SELECT embedding FROM memory_vectors WHERE owner = ? AND node_id = ?", ("u1", node_id)
            )
        return row["embedding"]

    m = await save(store, "Gym routine", "They exercise on Mondays.")
    original = await stored_vector(m["id"])
    await store.edit(m["id"], {"content": "They are applying for a visa."}, expected_revision=m["revision"])
    updated = await stored_vector(m["id"])
    assert updated != original
    hits = (await store.find(query="travel documents"))["nodes"]
    assert [(h["id"], h["match"]) for h in hits] == [(m["id"], "meaning")]
    calls = embedder.calls
    await store.edit(m["id"], {"summary": "Travel paperwork"})
    assert embedder.calls == calls
    assert await stored_vector(m["id"]) == updated


async def test_a_failed_embedding_still_saves_and_search_falls_back_to_words(database):
    store = GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True))
    m = await save(store, "Needs a passport", "They haven't got a passport yet.")
    assert (await vectors(database)) == {}
    assert [h["id"] for h in (await store.find(query="passport"))["nodes"]] == [m["id"]]


async def test_forgetting_a_memory_removes_its_vector(store, database):
    m = await save(store, "Needs a passport", "They haven't got a passport yet.")
    await store.forget(m["id"])
    assert (await vectors(database)) == {}


async def test_one_users_vectors_never_reach_another(database, embedder):
    a = GraphStore(database, owner="a1", embedder=embedder)
    b = GraphStore(database, owner="b1", embedder=embedder)
    await save(a, "Needs a passport", "They haven't got a passport yet.")
    assert (await b.find(query="travel documents"))["nodes"] == []
    mine = await save(b, "Needs a passport", "They haven't got a passport yet.")
    related = mine["related"]
    assert all(r["id"] != mine["id"] for r in related) and related == []


async def test_related_lists_close_memories_with_their_similarity(store):
    first = await save(store, "Works at Stark Industries", "Alex works as a software engineer at Stark Industries.")
    out = await store.remember(
        [
            {"label": "SDE at Stark Industries", "content": "Alex is an SDE at Stark Industries.", "force": True},
            {
                "label": "Engineer at Stark Industries",
                "content": "He is employed as an engineer at Stark Industries.",
                "force": True,
            },
        ]
    )
    one, two = out["saved"]
    assert "related" not in out
    ids = [r["id"] for r in one["related"]]
    assert first["id"] in ids and two["id"] in ids and one["id"] not in ids  # earlier, same batch, not itself
    assert set(one["related"][0]) == {"id", "label", "content", "similarity"}


async def test_backfill_fills_missing_vectors_once(database, embedder):
    plain = GraphStore(database, owner="u1")
    m = await save(plain, "Needs a passport", "They haven't got a passport yet.")
    assert await backfill(database, embedder) == {"embedded": 1, "failed": 0}
    assert (await vectors(database)) == {m["id"]: "fake/512"}
    calls = embedder.calls
    assert await backfill(database, embedder) == {"embedded": 0, "failed": 0}
    assert embedder.calls == calls


async def test_vectors_from_another_model_are_redone(database, embedder):
    m = await save(GraphStore(database, owner="u1"), "Needs a passport", "They haven't got a passport yet.")
    async with database.tx() as conn:
        vec = embedder.vector("anything")
        pg = conn.kind == "postgres"
        await conn.run(
            "INSERT INTO memory_vectors (owner, node_id, model, embedding, updated_at) "
            f"VALUES (?, ?, 'old/512', {'?::halfvec' if pg else '?'}, 'x')",
            ("u1", m["id"], to_pg(vec) if pg else to_blob(vec)),
        )
    assert (await backfill(database, embedder))["embedded"] == 1
    assert (await vectors(database)) == {m["id"]: "fake/512"}
    async with database.tx() as conn:
        await conn.run("UPDATE memory_vectors SET model = 'old/512'")
    store = GraphStore(database, owner="u1", embedder=embedder)
    assert [h["id"] for h in (await store.find(query="travel documents"))["nodes"]] == [m["id"]]
    assert (await vectors(database)) == {m["id"]: "fake/512"}


async def test_backfill_never_keeps_a_vector_for_old_text(database, embedder):
    store = GraphStore(database, owner="u1", embedder=embedder)
    m = await save(GraphStore(database, owner="u1"), "Needs a passport", "They haven't got a passport yet.")
    async with database.tx(write=False) as conn:
        rev = (await conn.one("SELECT revision FROM nodes WHERE id = ?", (m["id"],)))["revision"]
    await GraphStore(database, owner="u1").edit(
        m["id"], {"content": "They are applying for a visa."}, expected_revision=rev
    )
    async with store._tx() as conn:  # a vector made from the text at the old revision
        await store._save_vector(conn, m["id"], embedder.vector("Needs a passport"), rev)
    assert (await vectors(database)) == {}


async def test_backfill_counts_failures_and_stops(database):
    await save(GraphStore(database, owner="u1"), "Needs a passport", "They haven't got a passport yet.")
    assert await backfill(database, FakeEmbedder(fail=True)) == {"embedded": 0, "failed": 1}


async def test_repeated_searches_are_embedded_once(store, embedder):
    await save(store, "Needs a passport", "They haven't got a passport yet.")
    calls = embedder.calls
    await store.find(query="travel documents")
    await store.find(query="travel documents")
    assert embedder.calls == calls + 1


async def test_keywords_match_titles_before_text_and_any_keyword_counts(store):
    both = await save(store, "Passport and visa for Japan", "Both are needed before the trip.")
    one = await save(store, "Needs a passport", "They haven't got one yet.")
    text = await save(store, "Japan trip in May", "They still need a visa.")
    hits = (await store.find(keywords=["passport", "visa"]))["nodes"]
    assert [h["id"] for h in hits] == [both["id"], one["id"], text["id"]]
    assert [h["match"] for h in hits] == ["title", "title", "text"]


async def test_more_says_how_many_did_not_fit(store):
    for i in range(7):
        await save(store, f"Passport note {i}", f"Detail number {i} about the passport.", force=True)
    out = await store.find(keywords=["passport"], limit=5)
    assert len(out["nodes"]) == 5 and out["more"] == 2
    assert "more" not in await store.find(keywords=["passport"], limit=10)


async def test_a_query_alone_still_works_as_words_and_meaning(store):
    m = await save(store, "Needs a passport", "They haven't got a passport yet.")
    assert [(h["id"], h["match"]) for h in (await store.find(query="passport"))["nodes"]] == [(m["id"], "title")]


async def test_keywords_are_checked(store):
    with pytest.raises(InvalidInput, match="at most 5"):
        await store.find(keywords=["a", "b", "c", "d", "e", "f"])
    with pytest.raises(InvalidInput, match="sentences in query"):
        await store.find(keywords=["the user's travel documents and visa plans for Japan"])
    with pytest.raises(InvalidInput, match="keywords, a query, or both"):
        await store.find()


async def test_editing_the_text_lists_related_memories(store):
    other = await save(store, "Has a visa appointment", "Their visa interview is in June.")
    m = await save(store, "Needs a passport", "They haven't got a passport yet.")
    rev = (await store.get_nodes([m["id"]]))["nodes"][0]["revision"]
    edited = await store.edit(m["id"], {"content": "They are waiting on a visa."}, expected_revision=rev)
    assert [r["id"] for r in edited["related"]] == [other["id"]]
    assert set(edited["related"][0]) == {"id", "label", "content", "similarity"}
    assert "related" not in await store.edit(m["id"], {"summary": "Travel paperwork"})


async def test_backfill_can_do_one_user_first(database, embedder):
    mine = await save(GraphStore(database, owner="u1"), "Needs a passport", "They haven't got a passport yet.")
    theirs = await save(GraphStore(database, owner="u2"), "Needs a passport", "They haven't got a passport yet.")
    assert await backfill(database, embedder, owner="u1") == {"embedded": 1, "failed": 0}
    assert (await vectors(database)) == {mine["id"]: "fake/512"}
    assert (await backfill(database, embedder))["embedded"] == 1 and theirs["id"] in await vectors(database, "u2")


def test_long_text_in_any_script_fits_the_model():
    from open_memory.embeddings import memory_text

    assert len(memory_text("記憶", "記" * 6000).encode()) <= 8000
    assert memory_text("Gym", "Mondays.") == "Gym\nMondays."


async def test_a_retried_save_fills_a_missing_vector(database, embedder):
    m = await save(GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True)), "Gym", "Mondays.")
    again = await save(GraphStore(database, owner="u1", embedder=embedder), "Gym", "Mondays.")
    assert not again["created"] and m["id"] in await vectors(database)


async def test_vague_queries_and_dotted_keywords(store):
    assert (await store.find(query="what is it"))["nodes"] == []
    assert (await store.find(query="???"))["nodes"] == []
    m = await save(store, "Signed up with gmail.com", "Their account is on gmail.com, app v1.2.")
    assert [h["id"] for h in (await store.find(keywords=["gmail.com"]))["nodes"]] == [m["id"]]
    assert [h["id"] for h in (await store.find(keywords=["v1.2"]))["nodes"]] == [m["id"]]


async def test_archived_people_are_excluded_from_named_memory_lookup(store):
    priya = (await store.add_entity("Priya", "person"))["entity"]
    lunch = await save(store, "Lunch on Friday", "They have lunch every Friday.", about=[{"id": priya["id"]}])
    # The query has no words in common with the memory: it must follow the person link.
    before = (await store.find(query="Priya"))["nodes"]
    assert {h["id"]: h["match"] for h in before} == {priya["id"]: "name", lunch["id"]: "about"}
    await store.edit(priya["id"], {"status": "archived"})
    assert (await store.find(query="Priya"))["nodes"] == []
    restored = (await store.find(query="Priya", include_inactive=True))["nodes"]
    assert {h["id"] for h in restored} == {priya["id"], lunch["id"]}
    assert lunch["id"] in {h["id"] for h in (await store.find(keywords=["lunch"]))["nodes"]}


async def test_listing_leaves_out_me(store):
    await save(store, "Gym", "Mondays.")
    assert "me" not in [n["id"] for n in (await store.list_nodes())["nodes"]]


async def test_warm_up_readies_the_provider_and_never_raises():
    embedder = FakeEmbedder()
    await embedder.warm_up()
    assert embedder.calls == 1
    await FakeEmbedder(fail=True).warm_up()


async def test_calls_arriving_together_share_one_openai_client():
    made = []

    class Client:
        class embeddings:
            @staticmethod
            async def create(model, input, dimensions):
                data = [SimpleNamespace(index=i, embedding=[1.0] + [0.0] * 511) for i in range(len(input))]
                return SimpleNamespace(data=data)

    class Counted(OpenAIEmbedder):
        def _new_client(self):
            time.sleep(0.05)  # like the real import: long enough for the others to arrive
            made.append(1)
            return Client()

    embedder = Counted("key")
    await asyncio.gather(embedder.warm_up(), embedder.embed(["one"]), embedder.embed(["two"]))
    assert len(made) == 1


class SlowEmbedder(FakeEmbedder):
    """Answers after `delay`, while saves and searches give up after 0.05 s."""

    def __init__(self, delay: float):
        super().__init__()
        self.delay = delay

    async def embed(self, texts, within=5.0):
        return await super().embed(texts, within=within if within > 5 else 0.05)

    async def _embed(self, texts):
        await asyncio.sleep(self.delay)
        return await super()._embed(texts)


async def filled():
    from open_memory.store import _FILLING

    while _FILLING:  # a fill may start another one as it ends
        await asyncio.gather(*_FILLING.values())


async def test_a_slow_embedding_is_stored_when_it_arrives(database):
    embedder = SlowEmbedder(delay=0.2)
    store = GraphStore(database, owner="u1", embedder=embedder)
    m = await save(store, "Needs a passport", "They haven't got a passport yet.")
    assert (await vectors(database)) == {}  # saved without waiting
    await filled()
    assert m["id"] in await vectors(database)
    assert embedder.calls == 1  # the late answer was used, not asked for again


async def test_a_slow_embedding_for_an_edit_is_stored_when_it_arrives(store, database):
    m = await save(store, "Gym routine", "They exercise on Mondays.")
    slow = GraphStore(database, owner="u1", embedder=SlowEmbedder(delay=0.2))
    await slow.edit(m["id"], {"content": "They are applying for a visa."}, expected_revision=m["revision"])
    await filled()
    assert m["id"] in await vectors(database)
    hits = (await store.find(query="travel documents"))["nodes"]
    assert [(h["id"], h["match"]) for h in hits] == [(m["id"], "meaning")]


async def test_an_answer_for_text_that_changed_meanwhile_is_not_kept(database):
    store = GraphStore(database, owner="u1", embedder=SlowEmbedder(delay=0.2))
    m = await save(store, "Gym", "Mondays.")
    await store.edit(m["id"], {"content": "Tuesdays."}, expected_revision=m["revision"])
    await filled()
    fast = GraphStore(database, owner="u1", embedder=FakeEmbedder())
    assert [h["id"] for h in (await fast.find(query="tuesdays"))["nodes"]] == [m["id"]]
    assert (await fast.find(query="mondays"))["nodes"] == []


async def test_a_failed_fill_is_retried_by_the_next_search(database, embedder):
    m = await save(GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True)), "Gym", "Mondays.")
    await filled()
    assert (await vectors(database)) == {}
    await GraphStore(database, owner="u1", embedder=embedder).find(query="gym")
    assert m["id"] in await vectors(database)


async def test_a_search_embeds_memories_that_have_no_vector_and_finds_them(database, embedder):
    m = await save(GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True)), "Needs a passport", "Soon.")
    await filled()
    store = GraphStore(database, owner="u1", embedder=embedder)
    hits = (await store.find(query="travel documents"))["nodes"]
    assert [h["id"] for h in hits] == [m["id"]] and hits[0]["match"] == "meaning"
    assert m["id"] in await vectors(database)


async def test_a_search_leaves_a_slow_or_large_backlog_to_the_background(database):
    down = GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True))
    saved = [await save(down, f"Note {i}", f"Number {i}.") for i in range(SEARCH_FILL + 3)]
    await filled()
    store = GraphStore(database, owner="u1", embedder=FakeEmbedder())
    await store.find(query="anything")
    assert len(await vectors(database)) >= SEARCH_FILL
    await filled()
    assert set(await vectors(database)) == {m["id"] for m in saved}


async def test_a_search_never_stores_a_vector_for_another_owner(database, embedder):
    await save(GraphStore(database, owner="u2", embedder=FakeEmbedder(fail=True)), "Gym", "Mondays.")
    await filled()
    await GraphStore(database, owner="u1", embedder=embedder).find(query="gym")
    assert await vectors(database, "u2") == {}


async def test_a_provider_that_fails_every_memory_is_left_alone_for_a_while(database, monkeypatch):
    from open_memory import store as store_module

    monkeypatch.setattr(store_module, "_FILL_PAUSED", {})
    down = FakeEmbedder(fail=True)
    store = GraphStore(database, owner="u1", embedder=down)
    await save(store, "Gym", "Mondays.")
    await filled()
    calls = down.calls
    await save(store, "Swim", "Fridays.")  # its own embed, then no fill: paused
    await filled()
    assert down.calls == calls + 1


async def memory_count(db, owner="u1") -> int:
    async with db.tx(write=False) as conn:
        return (await conn.one("SELECT COUNT(*) AS n FROM nodes WHERE owner = ? AND kind = 'memory'", (owner,)))["n"]


async def test_a_near_copy_is_not_saved_and_names_what_it_repeats(store, database):
    first = await save(store, "Needs a passport", "They haven't got a passport yet.")
    out = await store.remember([{"label": "Needs a passport", "content": "They still haven't got a passport."}])
    (entry,) = out["saved"]
    assert entry["created"] is False and "id" not in entry
    assert [d["id"] for d in entry["duplicate_of"]] == [first["id"]]
    assert set(entry["duplicate_of"][0]) == {"id", "label", "content", "similarity"}
    assert entry["duplicate_of"][0]["similarity"] >= 0.8
    assert "force=true" in out["hint"] and await memory_count(database) == 1
    forced = await save(store, "Needs a passport", "They still haven't got a passport.", force=True)
    assert forced["created"] is True and await memory_count(database) == 2


async def test_only_the_same_type_about_the_same_thing_counts(store):
    await store.add_entity("Japan trip", "event")
    await save(store, "Needs a passport", "They haven't got a passport yet.")
    as_plan = await save(store, "Needs a passport", "They haven't got a passport.", type="plan")
    about_trip = await save(
        store, "Needs a passport", "They still haven't got a passport.", about=[{"name": "Japan trip"}]
    )
    other = await save(store, "Needs a visa for Japan", "They need a Japan visa before May.")
    assert as_plan["created"] and about_trip["created"] and other["created"]
    assert not any("duplicate_of" in m for m in (as_plan, about_trip, other))


async def test_replacing_extending_and_retrying_are_not_checked(store):
    first = await save(store, "Needs a passport", "They haven't got a passport yet.")
    retry = await save(store, "Needs a passport", "They haven't got a passport yet.")
    assert retry["id"] == first["id"] and retry["created"] is False and "duplicate_of" not in retry
    more = await save(store, "Needs a passport", "They still haven't got a passport.", extends=first["id"])
    new = await save(store, "Needs a passport", "They still haven't got one, again.", replaces=more["id"])
    assert more["created"] and new["created"]


async def test_without_meaning_a_near_copy_is_saved(database):
    down = GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True))
    await save(down, "Needs a passport", "They haven't got a passport yet.")
    again = await save(down, "Needs a passport", "They still haven't got a passport.")
    assert again["created"] is True and await memory_count(database) == 2
    await filled()  # the vector fill it started, done before the database closes


async def test_a_refused_memory_takes_no_source_and_the_rest_are_saved(store, database):
    await save(store, "Needs a passport", "They haven't got a passport yet.")
    out = await store.remember(
        [
            {"label": "Needs a passport", "content": "They still haven't got a passport.", "about": [{"name": "Me"}]},
            {"label": "Likes green tea", "content": "They drink green tea every morning."},
        ],
        source={"label": "chat", "content": "We talked."},
    )
    refused, tea = out["saved"]
    assert "duplicate_of" in refused and tea["created"] and out["source_id"]
    alone = await store.remember(
        [{"label": "Needs a passport", "content": "They still haven't got a passport.", "about": [{"name": "Me"}]}],
        source={"label": "chat", "content": "Again."},
    )
    assert "duplicate_of" in alone["saved"][0] and alone["source_id"] is None
    async with database.tx(write=False) as conn:
        assert (await conn.one("SELECT COUNT(*) AS n FROM nodes WHERE owner = 'u1' AND kind = 'source'"))["n"] == 1


async def test_naming_something_new_skips_the_check(store):
    await save(store, "Needs a passport", "They haven't got a passport yet.")
    m = await save(
        store,
        "Needs a passport",
        "They still haven't got a passport.",
        about=[{"name": "Me"}, {"name": "Passport Seva", "type": "organization"}],
    )
    assert m["created"] and "duplicate_of" not in m


async def test_the_same_event_on_another_day_is_not_a_duplicate(store):
    await save(
        store, "Dentist visit", "They went to the dentist for a check-up.", type="event", valid_from="2026-03-02"
    )
    again = await save(
        store, "Dentist visit", "They went to the dentist for a check-up again.", type="event", valid_from="2026-11-02"
    )
    assert again["created"] and "duplicate_of" not in again
    same_day = await save(
        store, "Dentist visit", "They went to the dentist for a check-up today.", type="event", valid_from="2026-11-02"
    )
    assert "duplicate_of" in same_day


async def test_a_retry_after_an_outage_is_kept_quietly(database, embedder):
    down = GraphStore(database, owner="u1", embedder=FakeEmbedder(fail=True))
    first = await save(down, "Needs a passport", "They haven't got a passport yet.")
    await filled()
    up = GraphStore(database, owner="u1", embedder=embedder)
    await save(up, "Needs a passport", "They still haven't got a passport.", force=True)
    retry = await save(up, "Needs a passport", "They haven't got a passport yet.")
    assert retry["id"] == first["id"] and retry["created"] is False and "duplicate_of" not in retry
