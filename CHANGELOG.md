# Changelog

## 1.6.0

- Added native Windows (`os.name == "nt"`) support while keeping the strict POSIX `dir_fd` / `O_NOFOLLOW` / `0700` / `0600` / `fcntl.flock` security path completely unchanged on macOS and Linux.
- Implemented Windows private storage and locking in `scripts/private_store.py` using `msvcrt.locking` (non-blocking retry loop with offset-0 unlock before close), ancestor/leaf symlink and NTFS reparse-point checks (`FILE_ATTRIBUTE_REPARSE_POINT`), binary-safe atomic writes (`os.replace` with sharing-violation retry and `os.link` exclusive creation), and Windows-safe rotation in `scripts/telemetry.py`.
- Updated `scripts/policy.py`, `scripts/registry.py`, `scripts/delivery.py`, `scripts/handoff_session.py`, `scripts/hook_cache.py`, `scripts/guard.py`, and CLI entry points for Windows platform diagnostics, `subprocess.list2cmdline` command formatting, UTF-8 stdio handling, fast-path support, and Windows `--self-check` verification (`windows_private_store` and `windows_file_lock`).
- Added cross-platform mocked Windows backend tests (`tests/test_windows_backend.py`), official Antigravity Marketplace manifest & skill contract tests in `tests/test_architecture_and_docs.py`, a Marketplace submission checklist (`docs/MARKETPLACE_SUBMISSION.md`), PowerShell install instructions in `README.md` / `README.zh-CN.md`, and `windows-latest` to the GitHub Actions CI matrix (`ubuntu-24.04`, `macos-latest`, `windows-latest` × Python `3.9`, `3.11`, `3.13`).
- Fixed sandbox `EPERM`/`EACCES` misclassification on the private anchor store: `private_store.is_permission_denied()` strictly separates OS permission denial from `UnsafePath` policy checks; `policy.load_policy()` records `store_access_denied=True` and `store_permission_denied` while remaining fail-safe; `handoff_session.py` (`relay`, `recover`, `abandon-draft`, `status`) and `anchor.py` (`read-ref`, `read`, `write`, `list`, `prune`, `migrate`, `secure-root`) surface `SANDBOX_BLOCKED` (exit code `3`) with diagnostics instead of `AUTOMATION_DISABLED` or `invalid_reference`.

## 1.5.1

- Upgraded `plugin.json` for Antigravity Marketplace discovery with `logo` (`assets/logo.svg`), `author`, `homepage`, `repository`, and keyword-rich `description` covering compaction, TTFT latency, KV-cache, handoff, context, token cost, and local benchmarking.
- Added vector visual assets (`assets/logo.svg` and `assets/hero-ttft-comparison.svg`) and streamlined `README.md` / `README.zh-CN.md` installation with a one-sentence Antigravity prompt and one-line `git clone` path while preserving all verified atomic install/uninstall commands.
- Added privacy-safe shareable report card export (`--card-md` and `--card-svg`) to `scripts/benchmark_my_logs.py analyze` (powered by pure-stdlib `scripts/benchmark_card.py`), emitting aggregate-only Before/After cards with zero transcript text, paths, or conversation IDs.

## 1.5.0

- The release separates relay decisions from storage and host actions. Interruption and retry are part of the relay lifecycle, historical references return their verified snapshot bytes regardless of later write-budget policy changes, and references can be read from an unrelated working directory.
- The package includes a three-step local walkthrough, a desktop verification worksheet, a generated CLI reference and a hosted CI matrix. The README distinguishes local evidence, modeled benefits and remaining desktop verification.
- Recipients acknowledge a scoped reference only on a successful read. All completed refresh paths record a replayable completion receipt. The delivery limit and cool-down bound repeated offers. Invalid local policy produces actionable diagnostics and disables automatic relay until corrected.
- Settled default-policy conversations can use a lightweight Hook path, and `transcriptPath` expands leading `~`. Truncated local HTTP replies map to structured transport errors. The benchmark ships a reproducible six-turn example with conservative, base and aggressive cost profiles.
- Existing 1.4.0 private data is relevant to upgrades. Keep a private backup before upgrading; `anchor.py list` is strictly read-only, `anchor.py read` on an empty store creates no files, and `anchor.py read` on a pre-v1.4 task head without a snapshot may acquire the maintenance lock and publish a derived snapshot.

## 1.4.0

Introduced revision-pinned references, durable relay intents, project identity checks, privacy controls, incremental transcript scanning and offline comparison of keep, compact and relay strategies. The previous release bundled a self-check and a synthetic host test suite.
