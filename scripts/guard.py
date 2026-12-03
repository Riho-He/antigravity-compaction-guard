#!/usr/bin/env python3
"""Antigravity hook entry points. Transcript state contains bounded telemetry only."""

import codecs
import hashlib
import json
import math
import os
import re
import stat
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import anchor as _anchor
import policy as _policy
import hook_cache
from hook_cache import (
    bucket as _bucket,
    lock_path_for,
    shard as _shard,
    state_dir_path,
    state_key as _state_key,
    state_path_for,
)

CHUNK_BYTES = 262_144
# Above this size JSONL telemetry is projected rather than materialized in memory.
MAX_PENDING_LINE_BYTES = 512 * 1024
_STATE_NAME = re.compile(r"(state|diag)-((?:cid|anon)-[0-9a-f]{24})\.json")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+ ()-]{0,127}")


def _normalize_transcript_path(raw):
    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    return os.path.expanduser(text) if text else ""


def resolve_session_key(payload):
    cid = str(payload.get("conversationId") or "").strip()
    if cid:
        return _anchor.session_key_for_cid(cid)
    tpath = _normalize_transcript_path(payload.get("transcriptPath"))
    if not tpath:
        return ""
    ws = _anchor.extract_primary_workspace(payload)
    key = os.path.realpath(tpath) + "|" + ws
    return "anon-" + hashlib.sha256(os.fsencode(key)).hexdigest()[:24]


def fresh_state(generation=1, tpath_norm="", file_dev=None, file_ino=None):
    return {
        "schema_version": _policy.STATE_SCHEMA_VERSION,
        "generation": int(generation),
        "path_digest": hashlib.sha256(os.fsencode(tpath_norm)).hexdigest()
        if tpath_norm
        else "",
        "file_dev": file_dev,
        "file_ino": file_ino,
        "file_mtime_ns": None,
        "file_ctime_ns": None,
        "file_size": 0,
        "offset": 0,
        "scan_offset": 0,
        "pending_eof": 0,
        "head_fp": "",
        "tail_fp": "",
        "checkpoints": 0,
        "last_ctx": None,
        "ctx_known": False,
        "last_ts": None,
        "last_step": -1,
        "last_event_offset": -1,
        "last_tx_model": "",
        "active_model": "",
        "reasoning_tier": "",
        "host_version": "",
        "workspace_id": "",
        "last_concrete_hook_model": "",
        "model_seq": 0,
        "model_observation": None,
        "warned_260k_ckpt": -1,
        "warned_300k_ckpt": -1,
        "warned_ckpts": 0,
        "last_ttl_warn_ts": None,
        "last_relay_nudge_marker": "",
        "unprojected_rows": 0,
        "quiet_proof": "",
    }


def load_state(session_key):
    try:
        raw = _anchor.read_private_text(state_path_for(session_key), 16_384)
        data = json.loads(raw)
        if not _owned_state(data, _state_key(session_key)):
            return fresh_state(), False
        st = fresh_state()
        st.update({k: data[k] for k in st.keys() & data.keys()})
        if any(
            type(st[k]) is not int
            for k in (
                "offset",
                "scan_offset",
                "file_size",
                "generation",
                "checkpoints",
                "model_seq",
                "warned_ckpts",
                "unprojected_rows",
            )
        ):
            return fresh_state(), False
        if not 0 <= st["offset"] <= st["scan_offset"] <= st["file_size"]:
            return fresh_state(), False
        if not isinstance(st["model_observation"], (dict, type(None))):
            return fresh_state(), False
        for k in ("last_tx_model", "last_concrete_hook_model", "active_model"):
            if st[k] and st[k] != _model_name(st[k]):
                return fresh_state(), False
        return st, True
    except (OSError, ValueError, TypeError):
        return fresh_state(), False


