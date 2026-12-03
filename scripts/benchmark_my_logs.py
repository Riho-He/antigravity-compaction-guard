#!/usr/bin/env python3
"""Read-only local transcript analysis, isolated hook replay and paired cost comparisons.

Original logs and optional measured observations are read-only. Only numeric/enum
projections are written to the temporary replay tree. All Hook calls, including the
manifest CLI timing, run with dedicated HOME, policy, state and anchor stores.
"""

import argparse
from bisect import bisect_right
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import guard as _guard
import policy as _policy
from benchmark_data import (
    boundary_pairs,
    calibration,
    compact_event,
    counter,
    digest,
    iter_jsonl_safe,
    load_hook_events,
    measured_intervals,
    pct,
    project_telemetry_event,
    stream_rows,
    timestamp,
    valid_hook_schedule,
)
from benchmark_card import (
    build_card_summary,
    render_markdown_card,
    render_svg_card,
    write_card_output,
)
from benchmark_sim import (
    BUCKETS,
    bucket_label,
    sensitivity_matrix,
    simulate_260k_70k,
    simulate_policy,
)

# Compatibility entry points used by existing offline callers.
__all__ = [
    "iter_jsonl_safe",
    "project_telemetry_event",
    "bucket_label",
    "simulate_260k_70k",
    "simulate_policy",
    "cmd_analyze",
    "cmd_list",
]

BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity/brain")
INSTANT_TOOLS = {
    "read_file",
    "edit_file",
    "write_file",
    "update_focus",
    "update_steps",
    "manage_task",
    "mcp_agy-fast_fast_batch_search",
    "mcp_agy-fast_fast_quick_outline",
    "mcp_agy-fast_fast_read_slices",
    "mcp_agy-fast_fast_apply_edits",
}


def parse_ts(value):
    return timestamp(value)


def find_transcript(cid, brain_dir=None, prefer_full=True):
    root = Path(brain_dir or BRAIN_DIR).expanduser().resolve()
    if (
        not isinstance(cid, str)
        or cid in ("", ".", "..")
        or any(c in cid for c in ("/", "\\", "\x00"))
    ):
        return None
    folder = root / cid / ".system_generated" / "logs"
    filenames = (
        ("transcript_full.jsonl", "transcript.jsonl")
        if prefer_full
        else ("transcript.jsonl", "transcript_full.jsonl")
    )
    for name in filenames:
        path = folder / name
        try:
            path.resolve().relative_to(root)
        except (ValueError, OSError, RuntimeError):
            continue
        if path.is_file():
            return str(path)
    return None


def cmd_list(args):
    root = Path(args.brain_dir or BRAIN_DIR).expanduser()
    if not root.is_dir():
        print("Brain directory not found")
        return 1
    rows = []
    bad = 0
    for cid in os.listdir(root):
        p = find_transcript(cid, root, prefer_full=args.mode == "fast")
        if not p:
            continue
        try:
            stat = os.stat(p)
            if args.mode == "fast":
                if stat.st_size >= 10000:
                    rows.append((stat.st_size, stat.st_mtime, cid))
                continue
            if stat.st_size < 20000:
                continue
            peak = ckpts = turns = 0
            stats = Counter()
            for _, obj in stream_rows(p, stats, oversized_projection=True):
                if obj.get("type") == "CHECKPOINT":
                    ckpts += 1
                elif obj.get("type") == "PLANNER_RESPONSE":
                    inp = counter(obj.get("input_tokens"))
                    cr = counter(obj.get("cache_read_tokens"))
                    if inp is not None and cr is not None:
                        peak = max(peak, inp + cr)
                        turns += 1
            bad += stats["bad_lines"]
            if turns >= 15:
                rows.append((ckpts, peak, stat.st_size, turns, stat.st_mtime, cid))
        except OSError:
            continue
    rows.sort(reverse=True)
    if args.mode == "fast":
        print(
            f"Fast stat-only listing ({len(rows)} sessions >=10KB). SizeKiB  Modified  Conversation ID"
        )
        for size, mtime, cid in rows[: max(0, args.top)]:
            print(
                f"{size / 1024:8.0f}  {time.strftime('%Y-%m-%d', time.localtime(mtime))}  {cid}"
            )
    else:
        print(
            f"Scanned {len(rows)} sessions (>=15 turns, malformed={bad}). Ckpt PeakCtx SizeKiB Turns Modified ID"
        )
        for ckpts, peak, size, turns, mtime, cid in rows[: max(0, args.top)]:
            print(
                f"{ckpts:4} {peak:8} {size / 1024:8.0f} {turns:5} {time.strftime('%Y-%m-%d', time.localtime(mtime))} {cid}"
            )
        print("Selection favours large, high-context sessions.")
    return 0


