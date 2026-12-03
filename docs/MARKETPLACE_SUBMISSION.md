# Antigravity Marketplace Submission Checklist

This document tracks official Antigravity Marketplace readiness for **Compaction Guard** (`compaction-guard`) against the [Antigravity Build Plugins guide](https://antigravity.google/docs/build-plugins).

## 1. Automated Contract Verification

Every CI run verifies the official manifest, hook, skill, license, and hygiene requirements via `tests/test_architecture_and_docs.py::test_marketplace_manifest_and_skill_contract` and `test_distribution_has_no_local_state_or_machine_paths`:

| Requirement | Status | Source of Truth |
| --- | --- | --- |
| Kebab-case `name` (`<= 64` chars) | Verified | `plugin.json` (`"compaction-guard"`) |
| Non-branded `displayName` | Verified | `plugin.json` (`"Compaction Guard"`) |
| Concise keyword-rich `description` (`<= 300` chars) | Verified | `plugin.json` |
| Semver `version` matching runtime `policy.VERSION` | Verified | `plugin.json` & `scripts/policy.py` |
| Bundled 1:1 square vector logo (`assets/logo.svg`) | Verified | `plugin.json` (`"assets/logo.svg"`, `viewBox="0 0 128 128"`) |
| Valid `author`, `homepage`, `repository`, `suggestedPrompts` | Verified | `plugin.json` |
| `hooks.json` root key matches `plugin.json["name"]` and targets exist | Verified | `hooks.json` |
| Every `skills/<name>/SKILL.md` has valid YAML frontmatter (`name` == dir name) | Verified | `skills/handoff/SKILL.md` |
| Pure Python 3.9+ stdlib only (zero pip installs / zero external deps) | Verified | `test_python39_grammar_and_standard_library_only` |
| Cross-platform CI (`ubuntu-24.04`, `macos-latest`, `windows-latest` × Python `3.9`/`3.11`/`3.13`) | Verified | `.github/workflows/ci.yml` |
| Zero secrets, zero local machine paths, zero symlinks, MIT license + `SECURITY.md` | Verified | `test_distribution_has_no_local_state_or_machine_paths` |

## 2. Official CLI Strict Validation

On a machine with the Antigravity CLI (`agy`) installed, run strict validation against the plugin directory before submitting:

```sh
agy plugin validate ./compaction-guard --strict
```

And confirm bundled runtime self-checks and tests pass on the target release checkout:

```sh
python3 -B -W default tools/generate_reference.py --check
python3 -B -W default scripts/guard.py --self-check
COMPACTION_GUARD_REQUIRE_HTTP=1 python3 -B -W default -m unittest discover -s tests -v
```

## 3. Packaging & Submission Steps

1. Build the deterministic release archive outside the source tree:
   ```sh
   python3 -B tools/build_release.py ../v1.6.0.zip
   ```
2. Verify the GitHub Actions CI workflow is green on all 9 matrix legs (`ubuntu-24.04`, `macos-latest`, `windows-latest` × Python `3.9`, `3.11`, `3.13`).
3. Tag and publish the matching GitHub Release (`v1.6.0`) with `v1.6.0.zip` and its SHA-256 checksum.
4. Submit `https://github.com/Riho-He/antigravity-compaction-guard` (and release artifact if requested) through the official Antigravity Marketplace / plugin submission portal, referencing:
   - Plugin manifest: `plugin.json`
   - Logo asset: `assets/logo.svg`
   - Security & privacy model: `SECURITY.md`
   - Live desktop verification log: `docs/LIVE_HOST_VERIFICATION.md`
