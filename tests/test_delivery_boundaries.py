"""Workspace-scoped digest reads, receiver acknowledgments, and maintenance isolation."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch
from child_runtime import child_environment, run_child, split_shell_command

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import anchor  # noqa: E402 (unpacked plugin scripts)
import private_store  # noqa: E402
import delivery  # noqa: E402


def draft(value):
    return "\n\n".join(f"## {i}. Section {i}\n{value} {i}" for i in range(1, 6))


class DeliveryBoundaries(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cg-delivery-")
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.workspace = home / "work tree '甲' & billing"
        self.workspace.mkdir()
        self.other = home / "other"
        self.other.mkdir()
        self.root = home / "private"
        self.origin = 1700000000
        env = patch.dict(
            os.environ,
            {
                **child_environment(home),
                "COMPACTION_GUARD_ANCHOR_ROOT": str(self.root),
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        self.saved = anchor.write_anchor(
            str(self.workspace), draft("synthetic"), now_epoch=self.origin
        )
        self.digest = self.saved["digest"]

    def bind(self, cid, **extra):
        record = dict(
            workspace_path=str(self.workspace),
            workspace_id=self.saved["workspace_id"],
            task="default",
            digest=self.digest,
            anchor_rev=1,
        )
        anchor.write_binding(cid, dict(record, **extra))

    def cli(self, args, *, cwd=None, payload=None, env=None, shell=False):
        result = run_child(
            args,
            cwd=cwd or self.other,
            env=dict(os.environ, **(env or {})),
            text=True,
            input=json.dumps(payload) if payload is not None else None,
            capture_output=True,
            timeout=10,
            shell=shell,
        )
        self.assertEqual(result.stderr, "", result.stderr)
        return result.returncode, json.loads(result.stdout)

    def read(self, *options, cwd=None, env=None):
        return self.cli(
            [
                sys.executable,
                "-B",
                str(SCRIPTS / "anchor.py"),
                "read-ref",
                self.digest,
                *options,
            ],
            cwd=cwd,
            env=env,
        )

    def hook(self, cid, offset, event="PreInvocation"):
        code, result = self.cli(
            [sys.executable, "-B", str(SCRIPTS / "guard.py"), "--event", event],
            payload=dict(
                conversationId=cid,
                workspacePaths=[str(self.workspace)],
                nowEpoch=self.origin + offset,
            ),
        )
        self.assertEqual(code, 0)
        return [
            step["systemMessage"]["systemMessage"]
            for step in result.get("injectSteps", [])
        ]

    def test_lost_offer_retried_once_per_interval_across_processes_and_ack_is_target_scoped(
        self,
    ):
        self.bind("left")
        self.bind("right")
        with ThreadPoolExecutor(2) as pool:
            simultaneous = list(
                pool.map(
                    lambda e: self.hook("left", 0, e), ["SessionStart", "PreInvocation"]
                )
            )
        self.assertEqual(sum(map(len, simultaneous)), 1)
        self.assertEqual(self.hook("left", 59), [])
        (repeated,) = self.hook("left", 60)
        self.assertEqual(anchor.load_binding("left")["delivery_state"], "offered")
        # Use the exact shell-escaped command from an unrelated cwd.
        shell_command = repeated.splitlines()[-1]
        self.assertTrue(os.path.isabs(split_shell_command(shell_command)[2]))
        if os.name == "nt":
            code, read = self.cli(shell_command, shell=True)
        else:
            code, read = self.cli(["/bin/sh", "-c", shell_command])
        self.assertEqual(code, 0)
        self.assertTrue(read["acknowledged"])
        self.assertIn("synthetic 5", read["body"])
        self.assertEqual(anchor.load_binding("left")["delivery_state"], "acknowledged")
        self.assertIsNone(anchor.load_binding("right").get("acknowledged_at"))
        first_ack = anchor.load_binding("left")["acknowledged_at"]
        if os.name == "nt":
            self.assertTrue(self.cli(shell_command, shell=True)[1]["acknowledged"])
        else:
            self.assertTrue(self.cli(["/bin/sh", "-c", shell_command])[1]["acknowledged"])
        self.assertEqual(first_ack, anchor.load_binding("left")["acknowledged_at"])
        self.assertEqual(self.hook("left", 3600), [])
        self.assertEqual(len(self.hook("right", 0)), 1)

    def test_closed_output_pipe_preserves_offer_and_next_successful_read_acknowledges(
        self,
    ):
        self.bind("closed")
        (message,) = self.hook("closed", 0)
        command = split_shell_command(message.splitlines()[-1])
        read_end, write_end = os.pipe()
        os.close(read_end)
        with os.fdopen(write_end, "wb") as out:
            failed = run_child(
                command, cwd=self.other, stdout=out, stderr=-1, timeout=10
            )
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(anchor.load_binding("closed")["delivery_state"], "offered")
        self.assertEqual(len(self.hook("closed", 60)), 1)
        rc, result = self.cli(command)
        self.assertEqual(rc, 0)
        self.assertTrue(result["acknowledged"])
        self.assertEqual(
            anchor.load_binding("closed")["delivery_state"], "acknowledged"
        )

    def test_replaced_binding_after_output_returns_nonzero_without_second_json(self):
        self.bind("changed", operation_id="a" * 64, lineage_id="one")
        script = """
import sys
sys.path.insert(0, sys.argv.pop(1))
import anchor, delivery
original = delivery.acknowledge_reference
def replace_then_commit(ref, receipt):
    record = anchor.load_binding("changed")
    record["operation_id"] = "b" * 64
    anchor.write_binding("changed", record)
    return original(ref, receipt)
