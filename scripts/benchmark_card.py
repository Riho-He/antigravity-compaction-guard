"""Render privacy-safe aggregate benchmark cards in Markdown and SVG.

Cards contain aggregate numeric metrics only: zero conversation IDs, workspace
paths, file names, model identifiers, or transcript text.
"""

import os
from pathlib import Path
import stat
import sys
from xml.sax.saxutils import escape

REPO_URL = "https://github.com/Riho-He/antigravity-compaction-guard"


def _fmt_tokens(count):
    value = float(count or 0)
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}B"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{int(round(value))}"


def _fmt_pct_delta(delta):
    if delta is None:
        return "N/A"
    return f"{delta:+.1%}"


def _fmt_seconds(value):
    if value is None:
        return "N/A"
    return f"{value:.1f} s"


def _fmt_minutes(value):
    if value is None:
        return "N/A"
    if abs(value) >= 120:
        return f"{value / 60.0:.1f} h ({value:.1f} m)"
    return f"{value:.1f} m"


def _fmt_break_even(turn, crossed, eligible):
    if not eligible:
        return "N/A"
    if turn is None:
        return f"not crossed (0/{eligible})"
    return f"turn {turn:g} ({crossed}/{eligible} sessions)"


def build_card_summary(version, historical, relay, matrix, hook_replay):
    """Build a sanitized aggregate-only payload for Markdown and SVG rendering."""
    base_be = {"median_first_turn": None, "crossed": 0, "eligible": 0}
    aggr_be = {"median_first_turn": None, "crossed": 0, "eligible": 0}
    for row in (matrix or {}).get("rows", []):
        if row.get("strategy") == "idle-relay":
            if row.get("profile") == "base":
                base_be = row.get("break_even_eff10", base_be)
            elif row.get("profile") == "aggressive":
                aggr_be = row.get("break_even_eff10", aggr_be)

    invocations = int(hook_replay.get("invocations", 0))
    alerts = int(hook_replay.get("alerts", 0))
    silent_rate = (
        (invocations - alerts) / invocations if invocations > 0 else None
    )

    return {
        "version": str(version),
        "sessions": int(historical.get("sessions", 0)),
        "turns": int(historical.get("turns", 0)),
        "input_tokens": int(historical.get("input_tokens", 0)),
        "cached_tokens": int(historical.get("cached_tokens", 0)),
        "compactions": int(historical.get("compactions", 0)),
        "compaction_pause_p50_s": historical.get("compaction_pause_p50_s"),
        "compaction_post_ctx_p50": historical.get("compaction_post_ctx_p50"),
        "compaction_rereads": int(historical.get("compaction_rereads", 0)),
        "buckets": [
            {
                "label": str(b["label"]),
                "turns": int(b["turns"]),
                "hit": float(b["hit"]),
                "observed": int(b["observed"]),
                "p50_s": b.get("p50_s"),
                "p90_s": b.get("p90_s"),
            }
            for b in historical.get("buckets", [])
        ],
        "idle_active_hit_p50": historical.get("idle_active_hit_p50"),
        "idle_30m_hit_p50": historical.get("idle_30m_hit_p50"),
        "idle_30m_cold_rate": historical.get("idle_30m_cold_rate"),
        "idle_30m_n": int(historical.get("idle_30m_n", 0)),
        "relay": {
            "relays": int(relay.get("relays", 0)),
            "opportunities": int(relay.get("opportunities", 0)),
            "eff25_delta": relay.get("eff25_delta"),
            "eff10_delta": relay.get("eff10_delta"),
            "eff10_aggressive_delta": relay.get("eff10_aggressive_delta"),
            "real_wall_m": relay.get("real_wall_m"),
            "sim_wall_m": relay.get("sim_wall_m"),
            "wall_saved_m": relay.get("wall_saved_m"),
            "wall_saved_pct": relay.get("wall_saved_pct"),
        },
        "break_even": {
            "base_turn": base_be.get("median_first_turn"),
            "base_crossed": int(base_be.get("crossed", 0)),
            "base_eligible": int(base_be.get("eligible", 0)),
            "aggressive_turn": aggr_be.get("median_first_turn"),
            "aggressive_crossed": int(aggr_be.get("crossed", 0)),
            "aggressive_eligible": int(aggr_be.get("eligible", 0)),
        },
        "hook": {
            "invocations": invocations,
            "alerts": alerts,
            "silent_rate": silent_rate,
            "p50_ms": hook_replay.get("p50_ms"),
            "p99_ms": hook_replay.get("p99_ms"),
        },
    }


