"""Relay transactions through real file, CLI and Hook boundaries with an isolated host double."""

import contextlib
import dataclasses
import errno
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from child_runtime import child_environment, run_child

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import anchor  # noqa: E402  (load the exact candidate tree above)
import delivery  # noqa: E402
import handoff_session as relay  # noqa: E402
import policy  # noqa: E402
import private_store  # noqa: E402
import registry  # noqa: E402
import relay_core  # noqa: E402
import relay_outbox  # noqa: E402

MD = "".join("## %d. Section %d\nFixture work.\n" % (i, i) for i in range(1, 6))
CLOCK = 1_770_000_000
KILLED = 76


class DiskHost:
    """Deliberately non-idempotent host. Its create counter survives a killed client."""

    def __init__(self, folder, kill_after_accept=False):
        self.path = folder / "host.json"
        self.kill_after_accept = kill_after_accept

    def targets(self):
        return json.loads(self.path.read_text()) if self.path.exists() else []

    def rpc(self, method, body, **kwargs):
        source = {
            "id": "source",
            "metadata": {"projectId": "p"},
            "annotations": {"title": "Fixture"},
        }
        targets = self.targets()
        if method == "GetConversation":
            row = next(
                (
                    row
                    for row in [source] + targets
                    if row["id"] == body["conversationId"]
                ),
                None,
            )
            if row is None:
                raise relay.ConversationServiceError("NOT_FOUND")
            return {"conversation": row}
        if method == "ListConversations":
            return {"conversations": targets}
        if method == "CreateConversation":
            cid = "target-" + str(len(targets) + 1)
            record = {
                "id": cid,
                "metadata": {"projectId": body["projectId"], "tags": body["tags"]},
                "state": {
                    "runState": "RUN_STATE_IDLE",
                    "updateTime": "2026-01-01T00:00:00Z",
                },
            }
            targets.append(record)
            self.path.write_text(json.dumps(targets))
            if self.kill_after_accept:
                os._exit(KILLED)
            return {"conversation": record}
        raise AssertionError("Unexpected transport call: " + method)


def stage_worker(folder, stop):
    """Exit from the candidate's actual side-effect boundary; parent reopens the same store."""
    host = DiskHost(folder, kill_after_accept=stop == "accepted")
    actual_journal = relay._journal
    publish = relay._save_fields
    execute = relay._execute_plan

    def journal(record, root, phase):
        actual_journal(record, root, phase)
        if stop == phase:
            os._exit(KILLED)

    def saved(record, fields):
        publish(record, fields)
        if stop == "snapshot":
            os._exit(KILLED)

    def parsed(ctx):
        if stop == "parse":
            os._exit(KILLED)
        return execute(ctx)

    with (
        mock.patch.object(relay, "call_conversation_service", host.rpc),
        mock.patch.object(relay, "_save_fields", saved),
        mock.patch.object(relay, "_journal", journal),
        mock.patch.object(relay, "_execute_plan", parsed),
    ):
        result = relay.execute_relay(
            workspace_path=str(folder / "workspace"),
            anchor_markdown=MD,
            source_cid="source",
            now_epoch=CLOCK,
        )
        if result.get("ok") and stop in ("offer", "ack"):
            target = result["conversation_id"]
            notice = delivery.offer(
                dict(
                    conversationId=target,
                    workspacePaths=[str(folder / "workspace")],
                    nowEpoch=CLOCK + 1,
                ),
                session_start=True,
                pol=policy.load_policy(),
            )
            assert notice["injectSteps"]
            if stop == "offer":
                os._exit(KILLED)
            read = delivery.read_scoped_reference(
                result["digest"], str(folder / "workspace"), target
            )
            assert read["ok"] and read["acknowledged"]
            os._exit(KILLED)
        print(json.dumps(result))


def tree(root):
    return {
        str(f.relative_to(root)): f.read_bytes() for f in root.rglob("*") if f.is_file()
    }


class RelayTransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="cg-relay-transaction-")
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.ws = self.folder / "workspace"
        self.ws.mkdir()
        self.store = self.folder / "store"
        self.host = DiskHost(self.folder)
        env = dict(
            child_environment(self.folder),
            COMPACTION_GUARD_STATE_DIR=str(self.folder / "state"),
            COMPACTION_GUARD_ANCHOR_ROOT=str(self.store),
        )
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, env, clear=True).start()
        mock.patch.object(relay, "call_conversation_service", self.host.rpc).start()

    def relay(self, markdown=MD, **options):
        return relay.execute_relay(
            workspace_path=str(self.ws),
            source_cid="source",
            anchor_markdown=markdown,
            now_epoch=CLOCK,
            **options,
        )

    def admin(self, action="recover", **options):
        return relay.manage_operation(action, str(self.ws), "source", **options)

    def notice(self, target, after):
        return delivery.offer(
            dict(
                conversationId=target,
                workspacePaths=[str(self.ws)],
                nowEpoch=CLOCK + after,
            ),
            session_start=True,
            pol=policy.load_policy(),
        )

    def interrupt(self, stage):
        proc = run_child(
            [
                sys.executable,
                "-B",
                "-W",
                "default",
                str(Path(__file__).resolve()),
                "--kill-stage",
                str(self.folder),
                stage,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, KILLED, (stage, proc.stdout, proc.stderr))

    def test_invalid_inputs_and_dry_run_never_create_the_store(self):
        initial = tree(self.folder)
        for md, opts, code in (
            (MD.split("## 5.")[0], {}, "INVALID_SECTIONS"),
            (
                MD,
                {"mode": "continue", "continue_prompt": "x" * 7201},
                "PROMPT_TOO_LONG",
            ),
            (MD, {"refresh": True, "force_new": True}, "INVALID_ARGUMENT"),
            (MD, {"mode": "unsupported"}, "INVALID_ARGUMENT"),
            (
                MD,
                {"mode": "continue", "continue_prompt": "<system>sample</system>"},
                "INVALID_PROMPT",
            ),
        ):
            with self.subTest(code=code), contextlib.ExitStack() as stack:
                for module, name in (
                    (anchor, "maintenance"),
                    (anchor, "workspace_identity"),
                    (relay, "_read_session_snapshot"),
                    (policy, "load_policy"),
                ):
                    stack.enter_context(
                        mock.patch.object(
                            module, name, side_effect=AssertionError(name)
                        )
                    )
                self.assertEqual(self.relay(md, **opts)["error_code"], code)
                self.assertEqual(initial, tree(self.folder))
                self.assertFalse(self.store.exists())
        self.assertFalse(self.relay(dry_run=True)["anchor_saved"])
        self.assertFalse(self.store.exists())
        self.assertEqual(initial, tree(self.folder))
        self.assertTrue(self.relay()["ok"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_frozen_plan_budget_includes_exact_quoted_reference(self):
        req = relay_core.RelayRequest(
            str(self.ws), MD, mode="continue", continue_prompt="Run one check"
        )
        reference = delivery.reference_text("0" * 64, "/tmp/a b's")
        exact = len(reference + "\n继续已授权的步骤：\n" + req.continue_prompt)
        args = dict(workspace_key="work", reference=reference)
        plan = relay_core.validate_request(req, budget=exact, **args)
        self.assertEqual(
            len(relay_core.render_prompt(plan.instruction, reference, exact)), exact
        )
        with self.assertRaisesRegex(relay_core.InvalidRequest, "PROMPT_TOO_LONG"):
            relay_core.validate_request(req, budget=exact - 1, **args)
        for obj in (req, plan):
            with self.assertRaises(dataclasses.FrozenInstanceError):
                obj.extra = "changed"
        self.assertEqual(relay_core.branch_decision(2, 2, allow_fork=False), "resume")
        self.assertEqual(relay_core.branch_decision(2, 3, allow_fork=False), "conflict")

    def test_effective_prompt_budget_precedes_session_state_and_locks(self):
        reference = delivery.reference_text("0" * 64, str(self.ws.resolve()))
        overhead = len(reference + "\n继续已授权的步骤：\n")
        hard_limit = policy.SETTINGS["anchor_inject_max_chars"].cap
        with mock.patch.object(relay, "_read_session_snapshot", side_effect=AssertionError("session read")), \
             mock.patch.object(policy, "load_policy", side_effect=AssertionError("policy read")):
            result = self.relay(mode="continue", continue_prompt="x" * (hard_limit - overhead + 1))
        self.assertEqual(result["error_code"], "PROMPT_TOO_LONG")
        self.assertFalse(self.store.exists())
        self.store.mkdir(mode=0o700)
        config = self.store / "policy.json"
        config.write_text(json.dumps({"anchor_inject_max_chars": overhead + 3}))
        config.chmod(0o600)
        before = tree(self.store)
        with mock.patch.object(relay, "_read_session_snapshot", side_effect=AssertionError("session read")), \
             mock.patch.object(anchor, "maintenance", side_effect=AssertionError("lock")):
            result = self.relay(mode="continue", continue_prompt="four")
        self.assertEqual(result["error_code"], "PROMPT_TOO_LONG")
        self.assertEqual(before, tree(self.store))
        self.assertTrue(self.relay(mode="continue", continue_prompt="yes")["ok"])
        self.assertEqual(relay_core.branch_decision(2, 3, allow_fork=True), "fork")

    def test_parse_process_exit_has_no_durable_effect(self):
        self.interrupt("parse")
        self.assertFalse(self.store.exists())
        self.assertTrue(self.relay()["ok"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_snapshot_commit_before_outbox_reenters_once(self):
        self.interrupt("snapshot")
        state = relay.execute_status(str(self.ws), "source", detail=True)["detail"]
        self.assertEqual(state["phase"], "writing")
        recovered = self.admin()
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(recovered["revision"], 1)
        self.assertTrue(self.relay()["ok"])
        self.assertEqual(len(self.host.targets()), 1)

    def offline_prepared(self):
        with mock.patch.object(
            relay,
            "call_conversation_service",
            side_effect=relay.ConversationServiceError("SERVICE_OFFLINE"),
        ):
            failed = self.relay()
        self.assertEqual(failed["error_code"], "SERVICE_OFFLINE")
        self.assertTrue(failed["anchor_saved"])
        return failed

    def test_other_normal_request_preserves_offline_outbox_for_public_recovery(self):
        first = self.offline_prepared()
        before = tree(self.store)
        stopped = self.relay(MD + "different", operation_id="future-key")
        self.assertEqual(stopped["error_code"], "PENDING_DRAFT")
        self.assertEqual(tree(self.store), before)
        self.assertFalse(self.host.targets())
        recovered = self.admin()
        self.assertEqual(recovered["digest"], first["digest"])
        self.assertEqual(self.relay()["conversation_id"], recovered["conversation_id"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_explicit_force_new_replaces_offline_outbox_without_overwriting_head(self):
        first = self.offline_prepared()
        head = Path(first["anchor_path"])
        original = head.read_bytes()
        fork = self.relay(MD + "different", force_new=True)
        self.assertTrue(fork["ok"], fork)
        self.assertNotEqual(fork["anchor_path"], str(head))
        self.assertEqual(head.read_bytes(), original)
        self.assertTrue(anchor.read_reference(first["digest"])["ok"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_durable_outbox_recovers_without_original_draft(self):
        self.interrupt("prepared")
        self.assertFalse(self.host.targets())
        recovered = self.admin()
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(self.relay()["conversation_id"], recovered["conversation_id"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_lost_dispatch_reply_recovers_positive_evidence_only(self):
        self.interrupt("accepted")
        state = relay.execute_status(str(self.ws), "source", detail=True)["detail"]
        self.assertTrue(state["dispatch_uncertain"])
        self.assertNotIn("abandon_draft", state["commands"])
        self.assertEqual(
            self.admin("abandon-draft", operation_id=state["operation_id"])[
                "error_code"
            ],
            "DRAFT_NOT_ABANDONABLE",
        )
        self.assertEqual(self.admin(target="source")["error_code"], "CREATE_UNKNOWN")
        self.assertEqual(
            self.relay(MD + "different", force_new=True)["error_code"], "PENDING_CREATE"
        )
        recovered = self.admin(target="target-1")
        self.assertTrue(recovered["ok"], recovered)
        self.assertEqual(len(self.host.targets()), 1)

    def test_dispatch_intent_alone_never_authorizes_resend(self):
        self.interrupt("dispatching")
        self.assertEqual(self.admin()["error_code"], "CREATE_UNKNOWN")
        self.assertEqual(self.relay()["error_code"], "CREATE_UNKNOWN")
        self.assertEqual(self.host.targets(), [])

    def test_drop_offer_then_failed_read_then_ack_stops_offers(self):
        self.interrupt("offer")
        receipt = self.relay()
        target, digest = receipt["conversation_id"], receipt["digest"]
        self.assertFalse(self.notice(target, 2))
        self.assertTrue(self.notice(target, 62)["injectSteps"])
        snapshot = Path(anchor.read_reference(digest)["snapshot_path"])
        offline = self.folder / "offline"
        snapshot.rename(offline)
        try:
            failed = delivery.read_scoped_reference(digest, str(self.ws), target)
            self.assertFalse(failed["ok"])
            self.assertNotEqual(
                anchor.load_binding(target)["delivery_state"], "acknowledged"
            )
        finally:
            offline.rename(snapshot)
        result = delivery.read_scoped_reference(digest, str(self.ws), target)
        self.assertTrue(result["acknowledged"])
        self.assertFalse(self.notice(target, 150))
        self.assertEqual(len(self.host.targets()), 1)

    def test_consumer_ack_is_durable_and_idempotent(self):
        self.interrupt("ack")
        receipt = self.relay()
        self.assertFalse(self.notice(receipt["conversation_id"], 100))
        self.assertTrue(
            delivery.read_scoped_reference(
                receipt["digest"], str(self.ws), receipt["conversation_id"]
            )["acknowledged"]
        )
        self.assertEqual(len(self.host.targets()), 1)

    def test_abandon_requires_the_current_operation_and_cannot_touch_another_workspace(
        self,
    ):
        self.interrupt("writing")
        detail = relay.execute_status(str(self.ws), "source", True)["detail"]
        op = detail["operation_id"]
        other = self.folder / "other"
        other.mkdir()
        self.assertEqual(
            relay.manage_operation("abandon-draft", str(other), "source", op)[
                "error_code"
            ],
            "TARGET_MISMATCH",
        )
        self.assertEqual(
            self.admin("abandon-draft", operation_id="wrong")["error_code"],
            "OPERATION_MISMATCH",
        )
        self.assertTrue(self.admin("abandon-draft", operation_id=op)["ok"])
        self.assertTrue(self.relay(MD + "replaced")["ok"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_force_new_escapes_old_writing_and_forks_a_stale_head(self):
        self.interrupt("writing")
        self.assertEqual(self.relay(MD + "changed")["error_code"], "PENDING_DRAFT")
        first = self.relay(MD + "changed", force_new=True)
        self.assertTrue(first["ok"], first)
        moved = anchor.write_anchor(
            str(self.ws), MD + "other writer", task=first["task"], expected_revision=1
        )
        self.assertEqual(moved["revision"], 2)
        fork = self.relay(MD + "new fork", force_new=True)
        self.assertTrue(fork["ok"], fork)
        self.assertNotEqual(first["task"], fork["task"])
        self.assertEqual(anchor.current_revision(str(self.ws), first["task"]), 2)
        self.assertEqual(len(self.host.targets()), 2)

    def test_public_status_abandon_and_recover_commands(self):
        self.interrupt("writing")
        script = str(ROOT / "scripts" / "handoff_session.py")
        scope = ["--workspace", str(self.ws), "--source-cid", "source"]

        def cli(*args):
            with (
                mock.patch.object(sys, "argv", [script, *args]),
                contextlib.redirect_stdout(io.StringIO()) as stream,
            ):
                code = relay.main()
            return code, json.loads(stream.getvalue())

        status_code, status = cli("status", "--detail", *scope)
        self.assertEqual(status_code, 0)
        op = status["detail"]["operation_id"]
        self.assertIn("abandon_draft", status["detail"]["commands"])
        code, abandoned = cli("abandon-draft", *scope, "--operation-id", op)
        self.assertEqual(code, 0)
        self.assertEqual(abandoned["action"], "abandoned")
        self.interrupt("prepared")
        code, recovered = cli("recover", *scope)
        self.assertEqual(code, 0)
        self.assertEqual(recovered["conversation_id"], "target-1")
        self.assertEqual(len(self.host.targets()), 1)

    def test_recovered_continuation_starts_offer_interval_at_dispatch(self):
        instruction = "Resume the agreed check."
        with mock.patch.object(relay, "_send_prepared", side_effect=OSError):
            failed = self.relay(mode="continue", continue_prompt=instruction)
        self.assertEqual(failed["error_code"], "STORE_UNAVAILABLE")
        # The note was saved hours before the host accepted the prompt.
        delay = 7200
        with mock.patch.object(relay.time, "time", return_value=CLOCK + delay):
            result = self.admin(instruction=instruction)
        self.assertTrue(result["ok"], result)
        cid = result["conversation_id"]
        self.assertEqual(self.notice(cid, delay + 59), {})
        self.assertTrue(self.notice(cid, delay + 60)["injectSteps"])
        self.assertEqual(anchor.load_binding(cid)["offer_count"], 2)

    def test_prepared_continuation_recovers_with_verified_instruction_only(self):
        instruction = "Run the pending fixture once."
        with mock.patch.object(relay, "_send_prepared", side_effect=OSError):
            failed = self.relay(mode="continue", continue_prompt=instruction)
        self.assertEqual(failed["error_code"], "STORE_UNAVAILABLE")
        self.assertFalse(
            any(instruction.encode() in value for value in tree(self.store).values())
        )
        self.assertEqual(self.admin()["error_code"], "CONTINUATION_INPUT_REQUIRED")
        self.assertEqual(
            self.admin(instruction="different")["error_code"], "OPERATION_MISMATCH"
        )
        self.assertTrue(self.admin(instruction=instruction)["ok"])
        self.assertEqual(len(self.host.targets()), 1)

    def test_completed_active_refresh_replay_never_mutates_later_force_new_target(self):
        for activation in ("local_ack", "remote_summary"):
            with self.subTest(activation=activation):
                temp = tempfile.TemporaryDirectory(prefix="cg-refresh-replay-")
                self.addCleanup(temp.cleanup)
                folder = Path(temp.name).resolve()
                ws = folder / "ws"
                ws.mkdir()
                store = folder / "anchors"
                host = DiskHost(folder)
                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "COMPACTION_GUARD_ANCHOR_ROOT": str(store),
                            "COMPACTION_GUARD_STATE_DIR": str(folder / "state"),
                            "COMPACTION_GUARD_DISABLE_GC": "1",
                        },
                    ),
                    mock.patch.object(
                        relay, "call_conversation_service", side_effect=host.rpc
                    ),
                ):
                    first = relay.execute_relay(
                        workspace_path=str(ws),
                        anchor_markdown=MD + "v1",
                        source_cid="source",
                        project_id="p",
                        now_epoch=CLOCK,
                    )
                    self.assertTrue(first["ok"], first)
                    self.assertEqual(first["conversation_id"], "target-1")
                    if activation == "local_ack":
                        acked = delivery.read_scoped_reference(
                            first["digest"], str(ws), "target-1"
                        )
                        self.assertTrue(acked["acknowledged"])
                    else:
                        targets = host.targets()
                        targets[0]["state"]["summary"] = "User already replied"
                        host.path.write_text(json.dumps(targets))

                    refreshed = relay.execute_relay(
                        workspace_path=str(ws),
                        anchor_markdown=MD + "followup",
                        source_cid="source",
                        project_id="p",
                        refresh=True,
                        operation_id="op-refresh-1",
                        now_epoch=CLOCK + 10,
                    )
                    self.assertTrue(refreshed["ok"], refreshed)
                    self.assertEqual(refreshed["action"], "target_active")
                    self.assertEqual(refreshed["conversation_id"], "target-1")
                    self.assertTrue(refreshed.get("followup_digest"))

                    second = relay.execute_relay(
                        workspace_path=str(ws),
                        anchor_markdown=MD + "new-successor",
                        source_cid="source",
                        project_id="p",
                        force_new=True,
                        now_epoch=CLOCK + 20,
                    )
                    self.assertTrue(second["ok"], second)
                    self.assertEqual(second["conversation_id"], "target-2")
                    before_binding = anchor.load_binding("target-2", root=str(store))
                    self.assertEqual(before_binding["anchor_rev"], 2)

                    replayed = relay.execute_relay(
                        workspace_path=str(ws),
                        anchor_markdown=MD + "followup",
                        source_cid="source",
                        project_id="p",
                        refresh=True,
                        operation_id="op-refresh-1",
                        now_epoch=CLOCK + 30,
                    )
                    self.assertTrue(replayed["ok"], replayed)
                    self.assertTrue(replayed.get("historical_receipt"))
                    self.assertEqual(replayed["conversation_id"], "target-1")
                    self.assertEqual(
                        replayed.get("followup_digest"), refreshed["followup_digest"]
                    )
                    after_binding = anchor.load_binding("target-2", root=str(store))
                    self.assertEqual(after_binding["anchor_rev"], 2)
                    self.assertEqual(after_binding["digest"], before_binding["digest"])

    def test_incomplete_read_maps_to_structured_transport_unknown(self):
        import conversation_service

        class TruncatedResponse:
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *_args):
                raise http.client.IncompleteRead(b"abc", 32)

        class FakeOpener:
            def open(self, *_args, **_kwargs):
                return TruncatedResponse()

        with mock.patch.object(
            conversation_service.urllib.request, "build_opener", return_value=FakeOpener()
        ):
            with self.assertRaises(conversation_service.ConversationServiceError) as ctx:
                conversation_service.call_conversation_service(
                    "CreateConversation",
                    {"projectId": "p"},
                    ls_address="127.0.0.1:43210",
                    csrf_token="tok-1",
                )
        self.assertEqual(ctx.exception.code, "TRANSPORT_UNKNOWN")

    def test_sandbox_eperm_maps_to_sandbox_blocked_and_keeps_unsafe_path_separate(self):
        script = str(ROOT / "scripts" / "handoff_session.py")
        scope = ["--workspace", str(self.ws), "--source-cid", "source"]
        note_file = self.folder / "note.md"
        note_file.write_text(MD, encoding="utf-8")

        def run_cli(*args):
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(sys, "argv", [script, *args]))
                stream = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                code = relay.main()
            return code, json.loads(stream.getvalue())

        # 1. Automatic relay hitting EPERM on policy.json returns SANDBOX_BLOCKED (exit 3) with diagnostics
        with mock.patch.object(
            policy, "_read_file", side_effect=PermissionError(errno.EPERM, "Operation not permitted")
        ):
            rc, out = run_cli("relay", *scope, "--mode", "idle", "--automatic", "--anchor-file", str(note_file))
        self.assertEqual(rc, 3)
        self.assertEqual(out["error_code"], "SANDBOX_BLOCKED")
        self.assertTrue(out["safe_mode"])
        self.assertEqual(out["policy_diagnostics"][0]["code"], "store_permission_denied")
        self.assertEqual(out["hint"], registry.ERRORS["SANDBOX_BLOCKED"])

        # 2. Corrupt policy.json still returns AUTOMATION_DISABLED (exit 1) with safe_mode & diagnostics
        self.store.mkdir(mode=0o700, exist_ok=True)
        pf = self.store / "policy.json"
        pf.write_text("{corrupt", encoding="utf-8")
        pf.chmod(0o600)
        rc, out = run_cli("relay", *scope, "--mode", "idle", "--automatic", "--anchor-file", str(note_file))
        self.assertEqual(rc, 1)
        self.assertEqual(out["error_code"], "AUTOMATION_DISABLED")
        self.assertTrue(out["safe_mode"])
        self.assertTrue(out["policy_diagnostics"])
        pf.unlink()

        # 3. Manual relay hitting EPERM during storage returns SANDBOX_BLOCKED (exit 3),
        #    while UnsafePath / generic OSError stays STORE_UNAVAILABLE (exit 1)
        with mock.patch.object(
            anchor, "maintenance", side_effect=PermissionError(errno.EACCES, "Permission denied")
        ):
            rc, out = run_cli("relay", *scope, "--mode", "idle", "--anchor-file", str(note_file))
        self.assertEqual(rc, 3)
        self.assertEqual(out["error_code"], "SANDBOX_BLOCKED")

        with mock.patch.object(
            anchor, "maintenance", side_effect=private_store.UnsafePath("insecure_permissions")
        ):
            rc, out = run_cli("relay", *scope, "--mode", "idle", "--anchor-file", str(note_file))
        self.assertEqual(rc, 1)
        self.assertEqual(out["error_code"], "STORE_UNAVAILABLE")

        # 4. recover & abandon-draft hitting EPERM return SANDBOX_BLOCKED (exit 3)
        with mock.patch.object(
            relay_outbox, "load", side_effect=PermissionError(errno.EPERM, "Operation not permitted")
        ):
            rc_rec, out_rec = run_cli("recover", *scope)
            rc_ab, out_ab = run_cli("abandon-draft", *scope, "--operation-id", "a" * 64)
            rc_st, out_st = run_cli("status", *scope)
        self.assertEqual((rc_rec, out_rec["error_code"]), (3, "SANDBOX_BLOCKED"))
        self.assertEqual((rc_ab, out_ab["error_code"]), (3, "SANDBOX_BLOCKED"))
        self.assertEqual((rc_st, out_st["error_code"]), (3, "SANDBOX_BLOCKED"))

        # 5. _recover_prepared differentiates store_access_denied vs corrupt policy safe_mode
        self.offline_prepared()
        with mock.patch.object(
            policy, "_read_file", side_effect=PermissionError(errno.EPERM, "Operation not permitted")
        ):
            rc, out = run_cli("recover", *scope)
        self.assertEqual(rc, 3)
        self.assertEqual(out["error_code"], "SANDBOX_BLOCKED")
        self.assertTrue(out["safe_mode"])
        self.assertEqual(out["policy_diagnostics"][0]["code"], "store_permission_denied")

        # Mark the prepared record automatic and corrupt policy.json -> AUTOMATION_DISABLED with diagnostics
        op_path = self.store / ".operations" / (anchor.session_key_for_cid("source") + ".json")
        op_doc = json.loads(op_path.read_text(encoding="utf-8"))
        op_doc["automatic"] = True
        private_store.atomic_write_private(str(op_path), json.dumps(op_doc))
        pf.write_text("{corrupt", encoding="utf-8")
        pf.chmod(0o600)
        rc, out = run_cli("recover", *scope)
        self.assertEqual(rc, 1)
        self.assertEqual(out["error_code"], "AUTOMATION_DISABLED")
        self.assertTrue(out["safe_mode"])
        self.assertTrue(out["policy_diagnostics"])
        pf.unlink()

    def test_cli_file_inputs_work_for_relay_refresh_recover_and_stdin_fallback(self):
        script = str(ROOT / "scripts" / "handoff_session.py")
        scope = ["--workspace", str(self.ws), "--source-cid", "source"]
        scratch = self.folder / "scratch"
        scratch.mkdir()
        note1 = scratch / "note1.md"
        note2 = scratch / "note2.md"
        note3 = scratch / "note3.md"
        note1.write_text(MD + "Round 1.\n", encoding="utf-8")
        note2.write_text(MD + "Round 2.\n", encoding="utf-8")
        note3.write_text(MD + "Round 3.\n", encoding="utf-8")

        prompt_bom_crlf = scratch / "prompt-bom.txt"
        prompt_bom_crlf.write_bytes(b"\xef\xbb\xbfVerify file input.\r\nReport checks.\r\n")
        prompt_lf = scratch / "prompt-lf.txt"
        prompt_lf.write_text("Verify file input.\nReport checks.\n", encoding="utf-8")

        class _NoStdin:
            def read(self, *_args, **_kwargs):
                raise AssertionError("stdin must not be read when --anchor-file is supplied")

        def run_cli(stdin_obj, *args):
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(sys, "argv", [script, *args]))
                stack.enter_context(mock.patch.object(sys, "stdin", stdin_obj))
                stream = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                code = relay.main()
            return code, json.loads(stream.getvalue())

        # 1. Initial idle relay via --anchor-file
        rc1, out1 = run_cli(_NoStdin(), "relay", *scope, "--mode", "idle", "--anchor-file", str(note1))
        self.assertEqual(rc1, 0, out1)
        self.assertTrue(out1["ok"])
        self.assertEqual(out1["revision"], 1)

        # 2. Refresh in place via --anchor-file
        rc2, out2 = run_cli(_NoStdin(), "relay", *scope, "--refresh", "--mode", "idle", "--anchor-file", str(note2))
        self.assertEqual(rc2, 0, out2)
        self.assertTrue(out2["ok"])
        self.assertEqual(out2["revision"], 2)
        self.assertEqual(out2["conversation_id"], out1["conversation_id"])

        # 3. Prepared offline continue via --anchor-file + BOM/CRLF --continue-prompt-file, recovered via LF file
        with mock.patch.object(
            relay,
            "call_conversation_service",
            side_effect=relay.ConversationServiceError("SERVICE_OFFLINE"),
        ):
            rc_off, out_off = run_cli(
                _NoStdin(),
                "relay",
                *scope,
                "--mode",
                "continue",
                "--force-new",
                "--anchor-file",
                str(note3),
                "--continue-prompt-file",
                str(prompt_bom_crlf),
            )
        self.assertEqual((rc_off, out_off["error_code"]), (3, "SERVICE_OFFLINE"))

        rc_rec, out_rec = run_cli(
            _NoStdin(),
            "recover",
            *scope,
            "--continue-prompt-file",
            str(prompt_lf),
        )
        self.assertEqual(rc_rec, 0, out_rec)
        self.assertTrue(out_rec["ok"])

        # 4. Backward compatibility: manual CLI stdin + inline --continue-prompt still works
        rc_stdin, out_stdin = run_cli(
            io.StringIO(MD + "Manual stdin.\n"),
            "relay",
            *scope,
            "--mode",
            "continue",
            "--force-new",
            "--continue-prompt",
            "Inline manual prompt",
        )
        self.assertEqual(rc_stdin, 0, out_stdin)
        self.assertTrue(out_stdin["ok"])
        self.assertEqual(out_stdin["mode"], "continue")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--kill-stage"]:
        stage_worker(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
