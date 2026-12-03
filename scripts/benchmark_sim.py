"""Causal, workload-conditioned cost ledgers for offline Compaction Guard comparisons."""

from collections import defaultdict
from dataclasses import dataclass
import random
from statistics import median

BUCKETS = [
    (0, 100000, "0-100k"),
    (100000, 200000, "100-200k"),
    (200000, 260000, "200-260k"),
    (260000, 300000, "260-300k"),
    (300000, 400000, "300-400k"),
    (400000, float("inf"), "400k+"),
]
STRATEGIES = ("keep", "compact", "idle-relay", "continue-relay")


def bucket_label(ctx):
    return next(label for lo, hi, label in BUCKETS if lo <= ctx < hi)


class Ledger:
    def __init__(self):
        self.inp = self.cr = self.out = 0
        self.seconds = 0.0

    def charge(self, inp, cr, out, seconds=None):
        self.inp += inp
        self.cr += cr
        self.out += out
        if seconds is not None:
            self.seconds += seconds

    def observed(self, record, time_key):
        self.charge(
            record.get("inp") or 0,
            record.get("cr") or 0,
            record.get("out") or 0,
            record.get(time_key),
        )

    def scaled_equivalent(self, cache_denominator):
        return cache_denominator * (self.inp + 4 * self.out) + self.cr

    def equivalent(self, cache_weight):
        return int(self.inp + cache_weight * self.cr + 4 * self.out)


@dataclass(frozen=True)
class Assumptions:
    warm_hit: float
    reread_tokens: int
    anchor_tokens: int
    t_retained: int
    compact_pause_s: float
    anchor_write_s: float
    relay_setup_s: float


PROFILES = {
    "conservative": Assumptions(0.70, 10000, 2500, 90000, 40, 15, 2),
    "base": Assumptions(0.90, 3000, 1500, 70000, 25, 8, 1),
    "aggressive": Assumptions(0.98, 1000, 800, 50000, 12, 3, 0.5),
}


class Recovery:
    """Track the first cumulative break-even after a modeled intervention."""

    def __init__(self):
        self.calls = 0
        self.cost_turn = None
        self.seconds_turn = None
        self.complete_time = True

    def sample(self, actual, simulated):
        if self.cost_turn is None and actual.scaled_equivalent(
            10
        ) >= simulated.scaled_equivalent(10):
            self.cost_turn = self.calls
        if self.seconds_turn is None and actual.seconds >= simulated.seconds:
            self.seconds_turn = self.calls


def _checkpoint_positions(turns, checkpoints):
    positioned = defaultdict(list)
    common = []
    legacy_positions = iter(i for i, t in enumerate(turns) if t.get("had_ckpt"))
    for ckpt in checkpoints:
        pos = ckpt.get("before_turn")
        if pos is None:
            pos = next(legacy_positions, None)
        if type(pos) is int and 0 <= pos <= len(turns):
            positioned[pos].append(ckpt)
        else:
            # Legacy callers may supply totals without positions. Never remove an
            # observed cost from the comparison when its ordering is unknown.
            common.append(ckpt)
    return positioned, common


