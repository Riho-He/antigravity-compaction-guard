"""Bounded JSONL reading, de-identified projections and measured paired comparisons."""

import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict

import anchor
import guard
from benchmark_sim import STRATEGIES, bucket_label

ROW_BYTES = 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,127}\Z")
COUNTERS = ("input_tokens", "cache_read_tokens", "output_tokens")


def pct(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    k = (len(s) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] if lo == hi else s[lo] * (hi - k) + s[hi] * (k - lo)


def label(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        return ""
    return value if not anchor.redact_secrets(value)[1] else ""


def counter(value):
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    if type(value) is float and value.is_integer() and 0 <= value < 2**63:
        return int(value)
    return None


def timestamp(value):
    if type(value) in (int, float):
        if 0 <= value <= 253402300799:
            return float(value)
        return None
    result = anchor.parse_iso_ts(value)
    return result if result is not None and math.isfinite(result) else None


def digest(text):
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def stream_rows(path, stats, *, oversized_projection=False):
    """Yield (end byte offset, object) for committed lines at a fixed initial EOF."""
    with open(path, "rb") as stream:
        limit = os.fstat(stream.fileno()).st_size
        stats["file_bytes"] = limit
        offset = 0
        while offset < limit:
            start = offset
            line = stream.readline(min(ROW_BYTES + 1, limit - offset))
            offset += len(line)
            large = len(line) > ROW_BYTES
            while line and not line.endswith(b"\n") and offset < limit:
                line = stream.readline(min(ROW_BYTES, limit - offset))
                offset += len(line)
                large = True
            if not line.endswith(b"\n"):
                stats["incomplete_tail"] = True
                break
            if large:
                stats["oversized_rows"] += 1
                if oversized_projection:
                    try:
                        obj = guard.project_large_row(stream, start, offset - start)
                        if isinstance(obj, dict):
                            yield offset, obj
                        else:
                            stats["unprojectable_large_row"] += 1
                    finally:
                        stream.seek(offset)
                continue
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError("non-object row")
            except (ValueError, UnicodeError, RecursionError):
                stats["bad_lines"] += 1
                continue
            yield offset, obj


def iter_jsonl_safe(path):
    """Compatibility API for explicit materialization. Production analysis uses stream_rows."""
    stats = Counter(bad_lines=0, incomplete_tail=False)
    records = [
        record for _, record in stream_rows(path, stats, oversized_projection=True)
    ]
    return records, dict(stats)


def project_telemetry_event(obj, stats=None):
    stats = stats if stats is not None else Counter()
    kind = obj.get("type")
    if kind not in ("CHECKPOINT", "PLANNER_RESPONSE"):
        return None
    original_time = obj.get("created_at")
    if (
        original_time is None
        or not isinstance(original_time, str)
        or timestamp(original_time) is None
    ):
        stats["missing_or_invalid_event_clock"] += 1
        original_time = None
    out = {"type": kind, "created_at": original_time}
    for key in COUNTERS:
        val = counter(obj.get(key))
        out[key] = val
        if val is None:
            prefix = "missing_" if obj.get(key) is None else "invalid_"
            stats[prefix + key] += 1
    out["model"] = guard._model_name(obj.get("model")) or None
    out["step_index"] = counter(obj.get("step_index"))
    return out


def compact_event(obj, stats):
    kind = obj.get("type")
    ev = project_telemetry_event(obj, stats)
    if ev is None:
        ev = {
            "type": kind if kind == "GENERIC" else "OTHER",
            "created_at": obj.get("created_at"),
        }
    if kind == "GENERIC":
        content = obj.get("content")
        ev["content_chars"] = len(content) if isinstance(content, str) else 0
        ev["call_id"] = label(obj.get("tool_call_id") or obj.get("call_id"))
    elif kind == "PLANNER_RESPONSE":
        calls = []
        raw_calls = obj.get("tool_calls")
        if isinstance(raw_calls, list):
            for c in raw_calls:
                if not isinstance(c, dict):
                    continue
                args = c.get("args")
                name = label(c.get("name")) or "unknown"
                path = (
                    (args.get("Path") or args.get("path"))
                    if isinstance(args, dict) and name == "read_file"
                    else None
                )
                calls.append(
                    (
                        name,
                        label(c.get("id") or c.get("tool_call_id")),
                        digest(path) if isinstance(path, str) and path else None,
                    )
                )
        ev["calls"] = calls
    return ev


def load_hook_events(path, requested):
    """Join local boundary logs only to explicitly requested conversations; never retain user text."""
    aliases = {}
    for cid in requested:
        for k in (cid, anchor.session_key_for_cid(cid), digest(cid)):
            aliases[k] = cid
    sessions = defaultdict(list)
    stats = Counter()
    for _, rec in stream_rows(path, stats):
        cid = (
            aliases.get(rec.get("conversation_id"))
            if isinstance(rec.get("conversation_id"), str)
            else None
        )
        if not cid:
            continue
        phase = rec.get("phase")
        if phase not in ("PreInvocation", "PostInvocation", "pre", "post"):
            stats["invalid_boundary"] += 1
            continue
        offset = counter(rec.get("offset"))
        n = counter(rec.get("invocation_num"))
        if offset is None:
            stats["invalid_boundary"] += 1
            continue
        sessions[cid].append(
            {
                "phase": "pre" if phase in ("pre", "PreInvocation") else "post",
                "offset": offset,
                "invocation_num": n,
                "at": timestamp(rec.get("at")),
                "model": guard._model_name(rec.get("model")),
                "tier": label(rec.get("reasoning_tier")),
                "host": label(rec.get("host_version")),
                "initial_num_steps": counter(rec.get("initial_num_steps")),
            }
        )
    return sessions, stats


def valid_hook_schedule(boundaries, file_bytes, stats):
    """Reject out-of-range or decreasing offsets. Offsets alone cannot identify a replaced file."""
    last_offset = 0
    for boundary in boundaries:
        offset = boundary["offset"]
        if offset < last_offset or offset > file_bytes:
            stats["unaligned_traces"] += 1
            return []
        last_offset = offset
    return boundaries


def boundary_pairs(boundaries):
    """Pair adjacent matching lifecycle calls in their recorded order."""
    pending = None
    for item in boundaries:
        if item["phase"] == "pre":
            pending = item
        elif pending is not None:
            if pending["invocation_num"] == item["invocation_num"]:
                yield pending, item
            pending = None


def measured_intervals(boundaries):
    return [
        (start, end["at"] - start["at"])
        for start, end in boundary_pairs(boundaries)
        if start["at"] is not None
        and end["at"] is not None
        and end["at"] >= start["at"]
    ]


def calibration(path, min_pairs=5):
    if min_pairs < 1:
        raise ValueError("min_pairs must be positive")
    groups = defaultdict(dict)
    stats = Counter()
    rows = 0
    for _, rec in stream_rows(path, stats):
        rows += 1
        strategy = rec.get("strategy")
        pair = label(rec.get("pair_id"))
        model = guard._model_name(rec.get("model"))
        tier, host = (label(rec.get(key)) for key in ("reasoning_tier", "host_version"))
        ctx = counter(rec.get("ctx"))
        tokens = [counter(rec.get(key)) for key in COUNTERS]
        start, end = timestamp(rec.get("started_at")), timestamp(rec.get("finished_at"))
        if (
            not all((pair, model, tier, host))
            or strategy not in STRATEGIES
            or ctx is None
            or None in tokens
            or start is None
            or end is None
            or end < start
        ):
            stats["invalid_observations"] += 1
            continue
        group = groups[(model, tier, host, bucket_label(ctx))]
        key = (pair, strategy)
        if key in group:
            group[key] = None  # ambiguous repeats cannot select a preferred trial
            stats["duplicate_arms"] += 1
        else:
            inp, cr, out = tokens
            group[key] = (end - start, inp + 0.10 * cr + 4 * out)
    report = []
    unmatched = 0
    for (model, tier, host, bucket), pairs in sorted(groups.items()):
        for strategy in STRATEGIES[1:]:
            delays, costs = [], []
            for (pair, arm), result in pairs.items():
                if arm != strategy or result is None:
                    continue
                base = pairs.get((pair, "keep"))
                if base is None:
                    unmatched += 1
                    continue
                delays.append(result[0] - base[0])
                costs.append(result[1] - base[1])
            if not delays:
                continue

            def distribution(vals):
                return {
                    "min": min(vals),
                    "p50": pct(vals, 0.5),
                    "p95": pct(vals, 0.95),
                    "max": max(vals),
                }

            report.append(
                {
                    "model": model,
                    "reasoning_tier": tier,
                    "host_version": host,
                    "context_bucket": bucket,
                    "strategy": strategy,
                    "pairs": len(delays),
                    "meets_min_pairs": len(delays) >= min_pairs,
                    "elapsed_delta_seconds": distribution(delays),
                    "eff10_delta": distribution(costs),
                }
            )
    stats["unmatched_alternatives"] = unmatched
    return {
        "observations": rows,
        "min_pairs": min_pairs,
        "groups": report,
        "quality": dict(stats),
        "basis": "Matched observed trial minus keep; sample ranges, no causal or threshold fit. "
        "eff10 = uncached + 0.10*cached + 4*output.",
    }