@dataclass
class Session:
    cid: str
    turns: list = field(default_factory=list)
    checkpoints: list = field(default_factory=list)
    telemetry: list = field(default_factory=list)
    tools: Counter = field(default_factory=Counter)
    quality: Counter = field(default_factory=Counter)
    boundaries: list = field(default_factory=list)


def _with_next(iterable):
    it = iter(iterable)
    current = next(it, None)
    while current is not None:
        following = next(it, None)
        yield current, following
        current = following


def collect_session(cid, path):
    result = Session(cid)
    rows = (
        (offset, compact_event(obj, result.quality))
        for offset, obj in stream_rows(path, result.quality, oversized_projection=True)
    )
    pending_by_id = OrderedDict()
    pending_fifo = deque(maxlen=1024)
    prior_reads = set()
    pre_checkpoint_reads = None
    post_window = 0
    had_ckpt = unknown_ctx = False
    previous_ts = previous_ctx = previous_model = None
    for (offset, ev), nxt in _with_next(rows):
        kind = ev["type"]
        ts = timestamp(ev.get("created_at"))
        next_ts = timestamp(nxt[1].get("created_at")) if nxt else None
        gap = (
            next_ts - ts
            if next_ts is not None and ts is not None and next_ts >= ts
            else None
        )
        if kind in ("PLANNER_RESPONSE", "CHECKPOINT"):
            projected = {k: v for k, v in ev.items() if k != "calls"}
            result.telemetry.append((offset, projected))
        if kind == "CHECKPOINT":
            result.checkpoints.append(
                {
                    "before_turn": len(result.turns),
                    "inp": ev["input_tokens"],
                    "cr": ev["cache_read_tokens"],
                    "out": ev["output_tokens"],
                    "pause_s": gap if gap is not None and gap <= 600 else None,
                    "post_ctx": None,
                    "post_hit": None,
                    "rereads": 0,
                    "unique_rereads": set(),
                }
            )
            pre_checkpoint_reads = prior_reads.copy()
            post_window = 25
            had_ckpt = True
            pending_by_id.clear()
            pending_fifo.clear()
        elif kind == "GENERIC":
            call_id = ev["call_id"]
            if call_id:
                tool = pending_by_id.pop(call_id, None)
            else:
                tool = pending_fifo.popleft() if pending_fifo else None
            if tool is None:
                result.quality["unmatched_tool_results"] += 1
                tool = "unknown"
            result.tools[tool] += ev["content_chars"]
        elif kind == "PLANNER_RESPONSE":
            for name, call_id, file_id in ev["calls"]:
                if call_id:
                    pending_by_id[call_id] = name
                    if len(pending_by_id) > 1024:
                        pending_by_id.popitem(last=False)
                        result.quality["evicted_call_ids"] += 1
                else:
                    if len(pending_fifo) == pending_fifo.maxlen:
                        result.quality["evicted_call_ids"] += 1
                    pending_fifo.append(name)
                if file_id:
                    if post_window and file_id in pre_checkpoint_reads:
                        ckpt = result.checkpoints[-1]
                        ckpt["rereads"] += 1
                        ckpt["unique_rereads"].add(file_id)
                    prior_reads.add(file_id)
            if post_window:
                post_window -= 1
                if not post_window:
                    pre_checkpoint_reads = None
            inp, cr = ev["input_tokens"], ev["cache_read_tokens"]
            if inp is None or cr is None:
                unknown_ctx = True
                previous_ctx = previous_ts = previous_model = None
                result.quality["excluded_turns_missing_context"] += 1
                continue
            ctx = inp + cr
            hit = cr / max(1, ctx)
            lat = None
            if (
                gap is not None
                and 0.1 <= gap <= 300
                and nxt
                and nxt[1]["type"] == "GENERIC"
                and ev["calls"]
                and ev["calls"][0][0] in INSTANT_TOOLS
            ):
                lat = gap
            if had_ckpt:
                result.checkpoints[-1].update(post_ctx=ctx, post_hit=hit)
            model = ev["model"]
            valid_gap = ts is not None and previous_ts is not None and ts >= previous_ts
            result.turns.append(
                {
                    "end_offset": offset,
                    "ctx": ctx,
                    "inp": inp,
                    "cr": cr,
                    "out": ev["output_tokens"],
                    "hit": hit,
                    "model": model,
                    "lat_s": lat,
                    "dt_prev_p": ts - previous_ts if valid_gap else None,
                    "delta": (
                        ctx - previous_ctx
                        if previous_ctx is not None and not had_ckpt
                        else None
                    ),
                    "had_ckpt": had_ckpt,
                    "unknown_since_previous": unknown_ctx,
                    "m_changed": bool(
                        model and previous_model and model != previous_model
                    ),
                }
            )
            previous_ts, previous_ctx, previous_model = ts, ctx, model
            had_ckpt = unknown_ctx = False
    return result


