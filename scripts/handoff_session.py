#!/usr/bin/env python3
"""Persist an immutable anchor and associate it with one local conversation."""

import argparse
from dataclasses import dataclass, replace
import shlex
import subprocess
import relay_core
import json
import os
import re
import sys
import time

import anchor
import delivery
import guard
import policy
import private_store
import registry
import relay_outbox
from relay_outbox import commit as _journal
from conversation_service import (
    ConversationServiceError,
    _validate_loopback_address as _validate_loopback_address,
    call_conversation_service,
)

HANDED_OFF_SUFFIX = "[已交接]"
HANDED_OFF_TAG = "handed-off"
RELAY_TAG = "handoff-relay"
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:@/+~-]{0,159}\Z")
_CID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,159}\Z")
_SOURCE = os.path.dirname(os.path.realpath(__file__))


def _hash(*parts):
    return relay_core.intent_hash(*parts)


def _id(value, *, cid=False):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if (
        not (_CID if cid else _ID).fullmatch(value)
        or anchor.redact_secrets(value)[0] != value
    ):
        return ""
    return value


def clean_base_title(raw_title, fallback="Session"):
    text = _safe_title(raw_title or fallback)
    text = re.sub(r"\s*\[已交接\]\s*", " ", text)
    return re.sub(r"\s*[·•-]\s*续\s*#\d+\s*$", "", text).strip()[:60] or "Session"


def _safe_title(value):
    text = anchor.redact_secrets(str(value or "")[:1024])[0]
    return " ".join(re.sub(r"[\x00-\x1f\x7f<>]", " ", text).split())[:160]


def format_relay_title(base_title, seq):
    return f"{clean_base_title(base_title)} · 续 #{int(seq)}"


def _get_conversation(cid, rpc):
    result = call_conversation_service(
        "GetConversation", {"conversationId": cid}, **rpc
    )
    obj = result.get("conversation", result) if isinstance(result, dict) else None
    if not _conversation_shape(obj) or obj.get("id") != cid:
        raise ConversationServiceError("INVALID_RESPONSE")
    return obj


def _conversation_shape(conv):
    return isinstance(conv, dict) and all(
        conv.get(key) is None or isinstance(conv[key], dict)
        for key in ("metadata", "annotations", "state")
    )


def _project(conv):
    return _id((conv.get("metadata") or {}).get("projectId") or conv.get("projectId"))


def _valid_target(conv, record, *, require_project):
    if not _conversation_shape(conv):
        return False
    cid = conv.get("id")
    if not cid or _id(cid, cid=True) != cid or cid == record["source_cid"]:
        return False
    raw = (conv.get("metadata") or {}).get("projectId") or conv.get("projectId")
    if raw is None or raw == "":
        return not require_project
    return raw == record["project_id"]


def _update_stamp(conv):
    stamp = (conv.get("state") or {}).get("updateTime")
    if (
        isinstance(stamp, str)
        and len(stamp) <= 40
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
            stamp,
        )
        and anchor.parse_iso_ts(stamp) is not None
    ):
        return stamp
    return ""


def _read_session_snapshot(source_cid):
    state, exists = (
        guard.load_state(anchor.session_key_for_cid(source_cid))
        if source_cid
        else ({}, False)
    )
    model = (
        state.get("active_model")
        or state.get("last_concrete_hook_model")
        or state.get("last_tx_model")
    )
    info = {
        "model": _id(model),
        "ctx": state.get("last_ctx") if state.get("ctx_known") else None,
        "offset": state.get("offset", 0),
        "step": state.get("last_step", -1),
        "checkpoints": state.get("checkpoints", 0),
        "workspace_id": state.get("workspace_id"),
        "tier": state.get("reasoning_tier") or "",
        "host_version": state.get("host_version") or "",
    }
    app_data = os.getenv("ANTIGRAVITY_APP_DATA_DIR")
    if not exists and app_data and _id(source_cid, cid=True):
        tx = os.path.join(
            app_data,
            "brain",
            source_cid,
            ".system_generated",
            "logs",
            "transcript.jsonl",
        )
        try:
            # Use complete lines from a bounded tail. If none is usable the fallback is reported.
            with open(tx, "rb") as f:
                eof = os.fstat(f.fileno()).st_size
                start = max(0, eof - 262144)
                f.seek(start)
                rows = f.read(eof - start).split(b"\n")[:-1]
                if start:
                    rows = rows[1:]
            for line in reversed(rows):
                try:
                    obj = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
                    info["model"] = _id(obj.get("model"))
                    counts = [obj.get(k) for k in ("input_tokens", "cache_read_tokens")]
                    if all(type(n) is int and n >= 0 for n in counts):
                        info["ctx"] = sum(counts)
                    break
        except OSError:
            pass
    if info["model"].lower() == "auto":
        info["model"] = ""
    return info


def _mark_source_handed_off(
    source_cid, base_title, existing_conv=None, *, ls_address=None, csrf_token=None
):
    rpc = {"ls_address": ls_address, "csrf_token": csrf_token}
    try:
        conv = existing_conv or _get_conversation(source_cid, rpc)
        tag = conv.get("etag")
        ann = conv.get("annotations")
        if (
            not isinstance(tag, str)
            or not re.fullmatch(r'"[!#-~]{0,200}"', tag)
            or not isinstance(ann, dict)
            or not isinstance(ann.get("tags", []), list)
        ):
            return False
        title = ann.get("title", "")
        tags = ann.get("tags", [])
        if not isinstance(title, str) or not title or title != _safe_title(title):
            return False
        if any(not isinstance(t, str) or _safe_title(t) != t for t in tags):
            return False
        if HANDED_OFF_SUFFIX in title and HANDED_OFF_TAG in tags:
            return True
        change = {
            "title": title
            if HANDED_OFF_SUFFIX in title
            else f"{title} {HANDED_OFF_SUFFIX}",
            "tags": tags if HANDED_OFF_TAG in tags else tags + [HANDED_OFF_TAG],
        }
        call_conversation_service(
            "UpdateConversation",
            {"conversationId": source_cid, "annotations": change},
            if_match=tag,
            **rpc,
        )
        return True
    except (OSError, ValueError, ConversationServiceError):
        return False


