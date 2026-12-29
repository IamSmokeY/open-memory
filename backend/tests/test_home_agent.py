"""What the agent's tools change, and that each change can be taken back exactly."""

import pytest

from open_memory import home
from open_memory.store import GraphError, GraphStore, InvalidInput


@pytest.fixture
def store(database):
    return GraphStore(database, owner="tester")


async def shown(store) -> list[dict]:
    """Every current memory, the way the agent is shown them."""
    async with store._read() as db:
        return await home._memories(store, db, "1 = 1", [], 50)


async def act(store, name, args, memories):
    changes: list[dict] = []
    out = await home._act(store, name, args, memories, changes, None)
    return out, changes


async def status(store, node_id) -> str:
    async with store._read() as db:
        return (await store._get_node_row(db, node_id))["status"]


async def content(store, node_id):
    async with store._read() as db:
        row = await store._get_node_row(db, node_id)
    return row["label"], row["content"]


def n_of(memories, label) -> int:
    return next(n for n, m in enumerate(memories, 1) if m["label"] == label)


async def test_saving_what_is_already_saved_gives_no_receipt(store):
    first = (await store.remember([{"label": "Tea at four", "content": "Tea is at four."}]))["saved"][0]["id"]
    out, changes = await act(store, "save", {"title": "Tea at four", "text": "Tea is at four.", "type": "fact"}, [])
    assert changes == [] and "already saved" in out
    assert await status(store, first) == "active"


async def test_undoing_a_removed_done_plan_leaves_it_done(store):
    await store.remember([{"label": "Book the hall", "content": "Book the hall for June.", "type": "plan"}])
    memories = await shown(store)
    _, done = await act(store, "plan", {"n": 1, "status": "done"}, memories)
    _, removed = await act(store, "remove", {"n": 1}, memories)
    assert removed[0]["before"] == "done"
    await home.undo(store, removed[0])
    assert await status(store, memories[0]["id"]) == "done"
    await home.undo(store, done[0])
    assert await status(store, memories[0]["id"]) == "active"


async def test_a_first_due_date_can_be_taken_back(store):
    await store.remember([{"label": "Renew the pass", "content": "Renew the pass.", "type": "plan"}])
    memories = await shown(store)
    _, moved = await act(store, "due", {"n": 1, "date": "2030-01-05"}, memories)
    assert memories[0]["valid_to"] == "2030-01-05"
    await home.undo(store, moved[0])
    assert (await shown(store))[0]["valid_to"] is None


async def test_moving_a_plan_twice_records_each_earlier_date(store):
    await store.remember([{"label": "Renew the pass", "content": "Renew the pass.", "type": "plan"}])
    memories = await shown(store)
    await act(store, "due", {"n": 1, "date": "2030-01-05"}, memories)
    _, second = await act(store, "due", {"n": 1, "date": "2030-02-05"}, memories)
    assert second[0]["before"] == "2030-01-05"


async def test_only_plans_take_a_status_or_a_date(store):
    await store.remember([{"label": "Tea at four", "content": "Tea is at four."}])
    memories = await shown(store)
    for name, args in (("plan", {"n": 1, "status": "done"}), ("due", {"n": 1, "date": "2030-01-05"})):
        with pytest.raises(InvalidInput):
            await act(store, name, args, memories)
    with pytest.raises(InvalidInput):
        await act(store, "plan", {"n": True, "status": "done"}, memories)


async def test_an_edit_is_taken_back_in_full(store):
    long = "Kept word for word. " * 300
    node = (await store.remember([{"label": "Long note", "content": long}]))["saved"][0]["id"]
    memories = await shown(store)
    _, edited = await act(store, "edit", {"n": 1, "title": "Long note, renamed"}, memories)
    assert (await content(store, node))[0] == "Long note, renamed"
    await home.undo(store, edited[0])
    assert await content(store, node) == ("Long note", long)