def isolated_env(td, policy):
    root = Path(td)
    for name in ("home", "anchors", "state", "tmp"):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    pf = root / "policy.json"
    # Snapshot only effective overrides. Re-serializing a full policy near the
    # reader's 16 KiB ceiling would otherwise discard valid model profiles.
    sparse = {
        key: value
        for key, value in policy.items()
        if key in _policy.DEFAULT_POLICY and value != _policy.DEFAULT_POLICY[key]
    }
    if "model_overrides" in sparse:
        sparse["model_overrides"] = {
            model: {k: v for k, v in profile.items() if k != "tiers" or v}
            for model, profile in sparse["model_overrides"].items()
        }
    encoded = json.dumps(
        sparse, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    if len(encoded) > 16384:
        raise ValueError(
            "Effective replay overrides exceed the private policy file limit"
        )
    pf.write_bytes(encoded)
    if os.name == "posix":
        os.chmod(pf, 0o600)
    env = {
        k: os.environ[k]
        for k in ("PATH", "SystemRoot", "WINDIR", "LANG", "LC_ALL")
        if k in os.environ
    }
    warning_filters = os.environ.get("PYTHONWARNINGS") or ",".join(sys.warnoptions)
    if warning_filters:
        env["PYTHONWARNINGS"] = warning_filters
    env.update(
        HOME=str(root / "home"),
        USERPROFILE=str(root / "home"),
        TMPDIR=str(root / "tmp"),
        TEMP=str(root / "tmp"),
        TMP=str(root / "tmp"),
        PYTHONDONTWRITEBYTECODE="1",
        COMPACTION_GUARD_ANCHOR_ROOT=str(root / "anchors"),
        COMPACTION_GUARD_STATE_DIR=str(root / "state"),
        COMPACTION_GUARD_POLICY_FILE=str(pf),
        COMPACTION_GUARD_DISABLE_GC="1",
    )
    return env


def _replay_worker():
    # Enter an isolated store here as well, so invoking the internal worker
    # directly cannot expose a live state or anchor tree to replayed hooks.
    policy = _policy.load_policy()
    with tempfile.TemporaryDirectory(prefix="cg-worker-") as td:
        child_env = isolated_env(td, policy)
        os.environ.clear()
        os.environ.update(child_env)
        _process_replay(td)


def _process_replay(parent):
    timings = []
    reasons = Counter()
    alerts = 0
    with tempfile.TemporaryDirectory(prefix="cg-projection-", dir=parent) as td:
        live = Path(td) / "projected.jsonl"
        with live.open("wb") as out:
            for line in sys.stdin:
                kind, item = json.loads(line)
                if kind == "event":
                    out.write(
                        (json.dumps(item, separators=(",", ":")) + "\n").encode("utf-8")
                    )
                    continue
                out.flush()
                start = time.perf_counter()
                res, codes = _guard.handle_pre_invocation(
                    dict(item, transcriptPath=str(live), workspacePaths=[td]),
                    return_meta=True,
                )
                timings.append((time.perf_counter() - start) * 1000)
                if res:
                    alerts += 1
                reasons.update(codes)
    print(json.dumps({"timings_ms": timings, "reasons": reasons, "alerts": alerts}))


def _hook_record(boundary, cid):
    t = boundary["at"]
    return {
        "hookEventName": "PreInvocation",
        "conversationId": cid,
        "nowEpoch": t if t is not None else -1,
        "replayClockUnknown": t is None,
        "modelName": boundary.get("model") or "auto",
        "reasoningTier": boundary.get("tier") or "",
        "hostVersion": boundary.get("host") or "",
        "invocationNum": boundary.get("invocation_num"),
        "initialNumSteps": boundary.get("initial_num_steps"),
    }


def attach_observed_profiles(session):
    """Use the pre-call profile only when its interval contains exactly one response."""
    turns = {turn["end_offset"]: turn for turn in session.turns}
    responses = [
        end for end, ev in session.telemetry if ev["type"] == "PLANNER_RESPONSE"
    ]
    for start, finish in boundary_pairs(session.boundaries):
        first = bisect_right(responses, start["offset"])
        last = bisect_right(responses, finish["offset"])
        if last - first != 1:
            continue
        turn = turns.get(responses[first])
        if turn is not None:
            turn.update(
                boundary_model=start["model"],
                boundary_tier=start["tier"],
                boundary_host=start["host"],
            )
            session.quality["turns_with_observed_profile"] += 1


def replay_plan(session, exact):
    cid = "replay-" + digest(session.cid)[:24]
    if exact:
        events = iter(session.telemetry)
        visible = next(events, None)
        for boundary in session.boundaries:
            if boundary["phase"] != "pre":
                continue
            while visible is not None and visible[0] <= boundary["offset"]:
                yield "event", visible[1]
                visible = next(events, None)
            yield "hook", _hook_record(boundary, cid)
    else:
        for _, ev in session.telemetry:
            if ev["type"] == "PLANNER_RESPONSE":
                # The response is not visible to this synthetic pre-invocation.
                # Its timestamp is only a start proxy. Its model was not known before the call.
                yield "hook", _hook_record({"at": timestamp(ev["created_at"])}, cid)
            yield "event", ev


def _report_child_warnings(stderr, child):
    # Only the categories leave the worker. Diagnostics may include local paths.
    for category in re.findall(r"^.*?:\d+: (\w*Warning):", stderr, re.MULTILINE):
        print(f"{category}: {child} emitted a Python warning", file=sys.stderr)


def replay(session, exact, policy):
    with tempfile.TemporaryDirectory(prefix="cg-replay-") as td:
        env = isolated_env(td, policy)
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=td) as plan:
            for item in replay_plan(session, exact):
                plan.write(json.dumps(item, separators=(",", ":")) + "\n")
            plan.seek(0)
            run = subprocess.run(
                [sys.executable, "-B", __file__, "_replay-worker"],
                stdin=plan,
                cwd=PLUGIN_ROOT,
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
    _report_child_warnings(run.stderr, "replay worker")
    return json.loads(run.stdout)


def cli_bench(policy, samples):
    if samples < 1:
        raise ValueError("cli_samples must be positive")
    with tempfile.TemporaryDirectory(prefix="cg-cli-") as td:
        env = isolated_env(td, policy)
        tx = Path(td) / "warm.jsonl"
        tx.write_text(
            json.dumps(
                {"type": "PLANNER_RESPONSE", "input_tokens": 1, "cache_read_tokens": 0}
            )
            + "\n"
        )
        req = json.dumps(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "benchmark-cli",
                "transcriptPath": str(tx),
                "modelName": "auto",
                "workspacePaths": [td],
                "nowEpoch": 1735689600,
            }
        )
        conf = json.loads((PLUGIN_ROOT / "hooks.json").read_text())["compaction-guard"]
        command = conf["PreInvocation"][0]["command"]
        times = []
        for i in range(samples + 1):
            start = time.perf_counter()
            proc = subprocess.run(
                command,
                shell=True,
                cwd=PLUGIN_ROOT,
                input=req,
                text=True,
                env=env,
                capture_output=True,
                check=True,
            )
            elapsed = (time.perf_counter() - start) * 1000
            _report_child_warnings(proc.stderr, "manifest command")
            output = json.loads(proc.stdout)
            if i:
                if output:
                    raise RuntimeError("Unexpected warm benchmark alert")
                times.append(elapsed)
    return times