def _receipt(record, action, *, extra=None):
    title = _safe_title(record.get("spawned_title")) or "续会话"
    cid = _id(record.get("spawned_cid"), cid=True)
    rev = record.get("anchor_rev")
    # Markdown structure is owned by the plugin, including when a title has punctuation.
    caption = re.sub(r"([\\\[\]()\x60*_])", r"\\\1", title)
    link = f"[进入「{caption}」](conversation://{cid})" if cid else ""
    labels = {
        "target_active": "目标已启动",
        "refreshed": "已更新待接收版本",
        "created": "已建立交接",
        "recovered": "已恢复交接",
        "existing": "已有交接",
    }
    result = {
        k: record[k]
        for k in (
            "workspace_id",
            "lineage_id",
            "task",
            "seq",
            "mode",
            "digest",
            "operation_id",
            "anchor_path",
            "snapshot_path",
            "chars",
            "redactions",
            "truncated",
            "trimmed_sections",
            "trimmed_header_fields",
            "requested_model",
            "model",
            "model_fallback_used",
            "source_marked",
        )
        if k in record
    }
    result.update(
        ok=True,
        action=action,
        reused=action == "refreshed",
        conversation_id=cid,
        title=title,
        revision=rev,
        link_markdown=link,
        relay_bar=f"{labels.get(action, '已保存交接')} · rev {rev} · {link}",
    )
    if extra:
        result.update(extra)
    return result


def _failure(code, record=None, **other):
    result = {
        "ok": False,
        "error_code": code,
        "anchor_saved": bool(record and record.get("digest")),
    }
    if record:
        for key in (
            "operation_id",
            "lineage_id",
            "task",
            "digest",
            "anchor_path",
            "spawned_cid",
        ):
            if key in record:
                result[key] = record[key]
        result["revision"] = record.get("anchor_rev")
    result.update(other)
    return result


def _checkpoint(
    ws, content, task, expected, source, verified_at, root, now, operation_id=""
):
    write = anchor.write_anchor(
        ws["workspace_path"],
        content,
        task=task,
        expected_revision=expected,
        source_cid=source,
        verified_at=verified_at,
        root=root,
        now_epoch=now,
        operation_id=operation_id,
    )
    write.pop("sanitized_body", None)
    return write


def _commit_draft(ws, record, content, verified_at, root, now):
    """Retry a HEAD commit only if its authenticated, managed Operation ID matches our durable intent."""
    expected = record["base_revision"]
    current = anchor.current_revision(ws["workspace_path"], record["task"], root=root)
    if current == expected + 1:
        ref = anchor.reference_for_current(
            ws["workspace_path"], record["task"], current, root=root
        )
        if ref.get("ok"):
            snap = anchor.read_reference(ref["digest"], root=root)
            if (
                snap.get("ok")
                and anchor.parse_anchor_metadata(snap["body"]).get("operation_id")
                == record["draft_op"]
            ):
                return dict(
                    ref,
                    anchor_path=anchor.anchor_path_for(ws, record["task"], root=root),
                    **anchor.recovered_write_stats(content, snap["body"]),
                )
    return _checkpoint(
        ws,
        content,
        record["task"],
        expected,
        record["source_cid"],
        verified_at,
        root,
        now,
        record["draft_op"],
    )


def _save_fields(record, write):
    record.update(
        {
            k: write[k]
            for k in (
                "digest",
                "task",
                "anchor_path",
                "snapshot_path",
                "chars",
                "redactions",
                "truncated",
                "trimmed_sections",
                "trimmed_header_fields",
            )
        }
    )
    record["anchor_rev"] = write["revision"]


def _attach(record, root):
    cid = record["spawned_cid"]
    with delivery.binding_lock(cid, root):
        binding = anchor.load_binding(cid, root=root)
        if binding and binding.get("operation_id") != record["operation_id"]:
            return _failure("BINDING_CONFLICT", record)
        if not binding:
            # 根會話沒有 incoming binding，但若已有 outgoing relay 代表它已是祖先節點，拒綁以防止形成環路。
            if anchor.load_relay_record(cid, root=root):
                return _failure("BINDING_CONFLICT", record)
            fields = (
                "operation_id",
                "workspace_id",
                "workspace_path",
                "project_id",
                "lineage_id",
                "task",
                "seq",
                "base_title",
                "anchor_rev",
                "digest",
                "anchor_path",
                "created_at",
            )
            binding = {k: record[k] for k in fields}
            in_prompt = record["mode"] == "continue"
            binding.update(
                parent_cid=record["source_cid"],
                inlined_in_prompt=in_prompt,
                consumed_at=None,
                delivery_state="offered" if in_prompt else "pending",
                # A prepared note can outlive a service outage. Start the retry
                # interval only once the submitted prompt has a confirmed target.
                last_offered_at=time.time() if in_prompt else None,
                offer_count=1 if in_prompt else 0,
            )
            if in_prompt:
                binding["delivered_digest"] = record["digest"]
            anchor.write_binding(cid, binding, root=root)
    anchor.write_relay_record(
        record["source_cid"], dict(record, phase="bound"), root=root
    )
    _journal(record, root, "bound")
    return _receipt(record, "created")


def _finish_refresh(record, root):
    with delivery.binding_lock(record["spawned_cid"], root):
        return _finish_refresh_locked(record, root)


def _finish_refresh_locked(record, root):
    cid = record["spawned_cid"]
    binding = anchor.load_binding(cid, root=root)
    if not binding:
        return _failure("BINDING_MISSING", record)
    if (
        binding.get("operation_id") != record.get("operation_id")
        or binding.get("workspace_id") != record["workspace_id"]
        or binding.get("task") != record["task"]
    ):
        return _failure("TARGET_MISMATCH", record)
    if binding.get("digest") != record["digest"]:
        if delivery.binding_is_active(binding):
            old = dict(
                record,
                anchor_rev=binding.get("anchor_rev"),
                digest=binding.get("digest"),
            )
            old["followup_digest"] = record["digest"]
            old["refresh_action"] = "target_active"
            _journal(old, root, "bound")
            return _receipt(
                old, "target_active", extra={"followup_digest": record["digest"]}
            )
        if binding.get("digest") != record.get("previous_digest"):
            return _failure("BINDING_CONFLICT", record)
        binding.update({k: record[k] for k in ("anchor_rev", "digest", "anchor_path")})
        anchor.write_binding(cid, binding, root=root)
    anchor.write_relay_record(
        record["source_cid"], dict(record, phase="bound"), root=root
    )
    _journal(record, root, "bound")
    return _receipt(record, "refreshed")


def _reconcile(record, rpc, explicit_target=None):
    """Find positive evidence of the previously accepted operation. Absence never authorizes a new POST."""
    label = "op:" + record["operation_id"]

    def matches(conv):
        if not _valid_target(conv, record, require_project=True):
            return False
        annotations, metadata = (
            conv.get("annotations") or {},
            conv.get("metadata") or {},
        )
        return any(
            isinstance(seq, list) and label in seq
            for seq in (annotations.get("tags"), metadata.get("tags"), conv.get("tags"))
        )

    try:
        if explicit_target:
            conv = _get_conversation(explicit_target, rpc)
            return conv if matches(conv) else None
        resp = call_conversation_service(
            "ListConversations", {"projectId": record["project_id"]}, **rpc
        )
        rows = resp.get("conversations")
        if not isinstance(rows, list):
            return None
        found = [c for c in rows if matches(c)]
        if len(found) == 1:
            return found[0]
    except ConversationServiceError:
        pass
    return None


