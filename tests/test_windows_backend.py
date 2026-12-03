"""Cross-platform unit tests exercising the Windows (nt / msvcrt) backend on any OS."""

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from child_runtime import _split_windows_cmdline

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import anchor  # noqa: E402
import delivery  # noqa: E402
import guard  # noqa: E402
import handoff_session  # noqa: E402
import hook_cache  # noqa: E402
import policy  # noqa: E402
import private_store  # noqa: E402


class FakeMsvcrt:
    """Stateful in-process emulator for Windows msvcrt.locking(fd, mode, nbytes)."""

    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self):
        self.held = {}  # (st_dev, st_ino) -> holder fd
        self.events = []

    def locking(self, fd, mode, nbytes):
        st = os.fstat(fd)
        key = (st.st_dev, st.st_ino)
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        self.events.append((mode, key, pos, nbytes))
        if mode == self.LK_NBLCK:
            if key in self.held:
                err = PermissionError(errno.EACCES, "Lock violation")
                err.winerror = 33
                raise err
            self.held[key] = fd
        elif mode == self.LK_UNLCK:
            if self.held.get(key) == fd:
                del self.held[key]
        else:
            raise ValueError(f"Unexpected locking mode: {mode}")


class WindowsBackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cg-win-mock-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "anchors"
        self.ws = self.base / "work tree '甲' & billing"
        self.ws.mkdir()
        self.msvcrt = FakeMsvcrt()

    @contextlib.contextmanager
    def windows_mode(self):
        env = {
            "HOME": str(self.base),
            "USERPROFILE": str(self.base),
            "TMPDIR": str(self.base),
            "TEMP": str(self.base),
            "TMP": str(self.base),
            "COMPACTION_GUARD_ANCHOR_ROOT": str(self.root),
            "COMPACTION_GUARD_STATE_DIR": str(self.base / "state"),
            "COMPACTION_GUARD_DISABLE_GC": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(mock.patch.object(os, "name", "nt"))
            stack.enter_context(mock.patch.object(private_store, "msvcrt", self.msvcrt))
            stack.enter_context(mock.patch.dict(sys.modules, {"msvcrt": self.msvcrt}))
            yield

    def test_private_store_roundtrip_exclusive_append_rotate_and_remove(self):
        with self.windows_mode():
            private_store.ensure_private_dir(str(self.root))
            target = self.root / "note.txt"
            private_store.atomic_write_private(str(target), "v1\n")
            self.assertEqual(private_store.read_private_text(str(target), 1024), "v1\n")
            self.assertEqual(private_store.is_safe_private_file(str(target)), (True, "ok"))

            # Exclusive write rejects existing target without overwriting
            with self.assertRaises(FileExistsError):
                private_store.atomic_write_private(str(target), "v2\n", exclusive=True)
            self.assertEqual(private_store.read_private_text(str(target), 1024), "v1\n")

            # Non-exclusive write replaces atomically
            private_store.atomic_write_private(str(target), "v2\n")
            self.assertEqual(private_store.read_private_text(str(target), 1024), "v2\n")

            # Append and directory-scoped replace (used by telemetry rotation)
            with private_store.directory_fd(str(self.root)) as pd:
                fd = private_store.open_private_append(pd, "events.jsonl")
                with os.fdopen(fd, "ab") as stream:
                    stream.write(b'{"ok":true}\n')
                private_store.replace_private_in_dir(pd, "events.jsonl", "events.jsonl.previous")
            self.assertIn("events.jsonl.previous", private_store.names_in(str(self.root)))

            # Remove private file
            private_store.remove_private(str(target))
            self.assertEqual(private_store.is_safe_private_file(str(target)), (False, "missing"))

            # secure_configured_root reports NTFS profile state without chmod
            secured = private_store.secure_configured_root(apply=True)
            self.assertEqual(
                secured,
                {"ok": True, "action": "already_private", "mode": "ntfs_user_profile"},
            )

    def test_windows_rejects_symlinks_and_ntfs_reparse_points(self):
        with self.windows_mode():
            private_store.ensure_private_dir(str(self.root))
            real_file = self.root / "real.txt"
            private_store.atomic_write_private(str(real_file), "secret")

            # Leaf symlink rejection (when OS permits creating symlinks)
            link_file = self.root / "leaf-link.txt"
            created = False
            try:
                link_file.symlink_to(real_file)
                created = True
            except OSError:
                if os.name != "nt":
                    raise
            if created:
                with self.assertRaises(private_store.UnsafePath) as ctx:
                    private_store.read_private_text(str(link_file), 1024)
                self.assertEqual(ctx.exception.reason, "symlink")

                # Ancestor symlink rejection
                sub = self.root / "real_dir"
                sub.mkdir()
                inner = sub / "item.txt"
                private_store.atomic_write_private(str(inner), "ok")
                dir_link = self.root / "dir-link"
                dir_link.symlink_to(sub, target_is_directory=True)
                with self.assertRaises(private_store.UnsafePath) as dctx:
                    private_store.read_private_text(str(dir_link / "item.txt"), 1024)
                self.assertEqual(dctx.exception.reason, "symlink")

            # NTFS reparse-point attribute (directory junction) rejection
            real_lstat = os.lstat

            def fake_lstat(path, *args, **kwargs):
                st = real_lstat(path, *args, **kwargs)
                if os.path.basename(os.fspath(path)) == "real.txt":
                    return SimpleNamespace(
                        st_mode=st.st_mode,
                        st_ino=st.st_ino,
                        st_dev=st.st_dev,
                        st_size=st.st_size,
                        st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
                    )
                return st

            with mock.patch.object(os, "lstat", side_effect=fake_lstat):
                with self.assertRaises(private_store.UnsafePath) as rctx:
                    private_store.read_private_text(str(real_file), 1024)
                self.assertEqual(rctx.exception.reason, "symlink")

    def test_windows_file_lock_contention_timeout_and_unlock_on_error(self):
        with self.windows_mode():
            lock_path = str(self.root / ".lock-test")
            with private_store.file_lock(lock_path, timeout_sec=0.2):
                # Contended re-acquisition on another handle times out cleanly
                with self.assertRaises(TimeoutError):
                    with private_store.file_lock(lock_path, timeout_sec=0.05):
                        pass
            # Lock must be released after exit
            self.assertEqual(self.msvcrt.held, {})
            # Verify unlock happens even if body raises
            with self.assertRaises(RuntimeError):
                with private_store.file_lock(lock_path, timeout_sec=0.2):
                    raise RuntimeError("boom")
            self.assertEqual(self.msvcrt.held, {})
            # Every lock and unlock operated at offset 0 for 1 byte
            self.assertTrue(self.msvcrt.events)
            self.assertTrue(all(pos == 0 and n == 1 for _, _, pos, n in self.msvcrt.events))

    def test_windows_atomic_write_retries_transient_sharing_violation(self):
        with self.windows_mode():
            private_store.ensure_private_dir(str(self.root))
            target = self.root / "retry.json"
            real_replace = os.replace
            attempts = {"n": 0}

            def flaky_replace(src, dst):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    err = PermissionError(errno.EACCES, "Sharing violation")
                    err.winerror = 32
                    raise err
                return real_replace(src, dst)

            with mock.patch.object(os, "replace", side_effect=flaky_replace):
                private_store.atomic_write_private(str(target), '{"ok":true}')
            self.assertEqual(attempts["n"], 3)
            self.assertEqual(private_store.read_private_text(str(target), 1024), '{"ok":true}')

    def test_windows_policy_read_delivery_cmdline_and_self_check(self):
        with self.windows_mode():
            self.assertIsNone(policy.platform_diagnostic())
            private_store.ensure_private_dir(str(self.root))
            pf = self.root / "policy.json"
            pf.write_text('{"t_max": 220000}', encoding="utf-8")
            pol = policy.load_policy()
            self.assertFalse(pol["safe_mode"])
            self.assertEqual(pol["t_max"], 220000)

            # Command formatting uses Windows double-quoting (list2cmdline), not POSIX shlex
            digest = "a" * 64
            msg = delivery.reference_text(digest, str(self.ws), "cid-win-1")
            cmdline = msg.splitlines()[-1]
            self.assertIn('"', cmdline)
            parsed = _split_windows_cmdline(cmdline)
            self.assertEqual(parsed[0], "python3")
            self.assertEqual(parsed[3], "read-ref")
            self.assertEqual(parsed[4], digest)
            self.assertEqual(parsed[6], str(self.ws))
            self.assertEqual(parsed[8], "cid-win-1")

            # handoff_session recovery detail also formats with Windows cmdline quoting
            detail = handoff_session._operation_detail(
                {
                    "phase": "prepared",
                    "operation_id": "b" * 64,
                    "source_cid": "src-win",
                    "mode": "continue",
                    "anchor_rev": 1,
                    "digest": digest,
                },
                anchor.workspace_identity(str(self.ws)),
                "src-win",
            )
            self.assertIn("recover", detail["commands"])
            self.assertEqual(
                _split_windows_cmdline(detail["commands"]["recover"])[3:5],
                ["--workspace", str(self.ws)],
            )

            # hook_cache.profile accepts Windows paths when default policy is active
            pf.unlink()
            tx = self.base / "tx.jsonl"
            tx.write_text('{"type":"PLANNER_RESPONSE","input_tokens":1000}\n', encoding="utf-8")
            payload = {
                "conversationId": "win-fast",
                "transcriptPath": str(tx),
                "workspacePaths": [str(self.ws)],
                "modelName": "A",
            }
            self.assertIsNotNone(hook_cache.profile(payload))

            # guard.run_self_check runs and passes Windows-specific checks
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = guard.run_self_check()
            self.assertEqual(rc, 0)
            report = json.loads(buf.getvalue())
            self.assertTrue(report["ok"])
            self.assertTrue(report["checks"]["windows_private_store"])
            self.assertTrue(report["checks"]["windows_file_lock"])

    def test_crlf_five_section_anchor_and_v13_conversion(self):
        import anchor_core

        crlf_note = (
            "# handoff\r\n"
            f"- **Worktree**: {self.ws}\r\n"
            "- **Task**: Mixed\r\n"
            "- **Revision**: 2\r\n\r\n"
            "## 1. Goal and constraints\r\n"
            "Keep CRLF notes readable.\r\n\r\n"
            "## 2. Changed files and symbols\r\n"
            "scripts/anchor_core.py\r\n\r\n"
            "## 3. Open failures and checks\r\n"
            "None\r\n\r\n"
            "## 4. Rejected approaches\r\n"
            "None\r\n\r\n"
            "## 5. Next steps and active files\r\n"
            "Verify Windows CI.\r\n"
        )
        self.assertEqual(anchor_core.validate_five_sections(crlf_note), [])
        _, parts = anchor_core.section_parts(crlf_note)
        self.assertEqual([num for num, _, _ in parts], ["1", "2", "3", "4", "5"])
        self.assertTrue(all("\r" not in title for _, title, _ in parts))

        ident = anchor.workspace_identity(str(self.ws))
        folder = self.root / ident["workspace_id"] / "tasks"
        private_store.ensure_private_dir(str(folder))
        head = folder / "Mixed.md"
        head.write_bytes(crlf_note.encode("utf-8"))
        if os.name == "posix":
            head.chmod(0o600)
        ref = anchor.reference_for_current(str(self.ws), "Mixed", 2, root=str(self.root))
        self.assertTrue(ref["ok"], ref)
        self.assertEqual(ref["revision"], 2)


if __name__ == "__main__":
    unittest.main()