def _summarize_historical(sessions):
    turns = [t for s in sessions for t in s.turns]
    ckpts = [c for s in sessions for c in s.checkpoints]
    quality = Counter()
    tools = Counter()
    for s in sessions:
        quality.update(s.quality)
        tools.update(s.tools)
    quality.pop("file_bytes", None)
    uncached = sum(t["inp"] for t in turns)
    cached = sum(t["cr"] for t in turns)
    lat_count = sum(t["lat_s"] is not None for t in turns)
    lat_buckets = {}
    bucket_rows = []
    for lo, hi, lbl in BUCKETS:
        group = [t for t in turns if lo <= t["ctx"] < hi]
        if group:
            vals = [t["lat_s"] for t in group if t["lat_s"] is not None]
            hit = sum(t["cr"] for t in group) / max(1, sum(t["ctx"] for t in group))
            p50_s = pct(vals, 0.5) if vals else None
            p90_s = pct(vals, 0.9) if vals else None
            if vals:
                lat_buckets[lbl] = p50_s
            bucket_rows.append(
                {
                    "label": lbl,
                    "turns": len(group),
                    "hit": hit,
                    "observed": len(vals),
                    "p50_s": p50_s,
                    "p90_s": p90_s,
                }
            )
    idle_rows = []
    active_hits = []
    idle_30m_hit_p50 = None
    idle_30m_cold_rate = None
    idle_30m_n = 0
    for lo, hi in ((0, 60), (60, 300), (300, 900), (900, 1800), (1800, float("inf"))):
        rows = [
            t
            for t in turns
            if t["dt_prev_p"] is not None
            and lo <= t["dt_prev_p"] < hi
            and t["ctx"] > 35000
            and not t["had_ckpt"]
            and not t["m_changed"]
        ]
        if rows:
            med_hit = pct([t["hit"] for t in rows], 0.5)
            cold_n = sum(t["hit"] < 0.2 for t in rows)
            idle_rows.append((lo, hi, len(rows), med_hit, cold_n))
            if hi <= 1800:
                active_hits.extend(t["hit"] for t in rows)
            else:
                idle_30m_n = len(rows)
                idle_30m_hit_p50 = med_hit
                idle_30m_cold_rate = cold_n / len(rows)
    pauses = [c["pause_s"] for c in ckpts if c["pause_s"] is not None]
    posts = [c["post_ctx"] for c in ckpts if c["post_ctx"] is not None]
    summary = {
        "sessions": len(sessions),
        "turns": len(turns),
        "compactions": len(ckpts),
        "input_tokens": uncached + cached,
        "cached_tokens": cached,
        "lat_count": lat_count,
        "quality": quality,
        "tools": tools,
        "buckets": bucket_rows,
        "idle_rows": idle_rows,
        "idle_active_hit_p50": pct(active_hits, 0.5) if active_hits else None,
        "idle_30m_hit_p50": idle_30m_hit_p50,
        "idle_30m_cold_rate": idle_30m_cold_rate,
        "idle_30m_n": idle_30m_n,
        "compaction_pause_p50_s": pct(pauses, 0.5) if pauses else None,
        "compaction_pause_n": len(pauses),
        "compaction_post_ctx_p50": pct(posts, 0.5) if posts else None,
        "compaction_rereads": sum(c["rereads"] for c in ckpts),
    }
    return lat_buckets, summary