async def test_a_long_memory_is_not_rewritten_from_its_start(store):
    await store.remember([{"label": "Long note", "content": "Kept word for word. " * 300}])
    memories = await shown(store)
    with pytest.raises(InvalidInput):
        await act(store, "edit", {"n": 1, "text": "A short rewrite."}, memories)


async def test_an_edit_refuses_a_memory_changed_since_it_was_shown(store):
    node = (await store.remember([{"label": "Tea at four", "content": "Tea is at four."}]))["saved"][0]["id"]
    memories = await shown(store)
    await store.edit(node, {"content": "Tea is at five."}, expected_revision=memories[0]["revision"])
    with pytest.raises(GraphError):
        await act(store, "edit", {"n": 1, "text": "Tea is at six."}, memories)
    assert (await content(store, node))[1] == "Tea is at five."


async def test_respell_changes_whole_words_everywhere_and_undoes_as_one(store):
    await store.remember(
        [
            {"label": "Ashaa met Kiran", "content": "Ashaa met Kiran at noon."},
            {"label": "Mail", "content": "Write to darsan@example.com or see Ashaa-Rao and Ashaaam."},
            {"label": "Other", "content": "Nothing to change here."},
        ]
    )
    memories = await shown(store)
    out, changes = await act(store, "respell", {"wrong": "Ashaa", "right": "Asha"}, memories)
    assert "1 memory" in out  # the address, the hyphenated name and the longer word are left alone
    met = memories[n_of(memories, "Asha met Kiran") - 1]
    assert await content(store, met["id"]) == ("Asha met Kiran", "Asha met Kiran at noon.")
    await home.undo(store, changes[0])
    assert await content(store, met["id"]) == ("Ashaa met Kiran", "Ashaa met Kiran at noon.")
    with pytest.raises(InvalidInput):  # one receipt, one undo
        await home.undo(store, changes[0])


async def test_respell_takes_the_new_spelling_literally_and_checks_titles_first(store):
    await store.remember(
        [{"label": "Path note", "content": "The Fold is here."}, {"label": "x" * 74 + " Fold", "content": "Fold."}]
    )
    memories = await shown(store)
    with pytest.raises(InvalidInput):  # the long title would pass 80 characters: nothing is changed
        await act(store, "respell", {"wrong": "Fold", "right": "Folder\\1"}, memories)
    assert (await content(store, memories[n_of(memories, "Path note") - 1]["id"]))[1] == "The Fold is here."


async def test_another_owner_cannot_use_an_undo_receipt(store, database):
    await store.remember([{"label": "Tea at four", "content": "Tea is at four."}])
    memories = await shown(store)
    _, edited = await act(store, "edit", {"n": 1, "text": "Tea is at five."}, memories)
    with pytest.raises(InvalidInput):
        await home.undo(GraphStore(database, owner="someone-else"), edited[0])
    await home.undo(store, edited[0])
    assert (await content(store, memories[0]["id"]))[1] == "Tea is at four."


async def test_a_replaced_memory_keeps_its_date_and_cannot_be_changed_again(store):
    await store.remember(
        [{"label": "Renew the pass", "content": "Renew the pass.", "type": "plan", "valid_to": "2030-01-05"}]
    )
    memories = await shown(store)
    args = {"n": 1, "title": "Renew the rail pass", "text": "Renew the rail pass at the station.", "type": "plan"}
    _, changed = await act(store, "save", args, memories)
    new = next(m for m in await shown(store) if m["id"] == changed[0]["id"])
    assert new["valid_to"] == "2030-01-05"
    with pytest.raises(InvalidInput):
        await act(store, "remove", {"n": 1}, memories)
    await home.undo(store, changed[0])
    assert await status(store, memories[0]["id"]) == "active" and await status(store, new["id"]) == "archived"