def simulate_policy(
    turns_seq,
    base_t_sys,
    lat_by_bucket,
    *,
    t_max=260000,
    t_retained=70000,
    adoption=1.0,
    baseline_ckpts=None,
    strategy="compact",
    seed=1,
    t_cliff=300000,
    max_ckpts=3,
    warm_hit=0.90,
    anchor_tokens=1500,
    reread_tokens=3000,
    compact_pause_s=25.0,
    relay_setup_s=1.0,
    anchor_write_s=8.0,
    escalation_step=3,
    model_policy=None,
    track_recovery=False,
):
    """A choice at boundary i can see only previously paid turns and preceding checkpoints.

    before_turn is the zero-based index of the next call. An out-of-position
    checkpoint has a cost common to both strategies. After divergence, token
    deltas and output work are workload proxies. Reported time covers observed
    response-to-tool intervals plus stated setup assumptions, not session wall time.
    """
    if strategy not in STRATEGIES or not 0 <= adoption <= 1 or not 0 <= warm_hit <= 1:
        raise ValueError("Invalid strategy, adoption, or warm hit rate")
    turns = list(turns_seq)
    timed, common = _checkpoint_positions(turns, baseline_ckpts or [])
    actual, simulated = Ledger(), Ledger()
    for ckpt in common:
        actual.observed(ckpt, "pause_s")
        simulated.observed(ckpt, "pause_s")

    rng = random.Random(seed)
    prior_ctx = None
    known_checkpoints = watermark_level = last_ckpt_alert = 0
    interventions = opportunities = 0
    actual_sum = simulated_sum = 0
    previous_model = None
    missed_latency_buckets = 0
    recovery = Recovery() if track_recovery else None
    for i, turn in enumerate(turns):
        for ckpt in timed[i]:
            actual.observed(ckpt, "pause_s")
            if recovery and interventions and ckpt.get("pause_s") is None:
                recovery.complete_time = False
            if not interventions:
                simulated.observed(ckpt, "pause_s")
                known_checkpoints += 1
                prior_ctx = None
                watermark_level = 0
        # A legacy had_ckpt flag still suppresses a stale previous context when no costs were supplied.
        if turn.get("had_ckpt") and not timed[i] and not interventions:
            known_checkpoints += 1
            prior_ctx = None
            watermark_level = 0

        if turn.get("unknown_since_previous") and not interventions:
            prior_ctx = None
        current_max, current_cliff = t_max, t_cliff
        checkpoint_limit, checkpoint_step = max_ckpts, escalation_step
        decision_model = turn.get("boundary_model") or previous_model
        if model_policy is not None and decision_model:
            active = model_policy(
                decision_model,
                turn.get("boundary_tier", ""),
                turn.get("boundary_host", ""),
            )
            current_max, current_cliff = active["t_max"], active["t_cliff"]
            checkpoint_limit, checkpoint_step = (
                active["max_ckpts"],
                active["ckpt_escalation_step"],
            )
        level = 0
        if prior_ctx is not None:
            if prior_ctx >= max(current_max, current_cliff):
                level = 2
            elif prior_ctx >= current_max:
                level = 1
        ckpt_alert = known_checkpoints >= checkpoint_limit and (
            not last_ckpt_alert
            or known_checkpoints >= last_ckpt_alert + checkpoint_step
        )
        alert = level > watermark_level or ckpt_alert
        watermark_level = max(watermark_level, level)
        if ckpt_alert:
            last_ckpt_alert = known_checkpoints
        intervened = False
        if alert and strategy != "keep":
            opportunities += 1
            intervened = rng.random() < adoption

        actual.observed(turn, "lat_s")
        actual_sum += turn["ctx"]
        if intervened:
            interventions += 1
            known_checkpoints = watermark_level = last_ckpt_alert = 0
            observed_ctx = prior_ctx or base_t_sys
            summary_cached = int(observed_ctx * warm_hit)
            if strategy == "compact":
                simulated.charge(
                    observed_ctx - summary_cached + 1200,
                    summary_cached,
                    4000,
                    compact_pause_s,
                )
                new_prefix = max(base_t_sys, t_retained) + reread_tokens
            else:
                # Both relays must draft an anchor. Creating idle sends no prompt.
                # This matched-workload scenario resumes idle only at the next
                # observed turn; continue additionally supplies a short instruction.
                simulated.charge(
                    observed_ctx - summary_cached,
                    summary_cached,
                    anchor_tokens,
                    anchor_write_s + relay_setup_s,
                )
                new_prefix = base_t_sys + anchor_tokens + reread_tokens
                if strategy == "continue-relay":
                    new_prefix += 300
            simulated_ctx = int(new_prefix + max(0, turn.get("delta") or 0))
        elif interventions:
            simulated_ctx = max(
                base_t_sys, (prior_ctx or base_t_sys) + (turn.get("delta") or 0)
            )
        else:
            simulated_ctx = turn["ctx"]

        if not interventions:
            simulated.observed(turn, "lat_s")
        else:
            # Use cold/warm assumptions as scenarios, never as an observed cache reset.
            model = turn.get("model")
            switched = model and previous_model and model != previous_model
            gap = turn.get("dt_prev_p")
            cold = intervened or switched or (gap is not None and gap >= 1800)
            cached = 0 if cold else int(simulated_ctx * warm_hit)
            delay = turn.get("lat_s")
            if delay is not None and bucket_label(turn["ctx"]) != bucket_label(
                simulated_ctx
            ):
                observed = lat_by_bucket.get(bucket_label(turn["ctx"]))
                alternate = lat_by_bucket.get(bucket_label(simulated_ctx))
                if observed and alternate is not None:
                    delay *= alternate / observed
                else:
                    missed_latency_buckets += 1
            simulated.charge(
                simulated_ctx - cached, cached, turn.get("out") or 0, delay
            )
        if recovery and interventions:
            recovery.calls += 1
            if turn.get("lat_s") is None or missed_latency_buckets:
                recovery.complete_time = False
            recovery.sample(actual, simulated)
        simulated_sum += simulated_ctx
        prior_ctx = simulated_ctx
        previous_model = turn.get("model")

    for ckpt in timed[len(turns)]:
        actual.observed(ckpt, "pause_s")
        if recovery and interventions and ckpt.get("pause_s") is None:
            recovery.complete_time = False
        if not interventions:
            simulated.observed(ckpt, "pause_s")
    result = {
        "strategy": strategy,
        "diverged": bool(interventions),
        "interventions": interventions,
        "opportunities": opportunities,
        "sim_ckpts": interventions if strategy == "compact" else 0,
        "sim_relays": interventions if strategy.endswith("-relay") else 0,
        "real_eff10": actual.equivalent(0.10),
        "sim_eff10": simulated.equivalent(0.10),
        "real_eff25": actual.equivalent(0.25),
        "sim_eff25": simulated.equivalent(0.25),
        "real_wall_m": actual.seconds / 60,
        "sim_wall_m": simulated.seconds / 60,
        "real_avg_ctx": actual_sum / max(1, len(turns)),
        "sim_avg_ctx": simulated_sum / max(1, len(turns)),
        "sim_hit": simulated.cr / max(1, simulated.inp + simulated.cr),
        "lat_obs_count": sum(t.get("lat_s") is not None for t in turns),
        "turn_count": len(turns),
        "unpositioned_checkpoints": len(common),
        "unscaled_latency_samples": missed_latency_buckets,
    }
    if recovery:
        for denominator, name in ((10, "net_eff10"), (4, "net_eff25")):
            result[name] = (
                actual.scaled_equivalent(denominator)
                - simulated.scaled_equivalent(denominator)
            ) / denominator
    if recovery and recovery.calls:
        recovery.sample(actual, simulated)  # includes any trailing checkpoint
        result["recovery"] = {
            "turns": recovery.calls,
            "cost_turn": recovery.cost_turn,
            "seconds_turn": recovery.seconds_turn if recovery.complete_time else None,
            "complete_time": recovery.complete_time,
        }
    return result