def historical_report(sessions, emit=True):
    lat_buckets, summary = _summarize_historical(sessions)
    if not emit:
        return lat_buckets
    print(
        f"=== HISTORICAL BASELINE ({summary['sessions']} sessions, {summary['turns']} turns, {summary['compactions']} checkpoints) ==="
    )
    print(
        f"Input tokens={summary['input_tokens']:,} cached={summary['cached_tokens']:,}; tool-interval coverage={summary['lat_count']}/{summary['turns']}."
    )
    print(
        f"Data quality: {dict(sorted(summary['quality'].items()))}. Missing output/checkpoint counts make cost totals lower bounds."
    )
    print(
        "Intervals use response to next fast-tool result; oversized records supply telemetry only. "
        "Baseline input totals count planner turns; checkpoint charges are added to both scenario ledgers."
    )
    for bucket in summary["buckets"]:
        timing = (
            f"p50={bucket['p50_s']:.2f}s p90={bucket['p90_s']:.2f}s"
            if bucket["observed"]
            else "interval=N/A"
        )
        print(
            f" {bucket['label']}: n={bucket['turns']} hit={bucket['hit']:.1%} observed={bucket['observed']} {timing}"
        )
    print("=== CACHE OBSERVATIONS (correlations) ===")
    for lo, hi, count, med_hit, cold_n in summary["idle_rows"]:
        print(
            f" response gap [{lo},{hi})s: n={count} median_hit={med_hit:.1%}"
            f" cold_proxy={cold_n}/{count}"
        )
    if summary["compactions"]:
        p = (
            f"{summary['compaction_pause_p50_s']:.2f}s"
            if summary["compaction_pause_p50_s"] is not None
            else "N/A"
        )
        pc = (
            f"{summary['compaction_post_ctx_p50']:,.0f}"
            if summary["compaction_post_ctx_p50"] is not None
            else "N/A"
        )
        print(
            f" Checkpoint-to-next-event median interval={p} ({summary['compaction_pause_n']}/{summary['compactions']}); post_ctx_p50={pc};"
            f" post-25-turn observed file revisits={summary['compaction_rereads']}"
        )
    if sum(summary["tools"].values()):
        total = sum(summary["tools"].values())
        print(
            " Top tool output chars: "
            + ", ".join(
                f"{name}={n / total:.1%}"
                for name, n in summary["tools"].most_common(3)
            )
        )
    return lat_buckets


