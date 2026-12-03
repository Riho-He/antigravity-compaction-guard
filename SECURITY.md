# Security and privacy

Compaction Guard runs in the account that launches Antigravity. A handoff can contain project paths, task names, source and target identifiers, revision metadata, open failures and whatever the note’s author includes. The snapshot digest identifies the exact stored bytes. Treat links, digests, notes and receipts as project data.

## Data flow

- Hooks inspect the host-supplied transcript to derive context and checkpoint counts. A normal new conversation starts without an earlier note. The host receives a local reference when there is an eligible handoff. An explicit cross-workspace override permits a manual read. A digest and POSIX user access are not per-workspace access controls. A matching target read records delivery acknowledgement without rewriting the note.
- The private root defaults to `~/.antigravity-anchors`. POSIX directories use mode 0700 and records use 0600. Local policy and optional observation records live there too. A configured alternate state parent can contain a separate plugin-owned child. Snapshots, journals and lineage can outlive an uninstall.
- The relay connects to the local ConversationService. The service address and CSRF token come from the host environment. The client bounds replies and rejects redirects. Idle creation omits the model prompt. Continue sends the current authorized instruction plus a reference to the host’s configured model. Model execution and billing depend on that host and provider.
- Redaction covers known credential shapes. User text can still contain customer information, source fragments, names, novel secret formats and sensitive paths. Summarize what a successor needs and omit values that should never be stored. POSIX permissions still allow access by processes running as the same user.
- Optional local telemetry records pseudonymous conversation keys, timestamps, invocation numbers, offsets and available model/tier/host labels. Leave recording off when these facts would disclose sensitive activity. Offline analysis reads the transcripts explicitly supplied to it.

## Reporting a problem

Use the repository’s private vulnerability-reporting channel if the maintainer has enabled it. Otherwise contact the maintainer privately using verified repository contact information. Describe the affected release, operating system, Python version, observed behavior and impact using synthetic values. Omit CSRF tokens, model credentials, private transcripts, full paths, user identifiers and raw snapshots. A public issue can request a private contact without including sensitive details.

For removing an installation or its local data, use the two [uninstall procedures](README.md#uninstall).
