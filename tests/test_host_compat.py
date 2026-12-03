"""Process-level runtime, local HTTP, and released 1.4 disk-format contracts."""

import hashlib
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

from child_runtime import child_environment, run_child, split_shell_command
import test_compaction_guard as release

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "golden-v1.4.json"


class HostAndCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cg-host-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.store = self.base / "anchors"
        env = dict(
            child_environment(self.base),
            COMPACTION_GUARD_ANCHOR_ROOT=str(self.store),
            COMPACTION_GUARD_STATE_DIR=str(self.base / "state"),
            COMPACTION_GUARD_DISABLE_GC="1",
        )
        replace = mock.patch.dict(os.environ, env, clear=True)
        replace.start()
        self.addCleanup(replace.stop)
        self.manifest = json.loads((ROOT / "hooks.json").read_text())[
            "compaction-guard"
        ]

    def cli(self, script, *args, content="", check=True):
        proc = run_child(
            [
                sys.executable,
                "-B",
                "-W",
                "default",
                str(ROOT / "scripts" / script),
                *args,
            ],
            input=content,
            capture_output=True,
            text=True,
            cwd=self.base,
            check=check,
        )
        return json.loads(proc.stdout)

    def hook(self, event, target, workspace, epoch):
        payload = {
            "conversationId": target,
            "workspacePaths": [workspace],
            "transcriptPath": str(self.base / "no-transcript.jsonl"),
            "nowEpoch": epoch,
        }
        proc = run_child(
            self.manifest[event][0]["command"],
            shell=True,
            cwd=ROOT,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def restore_v14(self):
        """The archived head/snapshot bytes already contain their real v1.4 digests."""
        fixture = json.loads(FIXTURE.read_text())
        self.assertEqual(fixture["source_version"], "1.4.0")
        for relative, template in fixture["files"].items():
            path = self.base / relative
            missing = []
            parent = path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir(mode=0o700)
            data = template.replace("{ANCHORS}", str(self.store)).encode()
            path.write_bytes(data)
            path.chmod(0o600)
            if ".snapshots" in path.parts:
                self.assertEqual(hashlib.sha256(data).hexdigest(), path.stem)
        return fixture["samples"]

    def test_manifest_interpreter_flags_and_detected_child_warning(self):
        probe = "import json,sys;print(json.dumps([sys.executable,sys.warnoptions,sys.dont_write_bytecode]))"
        for name in ("SessionStart", "PreInvocation"):
            words = split_shell_command(self.manifest[name][0]["command"])
            script_pos = next(i for i, word in enumerate(words) if word.endswith(".py"))
            result = run_child(
                [*words[:script_pos], "-c", probe],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            child, flags, bytecode_disabled = json.loads(result.stdout)
            self.assertTrue(os.path.samefile(child, sys.executable))
            self.assertIn("default", flags)
            self.assertTrue(bytecode_disabled)
        with self.assertRaisesRegex(AssertionError, "RuntimeWarning"):
            run_child(
                [
                    "python3",
                    "-c",
                    "import warnings; warnings.warn('fixture marker', RuntimeWarning)",
                ],
                capture_output=True,
                text=True,
                check=True,
            )

    @unittest.skipUnless(os.name == "posix", "v1.4 archive fixture uses POSIX root paths")
    def test_release_v14_heads_bindings_outgoing_journal_and_state(self):
        import anchor
        import guard

        samples = self.restore_v14()
        for name, row in samples.items():
            with self.subTest(name=name):
                digest = row["digest"]
                result = self.cli("anchor.py", "read-ref", digest, "--workspace", "/")
                self.assertTrue(result["ok"])
                self.assertEqual(
                    hashlib.sha256(result["body"].encode()).hexdigest(), digest
                )
                self.assertIn("Frozen v1.4 " + name, result["body"])
                self.assertEqual(anchor.current_revision("/", row["task"]), 1)
                self.assertEqual(anchor.load_binding(row["target"])["digest"], digest)
                self.assertEqual(
                    anchor.load_relay_record(row["source"])["digest"], digest
                )
                status = self.cli(
                    "handoff_session.py",
                    "status",
                    "--workspace",
                    "/",
                    "--source-cid",
                    row["source"],
                    "--detail",
                )
                self.assertEqual(status["ctx"], 270000)
                self.assertEqual(status["outgoing_relay"]["spawned_cid"], row["target"])
                self.assertEqual(status["detail"]["operation_id"], row["operation_id"])
                journal = status["operation"]
                self.assertEqual(
                    (journal["phase"], journal["digest"]), ("bound", digest)
                )
                state, present = guard.load_state(
                    anchor.session_key_for_cid(row["source"])
                )
                self.assertTrue(present)
                self.assertEqual(state["last_ctx"], 270000)
                historical = self.store / ".snapshots" / (digest + ".md")
                self.assertEqual(
                    hashlib.sha256(historical.read_bytes()).hexdigest(), digest
                )

    @unittest.skipUnless(os.name == "posix", "v1.4 archive fixture uses POSIX root paths")
    def test_release_v14_offers_and_confirmations(self):
        import anchor

        samples = self.restore_v14()
        now = 1735689600
        for key in ("offered", "in-prompt"):
            row = samples[key]
            self.assertEqual(
                self.hook("SessionStart", row["target"], "/", now + 7200), {}
            )
            acknowledged = self.cli(
                "anchor.py",
                "read-ref",
                row["digest"],
                "--workspace",
                "/",
                "--target-cid",
                row["target"],
            )
            self.assertTrue(acknowledged["ok"])
            self.assertTrue(acknowledged["acknowledged"])
            self.assertEqual(
                anchor.load_binding(row["target"])["delivery_state"], "acknowledged"
            )
        pending = samples["pending"]
        out = self.hook("SessionStart", pending["target"], "/", now)
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        command = split_shell_command(text.splitlines()[-1])
        self.assertIn(pending["digest"], command)
        self.assertEqual(
            self.hook("PreInvocation", pending["target"], "/", now + 1), {}
        )
        retried = self.hook("PreInvocation", pending["target"], "/", now + 3600)
        self.assertIn(pending["digest"], json.dumps(retried))
        ack = run_child(
            command, cwd=self.base, capture_output=True, text=True, check=True
        )
        self.assertIn("Frozen v1.4 pending", json.loads(ack.stdout)["body"])
        self.assertEqual(
            anchor.load_binding(pending["target"])["delivery_state"], "acknowledged"
        )
        self.assertEqual(
            self.hook("PreInvocation", pending["target"], "/", now + 7200), {}
        )

    def test_manifest_and_relay_cli_use_real_loopback_http(self):
        # This case must fail visibly if loopback is unavailable. No conditional fake transport.
        server = release.MockConversationServer()
        self.addCleanup(server.close)
        self.assertTrue(server.real_http)
        workspace = self.base / "example project"
        workspace.mkdir()
        credentials = mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_LS_ADDRESS": server.address,
                "ANTIGRAVITY_CSRF_TOKEN": server.expected_token,
            },
        )
        credentials.start()
        self.addCleanup(credentials.stop)
        for mode in ("idle", "continue"):
            source = "net-" + mode
            server.seed(source, title="Local transport fixture")
            args = [
                "relay",
                "--workspace",
                str(workspace),
                "--source-cid",
                source,
                "--mode",
                mode,
            ]
            if mode == "continue":
                args.extend(["--continue-prompt", "Run the agreed fixture check"])
            receipt = self.cli(
                "handoff_session.py",
                *args,
                content=release.sample_five_section_md(mode)
            )
            self.assertTrue(receipt["ok"])
            create = [
                body for method, body in server.calls if method == "CreateConversation"
            ][-1]
            self.assertEqual(create["projectId"], "proj-1")
            if mode == "idle":
                self.assertNotIn("prompt", create)
                offered = self.hook(
                    "SessionStart",
                    receipt["conversation_id"],
                    str(workspace),
                    1735689600,
                )
                message = offered["injectSteps"][0]["systemMessage"]["systemMessage"]
                read = run_child(
                    split_shell_command(message.splitlines()[-1]),
                    cwd=self.base,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("idle", json.loads(read.stdout)["body"])
            else:
                self.assertIn(receipt["digest"], create["prompt"][0]["text"])
                self.assertIn(
                    "Run the agreed fixture check", create["prompt"][0]["text"]
                )
            self.assertIn((source, '"version-one"'), server.update_versions)
        self.assertEqual(
            sum(method == "CreateConversation" for method, _ in server.calls), 2
        )
        server.seed("net-forbidden")
        server.force_status["CreateConversation"] = 403
        failed = self.cli(
            "handoff_session.py",
            "relay",
            "--workspace",
            str(workspace),
            "--source-cid",
            "net-forbidden",
            content=release.sample_five_section_md("offline"),
            check=False,
        )
        self.assertEqual(failed["error_code"], "FORBIDDEN")
        self.assertTrue(failed["anchor_saved"])
        self.assertNotIn(server.expected_token, json.dumps(failed))

    def test_read_ref_remains_immutable_when_write_policy_tightens(self):
        workspace = self.base / "policy-immutability-ws"
        workspace.mkdir()
        body = (
            "## 1. Goal\n"
            + ("Keep historical snapshot bytes immutable. " * 40)
            + "\n## 2. Files\n"
            + ("scripts/anchor.py " * 60)
            + "\n## 3. Checks\n"
            + ("Verify exact SHA-256 parity. " * 40)
            + "\n## 4. Rejected\n"
            + ("Re-trimming published snapshots breaks integrity. " * 35)
            + "\n## 5. Next\nMarker: amber-quartz.\n"
        )
        written = self.cli(
            "anchor.py", "write", "--workspace", str(workspace), content=body
        )
        self.assertTrue(written["ok"])
        digest = written["digest"]
        initial = self.cli("anchor.py", "read-ref", digest, "--workspace", str(workspace))
        self.assertTrue(initial["ok"])
        self.assertGreater(len(initial["body"]), 3000)
        self.assertEqual(hashlib.sha256(initial["body"].encode("utf-8")).hexdigest(), digest)

        policy_file = self.store / "policy.json"
        for limit, read_cap in ((1200, 65536), (50, 1024)):
            policy_file.write_text(
                json.dumps(
                    {"anchor_body_max_chars": limit, "anchor_max_read_bytes": read_cap}
                ),
                encoding="utf-8",
            )
            policy_file.chmod(0o600)
            reread = self.cli(
                "anchor.py", "read-ref", digest, "--workspace", str(workspace)
            )
            self.assertTrue(reread["ok"], (limit, reread))
            self.assertEqual(reread["body"], initial["body"])
            self.assertEqual(
                hashlib.sha256(reread["body"].encode("utf-8")).hexdigest(), digest
            )

    def test_manifest_preinvocation_expands_tilde_transcript_path(self):
        workspace = self.base / "tilde-ws"
        workspace.mkdir()
        log = self.base / "tx-tilde.jsonl"
        log.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": 270000,
                    "cache_read_tokens": 0,
                    "model": "test-model",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        payload = {
            "conversationId": "tilde-conv",
            "workspacePaths": [str(workspace)],
            "transcriptPath": "~/tx-tilde.jsonl",
            "modelName": "test-model",
            "nowEpoch": 1735689600,
        }
        first = run_child(
            self.manifest["PreInvocation"][0]["command"],
            shell=True,
            cwd=ROOT,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        alert = json.loads(first.stdout)
        self.assertTrue(alert.get("injectSteps"), alert)
        second = run_child(
            self.manifest["PreInvocation"][0]["command"],
            shell=True,
            cwd=ROOT,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(second.stdout), {})

    def test_truncated_chunked_http_reply_maps_to_structured_create_unknown(self):
        workspace = self.base / "truncated-http-ws"
        workspace.mkdir()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = listener.getsockname()[1]

        def serve():
            try:
                for _ in range(2):
                    conn, _ = listener.accept()
                    with conn:
                        data = b""
                        while b"\r\n\r\n" not in data:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            data += chunk
                        header_part = data.split(b"\r\n\r\n", 1)[0].decode(
                            "ascii", errors="replace"
                        )
                        if "GetConversation" in header_part:
                            body = json.dumps(
                                {
                                    "conversation": {
                                        "id": "src-trunc",
                                        "metadata": {"projectId": "proj-1"},
                                        "annotations": {"title": "Truncated fixture"},
                                    }
                                }
                            ).encode("utf-8")
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: application/json\r\n"
                                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                                + b"Connection: close\r\n\r\n"
                                + body
                            )
                        else:
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Transfer-Encoding: chunked\r\n"
                                b"Connection: close\r\n\r\n"
                                b"20\r\nabc"
                            )
            finally:
                listener.close()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2.0)
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{port}",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-truncated-test",
            },
        ):
            failed = self.cli(
                "handoff_session.py",
                "relay",
                "--workspace",
                str(workspace),
                "--source-cid",
                "src-trunc",
                content=release.sample_five_section_md("truncated"),
                check=False,
            )
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "CREATE_UNKNOWN")
        self.assertTrue(failed["anchor_saved"])
        status = self.cli(
            "handoff_session.py",
            "status",
            "--workspace",
            str(workspace),
            "--source-cid",
            "src-trunc",
            "--detail",
        )
        self.assertEqual(status["detail"]["phase"], "dispatching")

    def test_empty_history_read_creates_no_lock_or_store(self):
        workspace = self.base / "empty-read-ws"
        workspace.mkdir()
        self.assertFalse(self.store.exists())
        res = self.cli("anchor.py", "read", "--workspace", str(workspace), check=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "missing")
        self.assertFalse(self.store.exists())

    def test_self_check_succeeds_inside_active_host_conversation_env(self):
        with mock.patch.dict(
            os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "active-host-chat-123"}
        ):
            res = self.cli("guard.py", "--self-check")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["checks"]["scoped_read_acknowledged"])


if __name__ == "__main__":
    unittest.main()