def _remote_idle(conv, record):
    if (conv.get("annotations") or {}).get("archived"):
        return "TARGET_ARCHIVED"
    state = conv.get("state") or {}
    if state.get("runState") != "RUN_STATE_IDLE" or state.get("summary"):
        return "target_active"
    old, new = record.get("spawned_update_time"), _update_stamp(conv)
    return "waiting" if old and new == old else "target_active"


def _active_followup(outgoing, ws, markdown, source, verified_at, expected, root, now):
    rev = outgoing.get("anchor_rev")
    if expected is not None and expected != rev:
        return _failure(
            "REVISION_CONFLICT", outgoing, conflict=True, current_revision=rev
        )
    task = "follow-" + _hash(source, outgoing["spawned_cid"], markdown)[:24]
    version = anchor.current_revision(ws["workspace_path"], task, root=root)
    if version:
        draft = anchor.reference_for_current(
            ws["workspace_path"], task, version, root=root
        )
    else:
        draft = _checkpoint(ws, markdown, task, 0, source, verified_at, root, now)
    if not draft.get("ok"):
        return draft
    return _receipt(
        outgoing,
        "target_active",
        extra={
            "followup_digest": draft["digest"],
            "followup_task": task,
            "delivered_revision": rev,
        },
    )


def _record_active_followup(outgoing, intent, result, root):
    if result.get("ok"):
        saved = dict(
            outgoing,
            refresh_intent=intent,
            refresh_action="target_active",
            followup_digest=result["followup_digest"],
        )
        if result.get("followup_task"):
            saved["followup_task"] = result["followup_task"]
        if result.get("delivered_revision") is not None:
            saved["delivered_revision"] = result["delivered_revision"]
        _journal(saved, root, "bound")
    return result


def _refresh(
    outgoing,
    ws,
    markdown,
    expected,
    rpc,
    root,
    now,
    verified_at,
    snap,
    intent,
    recovering=None,
):
    source, cid = outgoing["source_cid"], outgoing["spawned_cid"]
    binding = anchor.load_binding(cid, root=root)
    if not binding or not binding.get("digest"):
        return _failure("BINDING_MISSING", outgoing)
    if recovering is None and (delivery.binding_is_active(binding)):
        return _record_active_followup(
            outgoing,
            intent,
            _active_followup(
                outgoing, ws, markdown, source, verified_at, expected, root, now
            ),
            root,
        )
    if recovering:
        return _complete_refresh_draft(recovering, ws, markdown, verified_at, root, now)
    try:
        target = _get_conversation(cid, rpc)
        if not _valid_target(target, outgoing, require_project=True):
            return _failure("TARGET_MISMATCH", outgoing)
        state = _remote_idle(target, outgoing)
    except ConversationServiceError as error:
        return _failure(
            "TARGET_DELETED" if error.code == "NOT_FOUND" else error.code, outgoing
        )
    if state == "target_active":
        return _record_active_followup(
            outgoing,
            intent,
            _active_followup(
                outgoing, ws, markdown, source, verified_at, expected, root, now
            ),
            root,
        )
    if state != "waiting":
        return _failure(state, outgoing)
    rec = dict(
        outgoing,
        previous_digest=binding["digest"],
        refresh_action="refreshed",
        handoff_offset=snap["offset"],
        handoff_step=snap["step"],
        handoff_ctx=snap["ctx"],
        refresh_intent=intent,
        base_revision=expected if expected is not None else outgoing["anchor_rev"],
        draft_op=_hash("refresh", outgoing["operation_id"], intent, binding["digest"]),
    )
    _journal(rec, root, "writing_refresh")
    return _complete_refresh_draft(rec, ws, markdown, verified_at, root, now)


def _complete_refresh_draft(rec, ws, markdown, verified_at, root, now):
    with delivery.binding_lock(rec["spawned_cid"], root):
        binding = anchor.load_binding(rec["spawned_cid"], root=root)
        if not binding or binding.get("operation_id") != rec.get("operation_id"):
            return _failure("BINDING_MISSING", rec)
        if delivery.binding_is_active(binding):
            original = anchor.load_relay_record(rec["source_cid"], root=root)
            if not original:
                return _failure("BINDING_MISSING", rec)
            result = _active_followup(
                original,
                ws,
                markdown,
                rec["source_cid"],
                verified_at,
                rec["base_revision"],
                root,
                now,
            )
            return _record_active_followup(
                original, rec["refresh_intent"], result, root
            )
        update = _commit_draft(ws, rec, markdown, verified_at, root, now)
        if not update.get("ok"):
            original = anchor.load_relay_record(rec["source_cid"], root=root)
            if original:
                _journal(original, root, "bound")
            return update
        _save_fields(rec, update)
        _journal(rec, root, "refreshing")
        return _finish_refresh_locked(rec, root)


def _dispatch(record, rpc, root, message, pol):
    body = {
        "title": record["spawned_title"],
        "model": record["requested_model"],
        "projectId": record["project_id"],
        "tags": [
            RELAY_TAG,
            "lineage:" + record["lineage_id"],
            "op:" + record["operation_id"],
        ],
    }
    if record["mode"] == "continue":
        reference = delivery.reference_text(record["digest"], record["workspace_path"])
        body["prompt"] = [
            {
                "text": relay_core.render_prompt(
                    message, reference, pol["anchor_inject_max_chars"]
                )
            }
        ]
    # Durable intent before the only potentially side-effecting RPC.
    _journal(record, root, "dispatching")
    try:
        try:
            response = call_conversation_service("CreateConversation", body, **rpc)
        except ConversationServiceError as error:
            fallback = pol["default_relay_model_fallback"]
            if error.code != "INVALID_MODEL" or fallback == body["model"]:
                raise
            body["model"] = fallback
            record.update(model=fallback, model_fallback_used=True)
            _journal(record, root, "dispatching")
            response = call_conversation_service("CreateConversation", body, **rpc)
    except ConversationServiceError as error:
        definite = error.code in {
            "NOT_CONFIGURED",
            "INVALID_ADDRESS",
            "NON_LOOPBACK_REFUSED",
            "AUTH_REQUIRED",
            "FORBIDDEN",
            "SERVICE_OFFLINE",
            "SANDBOX_BLOCKED",
            "INVALID_MODEL",
        } or error.http_status in {400, 404, 405, 413, 415, 422}
        if definite:
            _journal(record, root, "prepared")
        return _failure(error.code if definite else "CREATE_UNKNOWN", record)
    conv = response.get("conversation", response) if isinstance(response, dict) else {}
    if not _valid_target(conv, record, require_project=False):
        return _failure("CREATE_UNKNOWN", record)
    record["spawned_cid"] = conv["id"]
    record["spawned_update_time"] = _update_stamp(conv)
    _journal(record, root, "created")
    return _attach(record, root)