def simulation_report(sessions, lat_buckets, pol, emit=True):
    if emit:
        print(
            "\n=== COUNTERFACTUAL SCENARIOS (response-boundary decision proxy; matched work and assumptions) ==="
        )
        print(
            "Prices in equivalent tokens: uncached=1, cached=0.10 or 0.25, output=4. "
            "Warm hit=90%, first post-intervention turn cold, reread=3k. "
            "Compact uses +1200 input/4000 output and 25s; relay drafts an assumed 1500-token "
            "anchor using the prior context, takes 8s + 1s setup, and continue adds 300 input tokens. "
            "Idle waits until the next observed turn, excluding user think time. "
            "Post-fork checkpoint costs are replaced by modeled interventions. "
            "First observed context approximates base and can overstate it."
        )
    scenarios = [
        ("keep", "keep", 70000, 0),
        ("compact", "compact", 70000, 1),
        ("compact 90k retained", "compact", 90000, 1),
        ("compact partial adoption", "compact", 70000, 0.5),
        ("idle-relay", "idle-relay", 70000, 1),
        ("continue-relay", "continue-relay", 70000, 1),
    ]

    def run(session, strategy, retained, adoption, seed, hit=0.90):
        return simulate_policy(
            session.turns,
            session.turns[0]["ctx"],
            lat_buckets,
            t_max=pol["t_max"],
            t_cliff=pol["t_cliff"],
            max_ckpts=pol["max_ckpts"],
            escalation_step=pol["ckpt_escalation_step"],
            seed=seed,
            t_retained=retained,
            adoption=adoption,
            baseline_ckpts=session.checkpoints,
            strategy=strategy,
            warm_hit=hit,
            model_policy=lambda name, tier, host: _policy.effective_policy(
                pol, name, tier, host
            ),
        )

    relay_summary = {}
    for name, strategy, retained, adopt in scenarios:
        if name == "compact":
            name = f"{pol['t_max'] / 1000:g}k->{retained / 1000:g}k @100% adopt"
        rows = [
            run(s, strategy, retained, adopt, int(digest(s.cid)[:8], 16))
            for s in sessions
        ]

        def total(key):
            return sum(r[key] for r in rows)

        def delta(key):
            base = total("real_" + key)
            return (total("sim_" + key) - base) / base if base else 0.0

        # Seed sensitivity and a 70–98% warm-hit range are scenarios, not confidence bounds.
        sensitivity = []
        aggr_eff10 = None
        for seed, hit in ((0, 0.70), (1, 0.70), (0, 0.98), (1, 0.98)):
            alts = [
                run(
                    s, strategy, retained, adopt, int(digest(s.cid)[:8], 16) + seed, hit
                )
                for s in sessions
            ]
            denominator = total("real_eff10")
            gain = (
                (sum(a["sim_eff10"] for a in alts) - denominator) / denominator
                if denominator
                else 0.0
            )
            sensitivity.append(gain)
            if seed == 0 and hit == 0.98:
                aggr_eff10 = gain
        if strategy == "idle-relay":
            has_timing = bool(total("lat_obs_count"))
            real_wall = total("real_wall_m") if has_timing else None
            sim_wall = total("sim_wall_m") if has_timing else None
            wall_saved = (real_wall - sim_wall) if has_timing else None
            wall_saved_pct = (
                (wall_saved / real_wall) if (has_timing and real_wall) else None
            )
            relay_summary = {
                "relays": total("sim_relays"),
                "opportunities": total("opportunities"),
                "eff25_delta": delta("eff25"),
                "eff10_delta": delta("eff10"),
                "eff10_aggressive_delta": aggr_eff10,
                "real_wall_m": real_wall,
                "sim_wall_m": sim_wall,
                "wall_saved_m": wall_saved,
                "wall_saved_pct": wall_saved_pct,
            }
        if emit:
            if total("lat_obs_count"):
                timing = f"covered intervals + setup={total('real_wall_m'):.3f}m->{total('sim_wall_m'):.3f}m"
            else:
                timing = "covered intervals=N/A"
            print(
                f" [{name}] sim_ckpts={total('sim_ckpts')} relays={total('sim_relays')} "
                f"opportunities={total('opportunities')} eff10={delta('eff10'):+.1%} eff25={delta('eff25'):+.1%} "
                f"eff10_scenarios=[{min(sensitivity):+.1%},{max(sensitivity):+.1%}] {timing} "
                f"bucket_fallback_n={total('unscaled_latency_samples')}"
            )
    return relay_summary


def build_matrix(sessions, policy):
    by_bucket = defaultdict(list)
    for session in sessions:
        for turn in session.turns:
            if turn["lat_s"] is not None:
                by_bucket[bucket_label(turn["ctx"])].append(turn["lat_s"])
    medians = {label: pct(values, 0.5) for label, values in by_bucket.items()}
    threshold_keys = ("t_max", "t_cliff", "max_ckpts")
    thresholds = {key: policy[key] for key in threshold_keys}
    thresholds["escalation_step"] = policy["ckpt_escalation_step"]
    return sensitivity_matrix(
        sessions,
        medians,
        lambda model, tier, host: _policy.effective_policy(policy, model, tier, host),
        thresholds,
    )


def print_matrix(matrix, as_json=False):
    if as_json:
        print(json.dumps(matrix, indent=2, allow_nan=False))
        return
    print("\n=== SENSITIVITY MATRIX AND BREAK-EVEN POINT ===")
    if "source" in matrix:
        print(matrix["source"])
    print(matrix["basis"])
    print(matrix["break_even_basis"])
    if "boundary_evidence" in matrix:
        print(matrix["boundary_evidence"])
    print(
        "100% adoption at eligible alerts. Rates, token budgets and setup seconds per intervention:"
    )
    for name, a in matrix["assumptions"].items():
        print(
            f" {name}: warm={a['warm_hit']:.0%}, reread={a['reread_tokens']}, "
            f"anchor={a['anchor_tokens']}, compact retained={a['t_retained']}, "
            f"compact pause={a['compact_pause_s']}s, anchor write={a['anchor_write_s']}s, "
            f"relay setup={a['relay_setup_s']}s"
        )
    print(
        "profile | strategy | net eff10 | net eff25 | net interval s | "
        "eff10 first turn [crossed/eligible] | interval first turn [crossed/eligible]"
    )

    def point(stats):
        value = stats["median_first_turn"]
        label = "n/a" if value is None else format(value, "g")
        return f"{label} [{stats['crossed']}/{stats['eligible']}]"

    for row in matrix["rows"]:
        seconds = row["net_interval_seconds"]
        interval = "n/a" if seconds is None else format(seconds, "+g")
        print(
            f"{row['profile']} | {row['strategy']} | {row['net_eff10']:+,.1f} | "
            f"{row['net_eff25']:+,.2f} | {interval} | {point(row['break_even_eff10'])} | "
            f"{point(row['break_even_interval_seconds'])}"
        )