def save_state(session_key, st):
    stored = dict(
        st, session_key=_state_key(session_key), store_format="compaction-guard-state"
    )
    payload = json.dumps(
        stored, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    _anchor.atomic_write_private(state_path_for(session_key), payload)


def _owned_state(data, key):
    return (
        isinstance(data, dict)
        and data.get("schema_version") == _policy.STATE_SCHEMA_VERSION
        and data.get("session_key") == key
        and data.get("store_format") == "compaction-guard-state"
    )


def maybe_gc_state_dir(pol, now_ts):
    """One stable shard per maintenance interval; never unlink a lock or an unowned record."""
    if os.environ.get("COMPACTION_GUARD_DISABLE_GC") == "1":
        return
    root = state_dir_path()
    stamp = os.path.join(root, ".last-gc")

    try:
        if hook_cache.next_gc_bucket(now_ts, pol["state_gc_interval_sec"]) is None:
            return
        # No writer lock is held by the caller. A bucket shares one writer lock.
        with _anchor.file_lock(os.path.join(root, ".gc-lock"), timeout_sec=0.05):
            index = hook_cache.next_gc_bucket(now_ts, pol["state_gc_interval_sec"])
            if index is None:
                return
            bucket = _bucket(index)
            _anchor.atomic_write_private(stamp, json.dumps([now_ts, index]))
            cutoff = now_ts - pol["state_gc_max_age_days"] * 86400
            deadline = time.monotonic() + 0.025
            with _anchor.store.directory_fd(bucket) as bucket_fd:
                with _anchor.file_lock(
                    os.path.join(root, f".lock-shard-{index:02x}"), timeout_sec=0.05
                ):
                    with os.scandir(bucket_fd) as entries:
                        for entry in entries:
                            if time.monotonic() >= deadline:
                                break
                            name = _STATE_NAME.fullmatch(entry.name)
                            if (
                                not name
                                or _shard(name[2]) != index
                                or not entry.is_file(follow_symlinks=False)
                            ):
                                continue
                            if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                                continue
                            path = os.path.join(bucket, entry.name)
                            try:
                                record = json.loads(
                                    _anchor.read_private_text(path, 16_384)
                                )
                                owned = (
                                    _owned_state(record, name[2])
                                    if name[1] == "state"
                                    else isinstance(record, dict)
                                    and record.get("store_format")
                                    == "compaction-guard-diag"
                                    and record.get("session_key") == name[2]
                                )
                                if owned:
                                    _anchor.store.remove_private(path)
                            except (OSError, TypeError, ValueError):
                                continue
    except (OSError, TimeoutError, ValueError):
        return


def record_debug_diag(session_key, info):
    if os.environ.get("COMPACTION_GUARD_DEBUG") != "1" or not session_key:
        return
    key = _state_key(session_key)
    known = {
        _policy.REASON_CLIFF,
        _policy.REASON_WATERMARK,
        _policy.REASON_CHECKPOINTS,
        _policy.REASON_IDLE_TTL,
        _policy.REASON_MODEL_SWITCH,
        _policy.REASON_RELAY_REFRESH,
    }
    record = {
        "store_format": "compaction-guard-diag",
        "session_key": key,
        "event": "PreInvocation",
        "reasons": [c for c in info.get("reasons", []) if c in known],
    }
    try:
        with _anchor.file_lock(lock_path_for(key), timeout_sec=0.05):
            target = os.path.join(_bucket(_shard(key)), "diag-" + key + ".json")
            _anchor.atomic_write_private(target, json.dumps(record, sort_keys=True))
    except (OSError, ValueError):
        pass


# --- Pure Event Reducer & Unified fstat-Pinned Streaming Scanner ---


def _is_num(value):
    return (
        type(value) is int or (type(value) is float and value.is_integer())
    ) and 0 <= value < 2**63


def _model_name(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not _MODEL.fullmatch(value) or value.lower() == "auto":
        return ""
    return value if not _anchor.redact_secrets(value)[1] else ""


def reduce_event(obj, st, line_start=-1):
    """Apply only validated, bounded top-level telemetry fields."""
    et = obj.get("type")
    if et not in ("CHECKPOINT", "PLANNER_RESPONSE"):
        return
    st["last_event_offset"] = line_start
    st["last_ts"] = _anchor.parse_iso_ts(obj.get("created_at"))
    if et == "CHECKPOINT":
        st["checkpoints"] += 1
        st["last_ctx"] = None
        st["ctx_known"] = False
        return

    step = obj.get("step_index")
    if type(step) is int and 0 <= step <= 2**63 - 1:
        st["last_step"] = step
    inp, cr = obj.get("input_tokens"), obj.get("cache_read_tokens")
    st["ctx_known"] = _is_num(inp) and _is_num(cr)
    st["last_ctx"] = int(inp + cr) if st["ctx_known"] else None
    mdl = _model_name(obj.get("model"))
    if mdl:
        if mdl != st["last_tx_model"]:
            st["model_seq"] += 1
        st["last_tx_model"] = mdl


def _compute_head_tail_fp(f, offset):
    if offset <= 0:
        return "", ""
    fp_len = min(64, offset)
    f.seek(0)
    hdata = f.read(fp_len)
    f.seek(offset - fp_len)
    tdata = f.read(fp_len)
    return (
        hashlib.sha256(hdata).hexdigest()[:16],
        hashlib.sha256(tdata).hexdigest()[:16],
    )


# A large JSON string is scanned in C-sized runs. Only small string/scalar tokens
# and a bounded parser stack are retained, regardless of the size of a tool result.
_JSON_STRING_EDGE = re.compile(rb'["\\\x00-\x1f]')
_JSON_DELIM = re.compile(rb"[ \t\r\n,\]\}]")
_WHITESPACE = re.compile(rb"[ \t\r\n]*")
_PROJECT = frozenset(
    (
        "type",
        "model",
        "step_index",
        "created_at",
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
    )
)
_END = object()
_PUNCT = frozenset(b"{}[],:")
# Punctuation tokens are ints. Scalar tokens have a kind and a bounded value.


def _json_tokens(fd, length):
    buf = b""
    pos = 0
    remaining = length
    decoder = codecs.getincrementaldecoder("utf-8")()

    def refill():
        nonlocal buf, pos, remaining
        if pos < len(buf):
            return True
        if not remaining:
            return False
        buf = fd.read(min(CHUNK_BYTES, remaining))
        if not buf:
            raise ValueError("truncated JSON row")
        remaining -= len(buf)
        decoder.decode(buf, final=not remaining)
        pos = 0
        return True

    def take():
        nonlocal pos
        if not refill():
            raise ValueError("incomplete escape")
        ch = buf[pos]
        pos += 1
        return ch

    while refill():
        pos = _WHITESPACE.match(buf, pos).end()
        if pos == len(buf):
            continue
        ch = buf[pos]
        pos += 1
        if ch in _PUNCT:
            yield ch
            continue
        if ch == 34:  # JSON string
            raw = bytearray(b'"')
            while refill():
                edge = _JSON_STRING_EDGE.search(buf, pos)
                stop = edge.start() if edge else len(buf)
                if raw is not None and len(raw) + stop - pos > 1024:
                    raw = None
                if raw is not None:
                    raw.extend(buf[pos:stop])
                pos = stop
                if edge is None:
                    continue
                c = take()
                if c == 34:
                    if raw is not None:
                        raw.append(c)
                    break
                if c != 92:
                    raise ValueError("unescaped control")
                esc = take()
                if esc == 117:
                    extra = bytes(take() for _ in range(4))
                    if not re.fullmatch(rb"[a-fA-F0-9]{4}", extra):
                        raise ValueError("invalid unicode escape")
                elif esc in b'"\\/bfnrt':
                    extra = b""
                else:
                    raise ValueError("invalid escape")
                if raw is not None:
                    raw.extend(bytes((c, esc)) + extra)
            else:
                raise ValueError("unterminated string")
            yield ("string", json.loads(raw) if raw is not None else None)
        else:
            scalar = bytearray((ch,))
            while refill():
                edge = _JSON_DELIM.search(buf, pos)
                stop = edge.start() if edge else len(buf)
                if len(scalar) + stop - pos > 128:
                    raise ValueError("number exceeds telemetry precision")
                scalar.extend(buf[pos:stop])
                pos = stop
                if edge is not None:
                    break
            if scalar in (b"true", b"false", b"null") or scalar[0] in b"-0123456789":
                yield ("scalar", json.loads(scalar))
            else:
                raise ValueError("invalid scalar")


def project_large_row(fd, start, length):
    """Project a single complete row, including telemetry following large nested values."""
    fd.seek(start)
    tokens = iter(_json_tokens(fd, length))
    result = {}

    def next_token():
        return next(tokens, _END)

    def parse_value(token, depth):
        if depth > 128:
            raise ValueError("nesting exceeds supported depth")
        if isinstance(token, tuple):
            return token[1]
        if token not in (123, 91):  # object or array
            raise ValueError("expected JSON value")
        is_object = token == 123
        close = 125 if is_object else 93
        item = next_token()
        if item == close:
            return None
        while True:
            key = None
            if is_object:
                if (
                    not isinstance(item, tuple)
                    or item[0] != "string"
                    or next_token() != 58
                ):
                    raise ValueError("invalid object member")
                key = item[1]
                item = next_token()
            value = parse_value(item, depth + 1)
            if depth == 0 and key in _PROJECT:
                result[key] = value
            delim = next_token()
            if delim == close:
                return None
            if delim != 44:
                raise ValueError("missing delimiter")
            item = next_token()

    try:
        first = next_token()
        if first != 123:
            return None
        parse_value(first, 0)
        return result if next_token() is _END else None
    except (ValueError, UnicodeError, RecursionError):
        return None


def _complete_row(fd, piece, start, end, st):
    length = end - start
    if length > MAX_PENDING_LINE_BYTES:
        try:
            obj = project_large_row(fd, start, length)
        finally:
            fd.seek(end)
        if obj is None:
            st["unprojected_rows"] += 1
            return
    else:
        if length != len(piece):
            fd.seek(start)
            piece = fd.read(length)
        # Escaped field names and event values have the same meaning as literals.
        if not (
            b"CHECKPOINT" in piece or b"PLANNER_RESPONSE" in piece or b"\\" in piece
        ):
            return
        try:
            obj = json.loads(piece.decode("utf-8"))
        except (ValueError, RecursionError):
            return
    if isinstance(obj, dict):
        reduce_event(obj, st, start)


def update_from_transcript(tpath, st):
    """Consume newline-committed events through the open descriptor's captured EOF.

    During append, two short fingerprints verify the scanned prefix. Equal-size
    metadata changes and observed truncations trigger a full rebuild. Concurrent
    arbitrary rewrites combined with appends require a producer generation ID.
    """
    tpath = _normalize_transcript_path(tpath)
    if not tpath:
        return st, False
    try:

        def nonblocking(path, flags):
            return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))

        f = open(tpath, "rb", buffering=CHUNK_BYTES, opener=nonblocking)
    except OSError:
        return st, False
    with f:
        fs = os.fstat(f.fileno())
        if not stat.S_ISREG(fs.st_mode):
            return st, False
        norm = os.path.realpath(tpath)
        path_id = hashlib.sha256(os.fsencode(norm)).hexdigest()
        eof = fs.st_size
        previous = st
        scanned = st["scan_offset"]
        known = bool(st["path_digest"])
        changed = (
            st["path_digest"] != path_id
            or st["file_dev"] != fs.st_dev
            or st["file_ino"] != fs.st_ino
            or eof < scanned
        )
        timestamp_changed = (
            st["file_mtime_ns"] != fs.st_mtime_ns
            or st["file_ctime_ns"] != fs.st_ctime_ns
        )
        if known and not changed:
            if eof == st["file_size"] and timestamp_changed:
                changed = True
            elif eof > scanned and scanned:
                changed = _compute_head_tail_fp(f, scanned) != (
                    st["head_fp"],
                    st["tail_fp"],
                )
        if not changed and eof == scanned and not timestamp_changed:
            return st, True
        if changed:
            st = fresh_state(st["generation"] + int(known), norm, fs.st_dev, fs.st_ino)
            scanned = 0
        else:
            st = _clone_state(st)
        f.seek(scanned)
        start = st["offset"]
        while scanned < eof:
            part = f.readline(min(CHUNK_BYTES, eof - scanned))
            if not part:
                return previous, False
            scanned += len(part)
            if part.endswith(b"\n"):
                _complete_row(f, part, start, scanned, st)
                start = scanned
        st["offset"] = start
        st["scan_offset"] = scanned
        st["pending_eof"] = scanned if start < scanned else 0
        st["head_fp"], st["tail_fp"] = _compute_head_tail_fp(f, scanned)
        after = os.fstat(f.fileno())
        if after.st_size < eof or (
            after.st_size == eof
            and (
                after.st_mtime_ns != fs.st_mtime_ns
                or after.st_ctime_ns != fs.st_ctime_ns
            )
        ):
            return previous, False
        st["file_size"] = eof
        st["file_mtime_ns"] = fs.st_mtime_ns
        st["file_ctime_ns"] = fs.st_ctime_ns
        return st, True


