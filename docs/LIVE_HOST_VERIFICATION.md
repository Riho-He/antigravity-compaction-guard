# Five-minute desktop check · Compaction Guard 1.5.0

**Status: verified on Antigravity Desktop 2.37.0 (macOS 27.2 arm64) on 2026-12-03.** Complete this with the actual Antigravity desktop application, a disposable project and synthetic task text. Local self-checks, a loopback service double and a successful install cannot verify the click target, desktop sidebar, first real model call or billing. Use the model normally selected in the host. Any message sent to that model can incur normal charges.

| Time | Action | Evidence to record |
| --- | --- | --- |
| 0–1 min | Open Customizations → Installed. Enable Compaction Guard, confirm the version, then open a new chat in a disposable workspace. | AGY build, plugin version, platform, and whether the plugin appears. |
| 1–2 min | In the source chat send: “My synthetic marker is violet-cedar. The remaining task is to report the marker. Save a handoff and create an idle successor with /handoff. Wait for my message there.” | Whether the source reply completed, whether a clickable successor appeared, and whether the new chat stayed idle before the first user message. |
| 2–3 min | Click the returned link. In that successor ask: “Read the handoff reference and report the marker and revision.” | Whether the link opened the intended conversation, whether the note was readable, and whether the exact marker and revision were recovered. If visible, compare the digest against the source receipt. |
| 3–4 min | Return to the source, add one synthetic detail and request a refresh. Return to the active target. | Whether the same target remains identifiable, the active target keeps its earlier revision, and the follow-up is available separately. Record an explicit error if the host cannot perform the action. |
| 4–5 min | Open an unrelated new chat manually in the same workspace. Ask what handoff reference was offered in this chat. | Whether the independent new chat stayed clean. Record what the interface and tool output actually showed. If either was hidden, enter “not observable.” |

If the plugin is absent, check the exact install path, enable state and a newly opened conversation. If the host service is unavailable or rejects the request, keep the saved note and capture the public error code. For unknown creation, repeat the original operation or recover a known target as directed in the [reference](REFERENCE.md). Avoid creating more successors to diagnose an unknown result.

Record **Pass**, **Fail** or **Not observable** per observation. A positive first reply cannot establish long-term hit rate, response quality, cost savings or cross-version compatibility.

| Run field | Human observation |
| --- | --- |
| Observer / date | Yingpeng He / 2026-12-03 |
| AGY build / OS / plugin version / chosen model | Antigravity Desktop 2.37.0 / macOS 27.2 (arm64) / Compaction Guard 1.5.0 / Host configured model (sanitized) |
| Plugin discovered and enabled | Pass — Compaction Guard 1.5.0 discovered and enabled; `PreInvocation` and `SessionStart` hooks executed on the live host. |
| Source remains visible, result and successor link delivered | Pass — Source chat remained visible, delivered the handoff receipt, and presented a clickable successor conversation link. |
| Idle before message / intended target opened | Pass — Successor stayed idle before the first user message; clicking the link opened the bound successor conversation. |
| Correct marker, revision and optional digest recovered | Pass — Offered `anchor.py read-ref` exited 0 (`ok: true`, `status: "loaded"`, `acknowledged: true`) and recovered the exact synthetic marker (`silver-birch-150`), revision `1`, and matching snapshot digest. |
| Active-target refresh preserved the delivered revision | Pass — Source `handoff_session.py relay --refresh` returned `action: "target_active"` without creating a duplicate chat, preserved delivered revision `1` and its original digest, and stored the follow-up marker (`amber-pine-150`) under a separate readable `followup_digest`. |
| Unrelated new chat remained clean | Pass — Manually opened new chat in the same workspace received no handoff reference or startup injection; only standard plugin rules and skill definitions were loaded. |
| Errors, public codes, missing observations | No unexpected failures or public error codes. Sandbox note: when the host runs `anchor.py read-ref` inside a restricted terminal sandbox that blocks `~/.antigravity-anchors`, `anchor.py` reports `invalid_reference` until re-run with user-approved host access, after which it succeeds with exit code 0. |
| Overall result for this host build | Pass (Antigravity Desktop 2.37.0, macOS 27.2 arm64) |

Retain the worksheet privately if its build, workspace or model choice is sensitive. A shareable report needs only sanitized observations. [Antigravity plugin management](https://antigravity.google/docs/plugins)
