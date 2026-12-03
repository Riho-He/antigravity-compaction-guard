"""Deliver a content-addressed, locally readable reference to one conversation."""

import os
import json
import private_store
import re
import shlex
import subprocess
import time

import anchor
from policy import load_policy
from anchor_core import workspace_matches

DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def binding_lock(cid, root=None):
    key = anchor.session_key_for_cid(cid)
    # Fixed shards are never unlinked by GC. Both readers and refresh writers participate.
    slot = int(key[-4:], 16) % 64
    name = os.path.join(
        anchor.bindings_dir_path(root=root), ".lock-delivery-%02d" % slot
    )
    return anchor.file_lock(name, timeout_sec=1.5)


MAX_OFFERS = 3
MIN_OFFER_INTERVAL = 60


def _format_command(command):
    if os.name == "nt":
        return subprocess.list2cmdline(command)
    return shlex.join(command)


def reference_text(digest, workspace_path, target_cid=None):
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid reference")
    command = [
        "python3",
        "-B",
        os.path.realpath(anchor.__file__),
        "read-ref",
        digest,
        "--workspace",
        workspace_path,
    ]
    if target_cid:
        command.extend(("--target-cid", target_cid))
    return "Compaction Guard · 如需读取历史资料，请运行：\n" + _format_command(command)


def binding_is_active(record):
    return bool(
        record
        and (
            record.get("delivery_state") in ("offered", "acknowledged", "in_prompt")
            or record.get("consumed_at") is not None
            or record.get("inlined_in_prompt")
        )
    )


def prepare_scoped_reference(
    digest, workspace_path=None, target_cid=None, *, allow_cross_workspace=False
):
    """Resolve an immutable snapshot and, when matched, its exact recipient identity."""
    ref = anchor.read_reference(digest)
    if not ref.get("ok"):
        return ref, None
    ws = anchor.workspace_identity(workspace_path or os.getcwd())
    if not workspace_path and ws["workspace_id"] != ref["workspace_id"]:
        # A Git subdirectory can be identified precisely without claiming an outer
        # workspace for a nested worktree. Non-Git subdirectories need --workspace.
        git_root = anchor._git(ws["workspace_path"], "rev-parse", "--show-toplevel")
        if git_root:
            ws = anchor.workspace_identity(git_root)
    same_workspace = ref["workspace_id"] == ws["workspace_id"]
    if not same_workspace and not allow_cross_workspace:
        return {"ok": False, "error_code": "WORKSPACE_MISMATCH"}, None
    ref["acknowledged"] = False
    updated = anchor.parse_iso_ts(ref["updated_at"])
    days = max(0, (time.time() - updated) / 86400) if updated is not None else None
    ref["age_days"] = round(days, 3) if days is not None else None
    ref["stale"] = days is None or days > load_policy()["anchor_stale_days"]
    host_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if same_workspace and target_cid and host_cid and target_cid != host_cid:
        return {"ok": False, "error_code": "TARGET_BINDING_MISMATCH"}, None
    cid = target_cid or host_cid
    if not cid or not same_workspace:
        return ref, None
    with anchor.maintenance(), binding_lock(cid):
        record = anchor.load_binding(cid)
        if not _matches_reference(record, ws["workspace_path"], ref):
            # A continue prompt can precede binding publication. Likewise, an
            # ordinary manual read need not belong to the recipient's active task.
            if not target_cid:
                return ref, None
            return {"ok": False, "error_code": "TARGET_BINDING_MISMATCH"}, None
        receipt = (
            cid,
            ws["workspace_path"],
            record.get("operation_id"),
            record.get("lineage_id"),
        )
    return ref, receipt


def _matches_reference(record, workspace_path, ref):
    return bool(
        record
        and record.get("digest") == ref["digest"]
        and workspace_matches(record, ref["workspace_id"])
        and anchor.normalize_workspace_path(record.get("workspace_path"))
        == workspace_path
        and record.get("task") == ref["task"]
        and record.get("anchor_rev") == ref["revision"]
    )


def acknowledge_reference(ref, receipt):
    cid, path, operation, lineage = receipt
    with anchor.maintenance(), binding_lock(cid):
        record = anchor.load_binding(cid)
        if (
            not _matches_reference(record, path, ref)
            or record.get("operation_id") != operation
            or record.get("lineage_id") != lineage
        ):
            return False
        if record.get("delivery_state") != "acknowledged":
            now = int(time.time())
            record.update(
                delivery_state="acknowledged",
                acknowledged_at=now,
                consumed_at=now,
                delivered_digest=ref["digest"],
            )
            anchor.write_binding(cid, record)
        return True


