"""Regression tests for v1.4 streaming, storage, hook delivery and bounded alerts."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from child_runtime import child_environment
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import anchor
import guard
import policy


def row(obj):
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


def response(count, model="A", **fields):
    return dict(
        type="PLANNER_RESPONSE",
        input_tokens=count,
        cache_read_tokens=0,
        model=model,
        **fields,
    )


class StreamAndStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            **child_environment(self.root),
            "COMPACTION_GUARD_ANCHOR_ROOT": str(self.root / "anchors"),
            "COMPACTION_GUARD_STATE_DIR": str(self.root / "shared"),
            "COMPACTION_GUARD_DISABLE_GC": "1",
        }
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, env, clear=True).start()
        self.path = self.root / "log"
        self.req = {
            "conversationId": "fixture",
            "transcriptPath": str(self.path),
            "modelName": "auto",
            "workspacePaths": [str(self.root)],
            "nowEpoch": 1735689601,
        }
        self.key = guard.resolve_session_key(self.req)

    def scan(self, st=None):
        result, readable = guard.update_from_transcript(
            str(self.path), st or guard.fresh_state()
        )
        self.assertTrue(readable)
        return result

    def test_physical_pending_cursor_and_strict_newline(self):
        with (
            mock.patch.object(guard, "CHUNK_BYTES", 17),
            mock.patch.object(guard, "MAX_PENDING_LINE_BYTES", 80),
        ):
            body = row(
                dict(
                    response(310000),
                    ignored=["模拟", {"type": "CHECKPOINT", "payload": "x" * 1500}],
                )
            )
            self.path.write_bytes(body[:-1])
            before = self.scan()
            self.assertEqual(
                (before["scan_offset"], before["offset"]), (len(body) - 1, 0)
            )
            self.assertIsNone(before["last_ctx"])
            self.assertIs(self.scan(before), before)
            with self.path.open("ab") as f:
                f.write(b"\n" + rb'{"type":"CHECK\u0050OINT"}' + b"\n")
            after = self.scan(before)
            self.assertEqual(after["checkpoints"], 1)
            self.assertEqual(after["last_tx_model"], "A")
            self.assertEqual(after["offset"], self.path.stat().st_size)
            self.assertFalse(after["pending_eof"])

    def test_giant_row_projected_at_default_cap_and_later_events_processed(self):
        # The old cap was 64 MiB. Fields after the large value must remain visible.
        with self.path.open("wb") as f:
            f.write(b'{"tools":[{"type":"CHECKPOINT","text":"')
            for _ in range(65):
                f.write(b"x" * (1024 * 1024))
            f.write(
                b'"}],"input_tokens":310000,"cache_read_tokens":0,"model":"A","type":"PLANNER_RESPONSE"}\n'
            )
        st = self.scan()
        self.assertEqual(
            (st["last_ctx"], st["checkpoints"], st["unprojected_rows"]), (310000, 0, 0)
        )
        with self.path.open("ab") as f:
            f.write(row({"type": "CHECKPOINT"}) + row(response(150000)))
        st = self.scan(st)
        self.assertEqual(
            (st["last_ctx"], st["checkpoints"], st["offset"]),
            (150000, 1, self.path.stat().st_size),
        )

    def test_stream_decoder_skips_malformed_rows_without_nested_or_partial_false_positives(
        self,
    ):
        fixtures = [
            b'{"model":"A","type":"CHECKPOINT" garbage}',
            b'{"duplicate":{},"type":"CHECKPOINT","long":"' + b"x" * 2048 + b'\xff"}',
            b'{"type":"CHECKPOINT","long":"' + b"x" * 2048 + b'\\q"}',
            b'{"type":"CHECKPOINT",}',
            b'{"type":"CHECKPOINT","bad":[0,]}',
            b'{"type":"CHECKPOINT"}{"type":"CHECKPOINT"}',
        ]
        with mock.patch.object(guard, "CHUNK_BYTES", 11):
            for raw in fixtures:
                with self.subTest(prefix=raw[:45]):
                    self.assertIsNone(
                        guard.project_large_row(io.BytesIO(raw), 0, len(raw))
                    )
            raw = row(
                {
                    "ignored": ["é", {"type": "CHECKPOINT"}],
                    "type": "PLANNER_RESPONSE",
                    "model": "m-1",
                    "created_at": "2025-12-01T00:00:00Z",
                    "input_tokens": 110000,
                    "cache_read_tokens": 100000,
                }
            )
            got = guard.project_large_row(io.BytesIO(raw), 0, len(raw))
            self.assertEqual(got["type"], "PLANNER_RESPONSE")
            self.assertEqual(got["input_tokens"] + got["cache_read_tokens"], 210000)
            self.assertNotIn("ignored", got)

    def test_same_inode_middle_overwrite_and_partial_truncate_regrow(self):
        pad = row({"type": "GENERIC", "content": "X" * 250})
        self.path.write_bytes(pad + row(response(110000)) + pad)
        st = self.scan()
        prior = self.path.stat()
        with self.path.open("r+b") as f:
            f.seek(len(pad))
            f.write(row(response(310000)))
        os.utime(self.path, ns=(prior.st_atime_ns, prior.st_mtime_ns + 1_000_000))
        newer = self.scan(st)
        self.assertEqual(
            (newer["generation"], newer["last_ctx"]), (st["generation"] + 1, 310000)
        )
        raw = row(response(270000))
        self.path.write_bytes(raw[:-1] + b" ")
        st = self.scan()
        self.path.write_bytes(b"")
        reset = self.scan(st)
        self.assertEqual((reset["scan_offset"], reset["pending_eof"]), (0, 0))
        self.path.write_bytes(raw)
        self.assertEqual(self.scan(reset)["last_ctx"], 270000)

    def test_private_state_contains_only_bounded_telemetry_and_warm_calls_are_quiet(
        self,
    ):
        text = "do-not-store-original-work-notes"
        self.path.write_bytes(row(response(90000, content=text)))
        self.assertEqual(guard.handle_pre_invocation(self.req), {})
        state_path = Path(guard.state_path_for(self.key))
        blob = state_path.read_text()
        self.assertNotIn(str(self.root), blob)
        self.assertNotIn(text, blob)
        if os.name == "posix":
            self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(guard.load_state(self.key)[1])
        with contextlib.ExitStack() as stack:
            replaces = stack.enter_context(
                mock.patch.object(os, "replace", wraps=os.replace)
            )
            modes = (
                stack.enter_context(mock.patch.object(os, "fchmod", wraps=os.fchmod))
                if hasattr(os, "fchmod")
                else None
            )
            for _ in range(100):
                self.assertEqual(guard.handle_pre_invocation(self.req), {})
            self.assertEqual(replaces.call_count, 0)
            if modes is not None:
                self.assertEqual(modes.call_count, 0)

    def test_state_gc_only_owned_records_keeps_lock_inode_and_generic_directory_mode(
        self,
    ):
        parent = Path(os.environ["COMPACTION_GUARD_STATE_DIR"])
        parent.mkdir(mode=0o755)
        parent.chmod(0o755)
        foreign = parent / "state-external-cache"
        foreign.write_text("unrelated")
        # Select two states in the GC cycle's first bucket.
        keys = []
        for i in range(10000):
            k = anchor.session_key_for_cid("fixture-" + str(i))
            if guard._shard(k) == 0:
                keys.append(k)
                if len(keys) == 2:
                    break
        k, foreign_key = keys
        guard.save_state(k, guard.fresh_state())
        path = Path(guard.state_path_for(k))
        unknown = Path(guard.state_path_for(foreign_key))
        anchor.atomic_write_private(str(unknown), '{"other":"application"}')
        now = time.time()
        ago = now - 40 * 86400
        for sample in (path, unknown, foreign):
            os.utime(sample, (ago, ago))
        lock_path = Path(guard.lock_path_for(k))
        with mock.patch.dict(os.environ, COMPACTION_GUARD_DISABLE_GC="0"):
            with anchor.file_lock(str(lock_path)):
                inode = lock_path.stat().st_ino
                guard.maybe_gc_state_dir(policy.load_policy(), now)
                self.assertTrue(path.exists())
                self.assertEqual(lock_path.stat().st_ino, inode)
            (Path(guard.state_dir_path()) / ".last-gc").unlink()
            guard.maybe_gc_state_dir(policy.load_policy(), now)
        self.assertFalse(path.exists())
        self.assertTrue(unknown.exists())
        self.assertTrue(foreign.exists())
        if os.name == "posix":
            self.assertEqual(parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual(lock_path.stat().st_ino, inode)

    def test_model_switch_correlates_sources_and_active_choice_controls_profile(self):
        self.path.write_bytes(row(response(220000)))
        p = dict(
            policy.DEFAULT_POLICY,
            enable_model_switch_alert=True,
            model_overrides={"B": {"t_max": 200000}},
        )

        def invoke(model):
            return guard.handle_pre_invocation(
                dict(self.req, modelName=model), pol=p, return_meta=True
            )[1]

        self.assertEqual(invoke("A"), [])
        with self.path.open("ab") as f:
            f.write(row(response(220000, "B")))
        self.assertEqual(
            invoke("auto"), [policy.REASON_WATERMARK, policy.REASON_MODEL_SWITCH]
        )
        self.assertEqual(invoke("B"), [])
        self.assertEqual(invoke("A"), [policy.REASON_MODEL_SWITCH])
        with self.path.open("ab") as f:
            f.write(row(response(220000, "A")))
        self.assertEqual(invoke("auto"), [])
        st, _ = guard.load_state(self.key)
        self.assertEqual(st["active_model"], "A")
        self.assertEqual(
            st["workspace_id"],
            anchor.workspace_identity(str(self.root))["workspace_id"],
        )

    def test_non_regular_transcript_fails_open(self):
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.path)
        else:
            self.path.mkdir()
        self.assertFalse(
            guard.update_from_transcript(str(self.path), guard.fresh_state())[1]
        )

    def test_delivery_survives_missing_or_unwritable_state(self):
        notice = {
            "injectSteps": [{"systemMessage": {"systemMessage": "fixed reference"}}]
        }
        with (
            mock.patch("delivery.offer", return_value=notice),
            mock.patch.object(
                guard, "_evaluate_invocation", side_effect=PermissionError
            ),
        ):
            self.assertEqual(guard.handle_pre_invocation(self.req), notice)


if __name__ == "__main__":
    unittest.main()