async def test_version_makes_the_older_one_history_and_undoes(store):
    lib = [{"name": "Lib", "type": "project"}]
    await store.remember(
        [
            {"label": "Stars at 40", "content": "The library has 40 stars.", "about": lib},
            {"label": "Stars at 90", "content": "The library has 90 stars.", "about": lib, "force": True},
        ]
    )
    memories = await shown(store)
    old = memories[n_of(memories, "Stars at 40") - 1]["id"]
    args = {"n": n_of(memories, "Stars at 90"), "older": n_of(memories, "Stars at 40")}
    _, changes = await act(store, "version", args, memories)
    assert await status(store, old) == "superseded"
    assert changes[0]["kind"] == "versioned"
    await home.undo(store, changes[0])
    assert await status(store, old) == "active"


async def test_squash_folds_several_into_one_and_undoes(store):
    about = [{"name": "Tracker", "type": "project"}]
    texts = ["The tracker counts streaks.", "Its colours follow the heat map.", "It was rebuilt in one evening."]
    await store.remember(
        [{"label": f"Tracker step {i}", "content": t, "about": about, "force": True} for i, t in enumerate(texts)]
    )
    memories = await shown(store)
    ids = [m["id"] for m in memories if m["label"].startswith("Tracker step")]
    ns = [n_of(memories, f"Tracker step {i}") for i in range(3)]
    args = {"ns": ns, "title": "Tracker so far", "text": "The tracker counts streaks in heat-map colours."}
    said, changes = await act(store, "squash", args, memories)
    assert said.startswith("Squashed 3")
    assert [await status(store, i) for i in ids] == ["superseded"] * 3
    assert len(changes) == 1 and changes[0]["kind"] == "squashed"
    await home.undo(store, changes[0])
    assert [await status(store, i) for i in ids] == ["active"] * 3
    assert await status(store, changes[0]["id"]) == "archived"


async def test_a_dream_removes_nothing_and_a_squash_keeps_every_detail(store):
    about = [{"name": "Voice", "type": "project"}]
    await store.remember(
        [
            {"label": "Voice price", "content": "A call costs $0.05 a minute, at most 60 minutes.", "about": about},
            {
                "label": "Voice billing",
                "content": "Voice is billed at 200 credits a minute.",
                "about": about,
                "force": True,
            },
        ]
    )
    memories = await shown(store)
    ns = [n_of(memories, "Voice price"), n_of(memories, "Voice billing")]
    with pytest.raises(InvalidInput, match="removes no memory"):
        home._keeps_details("remove", {"n": ns[0]}, memories)
    short = {"ns": ns, "title": "Voice billing", "text": "Voice is billed at 200 credits a minute."}
    with pytest.raises(InvalidInput, match=r"0\.05.*60|60.*0\.05"):
        home._keeps_details("squash", short, memories)
    full = short | {
        "text": "Voice is billed at 200 credits a minute; the provider costs $0.05 a minute, 60 minutes at most."
    }
    home._keeps_details("squash", full, memories)


async def test_the_last_check_finds_a_rewrite_that_lost_a_detail(store):
    about = [{"name": "Site", "type": "project"}]
    long = "The site went live on 2026-12-12 at https://example.org/resume. " + "It has pages. " * 60 + "Visits: 4810."
    await store.remember([{"label": "Site live", "content": long, "about": about}])
    memories = await shown(store)
    n = n_of(memories, "Site live")
    _, changes = await act(
        store, "save", {"n": n, "title": "Site live", "text": "The site went live on 2026-12-12."}, memories
    )
    why = await home._lost(store, changes[0])
    assert "4810" in why and "https://example.org/resume" in why
    await home.undo(store, changes[0])
    assert await status(store, memories[n - 1]["id"]) == "active"


async def edges(store, kind) -> int:
    async with store._read() as db:
        return (await db.one("SELECT COUNT(*) AS n FROM edges WHERE owner = ? AND type = ?", (store.owner, kind)))["n"]


