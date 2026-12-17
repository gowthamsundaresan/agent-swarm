import json

from .store import Row

PREVIEW = 240


def notification(message: Row) -> Row:
    if (
        message["target"] != "global"
        or message["actor"] == "operator"
        or len(message["text"]) <= PREVIEW
    ):
        return message
    return message | {
        "text": message["text"][:PREVIEW],
        "read_full": {"board_read": {"seq": message["seq"]}},
    }


def experiment(trial: Row) -> Row:
    if len(json.dumps(trial, separators=(",", ":"))) <= 640:
        return trial
    summary: Row = {
        "id": trial["id"],
        "actor": trial["actor"],
        "hypothesis": trial["hypothesis"][:PREVIEW],
        "read_full": {
            "get_experiment": {"trial": trial["id"], "include_candidate": False}
        },
    }
    if len(json.dumps(trial["score"], separators=(",", ":"))) <= 512:
        summary["score"] = trial["score"]
    return summary