def _local_only(ws, markdown, task, expected, source, verified_at, root, now):
    key = task or "saved-" + _hash(ws["workspace_id"], markdown)[:24]
    if not task and anchor.current_revision(ws["workspace_path"], key, root=root):
        ref = anchor.reference_for_current(ws["workspace_path"], key, root=root)
        if ref.get("ok"):
            return ref
    return _checkpoint(ws, markdown, key, expected, source, verified_at, root, now)


@dataclass(frozen=True)
class RelayContext:
    plan: relay_core.ValidatedRelayPlan
    workspace: dict
    snapshot: dict
    policy: dict
    rpc: dict
    root: str
    now: int
    project: str
    model: str

    @property
    def request(self):
        return self.plan.request


def _request_workspace(path):
    ws = anchor.workspace_identity(path)
    if not ws or not os.path.isdir(ws["workspace_path"]):
        raise relay_core.InvalidRequest("WORKSPACE_REQUIRED")
    if anchor.redact_secrets(ws["workspace_path"])[0] != ws[
        "workspace_path"
    ] or re.search(r"[\x00-\x1f]", ws["workspace_path"]):
        raise relay_core.InvalidRequest("INVALID_WORKSPACE")
    return ws


def _budgeted_plan(request, workspace, instruction, hard_limit):
    # The install location and resolved workspace determine the exact quoted command length.
    reference = (
        delivery.reference_text("0" * 64, workspace["workspace_path"])
        if request.mode == "continue" else ""
    )
    relay_core.validate_instruction(request, instruction, reference, hard_limit)
    settings = policy.load_policy()
    budget = settings["anchor_inject_max_chars"]  # This cap is global across model profiles.
    if budget < hard_limit:
        relay_core.validate_instruction(request, instruction, reference, budget)
    return relay_core.make_plan(request, workspace["workspace_id"], instruction, budget), settings


def _request_context(request, project_id, ls_address, csrf_token, root, now_epoch):
    """Reject malformed input before storage and resolve a complete plan before reading session state."""
    relay_core.validate_structure(request)
    sanitized = anchor.redact_secrets(request.continue_prompt)[0].strip()
    hard_limit = policy.SETTINGS["anchor_inject_max_chars"].cap
    relay_core.validate_instruction(
        request, sanitized, "0" * 64, hard_limit,
        suspicious=anchor.has_suspicious_framing(sanitized),
    )
    source = request.source_cid or os.getenv("ANTIGRAVITY_CONVERSATION_ID", "")
    if source and _id(source, cid=True) != source:
        raise relay_core.InvalidRequest("INVALID_ARGUMENT")
    if (
        request.recover_target
        and _id(request.recover_target, cid=True) != request.recover_target
    ):
        raise relay_core.InvalidRequest("INVALID_ARGUMENT")
    if request.model and not _id(request.model):
        raise relay_core.InvalidRequest("INVALID_MODEL")
    if request.verified_at and (
        len(request.verified_at) > 64
        or anchor.parse_iso_ts(request.verified_at) is None
    ):
        raise relay_core.InvalidRequest("INVALID_ARGUMENT")
    project = (
        project_id
        if project_id is not None
        else os.getenv("ANTIGRAVITY_PROJECT_ID", "")
    )
    if project and not _id(project):
        raise relay_core.InvalidRequest("INVALID_PROJECT")
    model = _id(request.model)
    request = replace(
        request, model="" if model.lower() == "auto" else model, source_cid=source
    )
    ws = _request_workspace(request.workspace_path)
    plan, settings = _budgeted_plan(request, ws, sanitized, hard_limit)
    snapshot = _read_session_snapshot(source)
    pol = policy.effective_policy(
        settings,
        request.model or snapshot["model"],
        snapshot["tier"],
        snapshot["host_version"],
    )
    if pol.get("store_access_denied"):
        raise relay_core.InvalidRequest(
            "SANDBOX_BLOCKED",
            safe_mode=True,
            policy_diagnostics=pol["policy_diagnostics"],
            hint=registry.ERRORS["SANDBOX_BLOCKED"],
        )
    if request.automatic and (
        not pol["auto_relay"]
        or (request.mode == "continue" and not pol["auto_continue"])
    ):
        if pol.get("safe_mode"):
            raise relay_core.InvalidRequest(
                "AUTOMATION_DISABLED",
                safe_mode=True,
                policy_diagnostics=pol["policy_diagnostics"],
            )
        raise relay_core.InvalidRequest("AUTOMATION_DISABLED")
    if snapshot["workspace_id"] and snapshot["workspace_id"] != ws["workspace_id"]:
        raise relay_core.InvalidRequest("TARGET_MISMATCH")
    return RelayContext(
        plan,
        ws,
        snapshot,
        pol,
        dict(ls_address=ls_address, csrf_token=csrf_token),
        os.path.abspath(root or anchor.anchor_root_dir()),
        int(time.time() if now_epoch is None else now_epoch),
        project,
        request.model or snapshot["model"] or pol["default_relay_model_fallback"],
    )


def _record_owner(record, ws):
    if not record:
        return True
    if "workspace_id" in record or "workspace_key" in record:
        if not relay_core.workspace_matches(record, ws["workspace_id"]):
            return False
    elif not record.get("workspace_path"):
        return False
    return (
        "workspace_path" not in record
        or anchor.normalize_workspace_path(record["workspace_path"])
        == ws["workspace_path"]
    )


def _resume_create(record, rpc, root, target=""):
    if record["phase"] == "dispatching":
        conv = _reconcile(record, rpc, target or None)
        if conv is None:
            return _failure("CREATE_UNKNOWN", record)
        record.update(spawned_cid=conv["id"], spawned_update_time=_update_stamp(conv))
        _journal(record, root, "created")
    elif target and target != record.get("spawned_cid"):
        return _failure("TARGET_MISMATCH", record)
    result = _attach(record, root)
    if result.get("ok"):
        result["action"] = "recovered"
    return result


def _resume_pending(ctx, old):
    if not old:
        return None
    req = ctx.request
    action = relay_core.pending_action(
        old["phase"],
        same_intent=old.get("intent") == ctx.plan.intent,
        same_refresh=old.get("refresh_intent") == ctx.plan.intent,
        force_new=req.force_new,
    )
    if action == "proceed":
        return None
    if action == "abandon_draft":
        _journal(old, ctx.root, "abandoned")
        return None
    if action == "recover_create":
        return _resume_create(old, ctx.rpc, ctx.root, req.recover_target)
    if action == "writing_refresh":
        return _complete_refresh_draft(
            old, ctx.workspace, req.anchor_markdown, req.verified_at, ctx.root, ctx.now
        )
    if action == "refreshing":
        return _finish_refresh(old, ctx.root)
    return _failure(action, old)


