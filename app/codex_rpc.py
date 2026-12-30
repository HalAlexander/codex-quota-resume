"""Read the installed Codex App Server over a private stdio connection."""

import hashlib
import json
import queue
import subprocess
import threading
import time
from contextlib import contextmanager


class Unavailable(Exception):
    """Codex could not confirm the requested state."""


class AccountNotActive(Unavailable):
    """A different Codex login or workspace is active."""


class Rpc:
    def __init__(self, process):
        self.process = process
        self.responses = queue.Queue()
        self.counter = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in self.process.stdout:
                message = json.loads(line)
                if not isinstance(message, dict):
                    continue
                if "result" in message or "error" in message:
                    self.responses.put(message)
        except (OSError, ValueError):
            pass
        finally:
            self.responses.put(None)

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise Unavailable("Codex App Server disconnected") from exc

    def request(self, method, params=None):
        self.counter += 1
        call = {"id": self.counter, "method": method}
        if params is not None:
            call["params"] = params
        self.send(call)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                response = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if response is None:
                raise Unavailable(f"Codex App Server disconnected during {method}")
            if response.get("id") != self.counter:
                continue
            if "error" in response:
                code = response.get("error", {}).get("code", "unknown")
                raise Unavailable(f"{method} returned RPC error {code}")
            return response["result"]
        raise Unavailable(f"{method} did not respond within 20 seconds")


@contextmanager
def connect(command, *, client_name="quota_resume_local", experimental=False):
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise Unavailable("Could not launch the installed Codex CLI") from exc
    try:
        rpc = Rpc(process)
        initialize = {"clientInfo": {"name": client_name, "version": "0.1.0"}}
        if experimental:
            initialize["capabilities"] = {"experimentalApi": True}
        rpc.request("initialize", initialize)
        rpc.send({"method": "initialized"})
        yield rpc
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        process.stdin.close()
        process.stdout.close()


def identity_key(value):
    if not isinstance(value, str) or not value.strip():
        raise Unavailable("Codex did not return a confirmed identity")
    return hashlib.sha256(value.encode()).hexdigest()


def account_key(snapshot):
    return identity_key(snapshot.get("accountId"))


def active_identity(rpc):
    snapshot = rpc.request("account/read", {"refreshToken": False})
    if (snapshot.get("account") or {}).get("type") != "chatgpt":
        raise AccountNotActive("There is no active ChatGPT login")
    routing = snapshot.get("workspaceRouting") or {}
    return identity_key(routing.get("chatgptAccountId")), identity_key(snapshot.get("userId"))


def require_identity(rpc, account, user):
    if not user:
        raise Unavailable("The interrupted turn has no verified login owner")
    if active_identity(rpc) != (account, user):
        raise AccountNotActive("The originating ChatGPT login or workspace is inactive")


def usage_windows(snapshot):
    main = (snapshot.get("rateLimitsByLimitId") or {}).get("codex")
    main = main or snapshot.get("rateLimits") or {}
    return {name: main.get(name) for name in ("primary", "secondary")}


def position(rpc, thread_id):
    thread = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
    if thread.get("id") != thread_id or thread.get("ephemeral") is not False:
        raise Unavailable("This is not the requested saved chat")
    if thread.get("parentThreadId") or thread.get("agentRole"):
        raise Unavailable("Choose a top-level chat")
    turns = rpc.request("thread/turns/list", {
        "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
    }).get("data")
    if not turns:
        raise Unavailable("Codex has not exposed a saved turn for this chat")
    return thread, turns[0]


def quota_failure(turn):
    return turn.get("status") == "failed" and (
        turn.get("error") or {}
    ).get("codexErrorInfo") == "usageLimitExceeded"
