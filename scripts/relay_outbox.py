"""Durable relay intents, per-source serialization and replayable local receipts."""

import json
import os
import re
import time

import anchor
import private_store
from relay_core import intent_hash


def _journal_path(source, root):
    return os.path.join(
        root, ".operations", anchor.session_key_for_cid(source) + ".json"
    )


def load(source, root):
    try:
        data = json.loads(
            private_store.read_private_text(_journal_path(source, root), 16384)
        )
    except FileNotFoundError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("source_cid") != source
        or not data.get("operation_id")
    ):
        raise ValueError("Unreadable operation journal")
    return data


def _receipt_path(root, intent):
    if not isinstance(intent, str) or not re.fullmatch(r"[0-9a-f]{64}", intent):
        raise ValueError("Invalid receipt identifier")
    return os.path.join(root, ".operations", "receipt-" + intent + ".json")


def completed(root, intent):
    try:
        doc = json.loads(
            private_store.read_private_text(_receipt_path(root, intent), 16384)
        )
    except FileNotFoundError:
        return None
    if (
        not isinstance(doc, dict)
        or doc.get("phase") != "bound"
        or intent not in (doc.get("intent"), doc.get("refresh_intent"))
    ):
        raise ValueError("Invalid receipt")
    return doc


def _key_path(root, source, operator_key):
    return os.path.join(
        root, ".operations", "keys", intent_hash(source, operator_key) + ".id"
    )


def key_matches(root, source, operator_key, intent):
    if not operator_key:
        return True
    try:
        return (
            private_store.read_private_text(_key_path(root, source, operator_key), 64)
            == intent
        )
    except FileNotFoundError:
        return True


def reserve_key(root, source, operator_key, intent):
    if operator_key:
        try:
            private_store.atomic_write_private(
                _key_path(root, source, operator_key), intent, exclusive=True
            )
        except FileExistsError:
            if not key_matches(root, source, operator_key, intent):
                raise ValueError("Operation key already reserved")


def commit(record, root, phase):
    record["workspace_key"] = record["workspace_id"]
    record["phase"] = phase
    record["updated_at"] = int(time.time())
    serialized = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
    if phase == "bound":
        # Retain completed intent identities across other operations on the same source.
        receipt_key = record.get("refresh_intent") or record["intent"]
        private_store.atomic_write_private(_receipt_path(root, receipt_key), serialized)
    private_store.atomic_write_private(
        _journal_path(record["source_cid"], root), serialized
    )


def source_lock(source, root, timeout=3.0):
    slot = int(anchor.session_key_for_cid(source)[-4:], 16) % 64
    return anchor.file_lock(
        os.path.join(root, ".operations", ".lock-source-%02d" % slot),
        timeout_sec=max(3, timeout),
    )
