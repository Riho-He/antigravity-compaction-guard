"""Regression tests for read-only replay, causal decision boundaries and matched observations."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from child_runtime import child_environment
from unittest import mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import benchmark_my_logs as bench
import benchmark_data as data
import policy


def turn(ctx, previous=None):
    return {
        "ctx": ctx,
        "inp": ctx,
        "cr": 0,
        "out": 10,
        "lat_s": 0.6,
        "delta": ctx - previous if previous is not None else None,
        "model": "A",
        "hit": 0,
        "dt_prev_p": 1 if previous is not None else None,
        "had_ckpt": False,
        "m_changed": False,
    }


def response(ctx, at=None, **fields):
    return {
        "type": "PLANNER_RESPONSE",
        "input_tokens": ctx,
        "cache_read_tokens": 0,
        "output_tokens": 3,
        "model": "A",
        "created_at": at,
        **fields,
    }


def row(obj):
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


class BenchmarkRegression(unittest.TestCase):
    def test_causal_ledger_and_common_costs(self):
        seq = [turn(n) for n in (60000, 65000, 75000, 310000)]
        self.assertEqual(bench.simulate_policy(seq, 60000, {})["interventions"], 0)
        seq.append(turn(312000, 310000))
        ckpt = {"before_turn": 1, "inp": 80000, "cr": 100, "out": 10, "pause_s": 2}
        for strategy in ("keep", "compact", "idle-relay", "continue-relay"):
            baseline = bench.simulate_policy(seq, 60000, {}, strategy=strategy)
            charged = bench.simulate_policy(
                seq, 60000, {}, strategy=strategy, baseline_ckpts=[ckpt]
            )
            self.assertEqual(charged["real_eff10"] - baseline["real_eff10"], 80050)
            self.assertEqual(charged["sim_eff10"] - baseline["sim_eff10"], 80050)
            self.assertEqual(charged["interventions"], int(strategy != "keep"))
        zero = bench.simulate_policy(seq, 60000, {}, adoption=0, baseline_ckpts=[ckpt])
        for key in ("eff10", "eff25", "wall_m", "avg_ctx"):
            self.assertEqual(zero["real_" + key], zero["sim_" + key])
        interrupted = bench.simulate_policy(
            seq, 60000, {}, baseline_ckpts=[dict(ckpt, before_turn=4)]
        )
        self.assertEqual(interrupted["interventions"], 0)
        endings = [
            bench.simulate_policy(seq, 60000, {}, adoption=p)["interventions"]
            for p in (0, 0.5, 0.8, 1)
        ]
        self.assertEqual(endings, [0, 1, 1, 1])

    def test_completed_rows_and_bad_counters(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "x"
            large = row({"type": "GENERIC", "content": "large-tool-output" * 1024})
            path.write_bytes(
                large
                + row(response(50, output_tokens="unavailable"))
                + row(response(-1))
                + row(response(80, cache_read_tokens=float("inf")))
                + row(response(70))
                + b'{"type":"CHECKPOINT"}'
            )
            with mock.patch.object(data, "ROW_BYTES", 256):
                session = bench.collect_session("test", path)
            self.assertEqual(session.quality["oversized_rows"], 1)
            self.assertTrue(session.quality["incomplete_tail"])
            self.assertEqual(session.quality["invalid_output_tokens"], 1)
            self.assertEqual(session.quality["invalid_input_tokens"], 1)
            self.assertEqual(session.quality["invalid_cache_read_tokens"], 1)
            self.assertEqual(len(session.turns), 2)
            self.assertFalse(session.checkpoints)
            self.assertNotIn("large-tool-output", repr(session))
            records, stats = bench.iter_jsonl_safe(path)
            self.assertTrue(stats["incomplete_tail"])
            self.assertEqual(len(records), 5)

    def test_isolated_replay_and_cli_keep_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            anchor_root = root / "real"
            anchor_root.mkdir(mode=0o700)
            state = root / "state-override"
            state.mkdir(mode=0o755)
            pf = anchor_root / "policy.json"
            pf.write_text(json.dumps({"t_max": 200000}))
            pf.chmod(0o600)
            sentinels = []
            for name in (".bindings", ".relays"):
                directory = anchor_root / name
                directory.mkdir(mode=0o700)
                obj = directory / (
                    "binding-fixture.json"
                    if name == ".bindings"
                    else "relay-fixture.json"
                )
                obj.write_text('{"task":"sentinel"}')
                obj.chmod(0o600)
                os.utime(obj, (1, 1))
                sentinels.append(obj)
            (state / "state-other").write_text("owner")

            def snapshot():
                return sorted(
                    (
                        str(p.relative_to(root)),
                        p.stat().st_mode,
                        p.stat().st_mtime_ns,
                        p.read_bytes() if p.is_file() else None,
                    )
                    for base in (anchor_root, state)
                    for p in [base] + list(base.rglob("*"))
                )

            dp = root / "brain/cid/.system_generated/logs"
            dp.mkdir(parents=True)
            tx = dp / "transcript.jsonl"
            tx.write_bytes(
                row(response(220000, "2025-01-01T00:00:00Z")) + row(response(220000))
            )
            env = {
                **child_environment(root),
                "COMPACTION_GUARD_ANCHOR_ROOT": str(anchor_root),
                "COMPACTION_GUARD_STATE_DIR": str(state),
                "COMPACTION_GUARD_POLICY_FILE": str(pf),
            }
            with mock.patch.dict(os.environ, env, clear=True):
                before = snapshot()
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    result = bench.cmd_analyze(
                        argparse.Namespace(
                            brain_dir=str(root / "brain"),
                            cids=["cid"],
                            cli_bench=True,
                            cli_samples=2,
                            all_signals=True,
                        )
                    )
                self.assertEqual(result, 0)
                self.assertEqual(snapshot(), before)
                self.assertEqual(os.environ["COMPACTION_GUARD_STATE_DIR"], str(state))
            self.assertIn("'CONTEXT_WATERMARK': 1", out.getvalue())
            self.assertNotIn("IDLE_TTL", out.getvalue())
            self.assertIn("Full Subprocess CLI (n=2)", out.getvalue())

    def test_hook_offsets_and_measured_latency(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rows"
            first = row(response(310000))
            p.write_bytes(first + row(response(50000)))
            session = bench.collect_session("sample", p)
            h = Path(td) / "bounds"
            common = dict(
                conversation_id=data.digest("sample"),
                model="B",
                reasoning_tier="high",
                host_version="1",
                invocation_num=0,
            )
            h.write_bytes(
                row(dict(common, phase="PreInvocation", offset=0, at=10))
                + row(dict(common, phase="PostInvocation", offset=len(first), at=13))
                + row(dict(common, phase="PreInvocation", offset=len(first), at=15))
            )
            by_cid, stats = data.load_hook_events(h, ["sample"])
            session.boundaries = data.valid_hook_schedule(
                by_cid["sample"], p.stat().st_size, stats
            )
            self.assertEqual(
                [m[0] for m in bench.replay_plan(session, True)],
                ["hook", "event", "hook"],
            )
            self.assertEqual(data.measured_intervals(session.boundaries)[0][1], 3)
            self.assertEqual(data.valid_hook_schedule(by_cid["sample"], 1, stats), [])
            self.assertEqual(stats["unaligned_traces"], 1)

    def test_exact_host_model_and_tier_drive_observed_replay_and_simulation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "transcript.jsonl"
            first = row(response(175000))
            path.write_bytes(first + first)
            session = bench.collect_session("sample", path)

            def boundary(phase, offset, num, model):
                return dict(
                    phase=phase,
                    offset=offset,
                    invocation_num=num,
                    at=20 + num,
                    model=model,
                    tier="high",
                    host="build-2",
                )

            session.boundaries = [
                boundary("pre", 0, 1, "A"),
                boundary("post", len(first), 1, "A"),
                boundary("pre", len(first), 2, "B"),
                boundary("post", len(first) * 2, 2, "B"),
            ]
            pol = dict(
                policy.DEFAULT_POLICY,
                model_overrides={
                    "B": {"hosts": {"build-2": {"tiers": {"high": {"t_max": 170000}}}}}
                },
            )

            def effective(model, tier, host):
                return policy.effective_policy(pol, model, tier, host)

            self.assertEqual(
                bench.simulate_policy(session.turns, 50000, {}, model_policy=effective)[
                    "interventions"
                ],
                0,
            )
            bench.attach_observed_profiles(session)
            self.assertEqual(
                bench.simulate_policy(session.turns, 50000, {}, model_policy=effective)[
                    "interventions"
                ],
                1,
            )
            self.assertEqual(
                bench.replay(session, True, pol)["reasons"], {"CONTEXT_WATERMARK": 1}
            )
            ambiguous = bench.collect_session("sample", path)
            ambiguous.boundaries = [
                boundary("pre", 0, 1, "B"),
                boundary("post", len(first) * 2, 1, "B"),
            ]
            bench.attach_observed_profiles(ambiguous)
            self.assertTrue(all("boundary_model" not in t for t in ambiguous.turns))

    def test_paired_observations_group_by_host_model_and_tier(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "observations"
            common = dict(
                pair_id="pair1",
                model="A",
                host_version="1",
                reasoning_tier="high",
                ctx=280000,
                started_at=100,
                input_tokens=300,
                cache_read_tokens=4,
                output_tokens=2,
            )
            base = dict(common, strategy="keep", finished_at=106)
            alternate = dict(common, strategy="idle-relay", finished_at=103)
            p.write_bytes(
                row(base)
                + row(alternate)
                + row(dict(alternate, reasoning_tier="low"))
                + row(dict(base, pair_id="duplicate")) * 2
                + row(dict(alternate, pair_id="duplicate"))
            )
            report = data.calibration(p, 2)
            self.assertEqual(len(report["groups"]), 1)
            group = report["groups"][0]
            self.assertEqual(group["pairs"], 1)
            self.assertFalse(group["meets_min_pairs"])
            self.assertEqual(group["elapsed_delta_seconds"]["p50"], -3)
            self.assertEqual(report["quality"]["duplicate_arms"], 1)
            self.assertEqual(report["quality"]["unmatched_alternatives"], 2)

    def test_privacy_safe_markdown_and_svg_card_export(self):
        import xml.etree.ElementTree as ET

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            secret_cid = "secret-session-id-9999"
            dp = root / "brain" / secret_cid / ".system_generated/logs"
            dp.mkdir(parents=True)
            tx = dp / "transcript.jsonl"
            tx.write_bytes(
                row(
                    response(
                        65000,
                        "2025-01-01T00:00:00Z",
                        cache_read_tokens=58000,
                        model="PRIVATE-MODEL-X",
                        content="TOP_SECRET_PROMPT_TEXT",
                        tool_calls=[{"name": "read_file", "id": "c1"}],
                    )
                )
                + row(
                    {
                        "type": "GENERIC",
                        "call_id": "c1",
                        "created_at": "2025-01-01T00:00:08Z",
                        "content": "TOP_SECRET_FILE_BODY",
                    }
                )
                + row(
                    response(
                        280000,
                        "2025-01-01T00:40:00Z",
                        cache_read_tokens=10000,
                        model="PRIVATE-MODEL-X",
                        tool_calls=[{"name": "read_file", "id": "c2"}],
                    )
                )
                + row(
                    {
                        "type": "GENERIC",
                        "call_id": "c2",
                        "created_at": "2025-01-01T00:40:45Z",
                        "content": "TOP_SECRET_FILE_BODY",
                    }
                )
                + row(
                    response(
                        290000,
                        "2025-01-01T00:41:00Z",
                        cache_read_tokens=260000,
                        model="PRIVATE-MODEL-X",
                    )
                )
            )
            md_path = root / "out" / "card.md"
            svg_path = root / "out" / "card.svg"
            env = child_environment(root)
            with mock.patch.dict(os.environ, env, clear=True):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = bench.cmd_analyze(
                        argparse.Namespace(
                            brain_dir=str(root / "brain"),
                            cids=[secret_cid],
                            card_md=str(md_path),
                            card_svg=str(svg_path),
                        )
                    )
                self.assertEqual(rc, 0)
            md_text = md_path.read_text(encoding="utf-8")
            svg_text = svg_path.read_text(encoding="utf-8")
            ET.fromstring(svg_text)
            for artifact in (md_text, svg_text):
                self.assertNotIn(secret_cid, artifact)
                self.assertNotIn("TOP_SECRET_PROMPT_TEXT", artifact)
                self.assertNotIn("TOP_SECRET_FILE_BODY", artifact)
                self.assertNotIn("PRIVATE-MODEL-X", artifact)
                self.assertNotIn(str(root), artifact)
                self.assertIn("Compaction Guard", artifact)
            self.assertIn("| Metric | Baseline (`keep`) |", md_text)
            self.assertIn("30m+", md_text)
            self.assertIn("`100.0%` cold", md_text)
            self.assertIn("Privacy-Safe", svg_text)
            self.assertIn("45.0s (P50 45.0s)", svg_text)

            # Stdout mode ('-') writes only the card without mixing full report text
            with mock.patch.dict(os.environ, env, clear=True):
                out_md = io.StringIO()
                with contextlib.redirect_stdout(out_md):
                    rc = bench.cmd_analyze(
                        argparse.Namespace(
                            brain_dir=str(root / "brain"),
                            cids=[secret_cid],
                            card_md="-",
                        )
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(out_md.getvalue().startswith("### Compaction Guard"))
                self.assertNotIn("=== HISTORICAL BASELINE", out_md.getvalue())

            # Refuses to write through a symlink
            link = root / "linked.svg"
            symlink_created = False
            try:
                link.symlink_to(svg_path)
                symlink_created = True
            except OSError:
                if os.name != "nt":
                    raise
            if symlink_created:
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(ValueError):
                        bench.cmd_analyze(
                            argparse.Namespace(
                                brain_dir=str(root / "brain"),
                                cids=[secret_cid],
                                card_svg=str(link),
                            )
                        )


if __name__ == "__main__":
    unittest.main()