delivery.acknowledge_reference = replace_then_commit
sys.exit(anchor.main())
"""
        result = run_child(
            [
                sys.executable,
                "-B",
                "-W",
                "default",
                "-c",
                script,
                str(SCRIPTS),
                "read-ref",
                self.digest,
                "--workspace",
                str(self.workspace),
                "--target-cid",
                "changed",
            ],
            cwd=self.other,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not committed", result.stderr)
        wire = json.loads(result.stdout)
        self.assertTrue(wire["acknowledgment_requires_exit_zero"])
        self.assertIn("synthetic 5", wire["body"])
        self.assertNotIn("acknowledged_at", anchor.load_binding("changed"))

    def test_ignore_or_lose_all_three_offers_then_manual_recovery_remains(self):
        self.bind("ignore")
        self.assertEqual(
            [len(self.hook("ignore", t)) for t in (0, 30, 60, 120, 3000)],
            [1, 0, 1, 1, 0],
        )
        self.assertEqual(anchor.load_binding("ignore")["offer_count"], 3)
        self.assertTrue(
            self.read("--workspace", str(self.workspace), "--target-cid", "ignore")[1][
                "acknowledged"
            ]
        )

    def test_continue_in_prompt_is_one_offer_and_early_read_does_not_claim_an_unbound_target(
        self,
    ):
        env = {"ANTIGRAVITY_CONVERSATION_ID": "early"}
        code, unbound = self.read("--workspace", str(self.workspace), env=env)
        self.assertEqual(code, 0)
        self.assertFalse(unbound["acknowledged"])
        self.bind(
            "early",
            inlined_in_prompt=True,
            delivery_state="offered",
            offer_count=1,
            last_offered_at=self.origin,
            delivered_digest=self.digest,
        )
        self.assertEqual(self.hook("early", 1), [])
        self.assertEqual(len(self.hook("early", 60)), 1)
        self.assertTrue(
            self.read("--workspace", str(self.workspace), env=env)[1]["acknowledged"]
        )
        self.assertEqual(self.hook("early", 1000), [])

    def test_scoped_manual_cross_workspace_opt_in_never_consumes_a_binding(self):
        self.bind("source")
        self.assertTrue(self.read(cwd=self.workspace)[1]["ok"])
        code, wrong = self.read()
        self.assertNotEqual(code, 0)
        self.assertEqual(wrong["error_code"], "WORKSPACE_MISMATCH")
        self.assertNotIn("body", wrong)
        code, manual = self.read("--allow-cross-workspace", "--target-cid", "source")
        self.assertEqual(code, 0)
        self.assertFalse(manual["acknowledged"])
        self.assertIsNone(anchor.load_binding("source").get("acknowledged_at"))
        code, unknown = self.read(
            "--workspace", str(self.workspace), "--target-cid", "unknown"
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("body", unknown)

    def test_subdirectory_resolves_only_its_reported_git_worktree(self):
        with patch.object(
            os, "getcwd", return_value=str(self.workspace / "src")
        ), patch.object(anchor, "_git", return_value=str(self.workspace)):
            self.assertTrue(delivery.read_scoped_reference(self.digest)["ok"])
        with patch.object(
            os, "getcwd", return_value=str(self.other / "src")
        ), patch.object(anchor, "_git", return_value=str(self.other)):
            self.assertEqual(
                delivery.read_scoped_reference(self.digest)["error_code"],
                "WORKSPACE_MISMATCH",
            )

    def test_foreign_unfinished_operations_allow_prune_but_all_exact_references_are_protected(
        self,
    ):
        anchor.write_anchor(str(self.workspace), draft("new"), expected_revision=1)
        folder = self.root / ".operations"
        path = str(folder / "cid-case.json")
        other_id = anchor.workspace_identity(str(self.other))["workspace_id"]

        def operation(**fields):
            private_store.atomic_write_private(path, json.dumps(fields))

        def preview():
            return anchor.prune_snapshot(str(self.workspace), self.digest)

        for field in ["workspace_key", "workspace_id"]:
            operation(phase="writing", **{field: other_id})
            self.assertTrue(preview()["ok"])
        operation(workspace_key=self.saved["workspace_id"], phase="writing")
        self.assertEqual(preview()["error_code"], "REFERENCE_PROTECTED")
        operation(phase="legacy-unscoped")
        self.assertEqual(preview()["error_code"], "REFERENCE_PROTECTED")
        # An instruction checksum is not a snapshot. A same-workspace unfinished
        # record still holds maintenance until explicitly abandoned.
        checksum = "f" * 64
        operation(
            workspace_key=self.saved["workspace_id"],
            phase="writing",
            instruction_digest=checksum,
        )
        self.assertEqual(preview()["error_code"], "REFERENCE_PROTECTED")
        operation(
            workspace_key=self.saved["workspace_id"],
            phase="abandoned",
            instruction_digest=checksum,
        )
        self.assertTrue(preview()["ok"])
        self.bind("checksum", instruction_digest=checksum)
        self.assertTrue(anchor.load_binding("checksum"))
        private_store.remove_private(anchor.binding_path_for("checksum"))
        operation(workspace_key=other_id, digest=self.digest)
        self.assertEqual(preview()["error_code"], "REFERENCE_PROTECTED")

    def test_unicode_task_inventory_keeps_display_name_and_stable_key(self):
        task = "季度结算 / 中文"
        first = anchor.write_anchor(str(self.workspace), draft("first"), task=task)
        second = anchor.write_anchor(
            str(self.workspace),
            draft("second"),
            task=first["task"],
            expected_revision=1,
        )
        self.assertEqual(first["task"], second["task"])
        rows = anchor.list_workspace_anchors(str(self.workspace))["anchors"]
        self.assertTrue(
            any(r["task"] == first["task"] and r["task_display"] == task for r in rows)
        )


if __name__ == "__main__":
    unittest.main()
