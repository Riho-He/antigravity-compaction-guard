"""Opt-in local model-invocation boundaries, sharded by anonymized conversation."""

import datetime
import json
import os
import time

import anchor
import guard
import policy
import private_store


def record(payload, event, pol):
    if not (
        pol.get("record_hook_events")
        or os.getenv("COMPACTION_GUARD_RECORD_HOOK_EVENTS") == "1"
    ):
        return
    cid = payload.get("conversationId")
    phase = {"preinvocation": "PreInvocation", "postinvocation": "PostInvocation"}.get(
        event.lower()
    )
    raw_path = payload.get("transcriptPath")
    path = os.path.expanduser(raw_path.strip()) if isinstance(raw_path, str) else ""
    if not cid or not path or not phase:
        return
    try:
        offset = os.stat(path).st_size
    except FileNotFoundError:
        offset = 0
    session_key = anchor.session_key_for_cid(cid)
    now = payload.get("nowEpoch")
    when = datetime.datetime.fromtimestamp(
        now if type(now) in (int, float) else time.time(), datetime.timezone.utc
    )
    row = {
        "conversation_id": session_key,
        "phase": phase,
        "at": when.isoformat(),
        "offset": offset,
    }
    for original, name in (
        ("invocationNum", "invocation_num"),
        ("initialNumSteps", "initial_num_steps"),
    ):
        if type(payload.get(original)) is int and payload[original] >= 0:
            row[name] = payload[original]
    for original, name in (
        ("modelName", "model"),
        ("reasoningTier", "reasoning_tier"),
        ("hostVersion", "host_version"),
    ):
        value = guard._model_name(payload.get(original))
        if value and anchor.redact_secrets(value)[0] == value:
            row[name] = value
    directory = os.path.join(policy.default_anchor_root(), ".observations")
    slot = int(session_key[-4:], 16) % 64
    with private_store.file_lock(os.path.join(directory, ".lock-%02d" % slot)):
        with private_store.directory_fd(directory) as pd:
            # Rotate at 2 MiB per conversation. Only explicit recording writes these files.
            name = session_key + ".jsonl"
            fd = private_store.open_private_append(pd, name)
            with os.fdopen(fd, "ab") as stream:
                if os.fstat(stream.fileno()).st_size > 2 * 1024 * 1024:
                    os.replace(name, name + ".previous", src_dir_fd=pd, dst_dir_fd=pd)
                    fd = private_store.open_private_append(pd, name)
                    with os.fdopen(fd, "ab") as current:
                        current.write(
                            (json.dumps(row, separators=(",", ":")) + "\n").encode()
                        )
                else:
                    stream.write(
                        (json.dumps(row, separators=(",", ":")) + "\n").encode()
                    )