def _choose_base(ctx, incoming, outgoing, lineage):
    req = ctx.request
    origin = incoming or outgoing or {}
    key = anchor.task_key(req.task or origin.get("task") or lineage)
    base = req.expected_revision
    if base is None:
        previous = next(
            (r for r in (outgoing, incoming) if r and r.get("task") == key), {}
        )
        base = previous.get("anchor_rev", 0)
    # Advancing another worker's head is unsafe. Fork from the recorded snapshot only on an
    # implicit successor or an explicitly requested fresh branch, never on an explicit CAS.
    inherited = bool(incoming and not outgoing and not req.task)
    can_fork = req.expected_revision is None and (inherited or req.force_new)
    if type(base) is not int or base < 0:
        raise relay_core.InvalidRequest("BASE_REVISION_REQUIRED")
    observed = anchor.current_revision(
        ctx.workspace["workspace_path"], key, root=ctx.root
    )
    if relay_core.branch_decision(base, observed, allow_fork=can_fork) == "fork":
        key = _branch_key(ctx, incoming, outgoing)
        base = 0
    return key, base, can_fork


def _branch_key(ctx, incoming, outgoing):
    parent = outgoing or incoming or {}
    return (
        "branch-"
        + _hash(ctx.request.source_cid, parent.get("digest"), ctx.plan.intent)[:24]
    )


def _start_draft(ctx, incoming, outgoing):
    req = ctx.request
    lineage = (incoming or outgoing or {}).get("lineage_id") or "ln-" + _hash(
        req.source_cid
    )[:16]
    task, base, can_fork = _choose_base(ctx, incoming, outgoing, lineage)
    seq = max(int((r or {}).get("seq") or 1) for r in (incoming, outgoing)) + 1
    op = _hash("create", ctx.plan.intent, seq, base)
    record = dict(
        intent=ctx.plan.intent,
        operation_id=op,
        draft_op=op,
        base_revision=base,
        source_cid=req.source_cid,
        workspace_path=ctx.workspace["workspace_path"],
        workspace_id=ctx.workspace["workspace_id"],
        can_fork=can_fork,
        task=task,
        lineage_id=lineage,
        seq=seq,
        mode=req.mode,
        requested_model=ctx.model,
        model=ctx.model,
        model_fallback_used=False,
        created_at=ctx.now,
        automatic=req.automatic,
        requested_project=ctx.project,
        title_hint=_safe_title(req.title),
        instruction_sha256=relay_core.content_digest(ctx.plan.instruction.encode())
        if req.mode == "continue"
        else "",
        source_marked=False,
        handoff_step=ctx.snapshot["step"],
        handoff_offset=ctx.snapshot["offset"],
        handoff_ctx=ctx.snapshot["ctx"],
    )
    _journal(record, ctx.root, "writing")
    return record


def _publish_draft(ctx, record, incoming, outgoing):
    req = ctx.request

    def commit():
        return _commit_draft(
            ctx.workspace,
            record,
            req.anchor_markdown,
            req.verified_at,
            ctx.root,
            ctx.now,
        )

    write = commit()
    if (
        write.get("conflict")
        and relay_core.branch_decision(
            record["base_revision"],
            write.get("current_revision"),
            allow_fork=record.get("can_fork")
            and not record["task"].startswith("branch-"),
        )
        == "fork"
    ):
        record.update(
            task=_branch_key(ctx, incoming, outgoing), base_revision=0, can_fork=False
        )
        _journal(record, ctx.root, "writing")
        write = commit()
    if not write.get("ok"):
        _journal(record, ctx.root, "conflict")
        return write
    _save_fields(record, write)
    _journal(record, ctx.root, "prepared")
    return None


def _check_host_workspace(ctx, record, conv, incoming, outgoing):
    project = _project(conv)
    if not project or (ctx.project and ctx.project != project):
        return _failure(
            "PROJECT_MISMATCH" if project else "PROJECT_REQUIRED",
            record,
            action="saved_local",
        )
    if record.get("project_id") and record["project_id"] != project:
        return _failure("PROJECT_MISMATCH", record)
    meta = conv.get("metadata") or {}
    paths = meta.get("workspacePaths", conv.get("workspacePaths"))
    if paths is not None and not isinstance(paths, list):
        return _failure("WORKSPACE_UNCONFIRMED", record, action="saved_local")
    if paths and ctx.workspace["workspace_path"] not in [
        anchor.normalize_workspace_path(p) for p in paths if isinstance(p, str)
    ]:
        return _failure("TARGET_MISMATCH", record)
    if ctx.request.automatic and not (
        paths
        or ctx.snapshot["workspace_id"] == ctx.workspace["workspace_id"]
        or incoming
        or outgoing
    ):
        return _failure("WORKSPACE_UNCONFIRMED", record, action="saved_local")
    record["project_id"] = project
    return None


def _send_prepared(ctx, record, incoming, outgoing):
    try:
        conv = _get_conversation(ctx.request.source_cid, ctx.rpc)
    except ConversationServiceError as error:
        return _failure(error.code, record)
    failure = _check_host_workspace(ctx, record, conv, incoming, outgoing)
    if failure:
        return failure
    source_title = (conv.get("annotations") or {}).get("title")
    record["base_title"] = clean_base_title(
        ctx.request.title
        or (incoming or outgoing or {}).get("base_title")
        or source_title,
        ctx.workspace["display_name"],
    )
    record["spawned_title"] = format_relay_title(record["base_title"], record["seq"])
    result = _dispatch(record, ctx.rpc, ctx.root, ctx.plan.instruction, ctx.policy)
    if result.get("ok"):
        marked = _mark_source_handed_off(
            ctx.request.source_cid, record["base_title"], conv, **ctx.rpc
        )
        result["source_marked"] = record["source_marked"] = marked
        if marked:
            _journal(record, ctx.root, "bound")
    return result


def _existing_receipt(ctx, old):
    intent = ctx.plan.intent
    record = relay_outbox.completed(ctx.root, intent)
    if not record:
        return None
    if record.get("source_cid") != ctx.request.source_cid or not _record_owner(
        record, ctx.workspace
    ):
        return _failure("TARGET_MISMATCH")
    if not old or (old.get("refresh_intent") or old.get("intent")) != intent:
        extra = {"historical_receipt": True}
        for field in ("followup_digest", "followup_task", "delivered_revision"):
            if record.get(field) is not None:
                extra[field] = record[field]
        return _receipt(record, "existing", extra=extra)
    if old.get("phase") != "bound":
        return None
    if ctx.request.refresh:
        extra = {
            field: old[field]
            for field in ("followup_digest", "followup_task", "delivered_revision")
            if old.get(field) is not None
        }
        return _receipt(old, old.get("refresh_action", "refreshed"), extra=extra)
    return _receipt(old, "existing")


