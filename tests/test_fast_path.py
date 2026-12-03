"""Exercise the shipped PreInvocation wrapper and the checks behind a silent warm hit."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from child_runtime import child_environment, run_child

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import guard
import hook_cache
import hook_entry
import private_store

ROOT = Path(__file__).resolve().parents[1]


def response(ctx):
    return (
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "input_tokens": ctx,
                "cache_read_tokens": 0,
                "model": "A",
                "created_at": "2025-01-01T00:00:00Z",
            }
        )
        + "\n"
    )


class FastPathTests(unittest.TestCase):
    def test_self_check_failure_is_visible_and_hooks_still_fail_open(self):
        with mock.patch.object(guard, "run_self_check", side_effect=OSError):
            with mock.patch.object(sys, "argv", ["guard.py", "--self-check"]):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(hook_entry.main(), 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])
        with mock.patch.object(
            sys, "argv", ["hook_entry.py", "--event", "PreInvocation"]
        ):
            with mock.patch.object(sys, "stdin", io.StringIO("bad JSON")):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(hook_entry.main(), 0)
        self.assertEqual(json.loads(out.getvalue()), {})

    def setUp(self):
        scope = contextlib.ExitStack()
        self.addCleanup(scope.close)
        folder = Path(scope.enter_context(tempfile.TemporaryDirectory()))
        self.ws = folder / "中文 and spaces in a long workspace name"
        self.ws.mkdir()
        self.root = folder / "anchors"
        self.path = folder / "transcript.jsonl"
        self.path.write_text(response(80000))
        env = dict(
            child_environment(folder), COMPACTION_GUARD_ANCHOR_ROOT=str(self.root)
        )
        scope.enter_context(mock.patch.dict(os.environ, env, clear=True))
        self.p = dict(
            conversationId="host-chat",
            workspacePaths=[str(self.ws)],
            cwd=str(self.ws),
            artifactDirectoryPath=str(folder / "artifacts"),
            lastUserInput="PRIVATE_INPUT_MARKER",
            transcriptPath=str(self.path),
            modelName="A",
            reasoningTier="high",
            hostVersion="fixture",
            invocationNum=0,
            initialNumSteps=1,
        )
        self.command = json.loads((ROOT / "hooks.json").read_text())[
            "compaction-guard"
        ]["PreInvocation"][0]["command"]

    def invoke(self, payload=None):
        proc = run_child(
            self.command,
            shell=True,
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=True,
            input=json.dumps(self.p if payload is None else payload),
        )
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def test_normal_entry_uses_no_heavy_modules_and_never_stores_user_input(self):
        self.assertFalse(hook_cache.can_skip(self.p))
        self.assertEqual(self.invoke(), {})
        self.assertTrue(
            hook_cache.can_skip(
                dict(self.p, invocationNum=4, lastUserInput="different text")
            )
        )
        # Trace the actual CLI entry directly (avoiding runpy->pkgutil->typing on Python 3.11-3.13).
        probe = """
import sys
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, './scripts')
with open(script, 'rb') as stream:
    code = compile(stream.read(), script, 'exec')
before = set(sys.modules)
try:
    exec(code, {'__name__': '__main__', '__file__': script})
except SystemExit as done:
    assert done.code == 0