def read_scoped_reference(
    digest, workspace_path=None, target_cid=None, *, allow_cross_workspace=False
):
    """In-process read. The CLI separately flushes output before committing its receipt."""
    ref, receipt = prepare_scoped_reference(
        digest, workspace_path, target_cid, allow_cross_workspace=allow_cross_workspace
    )
    if receipt:
        if not acknowledge_reference(ref, receipt):
            return {"ok": False, "error_code": "TARGET_BINDING_MISMATCH"}
        ref["acknowledged"] = True
    return ref


def _can_offer(rec, now):
    if rec.get("delivery_state") == "acknowledged":
        return False
    count = rec.get("offer_count")
    if count is None:
        # A 1.4 receipt cannot distinguish reading from an earlier offer. Leave it
        # available for an explicit read without replaying historical notifications.
        return not binding_is_active(rec)
    return (
        type(count) is int
        and 0 <= count < MAX_OFFERS
        and (not count or now - rec["last_offered_at"] >= MIN_OFFER_INTERVAL)
    )


def _pin_legacy(cid, rec, ws):
    parent = rec.get("parent_cid")
    outgoing = anchor.load_relay_record(parent) if parent else None
    if (
        not outgoing
        or outgoing.get("spawned_cid") != cid
        or outgoing.get("task") != rec.get("task")
    ):
        return None
    if (
        outgoing.get("workspace_id") != ws["workspace_id"]
        or type(outgoing.get("anchor_rev")) is not int
    ):
        return None
    ref = anchor.reference_for_current(
        ws["workspace_path"], rec["task"], outgoing["anchor_rev"]
    )
    if ref.get("ok"):
        return dict(
            rec,
            digest=ref["digest"],
            anchor_rev=ref["revision"],
            workspace_id=ws["workspace_id"],
        )
    return None


def _creating_in_workspace(wsid):
    from pathlib import Path

    folder = Path(anchor.anchor_root_dir()) / ".operations"
    try:
        for path in folder.glob("cid-*.json"):
            op = json.loads(private_store.read_private_text(path, 16384))
            if (
                op.get("phase") in ("dispatching", "created")
                and op.get("workspace_id") == wsid
            ):
                return True
    except (ValueError, OSError, AttributeError):
        return True
    return False


def offer(payload, *, session_start=False, pol):
    cid = str(payload.get("conversationId") or "").strip()
    if not cid:
        return {}
    rec = anchor.load_binding(cid)
    manual = bool(session_start and pol.get("session_start_load_default"))
    if rec is None and not manual:
        return {}
    ws = anchor.workspace_identity(anchor.extract_primary_workspace(payload))
    if not ws:
        return {}
    with anchor.maintenance(), binding_lock(cid):
        rec = anchor.load_binding(cid)
        if rec is None:
            if not manual or _creating_in_workspace(ws["workspace_id"]):
                return {}
            ref = anchor.reference_for_current(ws["workspace_path"])
            if not ref.get("ok"):
                return {}
            rec = dict(
                workspace_path=ws["workspace_path"],
                workspace_id=ws["workspace_id"],
                task="default",
                anchor_rev=ref["revision"],
                digest=ref["digest"],
                origin="default-opt-in",
            )
        clock = payload.get("nowEpoch")
        now = float(clock) if type(clock) in (float, int) else time.time()
        if not _can_offer(rec, now):
            return {}
        if (
            anchor.normalize_workspace_path(rec.get("workspace_path"))
            != ws["workspace_path"]
        ):
            return {}
        if ("workspace_key" in rec or "workspace_id" in rec) and not workspace_matches(
            rec, ws["workspace_id"]
        ):
            return {}
        if not rec.get("digest"):
            pinned = _pin_legacy(cid, rec, ws)
            if not pinned:
                text = "旧版交接缺少可核验的版本。使用 /handoff resume 选择历史记录。"
                if (
                    rec.get("legacy_hint_sent")
                    or len(text) > pol["anchor_inject_max_chars"]
                ):
                    return {}
                anchor.write_binding(cid, dict(rec, legacy_hint_sent=True))
                return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
            rec = pinned
        digest = rec["digest"]
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            return {}
        ref = anchor.read_reference(digest)
        if not ref.get("ok") or ref.get("workspace_id") != ws["workspace_id"]:
            return {}
        if str(ref.get("revision")) != str(rec.get("anchor_rev")) or ref.get(
            "task"
        ) != rec.get("task"):
            return {}
        text = reference_text(digest, ws["workspace_path"], cid)
        updated = anchor.parse_iso_ts(
            anchor.parse_anchor_metadata(ref["body"]).get("updated_at")
        )
        if updated is not None and now - updated > pol["anchor_stale_days"] * 86400:
            text = "旧交接资料，仅在确认恢复时读取。 " + text
        if len(text) > pol["anchor_inject_max_chars"]:
            return {}
        # Only a successful scoped read acknowledges this exact target and revision.
        rec.update(
            offer_count=rec.get("offer_count", 0) + 1,
            last_offered_at=now,
            delivery_state="offered",
            delivered_digest=digest,
        )
        anchor.write_binding(cid, rec)
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