async def test_a_version_of_a_finished_plan_undoes_back_to_finished(store):
    trip = [{"name": "Trip", "type": "project"}]
    await store.remember(
        [
            {"label": "Book the train", "content": "Book the train.", "type": "plan", "about": trip},
            {"label": "Train booked for May 4", "content": "The train is booked for May 4.", "about": trip},
        ]
    )
    memories = await shown(store)
    plan = memories[n_of(memories, "Book the train") - 1]
    await store.edit(plan["id"], {"status": "done"})
    memories = await shown(store)
    args = {"n": n_of(memories, "Train booked for May 4"), "older": n_of(memories, "Book the train")}
    _, changes = await act(store, "version", args, memories)
    await home.undo(store, changes[0])
    assert await status(store, plan["id"]) == "done"
    assert await edges(store, "updates") == 0


async def test_undoing_a_reworded_memory_restores_its_status_and_unties_it(store):
    await store.remember([{"label": "Call the bank", "content": "Call the bank.", "type": "plan"}])
    memories = await shown(store)
    old = memories[0]
    await store.edit(old["id"], {"status": "dropped"})
    memories = await shown(store)
    args = {"n": 1, "title": "Call the bank about the card", "text": "Call the bank about the card.", "type": "plan"}
    _, changes = await act(store, "save", args, memories)
    assert changes[0]["kind"] == "changed"
    await home.undo(store, changes[0])
    assert await status(store, old["id"]) == "dropped"
    assert await status(store, changes[0]["id"]) == "archived"
    assert await edges(store, "updates") == 0


async def test_undoing_an_edit_leaves_a_later_edit_alone(store):
    await store.remember([{"label": "Desk", "content": "The desk is oak."}])
    memories = await shown(store)
    _, changes = await act(store, "edit", {"n": 1, "title": "Oak desk"}, memories)
    await store.edit(
        memories[0]["id"], {"content": "The desk is oak, 140 cm wide."}, expected_revision=memories[0]["revision"]
    )
    await home.undo(store, changes[0])  # only the title goes back; the text changed since is not touched
    assert await content(store, memories[0]["id"]) == ("Desk", "The desk is oak, 140 cm wide.")


async def test_squash_leaves_finished_plans_and_mixed_kinds_apart(store):
    await store.remember(
        [
            {"label": "Buy a lamp", "content": "Buy a lamp.", "type": "plan"},
            {"label": "Lamp is brass", "content": "The lamp is brass.", "force": True},
        ]
    )
    memories = await shown(store)
    with pytest.raises(InvalidInput):
        await act(store, "squash", {"ns": [1, 2], "title": "Lamp", "text": "Buy a brass lamp."}, memories)


async def test_dream_passes_cannot_be_called_from_outside(store):
    with pytest.raises(InvalidInput):
        async for _ in home.converse(store, "/dream-part"):
            pass


async def test_a_picture_must_come_from_a_memory():
    held = [{"label": "Logo", "content": "The logo is at https://example.org/logo.png"}]
    assert home._show({"kind": "image", "url": "https://example.org/logo.png"}, held)["url"].endswith("logo.png")
    with pytest.raises(InvalidInput):
        home._show({"kind": "image", "url": "https://evil.example/x.png?q=secret"}, held)
    with pytest.raises(InvalidInput):
        home._show({"kind": "choices", "title": "Pick?", "options": "Yes"})


async def test_a_long_memory_is_read_whole_before_it_is_rewritten(store):
    long = "The plan has many parts. " * 30 + "The last part is the room number 4417."
    await store.remember([{"label": "Trip plan", "content": long}])
    memories = await shown(store)
    new = "The plan has many parts. " * 24  # as long as the part that was shown
    with pytest.raises(InvalidInput) as refused:
        await act(store, "edit", {"n": 1, "text": new}, memories)
    assert "4417" in str(refused.value)  # it is given the rest, and the next edit is made knowing it
    assert (await content(store, memories[0]["id"]))[1] == long
    with pytest.raises(InvalidInput):  # a second edit sent along with the first has not read it yet
        await act(store, "edit", {"n": 1, "text": new}, memories)
    memories[0]["read"] = True  # the tool results went back to the agent
    out, _ = await act(store, "edit", {"n": 1, "text": new + " Room 4417."}, memories)
    assert out == "Edited."


