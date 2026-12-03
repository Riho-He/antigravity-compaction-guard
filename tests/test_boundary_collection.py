"""Observe only the structured, explicitly enabled Hook boundary fields."""

import json
import os
import sys
import tempfile
import unittest
from child_runtime import child_environment, run_child
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BoundaryCollectionTest(unittest.TestCase):
    def test_manifest_pre_and_opt_in_post_feed_the_benchmark(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            private = folder / "store"
            env = {
                **child_environment(td),
                "COMPACTION_GUARD_ANCHOR_ROOT": str(private),
            }
            cid = "fixture-measure"
            log = folder / "brain" / cid / ".system_generated/logs/transcript.jsonl"
            log.parent.mkdir(parents=True)
            log.write_bytes(b"")
            manifest = json.loads((ROOT / "hooks.json").read_text())["compaction-guard"]

            def invoke(phase, now):
                req = dict(
                    conversationId=cid,
                    workspacePaths=[td],
                    transcriptPath=str(log),
                    modelName="A",
                    reasoningTier="high",
                    initialNumSteps=0,
                    invocationNum=0,
                    nowEpoch=now,
                    lastUserInput="PRIVATE_TEXT_MARKER",
                )
                command = (
                    manifest[phase][0]["command"]
                    if phase in manifest
                    else "python3 ./scripts/guard.py --event PostInvocation"
                )
                result = run_child(
                    command,
                    shell=True,
                    cwd=ROOT,
                    input=json.dumps(req),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(json.loads(result.stdout), {})

            invoke("PreInvocation", 1700000000)
            self.assertFalse((private / ".observations").exists())
            env["COMPACTION_GUARD_RECORD_HOOK_EVENTS"] = "1"
            invoke("PreInvocation", 1700000001)
            log.write_bytes(
                b'{"type":"PLANNER_RESPONSE","input_tokens":8000,"cache_read_tokens":1000,"model":"A"}\n'
            )
            invoke("PostInvocation", 1700000003)
            files = list((private / ".observations").glob("*.jsonl"))
            self.assertEqual(len(files), 1)
            rows = [json.loads(s) for s in files[0].read_text().splitlines()]
            self.assertEqual(
                [r["phase"] for r in rows], ["PreInvocation", "PostInvocation"]
            )
            self.assertEqual([r["offset"] for r in rows], [0, log.stat().st_size])
            self.assertTrue(
                all(
                    r["conversation_id"] != cid
                    and r["model"] == "A"
                    and r["reasoning_tier"] == "high"
                    for r in rows
                )
            )
            self.assertNotIn("PRIVATE_TEXT_MARKER", files[0].read_text())
            if os.name == "posix":
                self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
            result = run_child(
                [
                    sys.executable,
                    "-B",
                    str(ROOT / "scripts/benchmark_my_logs.py"),
                    "--brain-dir",
                    str(folder / "brain"),
                    "analyze",
                    "--cids",
                    cid,
                    "--hook-events",
                    str(files[0]),
                ],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("2.00", result.stdout)
            self.assertNotIn("PRIVATE_TEXT_MARKER", result.stdout)


if __name__ == "__main__":
    unittest.main()