def render_markdown_card(summary):
    """Render a copy-paste-ready, privacy-safe GitHub Flavored Markdown card."""
    relay = summary["relay"]
    hook = summary["hook"]
    be = summary["break_even"]

    if relay["real_wall_m"] is not None and relay["sim_wall_m"] is not None:
        wait_before = f"{relay['real_wall_m']:.1f} min"
        wait_after = f"{relay['sim_wall_m']:.1f} min"
        saved_m = relay["wall_saved_m"] or 0.0
        saved_pct = relay["wall_saved_pct"] or 0.0
        wait_impact = f"{-saved_pct:+.1%} ({_fmt_minutes(saved_m)} saved)" if saved_m >= 0 else f"{-saved_pct:+.1%} ({_fmt_minutes(-saved_m)} added)"
    else:
        wait_before = "N/A"
        wait_after = "N/A"
        wait_impact = "No tool-interval samples"

    if summary["compactions"] > 0:
        pause_txt = _fmt_seconds(summary["compaction_pause_p50_s"])
        ckpt_before = f"{summary['compactions']} stalls ({pause_txt} med., {summary['compaction_rereads']} revisits)"
        ckpt_after = f"{relay['relays']} revision-pinned relays"
    else:
        ckpt_before = "0 built-in compactions"
        ckpt_after = f"{relay['relays']} revision-pinned relays"

    if summary["idle_30m_n"] > 0 and summary["idle_30m_hit_p50"] is not None:
        active_txt = (
            f"{summary['idle_active_hit_p50']:.1%}"
            if summary["idle_active_hit_p50"] is not None
            else "N/A"
        )
        idle_line = (
            f"Active `<30m` med. hit `{active_txt}` -> `30m+` med. hit "
            f"`{summary['idle_30m_hit_p50']:.1%}` (`{summary['idle_30m_cold_rate']:.1%}` cold, n={summary['idle_30m_n']})"
        )
    else:
        idle_line = "No `30m+` idle gaps observed in selected sessions"

    hook_perf = (
        f"P50 `{hook['p50_ms']:.2f} ms` / P99 `{hook['p99_ms']:.2f} ms`"
        if hook["p50_ms"] is not None and hook["p99_ms"] is not None
        else "N/A"
    )
    silent_txt = (
        f"`{hook['silent_rate']:.2%}` silent ({hook['alerts']}/{hook['invocations']} alerts)"
        if hook["silent_rate"] is not None
        else "N/A"
    )

    lines = [
        f"### Compaction Guard v{summary['version']} — Local Benchmark Card",
        "",
        (
            f"> **{summary['sessions']} sessions** · **{summary['turns']:,} turns** · "
            f"**{_fmt_tokens(summary['input_tokens'])} input tokens** · "
            f"**{summary['compactions']} built-in compactions** *(privacy-safe aggregate stats only)*"
        ),
        "",
        "| Metric | Baseline (`keep`) | Compaction Guard (`idle-relay`) | Impact |",
        "| --- | ---: | ---: | --- |",
        f"| Covered tool-interval + setup | {wait_before} | {wait_after} | {wait_impact} |",
        f"| Token cost @25% cache (`eff25`, 90% warm) | Baseline | {_fmt_pct_delta(relay['eff25_delta'])} | Counterfactual replay |",
        f"| Token cost @10% cache (`eff10`, 90% / 98% warm) | Baseline | {_fmt_pct_delta(relay['eff10_delta'])} / {_fmt_pct_delta(relay['eff10_aggressive_delta'])} | Break-even: {_fmt_break_even(be['base_turn'], be['base_crossed'], be['base_eligible'])} |",
        f"| Built-in compactions & revisits | {ckpt_before} | {ckpt_after} | Structured 5-section handoffs |",
        f"| Hook latency & quietness | — | {hook_perf} | {silent_txt} |",
        "",
        f"- **Idle KV-Cache**: {idle_line}",
    ]

    if summary["buckets"]:
        lines.extend([
            "",
            "| Context bucket | Turns | Cache hit | Interval P50 | Interval P90 |",
            "| --- | ---: | ---: | ---: | ---: |",
        ])
        for bucket in summary["buckets"]:
            lines.append(
                f"| `{bucket['label']}` | {bucket['turns']:,} | {bucket['hit']:.1%} | "
                f"{_fmt_seconds(bucket['p50_s'])} | {_fmt_seconds(bucket['p90_s'])} |"
            )

    lines.extend([
        "",
        f"*Generated locally by `scripts/benchmark_my_logs.py` ([Compaction Guard]({REPO_URL})) — aggregate metrics only; zero transcript text, paths, or session IDs.*",
    ])
    return "\n".join(lines) + "\n"