def _clone_state(st):
    # Each nested value is replaced, never mutated in place.
    return dict(st)


def evaluate_alerts(
    st,
    *,
    hook_model,
    now_ts,
    transcript_readable,
    pol,
    relay_record=None,
    invocation_num=None,
    initial_num_steps=None,
    target_consumed=False,
):
    """The live hook model is newer than any completed response available to this invocation."""
    st = _clone_state(st)
    alerts = []
    current_hook = _model_name(hook_model)
    prior = st["active_model"]
    observation = st["model_observation"] or {}
    tx_changed = st["model_seq"] != observation.get("tx_seq")
    chosen = current_hook or (st["last_tx_model"] if tx_changed else "") or prior
    if current_hook:
        st["last_concrete_hook_model"] = current_hook
    if chosen and (
        chosen != prior
        or tx_changed
        or (current_hook and observation.get("source") != "hook")
    ):
        st["active_model"] = chosen
        st["model_observation"] = {
            "tx_seq": st["model_seq"],
            "step": st["last_step"],
            "offset": st["last_event_offset"],
            "generation": st["generation"],
            "source": "hook" if current_hook else "transcript",
        }
    if not transcript_readable:
        return st, alerts

    ctx = st["last_ctx"] if st["ctx_known"] else None
    ckpts = st["checkpoints"]
    last_ts = st["last_ts"]
    active_relay = relay_record and relay_record.get("spawned_cid")
    if active_relay:
        if (
            target_consumed
            or relay_record.get("mode") != "idle"
            or invocation_num not in (None, 0)
        ):
            return st, alerts
        # Generic tool output, changing invocation numbers and repeated opens are not new decisions.
        after_handoff = st["last_event_offset"] >= int(
            relay_record.get("handoff_offset") or 0
        )
        if not after_handoff:
            return st, alerts
        revision = relay_record.get("anchor_rev") or 0
        cliff = ctx is not None and ctx >= pol["t_cliff"]
        marker = str(revision) + ("-cliff" if cliff else "-progress")
        previous_marker = st["last_relay_nudge_marker"]
        if previous_marker not in (marker, str(revision) + "-cliff"):
            st["last_relay_nudge_marker"] = marker
            alerts.append(
                {
                    "code": _policy.REASON_RELAY_REFRESH,
                    "ctx": ctx,
                    "threshold": pol["t_cliff"],
                    "escalated_cliff": cliff,
                }
            )
        return st, alerts

    if ctx is not None:
        cliff_cycle = [ckpts, pol["t_cliff"]]
        amber_cycle = [ckpts, pol["t_max"]]
        if ctx >= pol["t_cliff"] and st["warned_300k_ckpt"] != cliff_cycle:
            st["warned_300k_ckpt"] = cliff_cycle
            st["warned_260k_ckpt"] = amber_cycle
            alerts.append(
                {"code": _policy.REASON_CLIFF, "ctx": ctx, "threshold": pol["t_cliff"]}
            )
        elif (
            ctx < pol["t_cliff"]
            and ctx >= pol["t_max"]
            and st["warned_260k_ckpt"] != amber_cycle
        ):
            st["warned_260k_ckpt"] = amber_cycle
            alerts.append(
                {
                    "code": _policy.REASON_WATERMARK,
                    "ctx": ctx,
                    "threshold": pol["t_max"],
                }
            )

    if ckpts >= pol["max_ckpts"] and (
        not st["warned_ckpts"]
        or ckpts >= st["warned_ckpts"] + pol["ckpt_escalation_step"]
    ):
        st["warned_ckpts"] = ckpts
        alerts.append({"code": _policy.REASON_CHECKPOINTS, "ckpts": ckpts})

    if (
        pol["enable_idle_ttl_alert"]
        and ctx is not None
        and ctx >= pol["t_ttl_ctx"]
        and last_ts is not None
        and now_ts is not None
    ):
        idle_s = now_ts - last_ts
        if idle_s >= pol["ttl_sec"] and st["last_ttl_warn_ts"] != last_ts:
            st["last_ttl_warn_ts"] = last_ts
            alerts.append(
                {"code": _policy.REASON_IDLE_TTL, "idle_m": int(idle_s // 60)}
            )

    if (
        pol["enable_model_switch_alert"]
        and prior
        and chosen != prior
        and ctx is not None
        and ctx >= pol["t_model_ctx"]
    ):
        alerts.append(
            {
                "code": _policy.REASON_MODEL_SWITCH,
                "from_model": prior,
                "to_model": chosen,
            }
        )
    return st, alerts


def render_alert(alerts, relay_cli_path="", pol=None):
    if not alerts:
        return []
    pol = pol or _policy.DEFAULT_POLICY
    tags = []
    persistent = False
    for item in alerts:
        code = item["code"]
        if code == _policy.REASON_RELAY_REFRESH:
            if item.get("escalated_cliff"):
                tags.append(f"上下文 {item['ctx']:,} ≥ {item['threshold']:,}")
            tags.append("有新的交接进展时可用 /handoff --refresh 更新等待中的会话")
        elif code in (_policy.REASON_CLIFF, _policy.REASON_WATERMARK):
            tags.append(f"上下文 {item['ctx']:,} ≥ {item['threshold']:,}")
            persistent = True
        elif code == _policy.REASON_CHECKPOINTS:
            tags.append(f"本会话已压缩 {item['ckpts']} 次")
            persistent = True
        elif code == _policy.REASON_IDLE_TTL:
            tags.append(f"已闲置 {item['idle_m']} 分钟")
        elif code == _policy.REASON_MODEL_SWITCH:
            tags.append("已切换模型")
    if persistent:
        tags.append(
            "完成当前步骤后按 /handoff 交接并保留本轮答复"
            if pol.get("auto_relay")
            else "需要时可用 /handoff 交接"
        )
    message = "Compaction Guard · " + "，".join(tags) + "。"
    budget = pol["anchor_inject_max_chars"]
    if len(message) > budget:
        message = "Compaction Guard · " + tags[0]
    if len(message) > budget:
        return []
    return [{"systemMessage": {"systemMessage": message}}]


def _offer(payload, pol, session_start):
    import delivery

    try:
        return delivery.offer(payload, session_start=session_start, pol=pol)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return {}


def handle_session_start(payload, *, pol=None):
    return _offer(payload, pol or _policy.load_policy(), True)


def _evaluate_invocation(payload, key, pol):
    transcript = _normalize_transcript_path(payload.get("transcriptPath"))
    hm = _model_name(payload.get("modelName"))
    clock = payload.get("nowEpoch")
    if payload.get("replayClockUnknown"):
        now = None
    else:
        now = (
            float(clock)
            if type(clock) in (int, float) and math.isfinite(clock)
            else time.time()
        )

    if not os.environ.get("COMPACTION_GUARD_STATE_DIR", "").strip():
        _anchor.ensure_private_dir(_anchor.anchor_root_dir())
    _anchor.ensure_private_dir(state_dir_path())
    relay_rec = _anchor.load_relay_record(key)
    target_consumed = False
    if relay_rec and relay_rec.get("spawned_cid"):
        binding = _anchor.load_binding(relay_rec["spawned_cid"])
        import delivery
        target_consumed = not binding or delivery.binding_is_active(binding)
    with _anchor.file_lock(lock_path_for(key), timeout_sec=pol["lock_timeout_sec"]):
        old, exists = load_state(key)
        st, readable = update_from_transcript(transcript, old)
        prior_obs = st["model_observation"] or {}
        changed_tx = st["model_seq"] != prior_obs.get("tx_seq")
        mdl = hm or (st["last_tx_model"] if changed_tx else "") or st["active_model"]
        tier = payload.get("reasoningTier") or payload.get("reasoningLevel") or ""
        tier = _model_name(tier) if tier else ""
        host_version = _model_name(payload.get("hostVersion"))
        pol = _policy.effective_policy(pol, mdl, tier, host_version)
        st, alerts = evaluate_alerts(
            st,
            hook_model=hm,
            now_ts=now,
            transcript_readable=readable,
            pol=pol,
            relay_record=relay_rec,
            invocation_num=payload.get("invocationNum"),
            initial_num_steps=payload.get("initialNumSteps"),
            target_consumed=target_consumed,
        )
        st["reasoning_tier"] = tier
        st["host_version"] = host_version
        ws = _anchor.extract_primary_workspace(payload)
        if ws:
            st["workspace_id"] = _anchor.workspace_identity(ws)["workspace_id"]
        st["quiet_proof"] = hook_cache.settled_proof(
            payload, st, pol, readable=readable, has_relay=bool(relay_rec)
        )
        dirty = st != old or (not exists and readable)
        if dirty:
            save_state(key, st)
    # A quiet long-running session can cross the next maintenance deadline.
    maybe_gc_state_dir(pol, time.time())
    codes = [a["code"] for a in alerts]
    if codes:
        record_debug_diag(key, {"event": "PreInvocation", "reasons": codes})
    rendered = render_alert(alerts, pol=pol)
    return rendered, codes if rendered else []


def handle_pre_invocation(payload, *, return_meta=False, pol=None):
    pol = pol or _policy.load_policy()
    # Delivery is independent of transcript availability and state-store health.
    out = _offer(payload, pol, False)
    key = resolve_session_key(payload)
    codes = []
    if key:
        try:
            alerts, codes = _evaluate_invocation(payload, key, pol)
        except (
            OSError,
            TimeoutError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            OverflowError,
        ):
            alerts = []
        if alerts:
            steps = list(out.get("injectSteps", []))
            if steps and "systemMessage" in steps[-1]:
                fixed = steps[-1]["systemMessage"]["systemMessage"]
                notice = alerts[0]["systemMessage"]["systemMessage"]
                combined = fixed + "\n" + notice
                # A delivery receipt must never be truncated to make room for an optional notice.
                if len(combined) <= pol["anchor_inject_max_chars"]:
                    steps[-1] = {"systemMessage": {"systemMessage": combined}}
                else:
                    codes = []
            else:
                steps.extend(alerts)
            out = {"injectSteps": steps}
    return (out, codes) if return_meta else out


def run_self_check():
    """Verify hooks contract, lineage binding, noise-free policy, private perms, and anchor round-trip."""
    import tempfile

    diagnostic = _policy.platform_diagnostic()
    if diagnostic:
        print(json.dumps(dict(diagnostic, version=_policy.VERSION, platform=sys.platform)))
        return 1
    checks = {}
    with tempfile.TemporaryDirectory(prefix="cg-selfcheck-") as td:
        old_env = {
            k: os.environ.get(k)
            for k in (
                "COMPACTION_GUARD_STATE_DIR",
                "COMPACTION_GUARD_ANCHOR_ROOT",
                "COMPACTION_GUARD_POLICY_FILE",
                "ANTIGRAVITY_CONVERSATION_ID",
            )
        }
        try:
            sdir = os.path.join(td, "state")
            aroot = os.path.join(td, "anchors")
            ws = os.path.join(td, "sample-ws")
            os.makedirs(ws, exist_ok=True)
            os.environ["COMPACTION_GUARD_STATE_DIR"] = sdir
            os.environ["COMPACTION_GUARD_ANCHOR_ROOT"] = aroot
            os.environ.pop("COMPACTION_GUARD_POLICY_FILE", None)
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)

            # 1. Anchor write + pre-write redaction
            md = (
                "# HANDOFF_ANCHOR — sample\n\n"
                "## 1. Goal\n- verify\n## 2. Files\n- a.py\n"
                "## 3. Failures\n- none\n## 4. Rejected\n- none\n"
                "## 5. Next\n- done (api_key=sk-1234567890abcdef1234)\n"
            )
            w = _anchor.write_anchor(ws, md, task="ln-alpha", now_epoch=1_735_689_600)
            checks["anchor_write_ok"] = bool(w["ok"] and w["redactions"] >= 1)

            # 2. Manual unbound New Conversation stays clean by default
            r_clean = handle_session_start(
                {
                    "conversationId": "manual-new",
                    "workspacePaths": [ws],
                    "nowEpoch": 1_735_689_660,
                }
            )
            checks["manual_new_chat_clean"] = r_clean == {}

            # 3. A bound idle target receives one fixed reference to its snapshot.
            _anchor.write_binding(
                "relay-child-1",
                {
                    "workspace_path": os.path.realpath(ws),
                    "workspace_id": w["workspace_id"],
                    "lineage_id": "ln-alpha",
                    "task": w["task"],
                    "seq": 2,
                    "parent_cid": "root-1",
                    "anchor_rev": w["revision"],
                    "digest": w["digest"],
                    "inlined_in_prompt": False,
                    "consumed_at": None,
                },
            )
            req = {
                "conversationId": "relay-child-1",
                "workspacePaths": [ws],
                "nowEpoch": 1_735_689_660,
            }
            r_bound = handle_session_start(req)
            message = (
                r_bound.get("injectSteps", [{}])[0]
                .get("systemMessage", {})
                .get("systemMessage", "")
            )
            import delivery
            acknowledged = delivery.read_scoped_reference(w["digest"], ws, "relay-child-1")
            checks["scoped_read_acknowledged"] = acknowledged.get("acknowledged") is True
            checks["bound_relay_loaded"] = bool(
                w["digest"] in message
                and "## 1." not in message
                and handle_session_start(req) == {}
                and _anchor.read_reference(w["digest"]).get("ok")
            )

            # 4. PreInvocation watermark alert + dedup + noise-free idle/model switch defaults
            tx = os.path.join(td, "tx.jsonl")
            with open(tx, "wb") as f:
                f.write(
                    (
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "input_tokens": 160_000,
                                "cache_read_tokens": 0,
                                "model": "m1",
                                "created_at": "2025-01-01T00:00:00.123456789Z",
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            p_idle = {
                "conversationId": "sc-noise",
                "transcriptPath": tx,
                "modelName": "m2",
                "workspacePaths": [ws],
                "nowEpoch": 1_735_693_600,
            }
            o_idle, c_idle = handle_pre_invocation(p_idle, return_meta=True)
            checks["noise_free_idle_and_switch"] = o_idle == {} and c_idle == []

            tx2 = os.path.join(td, "tx2.jsonl")
            with open(tx2, "wb") as f:
                f.write(
                    (
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "input_tokens": 270_000,
                                "cache_read_tokens": 0,
                                "model": "m1",
                                "created_at": "2025-01-01T00:00:00.123456789Z",
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            p2 = {
                "conversationId": "sc-2",
                "transcriptPath": tx2,
                "workspacePaths": [ws],
                "nowEpoch": 1_735_689_605,
            }
            o1, c1 = handle_pre_invocation(p2, return_meta=True)
            o2, c2 = handle_pre_invocation(p2, return_meta=True)
            checks["pre_invocation_alert_once"] = (
                c1 == [_policy.REASON_WATERMARK] and c2 == [] and o2 == {}
            )

            if os.name == "posix":
                st_mode = os.lstat(state_dir_path()).st_mode & 0o777
                sf = state_path_for(resolve_session_key(p2))
                f_mode = os.lstat(sf).st_mode & 0o777
                b_mode = os.lstat(_anchor.bindings_dir_path()).st_mode & 0o777
                checks["posix_dir_0700"] = st_mode == 0o700 and b_mode == 0o700
                checks["posix_file_0600"] = f_mode == 0o600
            elif os.name == "nt":
                sf = state_path_for(resolve_session_key(p2))
                safe_file, _ = _anchor.is_safe_private_file(sf)
                lock_ok = False
                with _anchor.file_lock(
                    os.path.join(aroot, ".selfcheck.lock"), timeout_sec=0.5
                ):
                    lock_ok = True
                checks["windows_private_store"] = bool(
                    safe_file
                    and os.path.isdir(state_dir_path())
                    and os.path.isdir(_anchor.bindings_dir_path())
                    and not os.path.islink(state_dir_path())
                    and not os.path.islink(sf)
                )
                checks["windows_file_lock"] = lock_ok
            else:
                checks["posix_perms"] = "skipped_non_posix"
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    all_ok = all(v is True or isinstance(v, str) for v in checks.values())
    print(
        json.dumps(
            {
                "version": _policy.VERSION,
                "python": sys.version.split()[0],
                "platform": sys.platform,
                "ok": all_ok,
                "checks": checks,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if all_ok else 1


def process_event(payload, event):
    pol = _policy.load_policy()
    if event in ("preinvocation", "postinvocation") and (
        pol.get("record_hook_events")
        or os.environ.get("COMPACTION_GUARD_RECORD_HOOK_EVENTS") == "1"
    ):
        try:
            import telemetry
            telemetry.record(payload, event, pol)
        except Exception:
            pass
    if event == "sessionstart":
        return handle_session_start(payload, pol=pol)
    if event == "preinvocation":
        return handle_pre_invocation(payload, pol=pol)
    return {}


def main():
    from hook_entry import main as hook_main
    return hook_main()


if __name__ == "__main__":
    sys.exit(main())