def _break_even_summary(traces, field):
    crossed = [trace[field] for trace in traces if trace[field] is not None]
    return {
        "eligible": len(traces),
        "crossed": len(crossed),
        "median_first_turn": median(crossed) if crossed else None,
    }


def sensitivity_matrix(sessions, latencies, policy_for_model, thresholds):
    """Compare each strategy with keep on identical observed workloads."""
    rows = []
    for profile, assumptions in PROFILES.items():
        for strategy in STRATEGIES[1:]:
            results = [
                simulate_policy(
                    session.turns,
                    session.turns[0]["ctx"],
                    latencies,
                    strategy=strategy,
                    baseline_ckpts=session.checkpoints,
                    model_policy=policy_for_model,
                    track_recovery=True,
                    **thresholds,
                    **vars(assumptions),
                )
                for session in sessions
                if session.turns
            ]
            traces = [r["recovery"] for r in results if r["diverged"]]
            timed = [trace for trace in traces if trace["complete_time"]]
            seconds = None
            if timed and len(timed) == len(traces):
                seconds = round(
                    sum((r["real_wall_m"] - r["sim_wall_m"]) * 60 for r in results), 6
                )
            rows.append(
                {
                    "profile": profile,
                    "strategy": strategy,
                    "interventions": sum(r["interventions"] for r in results),
                    "net_eff10": round(sum(r["net_eff10"] for r in results), 1),
                    "net_eff25": round(sum(r["net_eff25"] for r in results), 2),
                    "net_interval_seconds": seconds,
                    "break_even_eff10": _break_even_summary(traces, "cost_turn"),
                    "break_even_interval_seconds": _break_even_summary(
                        timed, "seconds_turn"
                    ),
                }
            )
    return {
        "basis": "Modeled matched workload. Net = keep minus strategy. eff10/eff25: "
        "uncached input + 0.10/0.25 * cached input + 4 * output, in equivalent tokens. "
        "Time covers fast-tool intervals and setup only, excluding hook startup and host scheduling. "
        "No bill or human-time measurement.",
        "break_even_basis": "First cumulative net >= 0; turn 1 includes the first intervention. "
        "Median is among sessions crossing within their trace. No future extrapolation. "
        "Time requires all affected turns and checkpoint pauses and matched latency buckets.",
        "assumptions": {
            name: vars(profile).copy() for name, profile in PROFILES.items()
        },
        "adoption": 1.0,
        "rows": rows,
    }


def simulate_260k_70k(turns_seq, base_t_sys, lat_by_bucket):
    return simulate_policy(turns_seq, base_t_sys, lat_by_bucket)
