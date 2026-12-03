"""Policy schema, controlled overrides and fail-safe behavior on existing bad files."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import conversation_service
import policy
import registry


class LocalPolicyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "private"
        self.path = self.root / "policy.json"
        env = mock.patch.dict(os.environ, {
            "HOME": folder.name, "TMPDIR": folder.name,
            "PYTHONDONTWRITEBYTECODE": "1", "COMPACTION_GUARD_ANCHOR_ROOT": str(self.root),
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def write(self, raw):
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.path.write_bytes(raw)
        self.path.chmod(0o600)

    def test_first_run_explicitly_missing_and_recovery(self):
        fresh = policy.load_policy()
        self.assertFalse(self.root.exists())
        self.assertTrue(fresh["auto_relay"])
        self.assertFalse(fresh["safe_mode"])
        self.assertEqual(fresh["policy_diagnostics"], [])
        with mock.patch.dict(os.environ, {"COMPACTION_GUARD_POLICY_FILE": str(self.path)}):
            missing = policy.load_policy()
        self.assertTrue(missing["safe_mode"])
        self.assertFalse(self.root.exists())

        self.write(b'{"auto_relay": false}')
        self.assertFalse(policy.load_policy()["auto_relay"])
        self.write(b'{"auto_relay":false,')
        corrupt = policy.load_policy()
        self.assertFalse(corrupt["auto_relay"])
        self.assertFalse(corrupt["auto_continue"])
        self.assertIn("line 1, column", corrupt["policy_diagnostics"][0]["message"])
        self.assertIn("0600", corrupt["policy_diagnostics"][0]["hint"])
        self.write(b'{"auto_relay":false}')
        fixed = policy.load_policy()
        self.assertFalse(fixed["safe_mode"])
        self.assertFalse(fixed["auto_relay"])
        self.assertEqual(fixed["policy_diagnostics"], [])

    def test_parse_errors_never_reenable_automation_or_expose_input(self):
        inputs = (
            b'[]', b'{"auto_relay":true,"auto_relay":false}', b'{"auto_continue":true,"auto_relay":"off"}',
            b'{"auto_continue":true,"PRIVATE-INPUT-MARKER":true}', b'\xff\xff',
            b" " * 16400, b'{"model_overrides":{"x":{"hosts":{"y":{"unknown":1}}}}}',
        )
        for value in inputs:
            with self.subTest(raw_length=len(value)):
                self.write(value)
                config = policy.load_policy()
                self.assertTrue(config["safe_mode"])
                self.assertFalse(config["auto_relay"])
                self.assertFalse(config["auto_continue"])
                self.assertTrue(config["policy_diagnostics"])
                self.assertNotIn("PRIVATE-INPUT-MARKER", str(config["policy_diagnostics"]))

    @unittest.skipUnless(os.name == "posix", "POSIX private store")
    def test_existing_untrusted_policy_requires_repair(self):
        self.write(b'{"auto_relay":true}')
        self.path.chmod(0o666)
        self.assertTrue(policy.load_policy()["safe_mode"])
        self.path.unlink()
        self.path.symlink_to(self.root / "missing-target")
        self.assertIn("unreadable_policy", policy.load_policy()["policy_issues"])
        self.path.unlink()
        self.path.mkdir()
        self.assertIn("regular file", policy.load_policy()["policy_diagnostics"][0]["message"])

    def test_all_registered_values_change_in_isolation(self):
        for key, field in registry.SETTINGS.items():
            with self.subTest(key=key):
                default = field.default
                if key == "model_overrides":
                    value = {"model-a": {"t_max": 140000}}
                elif type(default) is bool:
                    value = not default
                elif field.cap:
                    value = field.cap - 1
                elif type(default) in (int, float):
                    value = default + 1
                else:
                    value = "test-model"
                self.write(json.dumps({key: value}).encode())
                effective = policy.load_policy()
                self.assertEqual(effective[key], value)
                self.assertEqual(effective["policy_issues"], [])
                self.assertFalse(effective["safe_mode"])

    def test_threshold_profile_scope_and_migration(self):
        self.write(json.dumps({
            "model_overrides": {"m": {"t_max": 12, "tiers": {"h": {"t_max": 8}},
                                      "hosts": {"build": {"t_max": 6, "tiers": {"h": {"t_max": 4}}}}}},
            "binding_gc_max_age_days": 1,
        }).encode())
        model = policy.load_policy()
        self.assertNotIn("binding_gc_max_age_days", model)
        self.assertFalse(model["safe_mode"])
        self.assertIn("retired_setting", model["policy_issues"])
        self.assertIn("persist", model["policy_diagnostics"][0]["hint"])
        self.assertEqual([policy.effective_policy(model, *args)["t_max"] for args in
                         [("m",), ("m", "h"), ("m", "", "build"), ("m", "h", "build")]],
                         [12, 8, 6, 4])

    def test_non_posix_diagnostic_without_file_io(self):
        with mock.patch.object(policy.os, "name", "nt"), mock.patch.object(policy, "_read_file") as read:
            result = policy.platform_diagnostic()
            self.assertEqual(result["error_code"], "UNSUPPORTED_PLATFORM")
            self.assertEqual(result["hint"], registry.ERRORS[result["error_code"]])
            self.assertTrue(policy.load_policy()["safe_mode"])
            read.assert_not_called()

    def test_peer_text_never_enters_registry_message(self):
        error = conversation_service.ConversationServiceError("AUTH_REQUIRED", "private peer text")
        self.assertEqual(str(error), registry.ERRORS["AUTH_REQUIRED"])
        self.assertNotIn("private", str(error))


if __name__ == "__main__":
    unittest.main()
