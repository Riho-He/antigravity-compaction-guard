# Changelog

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