async def test_respell_leaves_addresses_and_links_alone(store):
    text = (
        "Ashaa wrote from Ashaa.rao@example.org about https://example.org/?user=Ashaa&doc=12 and example.org/?u=Ashaa."
    )
    await store.remember([{"label": "Note from Ashaa", "content": text}])
    await act(store, "respell", {"wrong": "Ashaa", "right": "Asha"}, await shown(store))
    memories = await shown(store)
    assert memories[0]["label"] == "Note from Asha"
    assert memories[0]["content"] == text.replace("Ashaa wrote", "Asha wrote")


async def test_an_older_change_is_not_undone_over_a_newer_one(store):
    await store.remember([{"label": "File taxes", "content": "File taxes.", "type": "plan"}])
    memories = await shown(store)
    _, first = await act(store, "due", {"n": 1, "date": "2030-03-01"}, memories)
    _, second = await act(store, "due", {"n": 1, "date": "2030-03-05"}, memories)
    with pytest.raises(InvalidInput):
        await home.undo(store, first[0])
    await home.undo(store, second[0])
    assert (await shown(store))[0]["valid_to"].startswith("2030-03-01")
    await home.undo(store, first[0])  # and then the first, in reverse order
    assert not (await shown(store))[0].get("valid_to")


async def test_a_replacement_is_not_undone_once_it_was_replaced_again(store):
    await store.remember([{"label": "Rent", "content": "Rent is 900."}])
    memories = await shown(store)
    _, first = await act(store, "save", {"n": 1, "title": "Rent", "text": "Rent is 950."}, memories)
    memories = await shown(store)
    await act(store, "save", {"n": 1, "title": "Rent", "text": "Rent is 990."}, memories)
    with pytest.raises(InvalidInput):
        await home.undo(store, first[0])
    assert [m["content"] for m in await shown(store)] == ["Rent is 990."]


async def test_rewording_a_finished_plan_leaves_it_finished(store):
    await store.remember([{"label": "Renew passport", "content": "Renew the passport.", "type": "plan"}])
    memories = await shown(store)
    await act(store, "plan", {"n": 1, "status": "done"}, memories)
    args = {"n": 1, "title": "Renew passport", "text": "Renew the passport at the main office.", "type": "plan"}
    _, changes = await act(store, "save", args, memories)
    assert await status(store, changes[0]["id"]) == "done"


async def test_a_memory_changed_elsewhere_is_not_replaced(store):
    await store.remember([{"label": "Buy a lamp", "content": "Buy a lamp.", "type": "plan"}])
    memories = await shown(store)
    await store.edit(memories[0]["id"], {"status": "done"})  # another app closes it meanwhile
    with pytest.raises(InvalidInput):
        await act(store, "save", {"n": 1, "title": "Buy a lamp", "text": "Buy a desk lamp.", "type": "plan"}, memories)
    assert await status(store, memories[0]["id"]) == "done"


async def test_a_name_two_things_share_is_never_guessed(store):
    await store.remember(
        [{"label": "Alex called", "content": "Alex called.", "about": [{"name": "Alex", "type": "person"}]}]
    )
    await store.remember(
        [
            {
                "label": "Alex invoiced",
                "content": "Alex invoiced.",
                "about": [{"name": "Alex", "type": "organization", "new": True}],
            }
        ]
    )
    memories = [m for m in await shown(store) if m["label"] == "Alex called"]
    with pytest.raises(InvalidInput):
        await home._named(store, "Alex", memories)


