import asyncio
import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_swarm.config import Config, Post, Submit
from agent_swarm.context import PREVIEW, experiment, notification
from agent_swarm.problem import Scheduling
from agent_swarm.providers import prompt
from agent_swarm.store import Store
from agent_swarm.tools import Turn


def make(root):
    return Store(
        root / "db", Config.load(Path("deployment/mixed.yaml")), Scheduling(), False
    )


@given(
    st.sampled_from(["global", "Atlas", "Atlas/Planner"]),
    st.sampled_from(["operator", "Atlas/Optimizer"]),
    st.text(min_size=1, max_size=25),
    st.integers(1, 2000),
)
def test_only_long_global_posts_get_previews(target, author, word, size):
    text = (word * size)[:size]
    message = dict(seq=42, actor=author, text=text, target=target, root=7, parent=21)
    preview = notification(message)
    assert message["text"] == text
    assert notification(preview) == preview
    if target == "global" and author != "operator" and size > PREVIEW:
        assert preview["read_full"] == {"board_read": {"seq": 42}}
        assert preview["text"] == text[:PREVIEW]
        assert preview["root"] == 7 and preview["parent"] == 21
    else:
        assert preview == message


def test_previews_respect_delivery_and_access(tmp_path):
    store = make(tmp_path)
    a, b = store.claim(), store.claim()
    receiver = Turn(store, a, False)
    sender = Turn(store, b, False)
    text = "discovery " * 120 + "end"

    async def conversation():
        await sender.call("board_post", {"text": text})
        result = await receiver.call("tool_search", {"query": "board_read"})
        (preview,) = result["notifications"]
        assert preview["text"] != text
        args = preview["read_full"]["board_read"]
        assert (await receiver.call("board_read", args))["message"]["text"] == text
        with pytest.raises(ValueError):
            await receiver.call("board_read", args | {"after": 4})
        assert receiver.inbox() == []
        await sender.call("board_post", {"text": text, "target": a["id"]})
        (direct,) = receiver.inbox()
        assert direct["text"] == text
        await sender.call("board_post", {"text": text})
        assert (await receiver.call("board_read", {}))["notifications"][0][
            "text"
        ] == text
        store.finish(b["id"], b["lease"])
        chief = Turn(store, store.claim(), False)
        assert chief.actor == "supervisor"
        with pytest.raises(ValueError, match="Unknown message"):
            await chief.call("board_read", {"seq": direct["seq"]})
        with pytest.raises(ValueError, match="Unknown message"):
            await chief.call("board_read", {"seq": 999999})
        assert (await chief.call("board_read", args))["message"]["text"] == text

    asyncio.run(conversation())


def test_resume_retains_operator_instructions_and_trial_lookup(tmp_path):
    store = make(tmp_path)
    a, b = store.claim(), store.claim()
    turn = Turn(store, a, False)
    store.act("operator", Post(text="urgent " * 80 + "instruction"))
    store.act(b["id"], Post(text="old global post"), b["lease"])
    turn.inbox()
    candidate = Scheduling().simulate(3, Scheduling.baseline)[1]
    proposal = Submit(kind="submit", hypothesis="idea " * 380, candidate=candidate)
    store.act(b["id"], proposal, b["lease"])
    store.act(b["id"], Post(text="updated"), b["lease"])
    ctx = store.context(a["id"]) | {"notifications": turn.inbox()}
    text = prompt(store.config, a | {"native": "resume"}, "current task", ctx)
    live = json.loads(text.split("Current observations\n")[1])
    assert live["operator_messages"][0]["text"].endswith("instruction")
    assert "old global post" not in text and text.count("updated") == 1
    trial = live["experiments"][0]
    assert len(trial["hypothesis"]) == PREVIEW
    assert trial["score"] == ctx["experiments"][0]["score"]
    args = trial["read_full"]["get_experiment"]
    full = asyncio.run(turn.call("get_experiment", args))
    assert full["hypothesis"] == proposal.hypothesis and "candidate" not in full
    assert (
        asyncio.run(turn.call("get_experiment", {"trial": trial["id"]}))["candidate"]
        == candidate
    )
    large = ctx["experiments"][0] | {"score": {"details": "x" * 2500}}
    assert "score" not in experiment(large)
    assert "old global post" in prompt(store.config, a, "current task", ctx)