def _run_source(ctx):
    req = ctx.request
    old = relay_outbox.load(req.source_cid, ctx.root)
    incoming = anchor.load_binding(req.source_cid, root=ctx.root)
    outgoing = anchor.load_relay_record(req.source_cid, root=ctx.root)
    if any(not _record_owner(r, ctx.workspace) for r in (old, incoming, outgoing)):
        return _failure("TARGET_MISMATCH")
    if (
        outgoing
        and req.task
        and anchor.task_key(req.task) != outgoing.get("task")
        and not req.force_new
    ):
        return _failure("TARGET_MISMATCH", outgoing)
    if not relay_outbox.key_matches(
        ctx.root, req.source_cid, req.operation_id, ctx.plan.intent
    ):
        return _failure("OPERATION_KEY_CONFLICT")
    existing = _existing_receipt(ctx, old)
    if existing is not None:
        return existing
    pending = _resume_pending(ctx, old)
    if pending is not None:
        return pending
    if req.recover_target:
        return _failure("NO_PENDING_CREATE", old)
    if req.refresh and not outgoing:
        return _failure("NO_RELAY")
    relay_outbox.reserve_key(
        ctx.root, req.source_cid, req.operation_id, ctx.plan.intent
    )
    resume = bool(
        old
        and old.get("intent") == ctx.plan.intent
        and old["phase"] in ("writing", "prepared")
    )
    if outgoing and (req.refresh or not req.force_new) and not resume:
        return _refresh(
            outgoing,
            ctx.workspace,
            req.anchor_markdown,
            req.expected_revision,
            ctx.rpc,
            ctx.root,
            ctx.now,
            req.verified_at,
            ctx.snapshot,
            ctx.plan.intent,
        )
    record = old if resume else _start_draft(ctx, incoming, outgoing)
    if record["phase"] == "writing":
        failed = _publish_draft(ctx, record, incoming, outgoing)
        if failed:
            return failed
    return _send_prepared(ctx, record, incoming, outgoing)


def _execute_plan(ctx):
    req = ctx.request
    if req.dry_run:
        return dict(
            ok=True,
            action="dry_run",
            anchor_saved=False,
            mode=req.mode,
            model=ctx.model,
            workspace_id=ctx.workspace["workspace_id"],
            would_send_prompt=req.mode == "continue",
        )
    with anchor.maintenance(ctx.root):
        if req.source_cid:
            with relay_outbox.source_lock(
                req.source_cid, ctx.root, ctx.policy["lock_timeout_sec"]
            ):
                return _run_source(ctx)
        if req.refresh:
            return _failure("NO_RELAY")
        result = _local_only(
            ctx.workspace,
            req.anchor_markdown,
            req.task,
            req.expected_revision,
            "",
            req.verified_at,
            ctx.root,
            ctx.now,
        )
        if result.get("ok"):
            result.update(
                ok=False,
                error_code="SOURCE_ID_REQUIRED",
                action="saved_local",
                anchor_saved=True,
                would_send_prompt=req.mode == "continue",
                model=ctx.model,
            )
            result.pop("body", None)
        return result


def execute_relay(
    *,
    workspace_path,
    anchor_markdown,
    mode="idle",
    title="",
    continue_prompt="",
    model="",
    task="",
    refresh=False,
    force_new=False,
    expected_revision=None,
    verified_at="",
    source_cid="",
    project_id=None,
    ls_address=None,
    csrf_token=None,
    dry_run=False,
    root=None,
    now_epoch=None,
    automatic=False,
    operation_id="",
    recover_target="",
):
    unsupported = policy.platform_diagnostic()
    if unsupported:
        return unsupported
    request = relay_core.RelayRequest(
        workspace_path,
        anchor_markdown,
        mode=mode,
        title=title,
        continue_prompt=continue_prompt,
        model=model,
        task=task,
        refresh=refresh,
        force_new=force_new,
        expected_revision=expected_revision,
        verified_at=verified_at,
        source_cid=source_cid,
        operation_id=operation_id,
        recover_target=recover_target,
        automatic=automatic,
        dry_run=dry_run,
    )
    try:
        ctx = _request_context(
            request, project_id, ls_address, csrf_token, root, now_epoch
        )
        return _execute_plan(ctx)
    except relay_core.InvalidRequest as exc:
        return _failure(exc.code, **exc.details)
    except TimeoutError:
        return _failure("STORE_BUSY")
    except OSError as exc:
        if private_store.is_permission_denied(exc):
            return _failure("SANDBOX_BLOCKED", hint=registry.ERRORS["SANDBOX_BLOCKED"])
        return _failure("STORE_UNAVAILABLE")
    except (ValueError, TypeError, KeyError, RecursionError):
        return _failure("INVALID_INPUT_OR_RECORD")


def _active_operation_id(record):
    if record.get("phase") in ("writing_refresh", "refreshing"):
        return record.get("draft_op") or record["operation_id"]
    return record["operation_id"]


def _operation_detail(record, ws, source):
    if not record:
        return None
    phase = record["phase"]
    operation_id = _active_operation_id(record)
    options = [
        "--workspace",
        ws["workspace_path"],
        "--source-cid",
        source,
        "--operation-id",
        operation_id,
    ]
    script = ["python3", os.path.join(_SOURCE, "handoff_session.py")]
    commands = {}
    if phase in (
        "prepared",
        "dispatching",
        "created",
        "refreshing",
        "bound",
        "writing",
    ):
        command = script + ["recover"] + options
        if phase == "prepared" and record.get("mode") == "continue":
            command += ["--continue-prompt-file", "instruction.txt"]
        format_cmd = subprocess.list2cmdline if os.name == "nt" else shlex.join
        commands["recover"] = format_cmd(command)
    if relay_core.may_abandon(phase):
        format_cmd = subprocess.list2cmdline if os.name == "nt" else shlex.join
        commands["abandon_draft"] = format_cmd(script + ["abandon-draft"] + options)
    return {
        "phase": phase,
        "operation_id": operation_id,
        "workspace_key": ws["workspace_id"],
        "revision": record.get("anchor_rev"),
        "digest": record.get("digest"),
        "dispatch_uncertain": phase == "dispatching",
        "commands": commands,
    }


