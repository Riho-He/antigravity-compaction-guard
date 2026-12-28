<div align="center">

<img src="assets/logo.svg" alt="Compaction Guard" width="88" height="88" />

# Compaction Guard

**English** | [简体中文](README.zh-CN.md)

### Stop staring at 3-minute first-token freezes and amnesia-inducing compactions in Antigravity.

**Local, zero-dependency context watchdog & revision-pinned session relay for marathon coding and research chats.**

[![Release](https://img.shields.io/github/v/release/Riho-He/antigravity-compaction-guard?style=flat-square&color=2A5E76)](https://github.com/Riho-He/antigravity-compaction-guard/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Riho-He/antigravity-compaction-guard/ci.yml?style=flat-square&label=CI)](https://github.com/Riho-He/antigravity-compaction-guard/actions)
[![Stars](https://img.shields.io/github/stars/Riho-He/antigravity-compaction-guard?style=flat-square&color=f59e0b)](https://github.com/Riho-He/antigravity-compaction-guard/stargazers)
![Python](https://img.shields.io/badge/python-3.9%2B%20stdlib%20only-0ea5e9?style=flat-square)
![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-475569?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-3b82f6?style=flat-square)

[Install in 10s](#installation) · [Self-Benchmark in 60s](#benchmark-on-your-own-logs-in-60-seconds-read-only) · [Real-Log Proof](#proof-from-real-logs-not-toy-demos) · [CLI & Policy Reference](docs/REFERENCE.md)

</div>

---

<p align="center">
  <img src="assets/hero-ttft-comparison.svg" alt="Compaction Guard real-world TTFT latency cliff and savings" width="100%" />
</p>

### Real-World Impact at a Glance (3,034 Real Long-Session Turns · 834.6M Input Tokens)

| **`196.8 s` → `8.8 s`** | **`~2.9 Hours Saved`** | **`340` → `0` Amnesia Re-reads** | **`1.73 ms` P99 · `98.25%` Silent** |
| :---: | :---: | :---: | :---: |
| Escape 3+ minute cold-cache first-token freezes back to `0–100k` speed | `−16.4%` covered wait time across 10 real 500k+ sessions (`1,047.6m → 875.4m`) | Replaces 21 built-in compactions (`72s` stalls, `16.2` file re-reads each) with pinned 5-section handoffs | Pure Python stdlib, `1.10 ms` P50 in-process hook, zero pip installs, zero cloud telemetry |

---

## Installation

**Prerequisites:** Antigravity Desktop (live-verified on `2.37.0`), macOS, Linux, or Windows, Python `3.9+` (standard library only — zero `pip install`).

### Option 1 — Paste 1 Sentence into Antigravity (Fastest)

```text
Clone https://github.com/Riho-He/antigravity-compaction-guard into ~/.gemini/config/plugins/compaction-guard and run python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/guard.py --self-check to verify.
```

### Option 2 — 1-Line Terminal Install

**macOS / Linux:**

```sh
git clone --depth 1 https://github.com/Riho-He/antigravity-compaction-guard.git ~/.gemini/config/plugins/compaction-guard && python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/guard.py --self-check
```

**Windows (PowerShell):**

```powershell
git clone --depth 1 https://github.com/Riho-He/antigravity-compaction-guard.git "$HOME\.gemini\config\plugins\compaction-guard"; python -B "$HOME\.gemini\config\plugins\compaction-guard\scripts\guard.py" --self-check
```

Then open **Customizations → Installed** in Antigravity, enable **Compaction Guard**, and start a new chat. To trial inside a single repository first, install into `<workspace>/.agents/plugins/compaction-guard` instead. See [docs/LIVE_HOST_VERIFICATION.md](docs/LIVE_HOST_VERIFICATION.md) for the five-minute desktop check ([Antigravity plugin docs](https://antigravity.google/docs/plugins) · [Hook contract](https://antigravity.google/docs/build-plugins)).

<details>
<summary><strong>Advanced: Verified Atomic Install from Release ZIP / Local Checkout (CI-Tested)</strong></summary>

For upgrades, close Antigravity, back up `~/.antigravity-anchors`, run the keep-history uninstall below, and then install the new version. This atomic script refuses to overwrite an existing directory and verifies `plugin.json` (`1.6.0`). Run from the extracted `v1.6.0.zip` or cloned repository directory (or set `RELEASE_DIR` to its absolute path):

<!-- run: install -->
```sh
(
  set -eu
  src=${RELEASE_DIR:-"$PWD"}
  plugin="$HOME/.gemini/config/plugins/compaction-guard"
  python3 -B -c 'import json,sys; from pathlib import Path; m=json.loads(Path(sys.argv[1]).read_text()); sys.exit(0 if (m.get("name"),m.get("version"))==("compaction-guard","1.6.0") else "Expected Compaction Guard 1.6.0")' "$src/plugin.json"
  if [ -e "$plugin" ] || [ -L "$plugin" ]; then echo "Install destination already exists" >&2; exit 1; fi
  mkdir -p "$HOME/.gemini/config/plugins"
  stage=$(mktemp -d "$HOME/.gemini/config/plugins/.compaction-guard-install.XXXXXXXX")
  trap 'if [ -d "$stage" ]; then rm -r -- "$stage"; fi' EXIT
  cp -R "$src/assets" "$src/scripts" "$src/skills" "$src/rules" "$src/tests" "$src/tools" "$src/docs" "$src/.github" "$stage/"
  cp "$src/plugin.json" "$src/hooks.json" "$src/README.md" "$src/README.zh-CN.md" "$src/LICENSE" "$src/SECURITY.md" "$src/CHANGELOG.md" "$src/.gitignore" "$stage/"
  python3 -B -c 'import os,sys; os.rename(sys.argv[1],sys.argv[2])' "$stage" "$plugin"
)
```

Verify the install (expects `"version": "1.6.0"` and `"ok": true`):

<!-- run: verify -->
```sh
PYTHONDONTWRITEBYTECODE=1 python3 -B -W default "$HOME/.gemini/config/plugins/compaction-guard/scripts/guard.py" --self-check
```

</details>

---

## The Problem Every Heavy Antigravity User Hits

| Without Compaction Guard | With Compaction Guard |
| --- | --- |
| Your session quietly swells past **300k–400k tokens** — first-token wait (TTFT) P90 stretches to **81 seconds** (`3.4×` slower). | **98.25% of turns stay completely silent** (`1.10 ms` P50 hook overhead). Zero nag when context is healthy. |
| Step away for **30+ minutes** and come back to a **0.0% median cache hit** — cold prefill hits **`196.77 s` P90 (>3.2 min waiting for the very first token)**. | Alerts right at the **`260k` watermark** / **`300k` cliff** (plus optional `30m` idle TTL & model-switch guards) before you pay the cold-prefill tax. |
| Built-in compaction finally fires, freezes for **72 seconds**, slashes context down to `39k`, and the agent wastes the next 25 turns **re-reading 16 files it already read**. | One **`/handoff`** locks a **SHA-256 revision-pinned 5-section note** outside your Git repo and spawns a clean idle successor chat — click in and keep shipping at `0–100k` speed (`8.83 s` TTFT P50). |
| Ad-hoc `HANDOFF.md` files pollute your repo, leak secrets, get silently overwritten by old chats, or spawn duplicate chats on retry. | **Database-grade crash safety**: private `0700`/`0600` store in `~/.antigravity-anchors`, built-in secret redaction, immutable snapshots, active-target protection, and clean manual chats by default. |

---

## Proof From Real Logs (Not Toy Demos)

The numbers below combine the bundled read-only [`scripts/benchmark_my_logs.py`](scripts/benchmark_my_logs.py) and native host step-level TTFT telemetry across the exact same **10 real 500k+ Antigravity sessions (3,034 turns, 834.6M input tokens, 21 built-in compactions)**:

### 1. The First-Token (TTFT) & Latency Cliff

| Context bucket | Turns | Cache hit | Native TTFT P50 | Native TTFT P90 | Turn latency P50 / P90 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `0–100k` | 376 | 85.8% | **8.83 s** | **23.63 s** | 12.0 s / 35.0 s |
| `100–200k` | 680 | 91.5% | 9.68 s | 56.80 s | 15.0 s / 72.3 s |
| `200–260k` | 394 | 94.8% | 11.81 s | 53.11 s | 18.0 s / 66.8 s |
| `260–300k` | 230 | 95.7% | 11.41 s | 46.36 s | 19.0 s / 58.0 s |
| `300–400k` | **632** | 96.1% | **12.74 s** | **65.31 s** | **20.0 s / 88.8 s** |
| `400k+` | **722** | 95.0% | **13.83 s** | **81.08 s** | **22.0 s / 116.3 s** |

- **TTFT dominates user wait time:** At `400k+`, native TTFT P90 hits **`81.08 s`** (**3.4×** slower than `0–100k`), eating **60%–75%** of total turn latency before a single word streams.
- **Cold cache + long context is brutal:** When cache goes cold (`<20%` hit) at `200k+` context (`n=60`), **TTFT P50 jumps 2.6× (`12.55 s → 33.21 s`) and TTFT P90 explodes to `196.77 s` (>3.2 minutes for the first token)** — in `300–400k`, cold TTFT P50 hits **`56.69 s`** (**4.5×** slower than warm `12.61 s`).
- **Confirmed at scale:** Across the broader 379-session ledger (**13,443** native TTFT steps), the exact same curve holds (`0–100k` P50 `7.61 s` / P90 `31.22 s` → `400k+` P50 `13.13 s` / P90 `76.30 s`; `200k+` cold TTFT P90 **`193.02 s`**).

### 2. The 30-Minute KV-Cache Collapse & Compaction Amnesia

| Idle interval | Samples | Median cache hit | Cold replay rate (`<20%` hit) |
| --- | ---: | ---: | ---: |
| `0–1 min` | 2,103 | 98.6% | 0.4% (9/2,103) |
| `1–5 min` | 679 | 98.2% | 3.8% (26/679) |
| `5–15 min` | 108 | 98.6% | 22.2% (24/108) |
| `15–30 min` | 30 | 98.2% | 16.7% (5/30) |
| `30 min+` | 53 | **0.0%** | **62.3% (33/53)** |

- While active (`<30 min`), median cache hit holds steady at **`98.2%–98.6%`**. Past **30 minutes** idle, median hit drops straight to **`0.0%`** and **`62.3%`** (`33/53`) suffer a full cold replay.
- Across all **21 built-in compactions**, median stall was **`72.0 s`**, context collapsed to **`39,249` tokens**, and agents had to **re-read previously opened files `340` times within 25 turns (`16.2` re-reads per compaction)** — with `read_file` alone generating **`68.8%`** of all tool output bloat (`run_command` 15.7%, search tools 5.9% → top 3 = **90.4%**).

### 3. Before vs. After (Strict Counterfactual Replay on All 10 Sessions, 3,034 Turns)

Replaying those 10 sessions with the strict counterfactual model (`idle-relay` vs. `keep`, explicitly charging cold first-turn replay, anchor drafting, and reread overhead):

| Metric | Baseline (`keep`) | Compaction Guard (`idle-relay`) | Impact |
| --- | ---: | ---: | --- |
| First-token latency (TTFT, observed) | `400k+` P90 `81.08 s` · `200k+` cold P90 `196.77 s` | Back to `0–100k` fast lane (`8.83 s` P50 / `23.63 s` P90) | Eliminates 300k+ & 3-min cold-prefill stalls |
| Covered tool-interval + setup time | 1,047.6 min | 875.4 min | **−16.4%** (**~172.3 min / ~2.9 h saved**) |
| Token cost @25% cache price (`eff25`) | Baseline | Base (`90%` warm): **−19.7%** (`+52.3M`) | Aggressive (`98%` warm): **`+87.3M`** saved |
| Token cost @10% cache price (`eff10`) | Baseline | Aggressive (`98%` warm): **−16.8%** (`+34.6M`) | Base (`90%` warm): `+3.2%` (`−4.7M`)\* |
| Break-even turn (`eff10`) | — | **9 / 10 sessions** break even inside the chat | Median **turn 4** (base) / **turn 3** (aggressive) |
| Built-in compaction amnesia | 21 stalls (`72 s` med.), **340** file re-reads | Structured 5-section pinned handoffs | Keeps exact file paths, failures & next steps |
| Hook runtime overhead & noise | — | P50 **`1.10 ms`** / P99 **`1.73 ms`** | **98.25%** zero-interruption (`53 / 3,034` alerts) |

> \* **No-hype transparency:** The TTFT cliffs, `30m+` cache collapse, `72 s` pauses, and `340` post-compaction file re-reads are direct historical observations; the “After” deltas are counterfactual replay estimates from `benchmark_my_logs.py`, not provider invoices or a controlled A/B trial. Under cheap `@10%` cache pricing, the `base` profile (`90%` warm hit) shows `+3.2%` only because it assumes a *lower* post-relay hit rate than this workload’s real `98.2%–98.6%` active hit rate; under the `98%` profile matching observed active hits, `idle-relay` saves **16.8%** (`+34.6M eff10`), while conservative (`70%` hit) or very short chats may not break even. Run `python3 -B scripts/benchmark_my_logs.py example --matrix-json` for the bundled 6-turn sensitivity matrix, or **generate your own privacy-safe benchmark card in 60 seconds below**.

---

## Benchmark on Your Own Logs in 60 Seconds (Read-Only + Shareable Card)

Don’t just take our numbers for it — right after installing, **copy and paste the prompt below directly into Antigravity** to run a strictly read-only, privacy-safe Before vs. After evaluation on your own historical long sessions and export a shareable Markdown / SVG report card (zero transcript text, local paths, model names, or session IDs).

> **Share your card!** Post your generated privacy-safe Markdown table or SVG report card in **GitHub Discussions or Issues** — real community benchmarks across different workloads help everyone verify the impact and calibrate default thresholds.

```text
I just installed the local plugin ~/.gemini/config/plugins/compaction-guard/.
Use its read-only script `~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py` to run a Before vs. After evaluation on my own historical long sessions. Strictly respect privacy boundaries: output aggregate statistics only—never read or print conversation text, source code, secrets, or business data.

Follow these 3 steps:
1. List the metadata for my top 12 most-compacted / longest sessions (rank, compactions, peak context, turns, date, and ID only):
   python3 ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py list --top 12
   Stop and wait for me to confirm which session IDs to analyze.
2. Once I approve specific IDs, run the full replay and export privacy-safe report cards only on those IDs:
   python3 ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py analyze --cids <approved IDs> --card-md /tmp/compaction-guard-card.md --card-svg /tmp/compaction-guard-card.svg
3. Present the concise Before vs. After summary table and advise whether the default 260k / 70k / 30m thresholds need tuning for my workflow.
```

Prefer running the CLI commands yourself?

```sh
# 1. List your top 12 longest / most-compacted sessions (metadata only)
python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py list --top 12

# 2. Replay selected session IDs and export privacy-safe Markdown + SVG report cards
python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py analyze --cids <ID1> <ID2> --card-md benchmark-card.md --card-svg benchmark-card.svg

# 3. Inspect the bundled 6-turn sensitivity matrix (no local logs needed)
python3 -B ~/.gemini/config/plugins/compaction-guard/scripts/benchmark_my_logs.py example --matrix-json
```

---

## Usage

In any Antigravity conversation:

| Command / Flow | What it does |
| --- | --- |
| `/handoff` | Drafts the 5-section note, pins a SHA-256 snapshot, and creates an **idle** successor chat with a clickable link (zero automatic model prompt sent). |
| `/handoff save` | Saves or updates the private handoff note locally without creating a new chat. |
| `/handoff resume` | Lists saved tasks in the current workspace so you can inspect and resume an exact revision. |
| Refresh on source | Updates a waiting successor in place; if the successor is already active, preserves its delivered revision and saves new details under a separate `followup_digest`. |

> Continue mode (`--mode continue`) is opt-in and sends an authorized instruction plus the digest reference to the host’s configured model (which can incur normal model usage).
>
> **File inputs for agent invocations:** When an AI agent runs `/handoff`, `skills/handoff/SKILL.md` directs it to write the 5-section draft and any continuation prompt into temporary UTF-8 files (e.g., `<artifactDir>/scratch/`) with a structured file-writing tool (`write_file`) and pass only `--anchor-file`, `--continue-prompt-file`, or `anchor.py write --file` to the shell command—avoiding free-form natural language in shell heredocs or inline `--continue-prompt` strings that can falsely trigger host static command safety scanners. Direct `stdin` and `--continue-prompt` remain supported for manual CLI usage.

<details>
<summary><strong>Try a Revision-Pinned Handoff Locally (No Model Required)</strong></summary>

This self-contained walkthrough creates a temporary workspace, writes a revision, extracts its digest, and reads it back from an unrelated working directory before cleaning up its temporary folder:

<!-- run: save-read -->
```sh
(
  set -eu
  umask 077
  anchor="$HOME/.gemini/config/plugins/compaction-guard/scripts/anchor.py"
  demo=$(mktemp -d "${TMPDIR:-/tmp}/compaction-guard-demo.XXXXXXXX")
  trap 'rm -r -- "$demo"' EXIT
  mkdir "$demo/work" "$demo/other"
  python3 -B "$anchor" write --workspace "$demo/work" --task quick-start > "$demo/receipt.json" <<'NOTE'
## 1. Goal and constraints
Verify recovery of a synthetic handoff.
## 2. Changed files and symbols
No project files changed.
## 3. Open failures and checks
The successor must read this exact revision.
## 4. Rejected approaches
Reading the latest task head would lose the revision guarantee.
## 5. Next steps and active files
Report the marker violet-cedar.
NOTE
  digest=$(python3 -B -c 'import json,sys; r=json.load(sys.stdin); assert r["ok"] and r["revision"]==1; print(r["digest"])' < "$demo/receipt.json")
  cd "$demo/other"
  python3 -B "$anchor" read-ref "$digest" --workspace "$demo/work" > "$demo/recovered.json"
  python3 -B -c 'import json,sys; r=json.load(sys.stdin); assert r["ok"] and r["digest"]==sys.argv[1] and "violet-cedar" in r["body"]; print("Recovered revision", r["revision"], r["digest"])' "$digest" < "$demo/recovered.json"
)
```

</details>

---

## Engineered Like Infrastructure, Not a Throwaway Script

- **Cryptographically Revision-Pinned Handoffs (`/handoff`)**: Every handoff writes a concise five-section note (*Goal & constraints*, *Changed files & symbols*, *Open failures & checks*, *Rejected approaches*, *Next steps & active files*) pinned by SHA-256 snapshot digest. Later edits in the old chat can **never** mutate what the successor reads.
- **Active-Target Protection & Crash-Safe Relay**: Persists durable dispatch intent *before* calling the local `ConversationService`. If the host drops a response mid-create, retries reconcile the exact operation without spawning duplicate chats. Refreshing a waiting target updates in place; refreshing an already-active target preserves its delivered revision and delivers new context via an independent `followup_digest`.
- **Clean Manual Chats & Bounded Retries**: Manually opened chats always start clean by default. Bound successors receive their exact read command at most 3 times (≥60 seconds apart) and acknowledge **only** after verified exit code `0` output.
- **Zero Dependencies, Hardened Privacy**: Pure Python 3.9+ standard library (`0` third-party packages), private POSIX storage (`0700` dirs / `0600` files) completely outside your Git repos in `~/.antigravity-anchors`, automatic credential redaction, fail-safe policy diagnostics, and zero cloud telemetry.

**Best fit:** Long coding, debugging, or research sessions that span chats where repeatable handoffs and fast TTFT matter. **Skip it** for quick one-off chats or environments prohibiting local note storage. Private storage requires POSIX directory descriptors and file locks (`macOS` / `Linux`; native Windows storage is planned for `v1.6.0`).

---

## Architecture & Delivery Guarantees

```mermaid
flowchart LR
    T[Transcript] --> H[PreInvocation Hook]
    H --> P[Evaluate policy and deduplicate]
    P -->|alert| A[Agent drafts a note]
    A --> S[Private snapshot and durable operation]
    S -->|create or reconcile| C[Local ConversationService]
    C --> B[Bind successor to a digest]
    B --> R[Successor reads the exact revision]
```

```mermaid
stateDiagram-v2
    [*] --> Saved
    Saved --> Dispatching: record intent first
    Dispatching --> Bound: target identified
    Dispatching --> Unknown: response lost
    Unknown --> Bound: original operation reconciled
    Unknown --> Unknown: result still ambiguous
    Bound --> Offered: startup or next invocation
    Offered --> Offered: bounded retry
    Offered --> Read: matching read acknowledged
```

- **Pure functional core + thin I/O shell**: Validation, SHA-256 digesting, revision-conflict detection, and idempotency rules live in `scripts/relay_core.py` (enforced by AST import-graph tests); locking and loopback RPC live in the relay adapter.
- **Fast path for settled sessions**: Unchanged default-policy sessions hit a lightweight `PreInvocation` fast path (`1.10 ms` P50 in-process; ~28 ms full-process p50 on Python 3.14 / ~69 ms on Python 3.9 for a 32 MiB transcript). New data, pending bindings, policy overrides, or due maintenance fall through to the full handler.
- **Verified delivery**: Offered read commands embed the installed script path and source workspace so they work from any directory. A closed stdout pipe does not acknowledge delivery; only a verified exit code `0` read marks the binding acknowledged. See the complete [CLI, policy & error reference](docs/REFERENCE.md).

---

## Configuration & Privacy

Private state defaults to `~/.antigravity-anchors` (`0700` directories / `0600` files on POSIX; NTFS user-profile private directory with reparse-point rejection and `msvcrt` locking on Windows). Optional overrides go in `~/.antigravity-anchors/policy.json`:

| Key | Default | Description |
| --- | ---: | --- |
| `t_max` | `260000` | First context watermark alert threshold (input + cache-read tokens). |
| `t_cliff` | `300000` | Escalated latency-cliff alert threshold. |
| `max_ckpts` | `3` | First repeated-checkpoint alert threshold. |
| `enable_idle_ttl_alert` | `false` | Opt-in idle KV-cache alert (triggers past `ttl_sec` = `1800s` & `t_ttl_ctx` = `150000`). |
| `enable_model_switch_alert` | `false` | Opt-in model/reasoning-tier switch alert (triggers past `t_model_ctx` = `120000`). |
| `auto_relay` | `true` | Permit automatic idle handoff for an authorized task. |
| `auto_continue` | `false` | Permit automatic continuation within the user’s authorized scope. |

If `policy.json` is absent, defaults apply. Invalid JSON, duplicate keys, symlinks, insecure permissions, or a missing explicit `COMPACTION_GUARD_POLICY_FILE` fail safe by disabling automatic relay/continuation with actionable diagnostics until fixed. Retired key `binding_gc_max_age_days` no longer expires bindings or receipts.

Full configuration schema, error codes, and privacy model: [docs/REFERENCE.md](docs/REFERENCE.md) · [SECURITY.md](SECURITY.md).

---

## Uninstall

<details>
<summary><strong>Uninstall Plugin (Keep or Purge Private History)</strong></summary>

**Uninstall plugin and keep handoff history** (disable the plugin in Antigravity first; refuses symlinks or unrecognized installs):

<!-- run: uninstall-keep -->
```sh
python3 -B - <<'PY'
import json, shutil
from pathlib import Path
home = Path.home()
plugin = home / ".gemini/config/plugins/compaction-guard"
if any(p.is_symlink() for p in (plugin, plugin.parent, plugin.parent.parent, home / ".gemini")):
    raise SystemExit("Linked install path: inspect the target manually.")
if plugin.exists():
    if json.loads((plugin / "plugin.json").read_text()).get("name") != "compaction-guard":
        raise SystemExit("Unrecognized install: nothing removed.")
    shutil.rmtree(plugin)
PY
```

**Delete private handoff history as well** (run keep-history uninstall first and back up anything you need; permanently deletes `~/.antigravity-anchors` after verifying ownership and known entries):

<!-- run: uninstall-purge -->
```sh
python3 -B - <<'PY'
import os, re, shutil
from pathlib import Path
if os.environ.get("COMPACTION_GUARD_ANCHOR_ROOT") or os.environ.get("COMPACTION_GUARD_STATE_DIR"):
    raise SystemExit("Custom storage configured: inspect its dedicated plugin directory manually.")
store = Path.home() / ".antigravity-anchors"
if store.is_symlink():
    raise SystemExit("Linked store: inspect the target manually.")
if store.exists():
    known = {".bindings", ".relays", ".state", ".state-v4", ".operations", ".snapshots", ".locks",
             ".observations", ".maintenance.lock", "policy.json", ".DS_Store"}
    if store.stat().st_uid != os.getuid() or any(
        p.name not in known and not re.fullmatch(r"[\w.-]+-[0-9a-f]{12}", p.name)
        for p in store.iterdir()
    ):
        raise SystemExit("Unrecognized owner or entries: nothing removed.")
    shutil.rmtree(store)
PY
```

</details>

---

## Development & Verification

From the repository root:

```sh
# Check generated CLI & policy reference
python3 -B -W default tools/generate_reference.py --check

# Run full test suite (including real loopback HTTP, mocked Windows backend & cleanroom install/uninstall)
COMPACTION_GUARD_REQUIRE_HTTP=1 python3 -B -W default -m unittest discover -s tests -v

# Build deterministic release ZIP outside the source tree
python3 -B tools/build_release.py ../v1.6.0.zip
```

- **Battle-tested**: Full unit test suite and `8/8` self-checks passing with zero warnings; CI matrix covers `ubuntu-24.04`, `macos-latest`, and `windows-latest` across Python `3.9`, `3.11`, and `3.13` ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).
- **Live desktop verified**: All five real-host desktop checks passed on **Antigravity Desktop `2.37.0`** (`macOS 27.2 arm64`) — see [docs/LIVE_HOST_VERIFICATION.md](docs/LIVE_HOST_VERIFICATION.md), [docs/MARKETPLACE_SUBMISSION.md](docs/MARKETPLACE_SUBMISSION.md), and [CHANGELOG.md](CHANGELOG.md).

---

## License

[MIT License](LICENSE) — Copyright (c) 2026 Yingpeng He.