"""
        cmd = [
            sys.executable,
            "-B",
            "-W",
            "default",
            "-S",
            "-c",
            probe,
            "./scripts/hook_entry.py",
            "--event",
            "PreInvocation",
        ]
        for name, payload, forbidden in (
            ("warm", self.p, {"guard", "anchor", "delivery", "handoff_session", "conversation_service", "urllib.request"}),
            ("cold", dict(self.p, conversationId="new-cold"), {"relay_core", "dataclasses", "typing", "inspect"}),
        ):
            with self.subTest(path=name):
                args = cmd.copy()
                args[args.index(probe)] = probe + f"assert not {forbidden!r} & (set(sys.modules) - before)"
                result = run_child(args, cwd=ROOT, text=True, capture_output=True, check=True, input=json.dumps(payload))
                self.assertEqual(json.loads(result.stdout), {})
                self.assertEqual(result.stderr, "")
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"PRIVATE_INPUT_MARKER", path.read_bytes())

    def test_transcript_policy_binding_telemetry_and_receipt_invalidation(self):
        self.invoke()
        self.assertTrue(hook_cache.can_skip(self.p))
        with self.path.open("a") as out:
            out.write(response(310000))
        self.assertFalse(hook_cache.can_skip(self.p))
        self.assertIn("310,000", str(self.invoke()))
        self.assertTrue(hook_cache.can_skip(self.p))
        self.path.write_text(response(80000))
        self.assertFalse(hook_cache.can_skip(self.p))
        self.invoke()
        held = self.path.with_suffix(".replacement")
        held.write_text(response(90000))
        os.replace(held, self.path)
        self.assertFalse(hook_cache.can_skip(self.p))
        self.invoke()
        self.assertTrue(hook_cache.can_skip(self.p))
        config = self.root / "policy.json"
        config.write_text('{"t_max": 70000}')
        config.chmod(0o600)
        self.assertFalse(hook_cache.can_skip(self.p))
        self.assertIn("90,000", str(self.invoke()))
        config.unlink()
        self.assertFalse(hook_cache.can_skip(self.p))
        self.invoke()
        key = guard.resolve_session_key(self.p)
        for dirname, prefix in ((".bindings", "binding-"), (".relays", "relay-")):
            path = self.root / dirname / (prefix + key + ".json")
            path.parent.mkdir(exist_ok=True, mode=0o700)
            path.write_text("{}")
            self.assertFalse(hook_cache.can_skip(self.p))
            path.unlink()
        with mock.patch.dict(os.environ, COMPACTION_GUARD_RECORD_HOOK_EVENTS="1"):
            self.assertFalse(hook_cache.can_skip(self.p))
            self.invoke()
            self.assertEqual(
                len(list((self.root / ".observations").glob("*.jsonl"))), 1
            )
        for field in ("reasoningTier", "hostVersion", "modelName"):
            self.assertFalse(hook_cache.can_skip(dict(self.p, **{field: "new"})))
        with mock.patch.dict(
            os.environ, COMPACTION_GUARD_POLICY_FILE=str(self.root / "missing.json")
        ):
            self.assertFalse(hook_cache.can_skip(self.p))
        data_path = Path(guard.state_path_for(key))
        data = json.loads(data_path.read_text())
        data["last_ctx"] = 310000
        data_path.write_text(json.dumps(data))
        self.assertFalse(hook_cache.can_skip(self.p))

    def test_repeat_high_missing_models_cwd_and_pending_line(self):
        self.path.write_text(response(310000))
        for model in (None, "auto"):
            req = dict(self.p, conversationId="target-" + str(model))
            req.pop("workspacePaths")
            if model is None:
                req.pop("modelName")
            else:
                req["modelName"] = model
            self.assertIn("310,000", str(self.invoke(req)))
            self.assertTrue(hook_cache.can_skip(req))
            self.assertEqual(self.invoke(req), {})
        self.path.write_text(response(80000) + '{"type":')
        self.assertFalse(hook_cache.can_skip(req))
        self.invoke(req)
        self.assertFalse(hook_cache.can_skip(req))

    def test_legacy_state_reacquires_proof_and_same_size_rewrite_invalidates(self):
        self.path.write_text(response(260000))
        self.assertIn("260,000", str(self.invoke()))
        state_file = Path(guard.state_path_for(guard.resolve_session_key(self.p)))
        record = json.loads(state_file.read_text())
        record.pop("quiet_proof")
        private_store.atomic_write_private(state_file, json.dumps(record))
        self.assertFalse(hook_cache.can_skip(self.p))
        self.assertEqual(self.invoke(), {})
        self.assertTrue(hook_cache.can_skip(self.p))
        previous = self.path.stat()
        self.path.write_text(response(300000))
        os.utime(
            self.path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000)
        )
        self.assertEqual(self.path.stat().st_ino, previous.st_ino)
        self.assertEqual(self.path.stat().st_size, previous.st_size)
        self.assertFalse(hook_cache.can_skip(self.p))
        self.assertIn("300,000", str(self.invoke()))

    def test_gc_deadline_occupied_lock_and_idle_ttl_use_the_full_handler(self):
        self.invoke()
        key = guard.resolve_session_key(self.p)
        with private_store.file_lock(guard.lock_path_for(key)):
            self.assertFalse(hook_cache.can_skip(self.p))
        stamp = Path(guard.state_dir_path()) / ".last-gc"
        private_store.atomic_write_private(
            stamp, json.dumps([int(time.time()) - 3601, 0])
        )
        self.assertFalse(hook_cache.can_skip(self.p))
        self.invoke()
        self.assertEqual(json.loads(stamp.read_text())[1], 1)
        self.assertTrue(hook_cache.can_skip(self.p))
        self.path.write_text(response(170000))
        config = self.root / "policy.json"
        config.write_text('{"enable_idle_ttl_alert":true}')
        config.chmod(0o600)
        self.invoke(dict(self.p, nowEpoch=1735689600))
        self.assertFalse(hook_cache.can_skip(self.p))
        late = dict(self.p, nowEpoch=1735693201)
        self.assertIn("闲置", str(self.invoke(late)))
        self.assertEqual(self.invoke(late), {})


if __name__ == "__main__":
    unittest.main()