def _recover_prepared(record, ws, root, rpc, instruction):
    snap = _read_session_snapshot(record["source_cid"])
    pol = policy.effective_policy(
        policy.load_policy(),
        record["requested_model"],
        snap["tier"],
        snap["host_version"],
    )
    if pol.get("store_access_denied"):
        return _failure(
            "SANDBOX_BLOCKED",
            record,
            safe_mode=True,
            policy_diagnostics=pol["policy_diagnostics"],
            hint=registry.ERRORS["SANDBOX_BLOCKED"],
        )
    if record.get("automatic") and (
        not pol["auto_relay"]
        or (record["mode"] == "continue" and not pol["auto_continue"])
    ):
        if pol.get("safe_mode"):
            return _failure(
                "AUTOMATION_DISABLED",
                record,
                safe_mode=True,
                policy_diagnostics=pol["policy_diagnostics"],
            )
        return _failure("AUTOMATION_DISABLED", record)
    clean = anchor.redact_secrets(instruction)[0].strip()
    if record["mode"] == "continue":
        if not record.get("instruction_sha256") or not clean:
            return _failure(
                "CONTINUATION_INPUT_REQUIRED",
                record,
                hint="Supply --continue-prompt-file; legacy operations require the original relay command.",
            )
        if (
            anchor.has_suspicious_framing(clean)
            or relay_core.content_digest(clean.encode()) != record["instruction_sha256"]
        ):
            return _failure("OPERATION_MISMATCH", record)
        ref = delivery.reference_text(record["digest"], ws["workspace_path"])
        relay_core.render_prompt(clean, ref, pol["anchor_inject_max_chars"])
    saved = anchor.read_reference(record["digest"], root=root)
    if (
        not saved.get("ok")
        or saved.get("task") != record["task"]
        or saved.get("workspace_id") != ws["workspace_id"]
        or saved.get("revision") != record.get("anchor_rev")
    ):
        return _failure("TARGET_MISMATCH", record)
    req = relay_core.RelayRequest(
        ws["workspace_path"],
        "",
        mode=record["mode"],
        title=record.get("title_hint", ""),
        automatic=bool(record.get("automatic")),
        source_cid=record["source_cid"],
    )
    plan = relay_core.ValidatedRelayPlan(
        req, record["intent"], clean, pol["anchor_inject_max_chars"]
    )
    project = record.get("requested_project") or os.getenv("ANTIGRAVITY_PROJECT_ID", "")
    ctx = RelayContext(
        plan,
        ws,
        snap,
        pol,
        rpc,
        root,
        int(time.time()),
        project,
        record["requested_model"],
    )
    incoming = anchor.load_binding(req.source_cid, root=root)
    outgoing = anchor.load_relay_record(req.source_cid, root=root)
    if not all(_record_owner(r, ws) for r in (incoming, outgoing)):
        return _failure("TARGET_MISMATCH", record)
    return _send_prepared(ctx, record, incoming, outgoing)


def _recover_operation(record, ws, root, rpc, target, instruction):
    phase = record["phase"]
    if target and phase not in ("dispatching", "created", "bound"):
        return _failure("NO_PENDING_CREATE", record)
    if phase in ("dispatching", "created"):
        return _resume_create(record, rpc, root, target)
    if phase == "bound":
        if target and target != record.get("spawned_cid"):
            return _failure("TARGET_MISMATCH", record)
        return _receipt(record, "existing")
    if phase == "refreshing":
        return _finish_refresh(record, root)
    if phase == "writing":
        # The snapshot may already be durable if the process died after moving HEAD.
        rev = record.get("base_revision", -1) + 1
        ref = anchor.reference_for_current(
            ws["workspace_path"], record["task"], rev, root=root
        )
        if not ref.get("ok"):
            return _failure(
                "PENDING_DRAFT",
                record,
                hint="Retry the original relay or use abandon-draft.",
            )
        saved = anchor.read_reference(ref["digest"], root=root)
        if not saved.get("ok") or anchor.parse_anchor_metadata(saved["body"]).get(
            "operation_id"
        ) != record.get("draft_op"):
            return _failure(
                "PENDING_DRAFT",
                record,
                hint="Retry the original relay or use abandon-draft.",
            )
        record.update(
            digest=ref["digest"],
            anchor_rev=rev,
            anchor_path=anchor.anchor_path_for(ws, record["task"], root=root),
            snapshot_path=saved["snapshot_path"],
        )
        _journal(record, root, "prepared")
        phase = "prepared"
    if phase == "prepared":
        return _recover_prepared(record, ws, root, rpc, instruction)
    return _failure(
        "PENDING_REFRESH" if phase == "writing_refresh" else "NO_PENDING_CREATE",
        record,
        hint="Retry the original relay to supply the unpublished draft.",
    )


def manage_operation(
    action,
    workspace_path,
    source_cid="",
    operation_id="",
    target="",
    instruction="",
    *,
    root=None,
    ls_address=None,
    csrf_token=None,
):
    unsupported = policy.platform_diagnostic()
    if unsupported:
        return unsupported
    ws = anchor.workspace_identity(workspace_path)
    source = source_cid or os.getenv("ANTIGRAVITY_CONVERSATION_ID", "")
    if (
        not ws
        or not source
        or _id(source, cid=True) != source
        or (target and _id(target, cid=True) != target)
    ):
        return _failure("INVALID_ARGUMENT")
    if action not in ("recover", "abandon-draft") or (
        action == "abandon-draft" and not operation_id
    ):
        return _failure("INVALID_ARGUMENT")
    root = os.path.abspath(root or anchor.anchor_root_dir())
    try:
        # A missing record must not create a state root merely for a diagnostic.
        if not relay_outbox.load(source, root):
            return _failure(
                "NO_PENDING_DRAFT" if action == "abandon-draft" else "NO_PENDING_CREATE"
            )
        with anchor.maintenance(root), relay_outbox.source_lock(source, root):
            record = relay_outbox.load(source, root)
            if not record or not _record_owner(record, ws):
                return _failure("TARGET_MISMATCH")
            if operation_id and operation_id != _active_operation_id(record):
                return _failure("OPERATION_MISMATCH")
            if action == "abandon-draft":
                if record["phase"] == "abandoned":
                    return dict(
                        ok=True,
                        action="abandoned",
                        operation_id=operation_id,
                        retained_snapshot=record.get("digest"),
                        hint="The existing HEAD is preserved. Use --force-new for an independent successor.",
                    )
                if not relay_core.may_abandon(record["phase"]):
                    return _failure("DRAFT_NOT_ABANDONABLE", record)
                _journal(record, root, "abandoned")
                return dict(
                    ok=True,
                    action="abandoned",
                    operation_id=operation_id,
                    retained_snapshot=record.get("digest"),
                    hint="The existing HEAD is preserved. Use --force-new for an independent successor.",
                )
            return _recover_operation(
                record,
                ws,
                root,
                dict(ls_address=ls_address, csrf_token=csrf_token),
                target,
                instruction,
            )
    except relay_core.InvalidRequest as exc:
        return _failure(exc.code, **exc.details)
    except TimeoutError:
        return _failure("STORE_BUSY")
    except OSError as exc:
        if private_store.is_permission_denied(exc):
            return _failure("SANDBOX_BLOCKED", hint=registry.ERRORS["SANDBOX_BLOCKED"])
        return _failure("INVALID_INPUT_OR_RECORD")
    except (ValueError, KeyError, TypeError):
        return _failure("INVALID_INPUT_OR_RECORD")