def render_svg_card(summary):
    """Render a self-contained dark-slate SVG report card for community sharing."""
    relay = summary["relay"]
    hook = summary["hook"]
    be = summary["break_even"]

    subtitle = (
        f"{summary['sessions']} sessions · {summary['turns']:,} turns · "
        f"{_fmt_tokens(summary['input_tokens'])} input tokens · "
        f"{summary['compactions']} built-in compactions"
    )

    # KPI 1: Wait time saved
    if relay["wall_saved_pct"] is not None and relay["wall_saved_m"] is not None:
        kpi1_val = f"{-relay['wall_saved_pct']:+.1%}"
        if relay["wall_saved_m"] >= 0:
            kpi1_sub = f"~{_fmt_minutes(relay['wall_saved_m'])} saved"
        else:
            kpi1_sub = f"~{_fmt_minutes(-relay['wall_saved_m'])} added"
        kpi1_color = "#34D399" if relay["wall_saved_m"] >= 0 else "#FBBF24"
    else:
        kpi1_val = "N/A"
        kpi1_sub = "No interval samples"
        kpi1_color = "#94A3B8"

    # KPI 2: Token cost delta
    kpi2_val = f"{_fmt_pct_delta(relay['eff25_delta'])} eff25"
    kpi2_sub = f"eff10 @98%: {_fmt_pct_delta(relay['eff10_aggressive_delta'])}"

    # KPI 3: Compactions & relays
    kpi3_val = f"{summary['compactions']} stalls"
    if summary["compactions"] > 0:
        pause_txt = _fmt_seconds(summary["compaction_pause_p50_s"])
        kpi3_sub = f"{pause_txt} med · {summary['compaction_rereads']} revisits"
    else:
        kpi3_sub = f"{relay['relays']} relays simulated"

    # KPI 4: Hook overhead
    if hook["p50_ms"] is not None and hook["p99_ms"] is not None:
        kpi4_val = f"{hook['p50_ms']:.2f} ms P50"
        silent_part = (
            f"{hook['silent_rate']:.1%} silent"
            if hook["silent_rate"] is not None
            else "N/A"
        )
        kpi4_sub = f"P99 {hook['p99_ms']:.2f} ms · {silent_part}"
    else:
        kpi4_val = "N/A"
        kpi4_sub = "0 invocations"

    # Bucket bar chart (up to 6 buckets)
    buckets = summary["buckets"][:6]
    timed = [b for b in buckets if b.get("p90_s") is not None]
    bar_rows = []
    if timed:
        max_p90 = max(max(b["p90_s"] for b in timed), 1.0)
        palette = ["#10B981", "#22D3EE", "#38BDF8", "#F59E0B", "#F97316", "#EF4444"]
        for idx, bucket in enumerate(buckets):
            y = 228 + idx * 28
            p90 = bucket.get("p90_s")
            label = escape(bucket["label"])
            bar_rows.append(
                f'  <text x="116" y="{y + 13}" text-anchor="end" class="mono" font-size="11" fill="#CBD5E1">{label}</text>'
            )
            if p90 is not None:
                width = max(8, int(round((p90 / max_p90) * 285)))
                color = palette[min(idx, len(palette) - 1)]
                val_txt = escape(f"{p90:.1f}s (P50 {bucket['p50_s']:.1f}s)")
                bar_rows.append(
                    f'  <rect x="126" y="{y}" width="{width}" height="18" rx="4" fill="{color}"/>'
                )
                bar_rows.append(
                    f'  <text x="{134 + width}" y="{y + 13}" class="mono" font-size="10.5" fill="#E2E8F0">{val_txt}</text>'
                )
            else:
                bar_rows.append(
                    f'  <text x="126" y="{y + 13}" class="mono" font-size="10.5" fill="#64748B">N/A (n={bucket["turns"]})</text>'
                )
    else:
        bar_rows.append(
            '  <text x="36" y="268" class="sans" font-size="12" fill="#94A3B8">No tool-interval latency samples observed in selected sessions.</text>'
        )

    # Right snapshot panel values
    active_hit_txt = (
        f"{summary['idle_active_hit_p50']:.1%}"
        if summary["idle_active_hit_p50"] is not None
        else "N/A"
    )
    if summary["idle_30m_n"] > 0 and summary["idle_30m_hit_p50"] is not None:
        idle_30m_txt = f"{summary['idle_30m_hit_p50']:.1%} ({summary['idle_30m_cold_rate']:.0%} cold)"
    else:
        idle_30m_txt = "No 30m+ gaps"

    be_base_txt = _fmt_break_even(
        be["base_turn"], be["base_crossed"], be["base_eligible"]
    )
    be_aggr_txt = _fmt_break_even(
        be["aggressive_turn"], be["aggressive_crossed"], be["aggressive_eligible"]
    )

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 440" width="880" height="440" role="img" aria-label="Compaction Guard Local Benchmark Card">',
        "  <defs>",
        '    <linearGradient id="bg" x1="0" y1="0" x2="880" y2="440" gradientUnits="userSpaceOnUse">',
        '      <stop offset="0%" stop-color="#0B1220"/>',
        '      <stop offset="100%" stop-color="#0F172A"/>',
        "    </linearGradient>",
        "    <style>",
        '      .sans { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }',
        '      .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }',
        "    </style>",
        "  </defs>",
        '  <rect x="1" y="1" width="878" height="438" rx="16" fill="url(#bg)" stroke="#1E293B" stroke-width="2"/>',
        # Header
        '  <circle cx="34" cy="34" r="6" fill="#10B981"/>',
        '  <text x="48" y="40" class="sans" font-size="18" font-weight="700" fill="#F8FAFC">Compaction Guard · Local Benchmark Card</text>',
        f'  <text x="28" y="61" class="sans" font-size="12" fill="#94A3B8">{escape(subtitle)}</text>',
        '  <rect x="688" y="22" width="164" height="28" rx="14" fill="#132A3E" stroke="#1E4B6E" stroke-width="1"/>',
        f'  <text x="770" y="40" text-anchor="middle" class="mono" font-size="11" font-weight="600" fill="#38BDF8">v{escape(summary["version"])} · Privacy-Safe</text>',
        '  <line x1="28" y1="76" x2="852" y2="76" stroke="#1E293B" stroke-width="1"/>',
        # 4 KPI Cards
        '  <rect x="28" y="92" width="197" height="82" rx="10" fill="#111C31" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="42" y="114" class="sans" font-size="10.5" font-weight="700" fill="#94A3B8">WAIT TIME (IDLE-RELAY)</text>',
        f'  <text x="42" y="143" class="mono" font-size="20" font-weight="700" fill="{kpi1_color}">{escape(kpi1_val)}</text>',
        f'  <text x="42" y="163" class="sans" font-size="11" fill="#CBD5E1">{escape(kpi1_sub)}</text>',
        '  <rect x="237" y="92" width="197" height="82" rx="10" fill="#111C31" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="251" y="114" class="sans" font-size="10.5" font-weight="700" fill="#94A3B8">TOKEN COST DELTA</text>',
        f'  <text x="251" y="143" class="mono" font-size="18" font-weight="700" fill="#38BDF8">{escape(kpi2_val)}</text>',
        f'  <text x="251" y="163" class="sans" font-size="11" fill="#CBD5E1">{escape(kpi2_sub)}</text>',
        '  <rect x="446" y="92" width="197" height="82" rx="10" fill="#111C31" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="460" y="114" class="sans" font-size="10.5" font-weight="700" fill="#94A3B8">BUILT-IN COMPACTIONS</text>',
        f'  <text x="460" y="143" class="mono" font-size="20" font-weight="700" fill="#FBBF24">{escape(kpi3_val)}</text>',
        f'  <text x="460" y="163" class="sans" font-size="11" fill="#CBD5E1">{escape(kpi3_sub)}</text>',
        '  <rect x="655" y="92" width="197" height="82" rx="10" fill="#111C31" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="669" y="114" class="sans" font-size="10.5" font-weight="700" fill="#94A3B8">HOOK OVERHEAD</text>',
        f'  <text x="669" y="143" class="mono" font-size="18" font-weight="700" fill="#C4B5FD">{escape(kpi4_val)}</text>',
        f'  <text x="669" y="163" class="sans" font-size="11" fill="#CBD5E1">{escape(kpi4_sub)}</text>',
        # Lower left: Context bucket latency
        '  <rect x="28" y="190" width="516" height="206" rx="10" fill="#0E1729" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="42" y="213" class="sans" font-size="10.5" font-weight="700" letter-spacing="0.6" fill="#94A3B8">OBSERVED INTERVAL LATENCY BY CONTEXT (P90)</text>',
        *bar_rows,
        # Lower right: Cache & break-even snapshot
        '  <rect x="556" y="190" width="296" height="206" rx="10" fill="#0E1729" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="572" y="213" class="sans" font-size="10.5" font-weight="700" letter-spacing="0.6" fill="#94A3B8">CACHE &amp; RELAY SNAPSHOT</text>',
        '  <text x="572" y="242" class="sans" font-size="11.5" fill="#94A3B8">Active (&lt;30m) med. cache hit</text>',
        f'  <text x="836" y="242" text-anchor="end" class="mono" font-size="12" font-weight="700" fill="#34D399">{escape(active_hit_txt)}</text>',
        '  <text x="572" y="270" class="sans" font-size="11.5" fill="#94A3B8">30m+ idle med. hit</text>',
        f'  <text x="836" y="270" text-anchor="end" class="mono" font-size="12" font-weight="700" fill="#FCA5A5">{escape(idle_30m_txt)}</text>',
        '  <line x1="572" y1="286" x2="836" y2="286" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="572" y="310" class="sans" font-size="11.5" fill="#94A3B8">Simulated relays / alerts</text>',
        f'  <text x="836" y="310" text-anchor="end" class="mono" font-size="12" font-weight="700" fill="#E2E8F0">{relay["relays"]} / {relay["opportunities"]}</text>',
        '  <text x="572" y="338" class="sans" font-size="11.5" fill="#94A3B8">Break-even (90% warm)</text>',
        f'  <text x="836" y="338" text-anchor="end" class="mono" font-size="11" font-weight="600" fill="#38BDF8">{escape(be_base_txt)}</text>',
        '  <text x="572" y="366" class="sans" font-size="11.5" fill="#94A3B8">Break-even (98% warm)</text>',
        f'  <text x="836" y="366" text-anchor="end" class="mono" font-size="11" font-weight="600" fill="#34D399">{escape(be_aggr_txt)}</text>',
        # Footer
        '  <line x1="28" y1="408" x2="852" y2="408" stroke="#1E293B" stroke-width="1"/>',
        '  <text x="28" y="427" class="sans" font-size="10.5" fill="#64748B">Aggregate metrics only · Zero transcript text, paths, or session IDs</text>',
        '  <text x="852" y="427" text-anchor="end" class="mono" font-size="10.5" fill="#38BDF8">github.com/Riho-He/antigravity-compaction-guard</text>',
        "</svg>",
    ]
    return "\n".join(parts) + "\n"


def write_card_output(destination, content):
    """Write card content to stdout ('-') or a regular non-symlink file."""
    if destination == "-":
        sys.stdout.write(content)
        return
    target = Path(os.path.expanduser(destination))
    if target.is_symlink():
        raise ValueError("Refusing to write benchmark card through a symbolic link.")
    if os.name == "nt" and target.exists():
        st = os.lstat(str(target))
        if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise ValueError("Refusing to write benchmark card through a symbolic link.")
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(str(target), flags, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
