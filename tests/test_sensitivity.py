"""Check the public sensitivity matrix against single-turn arithmetic and a synthetic trace."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from child_runtime import child_environment, run_child

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import benchmark_my_logs as bench
import benchmark_sim as sim
import policy


class SensitivityTest(unittest.TestCase):
    def test_first_crossing_uses_fractional_cost_and_counts_equality(self):
        actual, alternate = sim.Ledger(), sim.Ledger()
        recovery = sim.Recovery()
        alternate.charge(0, 1, 0, 1)
        recovery.calls = 1
        recovery.sample(actual, alternate)
        self.assertIsNone(
            recovery.cost_turn
        )  # A 0.1-token deficit cannot round to zero.
        self.assertIsNone(recovery.seconds_turn)
        actual.charge(0, 1, 0, 1)
        recovery.calls = 2
        recovery.sample(actual, alternate)
        self.assertEqual((recovery.cost_turn, recovery.seconds_turn), (2, 2))
        alternate.charge(1000, 0, 0, 9)
        recovery.calls = 3
        recovery.sample(actual, alternate)
        self.assertEqual((recovery.cost_turn, recovery.seconds_turn), (2, 2))

    def test_empty_and_all_zero_workloads_have_no_intervention_or_payback(self):
        session = bench.Session(
            "zero",
            turns=[
                {
                    "ctx": 0,
                    "inp": 0,
                    "cr": 0,
                    "out": 0,
                    "lat_s": None,
                    "model": "M",
                }
            ],
        )
        for inputs in ([], [session]):
            matrix = bench.build_matrix(inputs, policy.DEFAULT_POLICY)
            self.assertEqual(len(matrix["rows"]), 9)
            for row in matrix["rows"]:
                self.assertEqual(row["interventions"], 0)
                self.assertEqual((row["net_eff10"], row["net_eff25"]), (0, 0))
                self.assertIsNone(row["net_interval_seconds"])
                self.assertEqual(
                    row["break_even_eff10"],
                    {
                        "eligible": 0,
                        "crossed": 0,
                        "median_first_turn": None,
                    },
                )

    def test_example_cli_and_real_analyze_share_the_engine(self):
        with tempfile.TemporaryDirectory() as td:
            sandbox = Path(td)
            logs = sandbox / "brain" / "example" / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            with (logs / "transcript.jsonl").open("w") as stream:
                for i, ctx in enumerate(
                    (65000, 261000, 272000, 281000, 287000, 290000)
                ):
                    response = dict(
                        type="PLANNER_RESPONSE",
                        created_at=f"2025-01-01T00:00:{i*3:02}Z",
                        input_tokens=ctx // 10,
                        cache_read_tokens=ctx - ctx // 10,
                        output_tokens=100,
                        model="fixture",
                        tool_calls=[{"name": "read_file", "id": str(i)}],
                    )
                    result = dict(
                        type="GENERIC",
                        created_at=f"2025-01-01T00:00:{i*3+1:02}Z",
                        tool_call_id=str(i),
                        content="done",
                    )
                    for event in (response, result):
                        stream.write(json.dumps(event) + "\n")
            env = child_environment(Path(td))

            def public(*args):
                run = run_child(
                    [
                        sys.executable,
                        "-B",
                        "-W",
                        "default",
                        str(SCRIPTS / "benchmark_my_logs.py"),
                        *args,
                        "--matrix-json",
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(run.stderr, "")
                return json.loads(run.stdout)

            example = public("example")
            measured = public(
                "--brain-dir", str(sandbox / "brain"), "analyze", "--cids", "example"
            )
        self.assertIn("Synthetic", example.pop("source"))
        self.assertEqual(example, measured)
        idle = [r for r in example["rows"] if r["strategy"] == "idle-relay"]
        self.assertEqual(
            [r["profile"] for r in idle], ["conservative", "base", "aggressive"]
        )
        self.assertEqual([r["net_eff10"] for r in idle], [-94145.0, 24745.0, 70404.8])
        self.assertEqual([r["net_eff25"] for r in idle], [-1287.5, 103787.5, 144104.0])
        self.assertEqual(
            [r["break_even_eff10"]["median_first_turn"] for r in idle], [None, 4, 3]
        )
        self.assertEqual([r["net_interval_seconds"] for r in idle], [None, -9.0, -3.5])
        self.assertEqual(
            [r["break_even_interval_seconds"]["eligible"] for r in idle], [0, 1, 1]
        )


if __name__ == "__main__":
    unittest.main()