def test_details_count_mail_addresses_and_a_picture_needs_the_whole_address():
    assert "kim@example.org" in home._details("Write to Kim@example.org.")
    held = [{"label": "Chart", "content": "See https://example.org.invalid/file for it."}]
    with pytest.raises(InvalidInput):
        home._show({"kind": "image", "title": "x", "url": "https://example.org"}, held)


async def test_the_home_page_and_a_summary_window_load(store):
    await store.remember(
        [{"label": "Tea at four", "content": "Tea is at four.", "about": [{"name": "Tea", "type": "project"}]}]
    )
    page = await home.home(store, "Asia/Kolkata", None)
    assert page["periods"] and "projects" in page
    first, last = home.window("7d", "Asia/Kolkata", None)
    assert first < last


async def test_a_reply_is_read_in_pieces_and_only_by_its_owner():
    import asyncio

    gate = asyncio.Event()

    async def reply():
        yield {"type": "step", "text": "Looking"}
        await gate.wait()
        yield {"type": "done", "answer": "Here."}

    run_id = (await home.run("tester", reply()))["id"]
    first = await home.read("tester", run_id, 0, wait=2)
    assert [e["type"] for e in first["events"]] == ["step"] and not first["done"]
    assert (await home.read("tester", run_id, first["next"], wait=0.05))["events"] == []  # nothing new yet
    gate.set()
    rest = await home.read("tester", run_id, first["next"], wait=2)
    assert [e["type"] for e in rest["events"]] == ["done"]
    assert (await home.read("tester", run_id, rest["next"], wait=1))["done"]
    with pytest.raises(GraphError):
        await home.read("someone-else", run_id, 0, wait=0.05)


async def test_a_reply_that_breaks_still_ends_with_a_word():
    async def reply():
        yield {"type": "step", "text": "Looking"}
        raise RuntimeError("boom")

    run_id = (await home.run("tester", reply()))["id"]
    out = await home.read("tester", run_id, 1, wait=2)
    assert out["events"][-1]["type"] == "error" and out["done"]


async def test_a_finished_plan_reworded_as_something_else_still_has_its_receipt(store):
    await store.remember([{"label": "Go to the fair", "content": "Go to the fair.", "type": "plan"}])
    memories = await shown(store)
    await act(store, "plan", {"n": 1, "status": "done"}, memories)
    args = {"n": 1, "title": "Went to the fair", "text": "Went to the fair on Sunday.", "type": "event"}
    _, changes = await act(store, "save", args, memories)
    assert changes and changes[0]["kind"] == "changed"
    await home.undo(store, changes[0])
    assert await status(store, memories[0]["id"]) == "done"


async def test_any_number_of_pages_can_read_a_dream():
    import asyncio

    home._JOBS["tester"] = {"id": "abc", "events": [{"type": "done", "answer": "x"}], "done": True, "ended": 0.0}
    home._JOBS["tester"]["more"] = asyncio.Condition()
    home._JOBS["tester"]["ended"] = __import__("time").time()
    try:
        run_id = home.join("tester")["id"]
        for _ in range(5):
            assert (await home.read("tester", run_id, 0, wait=0.05))["done"]
        with pytest.raises(GraphError):
            await home.read("tester", "dream.other", 0, wait=0.05)
    finally:
        del home._JOBS["tester"]


async def test_two_edits_of_one_memory_are_taken_back_in_reverse_order(store):
    await store.remember([{"label": "Desk", "content": "The desk is oak."}])
    memories = await shown(store)
    _, first = await act(store, "edit", {"n": 1, "text": "The desk is oak, 140 cm wide."}, memories)
    _, second = await act(store, "edit", {"n": 1, "text": "The desk is oak, 150 cm wide."}, memories)
    with pytest.raises(InvalidInput):
        await home.undo(store, first[0])
    await home.undo(store, second[0])
    await home.undo(store, first[0])
    assert (await content(store, memories[0]["id"]))[1] == "The desk is oak."
