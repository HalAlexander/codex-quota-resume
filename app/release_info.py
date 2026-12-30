"""Public version, portable defaults and an identity for the running Python code."""

import hashlib
import os
from functools import lru_cache
from pathlib import Path

VERSION = "v0.1.6-alpha"
RUNTIME_FILES = ("codex_rpc.py", "events.py", "local_logins.py", "native_receipt.py", "quota_switch.py",
                 "recovery.py", "release_info.py", "verification.py")


def default_home():
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def default_state():
    local = os.environ.get("LOCALAPPDATA")
    parent = Path(local) if local else Path.home() / ".local" / "state"
    return parent / "CodexQuotaResume" / "state"


@lru_cache(maxsize=1)
def runtime_digest():
    # Include the file names; distribute and run exactly these source bytes.
    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for name in RUNTIME_FILES:
        digest.update(name.encode("ascii") + b"\0")
        digest.update(hashlib.sha256((root / name).read_bytes()).digest())
    return digest.hexdigest()
