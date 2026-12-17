import asyncio
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from agent_swarm import notes, providers
from agent_swarm.config import Config, Post, Submit
from agent_swarm.problem import Scheduling
from agent_swarm.store import Store
from agent_swarm.tools import PUBLIC, Turn

NOTE = dict(
    title="Timing assumptions",
    summary="Repeat with a cold cache.",
    markdown="    measure()\n",
)


def make(root):
    return Store(
        root / "state.sqlite",
        Config.load(Path("deployment/mixed.yaml")),
        Scheduling(),
        False,
    )


def call(turn, name, **args):
    return asyncio.run(turn.call("tool_call", {"name": name, "arguments": args}))


def test_notes_are_shared_on_demand_and_survive_restart(tmp_path):
    store = make(tmp_path)
    a, b = store.claim(), store.claim()
    writer, reader = Turn(store, a, False), Turn(store, b, False)
    before = providers.prompt(store.config, b, "Task", store.context(b["id"]))
    assert set(PUBLIC) == {"tool_call", "tool_search"}
    names = asyncio.run(reader.call("tool_search", {"query": "notes"}))["tools"]
    assert {t["name"] for t in names} == {"notes_search", "notes_write", "notes_read"}
    saved = call(writer, "notes_write", **NOTE)
    assert saved["revision"] == saved["note_id"] == 1
    assert reader.inbox() == []
    assert providers.prompt(store.config, b, "Task", store.context(b["id"])) == before
    (header,) = call(reader, "notes_search", query="COLD timing")["notes"]
    assert "markdown" not in header and header["author"] == a["id"]
    assert call(reader, "notes_read", note_id=1)["markdown"] == NOTE["markdown"]
    store.finish(a["id"], a["lease"])
    supervisor = Turn(store, store.claim(), False)
    assert supervisor.actor == "supervisor"
    assert call(supervisor, "notes_read", note_id=1)["title"] == NOTE["title"]
    reopened = make(tmp_path)
    worker = Turn(reopened, reopened.claim(), False)
    assert call(worker, "notes_read", note_id=1)["summary"] == NOTE["summary"]
    other = make(tmp_path / "other")
    assert call(Turn(other, other.claim(), False), "notes_search")["notes"] == []


def test_prevent_duplicate_notes_and_review_related_titles(tmp_path):
    store = make(tmp_path)
    turn = Turn(store, store.claim(), False)
    call(turn, "notes_write", **NOTE)
    for change in (
        dict(title="TIMING   assumptions", markdown="different"),
        dict(title="Different", markdown="    measure()\r\n"),
    ):
        assert call(turn, "notes_write", **(NOTE | change))["existing"]["note_id"] == 1
    related = NOTE | dict(
        title="Timing assumptions revisited", markdown="Distinct method"
    )
    result = call(turn, "notes_write", **related)
    assert (
        result["related"][0]["note_id"] == 1 and "markdown" not in result["related"][0]
    )
    assert len(call(turn, "notes_search")["notes"]) == 1
    assert call(turn, "notes_write", reviewed=[1], **related)["note_id"] == 2
    assert call(turn, "notes_write", note_id=1, expected_revision=1, **NOTE)[
        "unchanged"
    ]
    assert "error" in call(turn, "notes_read", note_id=1, revision=2)


def test_atomic_edits_and_safe_markdown_export(tmp_path):
    store = make(tmp_path)
    turns = [Turn(store, store.claim(), False) for _ in range(2)]
    call(turns[0], "notes_write", **NOTE)

    def revise(turn):
        return call(
            turn,
            "notes_write",
            note_id=1,
            expected_revision=1,
            title="../../filename",
            summary="Revision",
            markdown=turn.actor,
        )

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(revise, turns))
    assert sum(r.get("revision") == 2 for r in results) == 1
    assert sum("error" in r for r in results) == 1
    assert (
        call(turns[0], "notes_read", note_id=1, revision=1)["markdown"]
        == NOTE["markdown"]
    )
    latest = call(turns[0], "notes_read", note_id=1)
    assert latest["markdown"] == latest["author"]
    target = tmp_path / "export"
    result = subprocess.run(
        [
            str(Path(sys.executable).parent / "swarm"),
            "export-notes",
            "--state",
            str(tmp_path),
            "--output",
            str(target),
        ],
        capture_output=True,
        check=True,
    )
    assert b"Exported 1" in result.stdout
    (file,) = target.iterdir()
    assert file.name == "note-1.md" and latest["markdown"] in file.read_text()
    with pytest.raises(FileExistsError):
        notes.export(tmp_path, target)


def test_notes_enforce_visibility_and_turn_ownership(tmp_path):
    store = make(tmp_path)
    a = store.claim()
    turn = Turn(store, a, False)
    store.act("operator", Post(text="private", target=a["id"]))
    private = turn.inbox()[0]["seq"]
    store.act("operator", Post(text="public"))
    public = turn.inbox()[0]["seq"]
    for args in ({"messages": [private]}, {"messages": [123456]}, {"trials": [1]}):
        assert "error" in call(turn, "notes_write", **NOTE, **args)
    assert call(turn, "notes_search")["notes"] == []
    store.act(
        a["id"],
        Submit(
            kind="submit",
            hypothesis="test",
            candidate=Scheduling().simulate(3, Scheduling.baseline)[1],
        ),
        a["lease"],
    )
    call(turn, "notes_write", **NOTE, messages=[public], trials=[1])
    entry = call(turn, "notes_read", note_id=1)
    assert entry["messages"] == [public] and entry["trials"] == [1]
    store.toggle(True)
    with pytest.raises(ValueError, match="expired"):
        notes.run(store, a["id"], a["lease"], notes.Write(**NOTE))


def test_search_pagination_and_bounds(tmp_path):
    store = make(tmp_path)
    turn = Turn(store, store.claim(), False)
    for n in range(12):
        call(turn, "notes_write", title=f"Test{n}", summary="Shared", markdown=str(n))
    first = call(turn, "notes_search")
    second = call(turn, "notes_search", offset=first["next_offset"])
    assert len(first["notes"]) == 10 and second["next_offset"] is None
    assert len({n["note_id"] for n in first["notes"] + second["notes"]}) == 12
    for extra in (
        dict(markdown=" "),
        dict(summary="a\nb\nc\nd"),
        dict(summary="x" * 281),
        dict(note_id=1),
        dict(expected_revision=1),
        dict(author="operator"),
    ):
        with pytest.raises(ValidationError):
            notes.Write(**(NOTE | extra))


@given(st.text(max_size=100))
def test_title_keys_are_stable(title):
    assert notes.key(title) == notes.key("   " + title + "   ")


def test_mathematics_requires_problem_certificate(tmp_path):
    store = make(tmp_path)
    turn = Turn(store, store.claim(), False)
    with pytest.raises(ValidationError):
        call(turn, "notes_write", **NOTE, kind="mathematics")
    with pytest.raises(ValueError, match="certificate"):
        call(turn, "notes_write", **NOTE, kind="mathematics", certificate=1)
    assert not call(turn, "notes_search")["notes"]
