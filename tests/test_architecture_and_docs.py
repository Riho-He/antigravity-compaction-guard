"""Machine-check the release contract against the code users actually execute."""
import ast
import dataclasses
import hashlib
import importlib
import importlib.machinery
import json
import os
import re
import shlex
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote
from child_runtime import child_environment, run_child


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "tools"))
import generate_reference as reference
import policy
import registry
import relay_core


PUBLIC_DOCS = ("README.md", "skills/handoff/SKILL.md", "rules/AGENTS.md")
PURE_STDLIB = {"__future__", "dataclasses", "enum", "hashlib", "json", "math", "re", "typing"}
PLATFORM_STDLIB = {"fcntl", "msvcrt"}
FORBIDDEN_PURE_CALLS = {"open", "input", "print", "eval", "exec", "compile", "__import__", "breakpoint"}
CODE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\Z")


def parsed(path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (item.name.split(".")[0] for item in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module.split(".")[0]


def string_value(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def assignment_reads(tree):
    """Find concrete reads of effective policy values outside validation/diagnostics."""
    keys = set()
    for function in [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]:
        if function.name in ("load_policy", "execute_status", "_with_tiers", "_profile"):
            continue
        for node in ast.walk(function):
            receiver = key = None
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                receiver, key = node.value, node.slice
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "get" and node.args:
                    receiver, key = node.func.value, node.args[0]
            # A textual occurrence in a comment, registry, defaults, or a diagnostic is not a consumer.
            if isinstance(receiver, ast.Name) and receiver.id in ("p", "pol", "policy", "effective", "effective_policy", "replay_policy"):
                keys.add(string_value(key))
    return keys


def literal_codes(node):
    """Inspect emitted values only, excluding test conditions in conditional expressions."""
    if isinstance(node, ast.IfExp):
        yield from literal_codes(node.body)
        yield from literal_codes(node.orelse)
    else:
        value = string_value(node)
        if value and CODE.fullmatch(value):
            yield value


def emitted_codes(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if string_value(key) == "error_code":
                    yield from literal_codes(value)
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "error_code":
                    yield from literal_codes(keyword.value)
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name in ("_failure", "ConversationServiceError", "InvalidRequest") and node.args:
                yield from literal_codes(node.args[0])


class ArchitectureAndDocs(unittest.TestCase):
    def test_functional_core_import_graph_and_boundaries(self):
        local = {p.stem: p for p in SCRIPTS.glob("*.py")}
        visited = set()
        pending = ["relay_core"]
        while pending:
            name = pending.pop()
            if name in visited:
                continue
            visited.add(name)
            tree = parsed(local[name])
            for dependency in imports(tree):
                if dependency in local:
                    pending.append(dependency)
                else:
                    self.assertIn(dependency, PURE_STDLIB, f"{name} imports {dependency}")
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    called = node.func.id if isinstance(node.func, ast.Name) else ""
                    self.assertNotIn(called, FORBIDDEN_PURE_CALLS, f"{name}:{node.lineno}")
        for record in (relay_core.RelayRequest, relay_core.ValidatedRelayPlan):
            self.assertTrue(dataclasses.is_dataclass(record))
            self.assertTrue(record.__dataclass_params__.frozen)
        functions = {n.name: n for n in parsed(SCRIPTS / "handoff_session.py").body if isinstance(n, ast.FunctionDef)}
        entry = functions["execute_relay"]
        self.assertLessEqual(entry.end_lineno - entry.lineno + 1, 100, "The I/O orchestrator absorbed the state machine")
        core_decisions = {
            getattr(node.func, "attr", getattr(node.func, "id", ""))
            for node in ast.walk(parsed(SCRIPTS / "anchor.py"))
            if isinstance(node, ast.Call)
        }
        self.assertTrue({"content_digest", "revision_conflict"}.issubset(core_decisions),
                        "Snapshot publication and the locked revision check must call the pure decisions")

    def test_state_decisions_are_pure_and_conservative(self):
        self.assertEqual(relay_core.pending_action("dispatching", same_intent=False, same_refresh=False, force_new=True), "PENDING_CREATE")
        self.assertFalse(relay_core.may_abandon("dispatching"))
        self.assertTrue(relay_core.may_abandon("writing"))
        self.assertFalse(relay_core.workspace_matches({"workspace_id": "a"}, "b"))
        material = b"revision bytes\n"
        self.assertEqual(relay_core.content_digest(material), hashlib.sha256(material).hexdigest())
        self.assertFalse(relay_core.revision_conflict(3, 3))
        self.assertEqual(relay_core.branch_decision(2, 3, allow_fork=False), "conflict")
        self.assertEqual(relay_core.branch_decision(2, 3, allow_fork=True), "fork")
        self.assertTrue(relay_core.revision_conflict(2, 3))
        self.assertTrue(relay_core.revision_conflict(None, 3))

    def test_python39_grammar_and_standard_library_only(self):
        paths = [p for p in ROOT.rglob("*.py") if ".git" not in p.relative_to(ROOT).parts]
        directories = {p.parent for p in paths}
        local = {p.stem for p in paths} | {p.name for p in directories}
        std = Path(sysconfig.get_path("stdlib")).resolve()
        library = [
            str(std),
            str(std / "lib-dynload"),
            str(std.parent / "DLLs"),
            str(Path(sys.base_prefix).resolve() / "DLLs"),
        ]
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), feature_version=9, filename=str(path))
            for module in imports(tree):
                if module in local or module in sys.builtin_module_names or module in PLATFORM_STDLIB:
                    continue
                if importlib.machinery.FrozenImporter.find_spec(module) is not None:
                    continue
                spec = importlib.machinery.PathFinder.find_spec(module, library)
                self.assertIsNotNone(spec, f"{path.relative_to(ROOT)} imports external module {module}")

    def test_registry_is_used_by_runtime_configuration_and_error_producers(self):
        self.assertEqual(policy.DEFAULT_POLICY, {name: spec.default for name, spec in registry.SETTINGS.items()})
        reads, emitted, runtime_codes = set(), set(), set()
        for path in SCRIPTS.glob("*.py"):
            tree = parsed(path)
            if path.stem != "registry":
                reads.update(assignment_reads(tree))
                runtime_codes.update(string_value(n) for n in ast.walk(tree) if isinstance(n, ast.Constant))
            emitted.update(emitted_codes(tree))
        self.assertFalse(set(registry.SETTINGS) - reads, "Settings lack a runtime read: " + str(sorted(set(registry.SETTINGS) - reads)))
        self.assertNotIn("binding_gc_max_age_days", registry.SETTINGS)
        unused_codes = registry.ERRORS.keys() - (runtime_codes | emitted)
        self.assertFalse(unused_codes, f"Undefined runtime use for registered errors: {sorted(unused_codes)}")
        self.assertTrue(emitted)
        self.assertEqual(emitted - registry.ERRORS.keys(), set(), "Every emitted literal error requires a registered public meaning")

    def test_generated_reference_matches_parsers_and_registry(self):
        published = (ROOT / "docs" / "REFERENCE.md").read_bytes()
        self.assertEqual(reference.render().encode("utf-8"), published)
        parser_map = reference.contract()
        actual = {script: {path: {opt for action in actions for opt in action.option_strings}
                           for path, actions, _ in commands} for script, commands in parser_map.items()}
        self.assertIn("--detail", actual["handoff_session.py"][("status",)])
        self.assertIn(("recover",), actual["handoff_session.py"])
        self.assertIn(("abandon-draft",), actual["handoff_session.py"])
        self.assertIn("--allow-cross-workspace", actual["anchor.py"][("read-ref",)])
        version = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(policy.VERSION, version)
        for rel in PUBLIC_DOCS:
            path = ROOT / rel
            doc = path.read_text(encoding="utf-8")
            self.assertRegex(doc, r"(?<![\d.])" + re.escape(version) + r"(?![\d.])", rel)
            links = re.findall(r"\[[^\]]*\]\(([^\n)]+)\)", doc)
            targets = {(path.parent / unquote(url.split("#")[0])).resolve() for url in links if "://" not in url}
            self.assertIn((ROOT / "docs" / "REFERENCE.md").resolve(), targets, rel)
            prefixes = {name.split("_", 1)[0] for name in registry.ERRORS}
            mentioned = re.findall(r"\b[A-Z]+(?:_[A-Z0-9]+)+\b", doc)
            for name in mentioned:
                if name.split("_", 1)[0] in prefixes:
                    self.assertIn(name, registry.ERRORS, f"{rel}: unknown diagnostic {name}")
            self.check_examples(doc, actual, rel)

    def check_examples(self, doc, actual, rel):
        # Verify every literal long option in a script example against its owning subcommand.
        # Prose, heredocs and command substitutions can accompany the executable examples.
        for line in doc.splitlines():
            for script, commands in actual.items():
                match = re.search(r"(?:^|[/\s`])" + re.escape(script) + r"(?:[\"']?\s+)(.*)", line)
                if not match:
                    continue
                example = re.split(r"[`|;&]|\.\s+", match[1], maxsplit=1)[0].split(" >")[0]
                try:
                    tokens = shlex.split(example)
                except ValueError:
                    continue
                if not tokens:
                    continue
                command = next((token for token in tokens if (token,) in commands), None)
                if command is None:
                    if tokens[0].isascii() and tokens[0].islower() and re.fullmatch(r"[a-z][a-z-]+", tokens[0]):
                        self.fail(f"{rel}: unknown {script} command {tokens[0]}")
                    continue
                allowed = commands[()] | commands[(command,)] | {"--help"}
                for token in tokens:
                    if token.startswith("--"):
                        self.assertIn(token.split("=")[0], allowed, f"{rel}: {script} {command}")

    @unittest.skipUnless(os.name == "posix", "POSIX /bin/sh install/uninstall blocks")
    def test_readme_installs_reads_and_uninstalls_after_normal_hook_use(self):
        blocks = dict(re.findall(r"^<!-- run: ([\w-]+) -->\n```sh\n(.*?)^```$",
                                 (ROOT / "README.md").read_text(encoding="utf-8"), re.M | re.S))
        self.assertEqual(tuple(blocks), ("install", "verify", "save-read", "uninstall-keep", "uninstall-purge"))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            env = child_environment(home)
            installed = home / ".gemini/config/plugins/compaction-guard"
            store = home / ".antigravity-anchors"
            def documented(key):
                result = run_child(["/bin/sh", "-eu"], input=blocks[key], cwd=ROOT if key == "install" else home,
                                   env=env, text=True, capture_output=True, check=True)
                return result.stdout
            documented("install")
            self.assertTrue(json.loads(documented("verify"))["ok"])
            self.assertIn("Recovered revision 1", documented("save-read"))
            log = home / "synthetic.jsonl"
            log.write_text('{"type":"PLANNER_RESPONSE","input_tokens":400,"cache_read_tokens":0,"model":"A"}\n')
            command = json.loads((installed / "hooks.json").read_text())["compaction-guard"]["PreInvocation"][0]["command"]
            payload = dict(conversationId="readme-fixture", transcriptPath=str(log), workspacePaths=[str(home)], modelName="A")
            run_child(["/bin/sh", "-ec", command], cwd=installed, env=env, input=json.dumps(payload),
                      text=True, capture_output=True, check=True)
            self.assertTrue((store / ".state-v4").is_dir())
            documented("uninstall-keep")
            self.assertFalse(installed.exists())
            self.assertTrue(any((store / ".snapshots").glob("*.md")))
            documented("uninstall-purge")
            self.assertFalse(store.exists())

    def test_marketplace_manifest_and_skill_contract(self):
        """Enforce official Antigravity Marketplace plugin & skill validation rules."""
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertIsInstance(manifest, dict)
        name = manifest.get("name", "")
        self.assertRegex(name, r"^[a-z0-9]+(?:-[a-z0-9]+)*\Z")
        self.assertLessEqual(len(name), 64)
        self.assertEqual(name, "compaction-guard")

        display_name = manifest.get("displayName", "")
        self.assertIsInstance(display_name, str)
        self.assertTrue(display_name.strip())
        for forbidden_brand in ("antigravity", "google", "gemini"):
            self.assertNotIn(forbidden_brand, display_name.lower())

        description = manifest.get("description", "")
        self.assertIsInstance(description, str)
        self.assertTrue(20 <= len(description) <= 300)

        version = manifest.get("version", "")
        self.assertRegex(version, r"^\d+\.\d+\.\d+\Z")
        self.assertEqual(version, policy.VERSION)

        logo = manifest.get("logo", "")
        self.assertIsInstance(logo, str)
        self.assertTrue(logo and "://" not in logo and ".." not in Path(logo).parts)
        logo_path = (ROOT / logo).resolve()
        self.assertTrue(logo_path.is_file(), f"Missing logo asset: {logo}")
        self.assertIn(logo_path.suffix.lower(), {".svg", ".png"})
        if logo_path.suffix.lower() == ".svg":
            svg_text = logo_path.read_text(encoding="utf-8")
            self.assertIn("<svg", svg_text)
            vb = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg_text)
            self.assertIsNotNone(vb, "SVG logo must declare a numeric viewBox")
            self.assertEqual(vb.group(1), vb.group(2), "Marketplace logo must be 1:1 square")

        author = manifest.get("author")
        self.assertIsInstance(author, dict)
        self.assertTrue(isinstance(author.get("name"), str) and author["name"].strip())
        self.assertTrue(str(author.get("url", "")).startswith("https://"))
        for field in ("homepage", "repository"):
            self.assertTrue(str(manifest.get(field, "")).startswith("https://"), field)

        prompts = manifest.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertTrue(prompts and all(isinstance(p, str) and p.strip() for p in prompts))

        hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(set(hooks.keys()), {name})
        for event_name, handlers in hooks[name].items():
            self.assertIsInstance(handlers, list)
            self.assertTrue(handlers, event_name)
            for handler in handlers:
                self.assertEqual(handler.get("type"), "command")
                self.assertIsInstance(handler.get("command"), str)
                self.assertTrue(handler["command"].strip())
                self.assertIsInstance(handler.get("timeout"), (int, float))
                self.assertGreater(handler["timeout"], 0)
                script_match = re.search(r"\./(scripts/[A-Za-z0-9_.-]+\.py)", handler["command"])
                self.assertIsNotNone(script_match, handler["command"])
                self.assertTrue((ROOT / script_match.group(1)).is_file(), script_match.group(1))

        skill_dirs = sorted(p for p in (ROOT / "skills").iterdir() if p.is_dir())
        self.assertTrue(skill_dirs)
        for skill_dir in skill_dirs:
            skill_md = skill_dir / "SKILL.md"
            self.assertTrue(skill_md.is_file(), str(skill_dir))
            body = skill_md.read_text(encoding="utf-8")
            fm = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", body, re.S)
            self.assertIsNotNone(fm, f"Missing YAML frontmatter in {skill_md}")
            fm_fields = {}
            for line in fm.group(1).splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    fm_fields[k.strip()] = v.strip().strip('"').strip("'")
            self.assertEqual(fm_fields.get("name"), skill_dir.name)
            self.assertRegex(fm_fields["name"], r"^[a-z0-9]+(?:-[a-z0-9]+)*\Z")
            self.assertTrue(fm_fields.get("description"), str(skill_md))

        self.assertTrue((ROOT / "docs" / "MARKETPLACE_SUBMISSION.md").is_file())

    def test_distribution_has_no_local_state_or_machine_paths(self):
        required = [
            "LICENSE",
            ".gitignore",
            "SECURITY.md",
            "CHANGELOG.md",
            ".github/workflows/ci.yml",
            "docs/LIVE_HOST_VERIFICATION.md",
            "docs/MARKETPLACE_SUBMISSION.md",
        ]
        self.assertTrue(all((ROOT / name).is_file() for name in required))
        forbidden_names = {".DS_Store", "__pycache__", ".env", ".antigravity-anchors"}
        private_key = re.compile(rb"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----\r?\n[A-Za-z0-9+/=\r\n]{100,}")
        host_credential = re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{36}|sk-proj-[A-Za-z0-9_-]{48,})")
        machine_path = re.compile(rb"(?:/U" rb"sers/[^/\s]+/|/private/tmp/cg" rb"150-[^\s]+|[A-Za-z]:\\Users\\[^\\\s]+\\)")
        for path in ROOT.rglob("*"):
            rel = path.relative_to(ROOT)
            if ".git" in rel.parts:
                continue
            self.assertFalse(forbidden_names.intersection(rel.parts), str(rel))
            self.assertFalse(path.is_symlink(), str(rel))
            if path.is_file():
                self.assertNotIn(path.suffix, (".pyc", ".pyo", ".zip", ".db"))
                data = path.read_bytes()
                for pattern in (machine_path, private_key, host_credential):
                    self.assertIsNone(pattern.search(data), str(rel))

    def test_builder_omits_linked_worktree_metadata(self):
        import build_release
        import zipfile

        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp) / "checkout"
            checkout.mkdir()
            (checkout / "plugin.json").write_text("{}\n")
            (checkout / ".git").write_text("gitdir: ../private-metadata/worktrees/checkout\n")
            output = Path(temp) / "release.zip"
            count, _ = build_release.write_archive(checkout, output)
            self.assertEqual(count, 1)
            with zipfile.ZipFile(output) as entries:
                self.assertEqual(entries.namelist(), ["compaction-guard/plugin.json"])

    def test_handoff_skill_prefers_file_input_flags(self):
        doc = (ROOT / "skills" / "handoff" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("--anchor-file", doc)
        self.assertIn("--continue-prompt-file", doc)
        self.assertIn("anchor.py write", doc)
        self.assertIn("--file", doc)
        self.assertIsNone(
            re.search(r"<<-?\s*['\"]?[A-Za-z_]+", doc),
            "skills/handoff/SKILL.md should not instruct agents to embed drafts in shell heredocs",
        )
        actual = {
            script: {
                path: {opt for action in actions for opt in action.option_strings}
                for path, actions, _ in commands
            }
            for script, commands in reference.contract().items()
        }
        self.assertIn("--anchor-file", actual["handoff_session.py"][("relay",)])
        self.assertIn("--continue-prompt-file", actual["handoff_session.py"][("relay",)])
        self.assertIn("--continue-prompt-file", actual["handoff_session.py"][("recover",)])
        self.assertIn("--file", actual["anchor.py"][("write",)])


if __name__ == "__main__":
    unittest.main()
