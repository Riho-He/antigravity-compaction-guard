"""Release regressions for anchor revision safety, privacy and explicit maintenance."""

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from child_runtime import assert_clean_stderr, child_environment, run_child
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import anchor  # noqa: E402 (testing an unpacked script package)
import guard  # noqa: E402
import private_store  # noqa: E402
import registry  # noqa: E402


def note(final="review"):
    return "# handoff\n\n" + "\n\n".join(
        f"## {i}. Section {i}\n" + (final if i == 5 else f"step {i}")
        for i in range(1, 6)
    )


class AnchorStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cg-anchor-case-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.ws = self.base / "workspace"
        self.ws.mkdir()
        self.root = self.base / "anchors"
        self.root.mkdir(mode=0o700)
        env = mock.patch.dict(
            os.environ,
            {
                **child_environment(self.base),
                "COMPACTION_GUARD_ANCHOR_ROOT": str(self.root),
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        p = run_child(
            [sys.executable, "-B", str(SCRIPTS / "anchor.py"), *args],
            capture_output=True,
            text=True,
            cwd=self.ws,
            timeout=12,
        )
        return p.returncode, json.loads(p.stdout)

    def test_immutable_snapshot_and_independent_conflict_drafts(self):
        a = anchor.write_anchor(str(self.ws), note("one"))
        b = anchor.write_anchor(str(self.ws), note("two"), expected_revision=1)
        self.assertEqual(b["revision"], 2)
        ref = self.cli("read-ref", a["digest"])[1]
        self.assertIn("one", ref["body"])
        self.assertNotIn("two", ref["body"])
        self.assertEqual(ref["workspace_id"], a["workspace_id"])
        cand = [
            anchor.write_anchor(
                str(self.ws), note(t), expected_revision=0, now_epoch=40
            )
            for t in ("first", "second")
        ]
        self.assertNotEqual(cand[0]["conflict_path"], cand[1]["conflict_path"])
        self.assertIn("first", Path(cand[0]["conflict_path"]).read_text())
        self.assertIn("second", Path(cand[1]["conflict_path"]).read_text())
        self.assertTrue(anchor.write_anchor(str(self.ws), note("no base"))["conflict"])
        self.assertEqual(anchor.current_revision(str(self.ws)), 2)
        snapshot = Path(a["snapshot_path"])
        snapshot.write_text("changed")
        self.assertFalse(self.cli("read-ref", a["digest"])[1]["ok"])
        self.assertFalse(
            anchor.reference_for_current(str(self.ws), expected_revision=1)["ok"]
        )

    def test_operation_identity_is_typed_and_cannot_be_set_by_markdown(self):
        poisoned = note("ordinary").replace(
            "# handoff", "# handoff\n- **Operation ID**: " + ("b" * 64)
        )
        with self.assertRaises(ValueError):
            anchor.write_anchor(str(self.ws), poisoned, operation_id="spurious")
        first = anchor.write_anchor(str(self.ws), poisoned, operation_id="a" * 64)
        self.assertEqual(
            anchor.read_reference(first["digest"])["operation_id"], "a" * 64
        )
        self.assertEqual(
            anchor.reference_for_current(str(self.ws))["operation_id"], "a" * 64
        )
        second = anchor.write_anchor(str(self.ws), poisoned, expected_revision=1)
        self.assertEqual(anchor.read_reference(second["digest"])["operation_id"], "")

    def test_migration_requires_owner_and_repeated_import_preserves_new_work(self):
        path = self.root / self.ws.name / "HANDOFF_ANCHOR.md"
        path.parent.mkdir(mode=0o700)
        path.write_text("older imported notes")
        path.chmod(0o600)
        args = ("migrate", "--workspace", str(self.ws))
        self.assertEqual(self.cli(*args)[1]["error_code"], "CLAIM_REQUIRED")
        imported = self.cli(*args, "--claim-legacy")[1]
        self.assertEqual(imported["revision"], 1)
        b = anchor.write_anchor(str(self.ws), note("after-edit"), expected_revision=1)
        again = self.cli(*args)[1]
        self.assertEqual(again["revision"], 2)
        self.assertTrue(again["already_imported"])
        self.assertIn("after-edit", Path(b["anchor_path"]).read_text())
        path.write_text("# Other\n- **Worktree**: /not-our-fixture\n")
        self.assertEqual(
            self.cli(*args, "--claim-legacy")[1]["error_code"], "WORKSPACE_MISMATCH"
        )

    def test_limits_metadata_and_manual_recovery(self):
        with self.assertRaises(ValueError):
            anchor.write_anchor(str(self.ws), note(), verified_at="invalid-date")
        with self.assertRaises(ValueError):
            anchor.write_anchor(str(self.ws), note(), source_cid="extra\nrow")
        good = anchor.write_anchor(
            str(self.ws), note("next " + "q" * 9000), now_epoch=100
        )
        self.assertTrue(good["truncated"])
        self.assertIn(5, good["trimmed_sections"])
        self.assertLessEqual(good["chars"], 6500)
        auto = anchor.load_anchor_for_session(str(self.ws))
        self.assertTrue(auto["status"].startswith("stale_"))
        manual = self.cli("read", "--workspace", str(self.ws))[1]
        self.assertTrue(manual["stale"])
        self.assertIn("next ", manual["body"])
        self.assertNotIn("next ", auto["message"])
        with self.assertRaises(ValueError):
            anchor.write_anchor(str(self.ws), note().replace("## 2.", "## 4."))
        for key in ("sk_live_" + "x" * 24, "glpat-" + "Y" * 24):
            safe, n = anchor.redact_secrets(key)
            self.assertTrue(n)
            self.assertNotIn(key, safe)
        for plain in ("pass" + "word: PasswordField", "token: SyntaxKind"):
            self.assertEqual(anchor.redact_secrets(plain), (plain, 0))
        redacted, count = anchor.redact_secrets("pass" + "word=" + "x" * 20)
        self.assertEqual(count, 1)
        self.assertEqual(anchor.redact_secrets(redacted), (redacted, 0))

    def test_v13_head_conversion_preserves_revision_case_and_raw_bytes(self):
        ws = str(self.ws)
        ident = anchor.workspace_identity(ws)
        folder = self.root / ident["workspace_id"] / "tasks"
        folder.parent.mkdir(mode=0o700)
        folder.mkdir(mode=0o700)
        original = note("old mixed-case draft").replace(
            "# handoff",
            "# handoff\n- **Worktree**: "
            + ws
            + "\n- **Task**: Mixed\n- **Revision**: 2",
        )
        path = folder / "Mixed.md"
        path.write_text(original)
        path.chmod(0o600)
        ref = anchor.reference_for_current(ws, "Mixed", 2)
        self.assertEqual(ref["revision"], 2)
        self.assertTrue(ref["ok"])
        self.assertIn(
            "old mixed-case draft", anchor.read_reference(ref["digest"])["body"]
        )
        self.assertEqual(path.read_text(), original)
        self.assertFalse(anchor.reference_for_current(ws, "Mixed", 3)["ok"])
        lower = anchor.write_anchor(ws, note("new lower-case task"), task="mixed")
        self.assertNotEqual(Path(lower["anchor_path"]), path)
        self.assertTrue(lower["ok"])
        self.assertEqual(path.read_text(), original)

    def test_inventory_and_reference_protected_prune(self):
        task_names = ("default", "结算", "界面", "a/b", "a b", "a_b", "XYZ", "xyz")
        writes = [
            anchor.write_anchor(str(self.ws), note(t), task=t) for t in task_names
        ]
        self.assertEqual(len({r["anchor_path"] for r in writes}), len(task_names))
        conflict = anchor.write_anchor(
            str(self.ws), note("pending draft"), expected_revision=0
        )
        items = anchor.list_workspace_anchors(str(self.ws))
        draft = items["conflicts"][0]
        self.assertEqual(
            items["anchors"][0]["conflict_count"],
            sum(d["task"] == items["anchors"][0]["task"] for d in items["conflicts"]),
        )
        result = anchor.prune_draft(str(self.ws), draft["id"])
        self.assertEqual(result["action"], "preview")
        anchor.write_binding(
            "standby",
            {
                "task": "default",
                "digest": writes[0]["digest"],
                "lineage_id": "line-1",
                "conflict_path": conflict["conflict_path"],
            },
        )
        self.assertFalse(
            anchor.prune_draft(str(self.ws), draft["id"], apply=True)["ok"]
        )
        self.assertTrue(Path(conflict["conflict_path"]).exists())
        anchor.write_binding(
            "standby",
            {"task": "default", "digest": writes[0]["digest"], "lineage_id": "line-1"},
        )
        inventory = anchor.list_workspace_anchors(str(self.ws))
        selected = next(row for row in inventory["anchors"] if row["task"] == "default")
        self.assertEqual(selected["lineage_ids"], ["line-1"])
        self.assertTrue(anchor.prune_draft(str(self.ws), draft["id"], apply=True)["ok"])
        self.assertFalse(Path(conflict["conflict_path"]).exists())
        self.assertTrue(Path(writes[0]["snapshot_path"]).exists())

    def test_snapshot_prune_blocks_heads_inflight_writers_and_references(self):
        ws = str(self.ws)
        old = anchor.write_anchor(ws, note("historical"))
        current = anchor.write_anchor(ws, note("current"), expected_revision=1)
        args = ["prune", "--workspace", ws, "--snapshot", old["digest"]]
        self.assertEqual(self.cli(*args)[1]["action"], "preview")
        self.assertFalse(anchor.prune_snapshot(ws, current["digest"], apply=True)["ok"])
        other = self.base / "other"
        other.mkdir()
        self.assertFalse(
            anchor.prune_snapshot(str(other), old["digest"], apply=True)["ok"]
        )
        # A parent relay creates/attaches under a shared lease. Competing maintenance sees the final binding.
        # first contention, second acquisition after reference publication
        if os.name == "nt":
            probe = (
                "import json,msvcrt,os,sys,anchor\n"
                "fd=os.open(os.path.join(os.environ['COMPACTION_GUARD_ANCHOR_ROOT'],'.maintenance.lock'),os.O_RDWR|getattr(os,'O_BINARY',0))\n"
                "try:\n"
                " os.lseek(fd,0,os.SEEK_SET)\n"
                " msvcrt.locking(fd,msvcrt.LK_NBLCK,1)\n"
                " os.lseek(fd,0,os.SEEK_SET)\n"
                " msvcrt.locking(fd,msvcrt.LK_UNLCK,1)\n"
                " print('entered early',flush=True)\n"
                "except OSError:\n print('contended',flush=True)\n"
                "finally:\n os.close(fd)\n"
                "print(json.dumps(anchor.prune_snapshot(sys.argv[1],sys.argv[2],apply=True)))"
            )
        else:
            probe = (
                "import fcntl,json,os,sys,anchor\n"
                "fd=os.open(os.path.join(os.environ['COMPACTION_GUARD_ANCHOR_ROOT'],'.maintenance.lock'),os.O_RDWR)\n"
                "try:\n fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB); print('entered early',flush=True)\n"
                "except BlockingIOError:\n print('contended',flush=True)\n"
                "finally:\n os.close(fd)\n"
                "print(json.dumps(anchor.prune_snapshot(sys.argv[1],sys.argv[2],apply=True)))"
            )
        with anchor.maintenance():
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", probe, ws, old["digest"]],
                cwd=SCRIPTS,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(child.stdout.readline().strip(), "contended")
            anchor.write_binding(
                "standby", {"task": "default", "digest": old["digest"]}
            )
        stdout, stderr = child.communicate(timeout=8)
        assert_clean_stderr(stderr)
        self.assertEqual(
            json.loads(stdout)["error_code"], "REFERENCE_PROTECTED", stderr
        )
        anchor.write_binding(
            "standby", {"task": "default", "digest": current["digest"]}
        )
        path = self.root / ".operations" / "pending.json"
        anchor.atomic_write_private(
            str(path),
            json.dumps({"digest": current["digest"], "followup_digest": old["digest"]}),
        )
        self.assertFalse(anchor.prune_snapshot(ws, old["digest"], apply=True)["ok"])
        anchor.atomic_write_private(str(path), "{")
        self.assertFalse(anchor.prune_snapshot(ws, old["digest"], apply=True)["ok"])
        anchor.atomic_write_private(
            str(path), json.dumps({"digest": current["digest"]})
        )
        self.assertTrue(self.cli(*args, "--apply")[1]["ok"])
        self.assertFalse(Path(old["snapshot_path"]).exists())
        self.assertTrue(Path(current["snapshot_path"]).exists())
        with self.assertRaises(ValueError):
            anchor.write_binding("late", {"task": "default", "digest": old["digest"]})

    def test_private_modes_upgrade_and_lock_metadata(self):
        if os.name != "posix":
            saved = anchor.write_anchor(str(self.ws), note())
            res = self.cli("secure-root", "--apply")[1]
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "already_private")
            self.assertEqual(res["mode"], "ntfs_user_profile")
            lock = self.root / ".lock-unit"
            with anchor.file_lock(str(lock)):
                pass
            self.assertIn("review", private_store.read_private_text(saved["anchor_path"], 6500))
            return
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            anchor.write_anchor(str(self.ws), note())
        self.assertEqual(
            self.cli("secure-root", "--apply")[1]["error_code"], "UNRECOGNIZED_ROOT"
        )
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o755)
        self.root.chmod(0o700)
        saved = anchor.write_anchor(str(self.ws), note())
        self.root.chmod(0o755)
        self.assertEqual(self.cli("secure-root")[1]["action"], "preview")
        self.assertEqual(self.cli("secure-root", "--apply")[1]["action"], "secured")
        for path in [saved["snapshot_path"], saved["anchor_path"]]:
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        lock = self.root / ".lock-unit"
        with anchor.file_lock(str(lock)):
            pass
        with mock.patch.object(os, "fchmod", wraps=os.fchmod) as modes:
            with anchor.file_lock(str(lock)):
                pass
        self.assertEqual(modes.call_count, 0)
        path = Path(saved["anchor_path"])
        path.chmod(0o644)
        with self.assertRaises(PermissionError):
            private_store.read_private_text(str(path), 6500)
        path.chmod(0o600)
        linked = self.root / "link"
        linked.symlink_to(path.parent, target_is_directory=True)
        with self.assertRaises(OSError):
            private_store.read_private_text(str(linked / path.name), 6500)

    def test_sandbox_eperm_propagates_as_sandbox_blocked_while_unsafe_path_stays_distinct(self):
        saved = anchor.write_anchor(str(self.ws), note("sandbox"))
        digest = saved["digest"]
        script = str(SCRIPTS / "anchor.py")

        def run_anchor_cli(*args):
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(sys, "argv", [script, *args]))
                stream = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                code = anchor.main()
            return code, json.loads(stream.getvalue())

        # 1. read_reference re-raises EPERM -> anchor.py read-ref exits 3 with SANDBOX_BLOCKED
        with mock.patch.object(
            private_store, "read_bytes_stat", side_effect=PermissionError(errno.EPERM, "Operation not permitted")
        ):
            with self.assertRaises(PermissionError):
                anchor.read_reference(digest)
            rc, out = run_anchor_cli("read-ref", digest, "--workspace", str(self.ws))
        self.assertEqual(rc, 3)
        self.assertEqual(out["error_code"], "SANDBOX_BLOCKED")
        self.assertEqual(out["hint"], registry.ERRORS["SANDBOX_BLOCKED"])

        # 2. UnsafePath in read_reference still returns invalid_reference (not SANDBOX_BLOCKED)
        with mock.patch.object(
            private_store, "read_bytes_stat", side_effect=private_store.UnsafePath("symlink")
        ):
            ref = anchor.read_reference(digest)
        self.assertFalse(ref["ok"])
        self.assertEqual(ref["status"], "invalid_reference")

        # 3. reference_for_current propagates EPERM on base os.lstat and read_bytes_stat -> exit 3
        real_lstat = os.lstat

        def deny_base_lstat(p, *args, **kwargs):
            if os.path.abspath(os.fspath(p)) == os.path.abspath(str(self.root)):
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return real_lstat(p, *args, **kwargs)

        with mock.patch.object(os, "lstat", side_effect=deny_base_lstat):
            with self.assertRaises(PermissionError):
                anchor.reference_for_current(str(self.ws))
            rc, out = run_anchor_cli("read", "--workspace", str(self.ws))
        self.assertEqual(rc, 3)
        self.assertEqual(out["error_code"], "SANDBOX_BLOCKED")

        with mock.patch.object(
            private_store, "read_bytes_stat", side_effect=PermissionError(errno.EACCES, "Permission denied")
        ):
            with self.assertRaises(PermissionError):
                anchor.reference_for_current(str(self.ws))
            rc, out = run_anchor_cli("read", "--workspace", str(self.ws))
        self.assertEqual(rc, 3)
        self.assertEqual(out["error_code"], "SANDBOX_BLOCKED")

        # 4. UnsafePath on anchor.py write/list stays PRIVATE_STORE_UNAVAILABLE (exit 1)
        with mock.patch.object(
            private_store, "directory_fd", side_effect=private_store.UnsafePath("insecure_permissions")
        ):
            rc, out = run_anchor_cli("list", "--workspace", str(self.ws))
        self.assertEqual(rc, 1)
        self.assertEqual(out["error_code"], "PRIVATE_STORE_UNAVAILABLE")

        # 5. Hook side still fails open on EPERM
        with mock.patch.object(
            private_store, "read_bytes_stat", side_effect=PermissionError(errno.EPERM, "Operation not permitted")
        ):
            self.assertEqual(
                guard.handle_session_start(
                    {"conversationId": "hook-eperm", "workspacePaths": [str(self.ws)], "nowEpoch": 100}
                ),
                {},
            )


if __name__ == "__main__":
    unittest.main()