def example_matrix():
    """Six synthetic turns, 90% cache hits, 100 output tokens and a 1s proxy each."""
    session = Session("synthetic-example")
    previous = None
    for ctx in (65000, 261000, 272000, 281000, 287000, 290000):
        uncached = ctx // 10
        session.turns.append(
            {
                "ctx": ctx,
                "inp": uncached,
                "cr": ctx - uncached,
                "out": 100,
                "model": "fixture",
                "lat_s": 1.0,
                "dt_prev_p": 3 if previous else None,
                "delta": ctx - previous if previous is not None else None,
            }
        )
        previous = ctx
    report = build_matrix([session], _policy.DEFAULT_POLICY)
    report["source"] = (
        "Synthetic six-turn example; no user transcripts, paired trials or bills."
    )
    return report


def cmd_analyze(args):
    matrix_only = getattr(args, "matrix_json", False)
    card_md = getattr(args, "card_md", "") or ""
    card_svg = getattr(args, "card_svg", "") or ""
    if card_md == "-" and card_svg == "-":
        raise ValueError("Only one of --card-md or --card-svg may write to stdout ('-').")
    card_stdout = card_md == "-" or card_svg == "-"
    quiet_report = matrix_only or card_stdout
    diagnostics = sys.stderr if quiet_report else sys.stdout
    root = os.path.abspath(os.path.expanduser(args.brain_dir or BRAIN_DIR))
    pol = _policy.load_policy()
    replay_policy = dict(pol)
    replay_policy["record_hook_events"] = False
    if getattr(args, "all_signals", False):
        replay_policy.update(enable_idle_ttl_alert=True, enable_model_switch_alert=True)
    captures = getattr(args, "hook_events", "")
    requested = list(dict.fromkeys(args.cids))
    schedules, capture_stats = (
        load_hook_events(captures, requested) if captures else ({}, Counter())
    )
    sessions = []
    for cid in requested:
        path = find_transcript(cid, root, prefer_full=not captures)
        if not path:
            print(
                "[WARN] One selected conversation has no readable transcript",
                file=diagnostics,
            )
            continue
        session = collect_session(cid, path)
        if captures and Path(path).name == "transcript.jsonl":
            session.boundaries = valid_hook_schedule(
                schedules.get(cid, []), session.quality["file_bytes"], capture_stats
            )
            attach_observed_profiles(session)
        elif captures:
            capture_stats["missing_primary_transcript"] += 1
        if session.turns or session.checkpoints or session.boundaries:
            sessions.append(session)
        elif any(v for k, v in session.quality.items() if k != "file_bytes"):
            print(
                f"Skipped session with no eligible turns; quality={dict(session.quality)}",
                file=diagnostics,
            )
    if not sessions or not any(s.turns for s in sessions):
        print(
            "No valid turns found in the specified conversation IDs.", file=diagnostics
        )
        return 1
    matrix = build_matrix(sessions, pol)
    if captures:
        matrix["boundary_evidence"] = (
            "Captured offsets are checked for order and range only. They cannot verify transcript "
            "identity after same-length replacement. Profiles assume the original transcript."
        )
    if matrix_only:
        print_matrix(matrix, as_json=True)
        return 0
    buckets, hist_summary = _summarize_historical(sessions)
    if not card_stdout:
        historical_report(sessions, emit=True)
    relay_summary = simulation_report(
        [s for s in sessions if s.turns], buckets, pol, emit=not card_stdout
    )
    if not card_stdout:
        print_matrix(matrix)
    lats = []
    n_alerts = 0
    reasons = Counter()
    durations = []
    missing_sessions = 0
    for session in sessions:
        if captures and not session.boundaries:
            missing_sessions += 1
            continue
        info = replay(session, bool(captures), replay_policy)
        n_alerts += info["alerts"]
        reasons.update(info["reasons"])
        lats.extend(info["timings_ms"])
        durations.extend(measured_intervals(session.boundaries))
    basis = (
        "observed Hook offsets, transcript identity unverified"
        if captures
        else "response proxy, invocation clock approximated and pre-call model unknown"
    )
    if not card_stdout:
        print(f"\n=== HOOK REPLAY ({basis}; {len(lats)} invocations) ===")
        if captures:
            print(
                f"Source boundary quality={dict(capture_stats)}, unmatched sessions={missing_sessions}/{len(sessions)}"
            )
            if durations:
                samples = [v for _, v in durations]
                print(
                    f"Observed pre→post latency n={len(samples)}/{len(lats)} p50={pct(samples, 0.5):.3f}s p95={pct(samples, 0.95):.3f}s"
                )
                strata = defaultdict(list)
                for boundary, seconds in durations:
                    key = tuple(
                        boundary[field] or "unknown"
                        for field in ("host", "model", "tier")
                    )
                    strata[key].append(seconds)
                for (host, model, tier), values in sorted(strata.items()):
                    print(
                        f" host={host} model={model} tier={tier} n={len(values)} "
                        f"p50={pct(values, 0.5):.3f}s p95={pct(values, 0.95):.3f}s"
                    )
        if lats:
            print(
                f" In-process Hook Latency : p50={pct(lats, 0.5):.2f}ms, p95={pct(lats, 0.95):.2f}ms, p99={pct(lats, 0.99):.2f}ms"
            )
            print(
                f" Non-empty Invocations   : {n_alerts}/{len(lats)} ({n_alerts / len(lats):.2%} alert rate)"
            )
        print(f" Per-reason counts       : {dict(reasons)}")
        if getattr(args, "cli_bench", False):
            times = cli_bench(replay_policy, args.cli_samples)
            print(
                f" Full Subprocess CLI (n={len(times)}): p50={pct(times, 0.5):.2f}ms, "
                f"p95={pct(times, 0.95):.2f}ms, p99={pct(times, 0.99):.2f}ms"
            )
    if card_md or card_svg:
        hook_summary = {
            "invocations": len(lats),
            "alerts": n_alerts,
            "p50_ms": pct(lats, 0.5) if lats else None,
            "p99_ms": pct(lats, 0.99) if lats else None,
        }
        card = build_card_summary(
            _policy.VERSION, hist_summary, relay_summary, matrix, hook_summary
        )
        if card_md:
            write_card_output(card_md, render_markdown_card(card))
            if card_md != "-":
                print(
                    f"Wrote privacy-safe Markdown benchmark card ({Path(card_md).name}).",
                    file=diagnostics,
                )
        if card_svg:
            write_card_output(card_svg, render_svg_card(card))
            if card_svg != "-":
                print(
                    f"Wrote privacy-safe SVG benchmark card ({Path(card_svg).name}).",
                    file=diagnostics,
                )
    return 0