def execute_status(workspace_path, source_cid="", detail=False):
    unsupported = policy.platform_diagnostic()
    if unsupported:
        return unsupported
    source = _id(source_cid or os.getenv("ANTIGRAVITY_CONVERSATION_ID"), cid=True)
    ws = anchor.workspace_identity(workspace_path)
    snap = _read_session_snapshot(source)
    pol = policy.effective_policy(
        policy.load_policy(), snap["model"], snap["tier"], snap["host_version"]
    )
    if pol.get("store_access_denied"):
        return _failure(
            "SANDBOX_BLOCKED",
            safe_mode=True,
            policy_diagnostics=pol["policy_diagnostics"],
            hint=registry.ERRORS["SANDBOX_BLOCKED"],
        )
    try:
        incoming = anchor.load_binding(source) if source else None
        outgoing = anchor.load_relay_record(source) if source else None
        op = relay_outbox.load(source, anchor.anchor_root_dir()) if source else None
    except OSError as exc:
        if private_store.is_permission_denied(exc):
            return _failure("SANDBOX_BLOCKED", hint=registry.ERRORS["SANDBOX_BLOCKED"])
        raise
    except (ValueError, KeyError, TypeError):
        # 與 execute_relay / manage_operation 一致：損毀或超長的 journal 必須 fail closed。
        return _failure("INVALID_INPUT_OR_RECORD")

    if (
        not ws
        or (snap["workspace_id"] and snap["workspace_id"] != ws["workspace_id"])
        or not all(_record_owner(r, ws) for r in (incoming, outgoing, op))
    ):
        return _failure("TARGET_MISMATCH")

    def view(record, keys):
        if not record:
            return None
        return {k: record.get(k) for k in keys}

    result = {
        "version": policy.VERSION,
        "workspace_id": ws["workspace_id"] if ws else None,
        "conversation_id_present": bool(source),
        "ctx": snap["ctx"],
        "checkpoints": snap["checkpoints"],
        "headroom_to_watermark": pol["t_max"] - snap["ctx"]
        if snap["ctx"] is not None
        else None,
        "detected_model": snap["model"] or None,
        "reasoning_tier": snap["tier"] or None,
        "host_version": snap["host_version"] or None,
        "thresholds": {
            k: pol[k]
            for k in (
                "t_max",
                "t_cliff",
                "max_ckpts",
                "auto_relay",
                "auto_continue",
                "enable_idle_ttl_alert",
                "enable_model_switch_alert",
                "session_start_load_default",
            )
        },
        "policy_issues": pol["policy_issues"],
        "policy_diagnostics": pol["policy_diagnostics"],
        "safe_mode": pol["safe_mode"],
        "incoming_lineage": view(
            incoming,
            ("lineage_id", "task", "seq", "anchor_rev", "digest", "delivery_state"),
        ),
        "outgoing_relay": view(
            outgoing, ("spawned_cid", "spawned_title", "mode", "anchor_rev", "digest")
        ),
        "operation": view(
            op, ("operation_id", "phase", "spawned_cid", "anchor_rev", "digest")
        ),
    }
    if detail:
        result["detail"] = _operation_detail(op, ws, source)
    return result


def _input(path, fallback, limit=1_048_576):
    if path:
        with open(path, "r", encoding="utf-8") as stream:
            text = stream.read(limit + 1)
    else:
        text = fallback() if callable(fallback) else fallback
    if len(text) > limit:
        raise ValueError("Input exceeds limit")
    return text


def main():
    cli = argparse.ArgumentParser(
        description="Save a versioned handoff and manage its delivery."
    )
    sub = cli.add_subparsers(dest="cmd", required=True)
    rel = sub.add_parser("relay")
    for name in (
        "workspace",
        "title",
        "continue-prompt",
        "continue-prompt-file",
        "anchor-file",
        "model",
        "task",
        "verified-at",
        "source-cid",
        "operation-id",
        "recover-target",
    ):
        rel.add_argument("--" + name, default="")
    rel.add_argument("--mode", choices=("idle", "continue"), default="idle")
    rel.add_argument("--expected-revision", type=int)
    for name in ("refresh", "force-new", "automatic", "dry-run"):
        rel.add_argument("--" + name, action="store_true")
    stat = sub.add_parser("status")
    stat.add_argument("--workspace", default="")
    stat.add_argument("--source-cid", default="")
    stat.add_argument("--detail", action="store_true")
    for name in ("recover", "abandon-draft"):
        admin = sub.add_parser(name)
        admin.add_argument("--workspace", default="")
        admin.add_argument("--source-cid", default="")
        admin.add_argument(
            "--operation-id", required=name == "abandon-draft", default=""
        )
        if name == "recover":
            admin.add_argument(
                "--target",
                "--recover-target",
                default="",
                help="Verify this target against the pending project and operation tag.",
            )
            admin.add_argument(
                "--continue-prompt-file",
                default="",
                help="Re-supply the authorized instruction for a prepared continuation.",
            )
    args = vars(cli.parse_args())
    if os.name == "nt":
        for _stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8")
                except Exception:
                    pass
    unsupported = policy.platform_diagnostic()
    if unsupported:
        print(json.dumps(unsupported))
        return 1
    try:
        ws = args.pop("workspace") or os.getcwd()
        cmd = args.pop("cmd")
        if cmd == "status":
            res = execute_status(ws, **args)
        elif cmd in ("recover", "abandon-draft"):
            prompt_file = args.pop("continue_prompt_file", "")
            res = manage_operation(cmd, ws, instruction=_input(prompt_file, ""), **args)
        else:
            content = _input(args.pop("anchor_file"), lambda: sys.stdin.read(1_048_577))
            args["continue_prompt"] = _input(
                args.pop("continue_prompt_file"), args["continue_prompt"]
            )
            res = execute_relay(workspace_path=ws, anchor_markdown=content, **args)
    except (OSError, ValueError, TypeError) as exc:
        if private_store.is_permission_denied(exc):
            res = _failure("SANDBOX_BLOCKED", hint=registry.ERRORS["SANDBOX_BLOCKED"])
        else:
            res = _failure("INVALID_INPUT_OR_RECORD")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res.get("conflict"):
        return 2
    if res.get("ok", True):
        return 0
    if res.get("error_code") in (
        "AUTH_REQUIRED",
        "FORBIDDEN",
        "NOT_CONFIGURED",
        "SERVICE_OFFLINE",
        "SANDBOX_BLOCKED",
        "TRANSPORT_UNKNOWN",
        "CREATE_UNKNOWN",
    ):
        return 3
    return 1


if __name__ == "__main__":
    sys.exit(main())
