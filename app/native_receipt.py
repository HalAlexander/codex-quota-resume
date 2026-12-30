"""Read the failed turn, the literal recovery input and the remaining queue."""

import json
from pathlib import Path

from codex_rpc import Unavailable, quota_failure
from recovery import queue_items


def paged_data(rpc, method, params):
    cursor = None
    seen = set()
    while True:
        page = rpc.request(method, {**params, **({"cursor": cursor} if cursor is not None else {})})
        yield from page["data"]
        cursor = page.get("nextCursor")
        if cursor is None:
            return
        if cursor in seen:
            raise Unavailable("The chat history returned a repeated cursor")
        seen.add(cursor)


def verify_native(job, rpc, project):
    thread_id = job["thread_id"]
    thread = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
    if (thread.get("id") != thread_id or thread.get("ephemeral") is not False
            or thread.get("parentThreadId") or thread.get("agentRole")
            or Path(thread.get("cwd", "")).resolve() != project.resolve()):
        raise ValueError("The native chat was not saved in the project covered by the trial")
    resumed = None
    following_turn = None
    matches = []
    params = {"threadId": thread_id, "sortDirection": "desc", "itemsView": "notLoaded", "limit": 30}
    for turn in paged_data(rpc, "thread/turns/list", params):
        if turn["id"] == job["expected_turn"]:
            if not quota_failure(turn):
                raise ValueError("The native record has no matching usageLimitExceeded")
            if following_turn != job["delivered_turn"]:
                raise ValueError("Another turn intervened before the recovery input")
            break
        following_turn = turn["id"]
        if turn["id"] == job["delivered_turn"]:
            resumed = turn
        item_params = {"threadId": thread_id, "turnId": turn["id"], "sortDirection": "asc", "limit": 30}
        for row in paged_data(rpc, "thread/items/list", item_params):
            item = row.get("item") or {}
            if row.get("turnId") != turn["id"]:
                raise ValueError("A chat history item belongs to a different turn")
            if item.get("type") == "userMessage" and any(
                part.get("type") == "text" and part.get("text") == job["prompt"] for part in item.get("content", [])
            ):
                matches.append(turn["id"])
    else:
        raise ValueError("The failed turn is no longer available in the original chat")
    if matches != [job["delivered_turn"]] or not resumed or type(resumed.get("startedAt")) is not int:
        raise ValueError("The native history does not prove exactly one matching recovery turn")
    if any(job["marker"] in json.dumps(item) for item in queue_items(rpc, thread_id)):
        raise ValueError("A matching recovery input is still waiting in the queue")
    return resumed