def main():
    if sys.argv[1:] == ["_replay-worker"]:
        _replay_worker()
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brain-dir", default="", help="Local transcript root")
    sub = parser.add_subparsers(dest="cmd", required=True)
    list_cmd = sub.add_parser(
        "list", help="List local sessions by size or observed context"
    )
    list_cmd.add_argument("--top", type=int, default=12)
    list_cmd.add_argument("--mode", choices=("fast", "scan"), default="scan")
    analyze = sub.add_parser(
        "analyze",
        help="Project selected conversations, replay hooks, and compare strategies",
    )
    analyze.add_argument("--cids", nargs="+", required=True)
    analyze.add_argument("--all-signals", action="store_true")
    analyze.add_argument(
        "--matrix-json",
        action="store_true",
        help="Print only modeled sensitivity and break-even JSON",
    )
    analyze.add_argument(
        "--card-md",
        default="",
        metavar="PATH",
        help="Write a privacy-safe Markdown summary card to PATH (or - for stdout)",
    )
    analyze.add_argument(
        "--card-svg",
        default="",
        metavar="PATH",
        help="Write a privacy-safe SVG report card to PATH (or - for stdout)",
    )
    analyze.add_argument(
        "--hook-events",
        default="",
        metavar="JSONL",
        help="Local captured lifecycle boundaries, offsets refer to transcript.jsonl",
    )
    analyze.add_argument("--cli-bench", action="store_true")
    analyze.add_argument("--cli-samples", type=int, default=30)
    example = sub.add_parser(
        "example", help="Run a synthetic six-turn sensitivity example"
    )
    example.add_argument(
        "--matrix-json", action="store_true", help="Print machine-readable results"
    )
    measured = sub.add_parser(
        "calibrate",
        help="Compare observed matched trial arms per host, model, tier and context bucket",
    )
    measured.add_argument("--observations", required=True, metavar="JSONL")
    measured.add_argument("--min-pairs", type=int, default=5)
    args = parser.parse_args()
    if os.name == "nt":
        for _stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8")
                except Exception:
                    pass
    try:
        if args.cmd == "example":
            print_matrix(example_matrix(), args.matrix_json)
            return 0
        if args.cmd == "list":
            return cmd_list(args)
        if args.cmd == "analyze":
            return cmd_analyze(args)
        print(
            json.dumps(
                calibration(args.observations, args.min_pairs),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(
            f"Benchmark failed ({type(exc).__name__}): verify selected local files and options.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
