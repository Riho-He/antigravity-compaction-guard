"""A settled PreInvocation can reuse a decision only while its inputs remain identical."""

import hashlib
import json
import os
import re
import stat
import time

import policy
import private_store

LOCK_SHARDS = 64
STATE_KEY = re.compile(r"(?:cid|anon)-[0-9a-f]{24}\Z")


def state_dir_path():
    parent = os.environ.get("COMPACTION_GUARD_STATE_DIR", "").strip()
    if parent:
        return os.path.join(
            os.path.abspath(os.path.expanduser(parent)), "compaction-guard-state-v4"
        )
    return os.path.join(policy.default_anchor_root(), ".state-v4")


def state_key(key):
    if STATE_KEY.fullmatch(key):
        return key
    return "cid-" + hashlib.sha256(os.fsencode(key)).hexdigest()[:24]


def shard(key):
    return int(state_key(key)[-4:], 16) % LOCK_SHARDS


def bucket(number):
    return os.path.join(state_dir_path(), f"records-{number:02x}")


def state_path_for(key):
    return os.path.join(bucket(shard(key)), "state-" + state_key(key) + ".json")


def lock_path_for(key):
    return os.path.join(state_dir_path(), f".lock-shard-{shard(key):02x}")


def next_gc_bucket(now, interval):
    path = os.path.join(state_dir_path(), ".last-gc")
    try:
        recorded, number = json.loads(private_store.read_private_text(path, 128))
        if now - recorded < interval:
            return None
        return (number + 1) % LOCK_SHARDS
    except (FileNotFoundError, TypeError, ValueError):
        return 0


def _absent(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def _workspace(payload):
    # Only canonicalize native absolute paths here. Other host shapes use the full resolver.
    for field in (
        "workspacePaths",
        "workspace_paths",
        "workspaceRoots",
        "workspace_roots",
        "workspaceUris",
    ):
        values = payload.get(field)
        if isinstance(values, list):
            for value in values:
                if value:
                    return value
    return payload.get("cwd")


def profile(payload):
    """Only payload fields used by an unbound PreInvocation enter the decision."""
    if os.name not in ("posix", "nt") or any(
        os.environ.get(k) == "1"
        for k in ("COMPACTION_GUARD_DEBUG", "COMPACTION_GUARD_RECORD_HOOK_EVENTS")
    ):
        return None
    cid = payload.get("conversationId")
    transcript = payload.get("transcriptPath")
    workspace = _workspace(payload)
    if not isinstance(cid, str) or not cid.strip() or len(cid) > 256:
        return None
    if not isinstance(transcript, str) or transcript != transcript.strip():
        return None
    transcript = os.path.expanduser(transcript)
    if not all(
        isinstance(s, str) and os.path.isabs(s) and s == s.strip()
        for s in (transcript, workspace)
    ):
        return None
    model = payload.get("modelName") or ""
    tier = payload.get("reasoningTier") or payload.get("reasoningLevel") or ""
    host = payload.get("hostVersion") or ""
    if not all(isinstance(s, str) and len(s) <= 128 for s in (model, tier, host)):
        return None
    # Only digests enter the state file. In particular, lastUserInput and artifact paths are never cached.
    root = policy.default_anchor_root()
    if os.environ.get("COMPACTION_GUARD_POLICY_FILE") or not _absent(
        os.path.join(root, "policy.json")
    ):
        return None
    return (
        state_key(cid.strip()),
        os.path.realpath(transcript),
        os.path.realpath(workspace),
        model,
        tier,
        host,
    )


def _proof(profile_key, state):
    public_state = {
        k: v
        for k, v in state.items()
        if k not in ("quiet_proof", "session_key", "store_format")
    }
    encoded = json.dumps(
        [policy.VERSION, profile_key, public_state],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def settled_proof(payload, state, pol, *, readable, has_relay):
    # Idle TTL is time-dependent. Telemetry, local overrides, unresolved partial rows,
    # and live relays must run their ordinary handlers on every invocation.
    if not readable or has_relay or state["offset"] != state["file_size"]:
        return ""
    if (
        pol.get("safe_mode")
        or pol.get("policy_issues")
        or any(pol.get(k) != v for k, v in policy.DEFAULT_POLICY.items())
    ):
        return ""
    try:
        ident = profile(payload)
        return _proof(ident, state) if ident else ""
    except (OSError, ValueError, TypeError):
        return ""


def _same_file(path, state):
    fd = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
    )
    try:
        current = os.fstat(fd)
        return stat.S_ISREG(current.st_mode) and (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        ) == (
            state["file_dev"],
            state["file_ino"],
            state["file_size"],
            state["file_mtime_ns"],
            state["file_ctime_ns"],
        )
    finally:
        os.close(fd)


def can_skip(payload):
    """A hit performs no write and never consumes a pending reference or notification."""
    try:
        ident = profile(payload)
        if not ident:
            return False
        key, transcript = ident[:2]
        path = state_path_for(key)
        lock = lock_path_for(key)
        if _absent(path) or _absent(lock):
            return False
        root = policy.default_anchor_root()
        with private_store.file_lock(lock, shared=True, timeout_sec=0.05):
            state = json.loads(private_store.read_private_text(path, 16384))
            if (
                state.get("store_format") != "compaction-guard-state"
                or state.get("session_key") != key
            ):
                return False
            if state.get("schema_version") != policy.STATE_SCHEMA_VERSION or state.get(
                "quiet_proof"
            ) != _proof(ident, state):
                return False
            if not _same_file(transcript, state):
                return False
            # New records can be published atomically while a chat is idle. Recheck
            # them on every hit even when the transcript and host payload are identical.
            if not _absent(os.path.join(root, ".bindings", f"binding-{key}.json")):
                return False
            if not _absent(os.path.join(root, ".relays", f"relay-{key}.json")):
                return False
            if os.environ.get("COMPACTION_GUARD_DISABLE_GC") != "1":
                if (
                    next_gc_bucket(
                        time.time(), policy.DEFAULT_POLICY["state_gc_interval_sec"]
                    )
                    is not None
                ):
                    return False
            return True
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        return False
