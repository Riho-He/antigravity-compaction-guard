#!/usr/bin/env python3
"""
Unified anchor resolver, lineage binding store, pre-write secret redactor,
section-budgeted trimmer, and revision-locked private storage for
Compaction Guard v1.6.0.

Both `SessionStart`/`PreInvocation` hooks and the `/handoff` + auto-relay CLI
route through this module so workspace isolation, lineage binding, permissions,
redaction, and version metadata are guaranteed identical across read and write paths.
"""

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import policy as _policy
import registry as _registry

import private_store as store
from anchor_core import (
    SECTION as _SECTION,
    content_digest,
    revision_conflict,
    workspace_matches,
    section_parts as _parts,
    validate_five_sections,
)
from private_store import (
    atomic_write_private,
    ensure_private_dir,
    file_lock,
    is_safe_private_file,
    read_private_text,
)

LEGACY_GEMINI_ANCHOR_ROOT = os.path.abspath(
    os.path.expanduser("~/.gemini/antigravity/project-anchors")
)

TRUNC_SUFFIX = "\n\n... [Compaction Guard: truncated]\n"

# --- Secret Redaction ---

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b("
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|"
    r"(?:glpat-|sk_live_|rk_live_)[A-Za-z0-9_-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"ya29\.[0-9A-Za-z_-]{20,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"xox[baprs]-[0-9A-Za-z-]{16,}|"
    r"hf_[A-Za-z0-9]{20,}|"
    r"npm_[A-Za-z0-9]{20,}|"
    r"pypi-[A-Za-z0-9_-]{20,}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")\b"
)
_AUTH_HDR_RE = re.compile(r"(?i)(\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/-]{16,}=*")
_CONN_URI_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/?#\s:@\"'<>]+:)([^/?#\s\"'<>]+)(@)"
)
# Sensitive explicit key-value assignments (plain, JSON, YAML, quoted or unquoted)
_SENSITIVE_KV_RE = re.compile(r"""(?ix)
    (?<![A-Za-z0-9])
    (
        (?:["']?
            (?:
                password|passwd|pwd|
                secret|client[_-]?secret|signing[_-]?secret|webhook[_-]?secret|
                api[_-]?key|private[_-]?key|access[_-]?key|secret[_-]?key|
                aws[_-]?secret[_-]?access[_-]?key|
                session[_-]?(?:id|token|key)|
                (?:access|refresh|auth|csrf|id|bearer|oauth|api)[_-]?token|
                authorization|cookie
            )
        ["']?)
        \s*[:=]\s*
    )
    (?:
        "([^"\r\n]{4,})"
        | '([^'\r\n]{4,})'
        | ([^\s"'`,;}\]]{4,})
    )
    """)
# Bare "token" key: only redact high-entropy / credential-like values (avoids token=IDENT, token: SyntaxKind)
_BARE_TOKEN_KV_RE = re.compile(r"""(?ix)
    ((?:["']?\btoken["']?)\s*[:=]\s*)
    (?:
        "([^"\r\n]{16,})"
        | '([^'\r\n]{16,})'
        | ([^\s"'`,;}\]]{16,})
    )
    """)
_SUSPICIOUS_INJECTION_RE = re.compile(
    r"(?i)(</handoff_reference>|<\s*/?\s*system\s*>|ignore\s+(?:all\s+)?previous\s+instructions)"
)
_PLACEHOLDER_VALS = {
    "redacted",
    "[redacted]",
    "[redacted_secret]",
    "[redacted_token]",
    "[redacted_pass]",
    "changeme",
    "change_me",
    "placeholder",
    "your_api_key",
    "your-api-key",
    "example",
    "none",
    "null",
    "true",
    "false",
    "undefined",
}


def _looks_like_secret_value(val, strict_entropy=False):
    v = (val or "").strip()
    if not v:
        return False
    low = v.lower()
    if low in _PLACEHOLDER_VALS or (low.startswith("<") and low.endswith(">")):
        return False
    if v.startswith("$") and re.fullmatch(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?", v):
        return False
    if not strict_entropy:
        return True
    if len(v) < 16:
        return False
    classes = sum(
        (
            bool(re.search(r"[a-z]", v)),
            bool(re.search(r"[A-Z]", v)),
            bool(re.search(r"[0-9]", v)),
            bool(re.search(r"[^A-Za-z0-9]", v)),
        )
    )
    if re.fullmatch(r"[0-9a-fA-F]{24,}", v):
        return True
    return bool(re.search(r"[0-9]", v)) and classes >= 2


def redact_secrets(text):
    """Redact credentials while avoiding false positives on code tokens like `token=IDENT`."""
    redactions = 0

    def _sub_count(pattern, repl, s):
        nonlocal redactions

        def substitute(match):
            nonlocal redactions
            replacement = match.expand(repl)
            if replacement != match.group(0):
                redactions += 1
            return replacement

        return pattern.sub(substitute, s)

    out = _sub_count(_PEM_RE, "[REDACTED_PRIVATE_KEY]", text)
    out = _sub_count(_KNOWN_TOKEN_RE, "[REDACTED_SECRET]", out)
    out = _sub_count(_AUTH_HDR_RE, r"\1[REDACTED_TOKEN]", out)
    out = _sub_count(_CONN_URI_RE, r"\1[REDACTED_PASS]\3", out)

    def _kv_repl(strict_entropy):
        def _inner(m):
            nonlocal redactions
            prefix = m.group(1)
            q_dbl, q_sgl, bare = m.group(2), m.group(3), m.group(4)
            val = q_dbl if q_dbl is not None else (q_sgl if q_sgl is not None else bare)
            # Preserve unquoted type annotations such as password: PasswordField.
            if (
                q_dbl is None
                and q_sgl is None
                and ":" in prefix
                and re.fullmatch(
                    r"(?:[A-Z][a-zA-Z]*?(?:Field|Type|Kind|Config)|str|bytes|Optional\[str)",
                    val,
                )
            ):
                return m.group(0)
            if bare is not None and re.match(
                r"\[REDACTED(?:_[A-Z]+)?\]", m.string[m.start(4) :]
            ):
                return m.group(0)
            if not _looks_like_secret_value(val, strict_entropy=strict_entropy):
                return m.group(0)
            redactions += 1
            if q_dbl is not None:
                return f'{prefix}"[REDACTED]"'
            if q_sgl is not None:
                return f"{prefix}'[REDACTED]'"
            return f"{prefix}[REDACTED]"

        return _inner

    out = _SENSITIVE_KV_RE.sub(_kv_repl(False), out)
    out = _BARE_TOKEN_KV_RE.sub(_kv_repl(True), out)
    return out, redactions


def has_suspicious_framing(text):
    return bool(_SUSPICIOUS_INJECTION_RE.search(text or ""))


# --- Path, Session Key & Workspace Resolution ---


def safe_slug(raw, fallback="ws", max_len=40):
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._-")
    if not s:
        return fallback
    return s[:max_len]


def task_key(raw):
    """Plain lower-case v1.3 keys stay stable; other names receive a reserved Unicode-safe ID."""
    value = str(raw or "default")
    if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", value) or re.fullmatch(
        r"~[0-9a-f]{64}", value
    ):
        return value
    return "~" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _existing_task_key(ws, task, root):
    """Keep a v1.3 ASCII task usable when its exact spelling is present in the private header."""
    raw = str(task or "default")
    key = task_key(raw)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}", raw):
        return key
    candidate = os.path.join(anchor_dir_for(ws, root), "tasks", raw + ".md")
    try:
        metadata = parse_anchor_metadata(read_private_text(candidate, 65_536))
    except (OSError, ValueError):
        return key
    if (
        metadata.get("task") == raw
        and normalize_workspace_path(metadata.get("worktree", ""))
        == ws["workspace_path"]
    ):
        return raw
    if metadata.get("task") and metadata["task"] != raw:
        return "~" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return key


def session_key_for_cid(cid):
    """Canonical collision-free session key for a conversation ID."""
    c = str(cid or "").strip()
    if not c:
        return ""
    if c.startswith("cid-") and len(c) == 28 and re.fullmatch(r"cid-[0-9a-f]{24}", c):
        return c
    if c.startswith("anon-") and len(c) == 29 and re.fullmatch(r"anon-[0-9a-f]{24}", c):
        return c
    return "cid-" + hashlib.sha256(c.encode("utf-8")).hexdigest()[:24]


def normalize_workspace_path(raw):
    """Normalize a workspace path or file:// URI (POSIX, Windows drive, UNC)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        from urllib.parse import urlparse
        from urllib.request import url2pathname

        parsed = urlparse(s)
        path_part = url2pathname(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            s = f"//{parsed.netloc}{path_part}"
        else:
            s = path_part
    s = os.path.expanduser(s)
    if s.startswith("//") and not s.startswith("///"):
        return s.rstrip("/\\")
    try:
        return os.path.realpath(s)
    except Exception:
        return os.path.abspath(s).rstrip("/\\")


def extract_primary_workspace(payload):
    """Return normalized primary workspace path from hook payload, or empty string if absent."""
    if not isinstance(payload, dict):
        return ""
    for key in (
        "workspacePaths",
        "workspace_paths",
        "workspaceRoots",
        "workspace_roots",
        "workspaceUris",
    ):
        lst = payload.get(key)
        if isinstance(lst, list):
            for item in lst:
                p = normalize_workspace_path(item)
                if p:
                    return p
    return normalize_workspace_path(payload.get("cwd"))


def workspace_identity(workspace_path):
    """
    Derive deterministic, collision-free workspace identity from a normalized absolute path.
    Two repos with the same basename or pure-CJK names get distinct `<slug>-<hash12>` IDs.
    """
    norm = normalize_workspace_path(workspace_path)
    if not norm:
        return None
    display_name = os.path.basename(norm.rstrip("/\\")) or norm
    slug = safe_slug(redact_secrets(display_name)[0], fallback="ws")
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return {
        "workspace_path": norm,
        "display_name": display_name,
        "slug": slug,
        "workspace_id": f"{slug}-{digest}",
        "legacy_name": safe_slug(display_name, fallback=""),
    }


def anchor_root_dir():
    return _policy.default_anchor_root()


def maintenance(root=None):
    """Hold a cross-process shared lease from creation of a snapshot through attachment to its recipient."""
    return store.reference_lock(root or anchor_root_dir())


def anchor_dir_for(ws_ident, root=None):
    base = root or anchor_root_dir()
    return os.path.join(base, ws_ident["workspace_id"])


def anchor_path_for(ws_ident, task="default", root=None):
    adir = anchor_dir_for(ws_ident, root=root)
    t = _existing_task_key(ws_ident, task, root)
    if t == "default":
        return os.path.join(adir, "HANDOFF_ANCHOR.md")
    return os.path.join(adir, "tasks", f"{t}.md")


def bindings_dir_path(root=None):
    base = root or anchor_root_dir()
    return os.path.join(base, ".bindings")


def relays_dir_path(root=None):
    base = root or anchor_root_dir()
    return os.path.join(base, ".relays")


def binding_path_for(target_cid_or_key, root=None):
    sk = session_key_for_cid(target_cid_or_key)
    if not sk:
        return ""
    return os.path.join(
        bindings_dir_path(root=root),
        f"binding-{safe_slug(sk, fallback='s', max_len=48)}.json",
    )


def relay_record_path_for(source_cid_or_key, root=None):
    sk = session_key_for_cid(source_cid_or_key)
    if not sk:
        return ""
    return os.path.join(
        relays_dir_path(root=root),
        f"relay-{safe_slug(sk, fallback='s', max_len=48)}.json",
    )


def legacy_anchor_candidates(ws_ident, root=None):
    """Return possible v1.1 legacy anchor paths (excluding generic 'default')."""
    lname = ws_ident.get("legacy_name") or ""
    if not lname or lname == "default":
        return []
    base = root or anchor_root_dir()
    cands = [os.path.join(base, lname, "HANDOFF_ANCHOR.md")]
    if root is None and not os.environ.get("COMPACTION_GUARD_ANCHOR_ROOT"):
        cands.append(
            os.path.join(LEGACY_GEMINI_ANCHOR_ROOT, lname, "HANDOFF_ANCHOR.md")
        )
    return cands


# --- Lineage Binding & Outgoing Relay Store ---


# Persisted references from bindings, relay receipts, and current/previous journals.
# Checksums of a command or instruction do not identify snapshot files.
_SNAPSHOT_FIELDS = frozenset(
    {
        "digest",
        "snapshot_digest",
        "delivered_digest",
        "previous_digest",
        "followup_digest",
    }
)


def _ensure_references_exist(record, root):
    pending = [record]
    for obj in pending:
        if isinstance(obj, list):
            pending.extend(item for item in obj if isinstance(item, (dict, list)))
            continue
        for key, value in obj.items():
            if isinstance(value, (dict, list)):
                pending.append(value)
            elif key in _SNAPSHOT_FIELDS:
                if (
                    not _DIGEST.fullmatch(str(value))
                    or not is_safe_private_file(_snapshot_path(value, root))[0]
                ):
                    raise ValueError("Snapshot reference is unavailable")


def write_binding(target_cid_or_key, record, root=None):
    """Atomically store a private session-to-lineage binding (0600 in 0700 dir)."""
    with maintenance(root):
        p = binding_path_for(target_cid_or_key, root=root)
        if not p:
            raise ValueError("Valid target conversation ID is required")
        if root is not None:
            ensure_private_dir(root)
        _ensure_references_exist(record, root)
        data = dict(record)
        data["schema_version"] = 1
        payload = json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        atomic_write_private(p, payload)
        return p


def load_binding(target_cid_or_key, root=None):
    """Load a verified private binding for a conversation ID or session key; return dict or None."""
    p = binding_path_for(target_cid_or_key, root=root)
    if not p:
        return None
    try:
        obj = json.loads(read_private_text(p, 16_384))
        if isinstance(obj, dict) and obj.get("task"):
            return obj
    except (OSError, ValueError):
        pass
    return None


def write_relay_record(source_cid_or_key, record, root=None):
    """Atomically store outgoing relay metadata for a source conversation (0600 in 0700 dir)."""
    with maintenance(root):
        p = relay_record_path_for(source_cid_or_key, root=root)
        if not p:
            raise ValueError("Valid source conversation ID is required")
        if root is not None:
            ensure_private_dir(root)
        _ensure_references_exist(record, root)
        data = dict(record)
        data["schema_version"] = 1
        payload = json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        atomic_write_private(p, payload)
        return p


def load_relay_record(source_cid_or_key, root=None):
    """Load outgoing relay metadata for a source conversation; return dict or None."""
    p = relay_record_path_for(source_cid_or_key, root=root)
    if not p:
        return None
    try:
        obj = json.loads(read_private_text(p, 16_384))
        if isinstance(obj, dict) and obj.get("spawned_cid"):
            return obj
    except (OSError, ValueError):
        pass
    return None


# --- Budgeting, Metadata Parsing & Section Preservation ---


def truncate_on_line(text, limit, suffix=TRUNC_SUFFIX):
    """Strictly guarantee len(output) <= limit."""
    if len(text) <= limit:
        return text, False
    if limit <= len(suffix):
        return text[: max(0, limit)], True
    max_head = limit - len(suffix)
    cut = text[:max_head]
    nl = cut.rfind("\n")
    if nl > max_head // 2:
        cut = cut[:nl]
    out = cut + suffix
    if len(out) > limit:
        out = out[:limit]
    return out, True


def parse_iso_ts(ts_str):
    """Parse ISO-8601 timestamps including 'Z' and >6 fractional digits on Python 3.9+."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if not s:
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})\.(\d+)(.*)$", s)
    if m:
        frac = (m.group(2) + "000000")[:6]
        s = f"{m.group(1)}.{frac}{m.group(3)}"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


_DIGEST = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_HEADER_FIELD = re.compile(r"^\s*-\s*\*\*([^*]+)\*\*\s*:\s*(.+?)\s*$")
_HARD_READ_CAP = 65_536


def parse_anchor_metadata(text):
    # 僅在解析文字標頭時剝除單一檔首 UTF-8 BOM，不更動原始雜湊位元組。
    if text.startswith("\ufeff"):
        text = text[1:]
    header = _SECTION.split(text, maxsplit=1)[0]
    meta = {}
    for line in header.splitlines():
        m = _HEADER_FIELD.fullmatch(line)
        if m:
            meta[m[1].strip().lower().replace(" ", "_")] = m[2].strip().strip("`")
    return meta


def _clipped_header_fields(safe_input):
    header, _ = _parts(safe_input)
    meta = parse_anchor_metadata(header)
    clipped = [key for key in ("phase", "model_tier") if len(meta.get(key, "")) > 160]
    title = next((line for line in header.splitlines() if line.startswith("# ")), "")
    if len(title) > 160:
        clipped.append("title")
    return clipped


def recovered_write_stats(original, stored):
    """Reconstruct the draft's trimming receipt after recovering a committed HEAD."""
    safe, redactions = redact_secrets(original.strip())
    _, before = _parts(safe)
    _, after = _parts(stored)
    trimmed = [int(a[0]) for a, b in zip(before, after) if a != b]
    clipped = _clipped_header_fields(safe)
    return dict(
        chars=len(stored),
        redactions=redactions,
        truncated=bool(trimmed or clipped),
        trimmed_sections=trimmed,
        trimmed_header_fields=clipped,
    )


def _budget(text, limit):
    header, sections = _parts(text)
    if validate_five_sections(text):
        raise ValueError("Expected five ordered, nonempty handoff sections")
    titles = [heading[:100] for _, heading, _ in sections]
    fixed = (
        header
        + "\n\n"
        + "".join(
            "## " + n + ". " + title + "\n\n\n"
            for (n, _, _), title in zip(sections, titles)
        )
    )
    remaining = limit - len(fixed)
    if remaining < 5:
        raise ValueError(
            "anchor_body_max_chars cannot fit the metadata and five headings"
        )
    lengths = [len(item[2]) for item in sections]
    allocated = [min(1, n) for n in lengths]
    remaining -= sum(allocated)
    # Share unused space among remaining sections, with double weight for next steps.
    while remaining and any(a < n for a, n in zip(allocated, lengths)):
        active = [i for i in range(5) if allocated[i] < lengths[i]]
        weights = sum(2 if i == 4 else 1 for i in active)
        quantum = max(1, remaining // weights)
        for i in reversed(active):
            extra = min(
                remaining, lengths[i] - allocated[i], quantum * (2 if i == 4 else 1)
            )
            allocated[i] += extra
            remaining -= extra
    out = [header]
    trimmed = []
    for i, (num, title, body) in enumerate(sections):
        shortened, cut = truncate_on_line(
            body, allocated[i], suffix="\n… [section trimmed]"
        )
        out.append("## " + num + ". " + titles[i] + "\n" + shortened)
        if cut or title != titles[i]:
            trimmed.append(int(num))
    result = "\n\n".join(out) + "\n"
    if len(result) > limit or validate_five_sections(result):
        raise ValueError(
            "Unable to preserve the five sections within the requested budget"
        )
    return result, trimmed


def budget_five_sections(text, limit):
    result, trimmed = _budget(text, limit)
    return result, bool(trimmed)


def _git(workspace, *args):
    import subprocess

    try:
        p = subprocess.run(
            ["git", "-C", workspace, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1,
            check=False,
        )
        return p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""


def _git_head_short(ws_path):
    v = _git(ws_path, "rev-parse", "--short", "HEAD")
    return v if re.fullmatch(r"[0-9a-f]{4,64}", v) else ""


def _branch(ws_path):
    v = _git(ws_path, "symbolic-ref", "--short", "-q", "HEAD")
    return v if re.fullmatch(r"[\w./-]{1,160}", v) and redact_secrets(v)[0] == v else ""


def _stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validated_cid(cid):
    if not cid:
        return ""
    if (
        not isinstance(cid, str)
        or not _IDENTIFIER.fullmatch(cid)
        or redact_secrets(cid)[0] != cid
    ):
        raise ValueError("Invalid source session identifier")
    return cid


def _compose(
    raw,
    ws,
    task,
    revision,
    updated,
    verified,
    source,
    commit,
    branch,
    migration,
    operation_id="",
    task_display="",
):
    header, sections = _parts(raw)
    title = next(
        (line for line in header.splitlines() if line.startswith("# ")),
        "# HANDOFF_ANCHOR",
    )
    if redact_secrets(task)[0] != task:
        raise ValueError("Task identifier contains a credential")
    fields = {
        "Workspace ID": ws["workspace_id"],
        "Task": task,
        "Revision": revision,
        "Updated At": updated,
    }
    if task_display and task_display != task:
        fields["Task Display"] = task_display
    path = ws["workspace_path"]
    if not re.search(r"[\x00-\x1f`]", path) and redact_secrets(path)[0] == path:
        fields["Worktree"] = path
    for key, val in (
        ("Operation ID", operation_id),
        ("Verified At", verified),
        ("Source Session", source),
        ("Base Commit", commit),
        ("Branch", branch),
        ("Legacy Source SHA256", migration),
    ):
        if val:
            fields[key] = val
    meta = parse_anchor_metadata(raw)
    for key in ("phase", "model_tier"):
        if key in meta:
            fields[key.replace("_", " ").title()] = meta[key][:160]
    rows = [title[:160], ""]
    rows.extend(f"- **{key}**: `{value}`" for key, value in fields.items())
    for n, heading, body in sections:
        rows.extend(("", f"## {n}. {heading}", body))
    return "\n".join(rows) + "\n"


def _limits():
    p = _policy.load_policy()
    return min(p["anchor_max_read_bytes"], _HARD_READ_CAP), min(
        p["anchor_body_max_chars"], 6500
    )


def _snapshot_path(digest, root):
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("Invalid snapshot reference")
    return os.path.join(root or anchor_root_dir(), ".snapshots", digest + ".md")


def _publish(body, root):
    digest = content_digest(body.encode("utf-8"))
    path = _snapshot_path(digest, root)
    if root is not None:
        ensure_private_dir(root)
    try:
        atomic_write_private(path, body, exclusive=True)
    except FileExistsError:
        if read_private_text(path, _HARD_READ_CAP) != body:
            raise ValueError("Snapshot integrity check failed")
    return digest, path


def read_reference(digest, root=None):
    """Read a content-addressed snapshot as untrusted tool data, validating its exact bytes."""
    try:
        path = _snapshot_path(digest, root)
        if root is not None:
            with store.directory_fd(root):
                pass
        data, _ = store.read_bytes_stat(path, _HARD_READ_CAP)
        if content_digest(data) != digest:
            return {"ok": False, "status": "integrity_error"}
        raw = data.decode("utf-8")
        meta = parse_anchor_metadata(raw)
        revision = int(meta["revision"])
        opid = meta.get("operation_id", "")
        if opid and not _DIGEST.fullmatch(opid):
            raise ValueError("Malformed operation ID")
        task = meta["task"]
        wsid = meta["workspace_id"]
        if (
            revision < 1
            or not re.fullmatch(
                r"(?:[A-Za-z0-9][A-Za-z0-9._-]{0,39}|~[a-f0-9]{64})", task
            )
            or not re.fullmatch(r"[A-Za-z0-9._-]+-[0-9a-f]{12}", wsid)
        ):
            raise ValueError("Malformed snapshot metadata")
        body, count = redact_secrets(raw)
        _, parts = _parts(body)
        trimmed = sorted(
            {
                int(number)
                for number, _, text in parts
                if text.endswith("… [section trimmed]")
            }
        )
        return {
            "ok": True,
            "status": "loaded",
            "digest": digest,
            "snapshot_path": path,
            "operation_id": opid,
            "body": body,
            "task": task,
            "workspace_id": wsid,
            "revision": revision,
            "redactions": count,
            "trimmed_sections": trimmed,
            "updated_at": meta.get("updated_at", ""),
            "verified_at": meta.get("verified_at", ""),
            "base_commit": meta.get("base_commit", ""),
            "branch": meta.get("branch", ""),
        }
    except FileNotFoundError:
        return {"ok": False, "status": "missing"}
    except OSError as exc:
        if store.is_permission_denied(exc):
            raise
        return {"ok": False, "status": "invalid_reference"}
    except (KeyError, ValueError):
        return {"ok": False, "status": "invalid_reference"}


def _checked_revision(body):
    rev = parse_anchor_metadata(body).get("revision", "")
    if not re.fullmatch(r"[1-9][0-9]{0,15}", rev):
        raise ValueError("Existing anchor has invalid revision metadata")
    return int(rev)


def current_revision(workspace_path, task="default", root=None):
    ws = workspace_identity(workspace_path)
    if not ws:
        raise ValueError("Workspace required")
    try:
        return _checked_revision(
            read_private_text(anchor_path_for(ws, task, root), _HARD_READ_CAP)
        )
    except FileNotFoundError:
        return 0


def _task_lock(ws, task, root):
    shard = hashlib.sha256(task.encode("utf-8")).hexdigest()[:2]
    return os.path.join(anchor_dir_for(ws, root), ".locks", "task-" + shard)


def _legacy_sections(text):
    quoted = "\n".join("> " + ln for ln in text.splitlines())
    return (
        "# Imported handoff\n\n## 1. Legacy notes\n"
        + quoted
        + "\n\n## 2. Files\nUnrecorded\n\n## 3. Checks\nUnrecorded\n\n"
        "## 4. Decisions\nUnrecorded\n\n## 5. Next\nReview imported notes.\n"
    )


def write_anchor(
    workspace_path,
    content,
    *,
    task="default",
    expected_revision=None,
    operation_id="",
    source_cid="",
    verified_at="",
    allow_missing_sections=False,
    root=None,
    now_epoch=None,
):
    return _write_anchor(
        workspace_path,
        content,
        task=task,
        expected_revision=expected_revision,
        operation_id=operation_id,
        source_cid=source_cid,
        verified_at=verified_at,
        allow_missing_sections=allow_missing_sections,
        root=root,
        now_epoch=now_epoch,
    )


def _write_anchor(
    workspace_path,
    content,
    *,
    task="default",
    expected_revision=None,
    operation_id="",
    source_cid="",
    verified_at="",
    allow_missing_sections=False,
    root=None,
    now_epoch=None,
    migration="",
):
    with maintenance(root):
        ws = workspace_identity(workspace_path)
        if not ws:
            raise ValueError("Workspace required")
        if root is not None:
            ensure_private_dir(root)
        if not isinstance(operation_id, str) or (
            operation_id and not _DIGEST.fullmatch(operation_id)
        ):
            raise ValueError("Invalid operation ID")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Anchor content cannot be empty")
        raw = content.strip()
        missing = validate_five_sections(raw)
        if missing:
            if not allow_missing_sections:
                raise ValueError("Invalid handoff sections: " + ", ".join(missing))
            raw = _legacy_sections(raw)
        if verified_at and (
            not isinstance(verified_at, str)
            or len(verified_at) > 64
            or parse_iso_ts(verified_at) is None
        ):
            raise ValueError("Invalid verification timestamp")
        source = _validated_cid(source_cid)
        verified = _stamp(parse_iso_ts(verified_at)) if verified_at else ""
        raw_task = str(task or "default")
        task = _existing_task_key(ws, task, root)
        display = ""
        if raw_task != task:
            display = " ".join(redact_secrets(raw_task)[0].split()).replace("`", "")[
                :120
            ]
            display = "".join(c for c in display if c.isprintable())
        path = anchor_path_for(ws, task, root)
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise ValueError("expected_revision must be a nonnegative integer")
        updated = _stamp(time.time() if now_epoch is None else now_epoch)
        branch, commit = (
            _branch(ws["workspace_path"]),
            _git_head_short(ws["workspace_path"]),
        )
        limit, cap = _limits()
        with file_lock(_task_lock(ws, task, root)):
            try:
                old = read_private_text(path, limit)
                rev = _checked_revision(old)
            except FileNotFoundError:
                old, rev = "", 0
            old_meta = parse_anchor_metadata(old)
            if rev:
                recorded = old_meta.get("worktree") or old_meta.get("workspace_path")
                recorded_id = old_meta.get("workspace_id")
                if (
                    (
                        recorded
                        and normalize_workspace_path(recorded) != ws["workspace_path"]
                    )
                    or (recorded_id and recorded_id != ws["workspace_id"])
                    or old_meta.get("task") != task
                ):
                    return {
                        "ok": False,
                        "conflict": True,
                        "error_code": "ANCHOR_OWNER_MISMATCH",
                        "current_revision": rev,
                    }
            if migration and rev:
                if old_meta.get("legacy_source_sha256") == migration:
                    digest, snapshot = _publish(old, root)
                    return {
                        "ok": True,
                        "already_imported": True,
                        "revision": rev,
                        "anchor_path": path,
                        "snapshot_path": snapshot,
                        "digest": digest,
                        "task": task,
                        "workspace_id": ws["workspace_id"],
                    }
                return {
                    "ok": False,
                    "conflict": True,
                    "error_code": "TARGET_EXISTS",
                    "current_revision": rev,
                    "anchor_path": path,
                }
            fingerprint = migration or old_meta.get("legacy_source_sha256", "")
            if not _DIGEST.fullmatch(fingerprint or ""):
                fingerprint = ""
            safe_input, redactions = redact_secrets(raw)
            clipped_header_fields = _clipped_header_fields(safe_input)
            final = _compose(
                safe_input,
                ws,
                task,
                rev + 1,
                updated,
                verified,
                source,
                commit,
                branch,
                fingerprint,
                operation_id,
                display or old_meta.get("task_display", ""),
            )
            safe, metadata_redactions = redact_secrets(final)
            redactions += metadata_redactions
            final, trimmed = _budget(safe, cap)
            if len(final.encode("utf-8")) > limit:
                raise ValueError("Anchor exceeds configured byte budget")
            result = {
                "workspace_id": ws["workspace_id"],
                "task": task,
                "anchor_path": path,
                "chars": len(final),
                "redactions": redactions,
                "truncated": bool(trimmed or clipped_header_fields),
                "trimmed_sections": trimmed,
                "trimmed_header_fields": clipped_header_fields,
            }
            if revision_conflict(expected_revision, rev):
                draft = (
                    os.path.splitext(path)[0]
                    + f".conflict-rev{rev}-{os.urandom(16).hex()}.md"
                )
                atomic_write_private(draft, final, exclusive=True)
                return dict(
                    result,
                    ok=False,
                    conflict=True,
                    current_revision=rev,
                    expected_revision=expected_revision,
                    error_code=(
                        "EXPECTED_REVISION_REQUIRED"
                        if expected_revision is None
                        else "REVISION_CONFLICT"
                    ),
                    conflict_path=draft,
                )
            digest, snapshot = _publish(final, root)
            atomic_write_private(path, final)
            return dict(
                result,
                ok=True,
                conflict=False,
                revision=rev + 1,
                digest=digest,
                snapshot_path=snapshot,
                sanitized_body=final,
            )


def reference_for_current(
    workspace_path, task="default", expected_revision=None, *, root=None
):
    """Resolve an exact, verified head under the same lock as writers, including v1.3 heads."""
    ws = workspace_identity(workspace_path)
    if not ws:
        return {"ok": False, "status": "no_workspace"}
    base = root or anchor_root_dir()
    try:
        os.lstat(base)
    except (FileNotFoundError, NotADirectoryError):
        return {"ok": False, "status": "missing"}
    key = _existing_task_key(ws, task, root)
    path = anchor_path_for(ws, key, root)
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return {"ok": False, "status": "missing"}
    with maintenance(root):
        key = _existing_task_key(ws, task, root)
        path = anchor_path_for(ws, key, root)
        try:
            # Unbound new sessions should not allocate any private state.
            try:
                os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                return {"ok": False, "status": "missing"}
            with file_lock(_task_lock(ws, key, root)):
                data, st = store.read_bytes_stat(path, _limits()[0])
                raw = data.decode("utf-8")
                meta = parse_anchor_metadata(raw)
                rev = _checked_revision(raw)
                if expected_revision is not None and expected_revision != rev:
                    return {"ok": False, "status": "revision_mismatch"}
                owner = meta.get("workspace_id")
                recorded = meta.get("worktree") or meta.get("workspace_path")
                if owner and owner != ws["workspace_id"]:
                    return {"ok": False, "status": "workspace_mismatch"}
                if (
                    recorded
                    and normalize_workspace_path(recorded) != ws["workspace_path"]
                ):
                    return {"ok": False, "status": "workspace_mismatch"}
                if (not owner and not recorded) or meta.get("task") != key:
                    return {"ok": False, "status": "unverified_owner_or_task"}
                digest = content_digest(data)
                published = read_reference(digest, root)
                if not published["ok"]:
                    if published["status"] != "missing":
                        return {"ok": False, "status": "snapshot_unavailable"}
                    # Existing pre-v1.4 files have no workspace ID; serialize vetted fields once.
                    if validate_five_sections(raw):
                        return {"ok": False, "status": "invalid_sections"}
                    source = meta.get("source_session", "")
                    verified = parse_iso_ts(meta.get("verified_at"))
                    updated = parse_iso_ts(meta.get("updated_at"))
                    commit = meta.get("base_commit", "")
                    raw = _compose(
                        raw,
                        ws,
                        key,
                        rev,
                        _stamp(st.st_mtime if updated is None else updated),
                        _stamp(verified) if verified is not None else "",
                        (
                            source
                            if _IDENTIFIER.fullmatch(source)
                            and redact_secrets(source)[0] == source
                            else ""
                        ),
                        commit if re.fullmatch(r"[0-9a-f]{4,64}", commit) else "",
                        (
                            meta.get("branch", "")
                            if re.fullmatch(r"[\w./-]{1,160}", meta.get("branch", ""))
                            else ""
                        ),
                        (
                            meta.get("legacy_source_sha256", "")
                            if _DIGEST.fullmatch(meta.get("legacy_source_sha256", ""))
                            else ""
                        ),
                    )
                    safe, _ = redact_secrets(raw)
                    body, _ = _budget(safe, _limits()[1])
                    digest, _ = _publish(body, root)
                    published = read_reference(digest, root)
                if not published["ok"]:
                    return published
                return {
                    k: published[k]
                    for k in (
                        "ok",
                        "status",
                        "digest",
                        "snapshot_path",
                        "revision",
                        "task",
                        "workspace_id",
                        "updated_at",
                        "operation_id",
                        "verified_at",
                        "base_commit",
                        "branch",
                    )
                }
        except FileNotFoundError:
            return {"ok": False, "status": "missing"}
        except store.Oversized:
            return {"ok": False, "status": "oversized_pointer"}
        except store.UnsafePath as exc:
            return {"ok": False, "status": "unsafe_" + exc.reason}
        except OSError as exc:
            if store.is_permission_denied(exc):
                raise
            return {"ok": False, "status": "invalid_anchor"}
        except ValueError:
            return {"ok": False, "status": "invalid_anchor"}


def _load_current(workspace_path, task, root, now_epoch, pol, explicit):
    ws = workspace_identity(workspace_path)
    if not ws:
        return {"ok": False, "status": "no_workspace", "message": ""}
    key = _existing_task_key(ws, task, root)
    ref = reference_for_current(workspace_path, key, root=root)
    if not ref["ok"]:
        if ref["status"] == "missing" and key == "default":
            for candidate in legacy_anchor_candidates(ws, root):
                if os.path.lexists(candidate):
                    return {
                        "ok": False,
                        "status": "legacy_pointer",
                        "message": "Legacy handoff found. Inspect and migrate it explicitly.",
                    }
        return dict(
            ref,
            message=(
                ""
                if ref["status"] == "missing"
                else "[Compaction Guard] Handoff unavailable."
            ),
        )
    snap = read_reference(ref["digest"], root)
    if not snap["ok"]:
        return dict(snap, message="")
    now = time.time() if now_epoch is None else now_epoch
    ts = parse_iso_ts(snap["updated_at"])
    age = max(0.0, (now - ts) / 86400.0) if ts is not None else None
    stale = age is None or age > pol["anchor_stale_days"]
    from delivery import reference_text

    note = reference_text(ref["digest"], ws["workspace_path"])
    status = "loaded"
    if not explicit:
        if stale:
            status = "stale_%dd" % round(age) if age is not None else "stale_unknown"
            note = "An older handoff is available for explicit resume."
        elif has_suspicious_framing(snap["body"]):
            status = "suspicious_pointer"
            note = "Handoff contains instruction-like text. Use explicit resume if required."
        if len(note) > pol["anchor_inject_max_chars"]:
            note = ""
    message = snap["body"] if explicit else note
    result = dict(
        ref,
        status=status,
        age_days=None if age is None else round(age, 3),
        stale=stale,
        message=message,
        anchor_path=anchor_path_for(ws, key, root),
        body_chars=len(snap["body"]),
        total_chars=len(message),
        redactions=snap["redactions"],
        truncated=bool(snap["trimmed_sections"]),
        trimmed_sections=snap["trimmed_sections"],
    )
    if explicit:
        current = _git_head_short(ws["workspace_path"])
        result.update(
            body=snap["body"],
            head_changed=bool(
                snap["base_commit"] and current and current != snap["base_commit"]
            ),
        )
    return result


def load_anchor_for_session(
    workspace_path,
    *,
    task="default",
    root=None,
    now_epoch=None,
    pol=None,
    lineage_meta=None,
):
    return _load_current(
        workspace_path, task, root, now_epoch, pol or _policy.load_policy(), False
    )


def _record_references(root, workspace_id):
    """Count references conservatively, including incomplete operations and older path-only records."""
    refs = {}
    incomplete = False
    for sub in (".bindings", ".relays", ".operations"):
        folder = os.path.join(root, sub)
        try:
            names = store.names_in(folder)
        except OSError:
            incomplete = True
            continue
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                record = json.loads(
                    read_private_text(os.path.join(folder, name), 131072)
                )
                if not isinstance(record, dict):
                    raise ValueError("invalid record")
            except (OSError, ValueError):
                incomplete = True
                continue
            # Retain all exact references, even under inconsistent/foreign metadata.
            # A digest-less operation blocks only its authenticated workspace; older
            # records without usable ownership evidence conservatively block all.
            owner = record.get("workspace_key", record.get("workspace_id"))
            foreign = (
                isinstance(owner, str)
                and re.fullmatch(r"[A-Za-z0-9._-]+-[0-9a-f]{12}", owner)
                and workspace_matches(record, owner)
                and owner != workspace_id
            )
            belongs_here = not foreign
            lineage = record.get("lineage_id") or ""
            validated = (
                lineage
                if isinstance(lineage, str) and _IDENTIFIER.fullmatch(lineage)
                else ""
            )
            pending = [record]
            exact_digest = False
            path_reference = False
            for obj in pending:
                if isinstance(obj, list):
                    pending.extend(
                        item for item in obj if isinstance(item, (dict, list))
                    )
                    continue
                for key, value in obj.items():
                    if isinstance(value, (dict, list)):
                        pending.append(value)
                    elif key in _SNAPSHOT_FIELDS:
                        if not isinstance(value, str) or not _DIGEST.fullmatch(value):
                            incomplete |= belongs_here
                        else:
                            refs.setdefault(value, {})[(sub, name)] = validated
                            exact_digest = True
                    elif key in (
                        "anchor_path",
                        "snapshot_path",
                        "conflict_path",
                    ) and isinstance(value, str):
                        path_reference = True
                        refs.setdefault(value, {})[(sub, name)] = validated
            abandoned_without_references = (
                sub == ".operations"
                and record.get("phase") == "abandoned"
                and not path_reference
            )
            if not exact_digest and belongs_here and not abandoned_without_references:
                # Legacy path-only data cannot identify every historical revision it may need.
                incomplete = True
    return refs, incomplete


def _age(st):
    return round(max(0, time.time() - st.st_mtime) / 86400, 2)


def list_workspace_anchors(workspace_path, *, root=None):
    ws = workspace_identity(workspace_path)
    if not ws:
        return {"workspace_id": "", "anchors": [], "conflicts": [], "snapshots": []}
    base = os.path.abspath(root or anchor_root_dir())
    adir = anchor_dir_for(ws, base)
    refs, incomplete = _record_references(base, ws["workspace_id"])
    anchors, conflicts, snapshots = [], [], []
    for folder in (adir, os.path.join(adir, "tasks")):
        for name in store.names_in(folder):
            if not name.endswith(".md"):
                continue
            if (
                folder == adir
                and name != "HANDOFF_ANCHOR.md"
                and not name.startswith("HANDOFF_ANCHOR.conflict-rev")
            ):
                continue
            path = os.path.join(folder, name)
            try:
                raw, st = store.read_bytes_stat(path, _HARD_READ_CAP)
                body = raw.decode("utf-8")
                meta = parse_anchor_metadata(body)
                maybe_task = meta.get("task") or (
                    "default" if folder == adir else name[:-3].split(".conflict-rev")[0]
                )
                task = _existing_task_key(ws, maybe_task, base)
                digest = content_digest(raw)
                if not meta.get("revision") or (
                    not meta.get("workspace_id") and not meta.get("worktree")
                ):
                    incomplete = True
                references = dict(refs.get(path, {}))
                references.update(refs.get(digest, {}))
                common = {
                    "task": task,
                    "task_display": redact_secrets(meta.get("task_display", task))[0],
                    "revision": int(meta.get("revision", 0)),
                    "digest": digest,
                    "size_bytes": st.st_size,
                    "age_days": _age(st),
                    "reference_count": len(references),
                    "lineage_ids": sorted(set(filter(None, references.values()))),
                    "anchor_path": path,
                    "updated_at": meta.get("updated_at") or _stamp(st.st_mtime),
                    "branch": meta.get("branch", ""),
                    "verified_at": meta.get("verified_at", ""),
                    "verified_revision": (
                        int(meta.get("revision", 0))
                        if meta.get("verified_at")
                        else None
                    ),
                }
                if re.fullmatch(
                    r".+\.conflict-rev[0-9]+-(?:[a-f0-9]{32}|[0-9]+)\.md", name
                ):
                    draft_id = hashlib.sha256(
                        (os.path.relpath(path, adir) + "\0" + digest).encode()
                    ).hexdigest()
                    conflicts.append(dict(common, id=draft_id))
                elif os.path.basename(anchor_path_for(ws, task, base)) == name:
                    title = next(
                        (
                            line[2:]
                            for line in (body[1:] if body.startswith("\ufeff") else body).splitlines()
                            if line.startswith("# ")
                        ),
                        "",
                    )
                    anchors.append(
                        dict(
                            common,
                            title=redact_secrets(title)[0],
                            phase=redact_secrets(meta.get("phase", ""))[0],
                            source_session=redact_secrets(
                                meta.get("source_session", "")
                            )[0],
                        )
                    )
            except (ValueError, OSError):
                incomplete = True
                continue
    for head in anchors:
        head["conflict_count"] = sum(row["task"] == head["task"] for row in conflicts)
    head_digests = {head["digest"] for head in anchors}
    folder = os.path.join(base, ".snapshots")
    for name in store.names_in(folder):
        if not re.fullmatch(r"[a-f0-9]{64}\.md", name):
            continue
        digest = name[:-3]
        path = os.path.join(folder, name)
        try:
            raw, st = store.read_bytes_stat(path, _HARD_READ_CAP)
            meta = parse_anchor_metadata(raw.decode("utf-8"))
            if content_digest(raw) != digest:
                incomplete = True
                continue
            if meta.get("workspace_id") != ws["workspace_id"]:
                continue
            references = dict(refs.get(digest, {}))
            references.update(refs.get(path, {}))
            snapshots.append(
                {
                    "id": digest,
                    "task": meta.get("task", ""),
                    "revision": int(meta["revision"]),
                    "size_bytes": st.st_size,
                    "age_days": _age(st),
                    "is_head": digest in head_digests,
                    "reference_count": len(references) + int(digest in head_digests),
                }
            )
        except (ValueError, OSError, KeyError):
            incomplete = True
            continue
    anchors.sort(key=lambda a: parse_iso_ts(a["updated_at"]) or 0, reverse=True)
    return {
        "workspace_id": ws["workspace_id"],
        "workspace_path": ws["workspace_path"],
        "anchors": anchors,
        "conflicts": conflicts,
        "snapshots": snapshots,
        "reference_scan_complete": not incomplete,
    }


def _prune(workspace_path, candidate_id, *, kind, apply, root):
    if not isinstance(candidate_id, str) or not _DIGEST.fullmatch(candidate_id):
        raise ValueError("Expected an ID from the workspace inventory")
    base = root or anchor_root_dir()
    with store.reference_lock(base, exclusive=apply):
        report = list_workspace_anchors(workspace_path, root=root)
        records = report["snapshots"] if kind == "snapshot" else report["conflicts"]
        row = next((r for r in records if r["id"] == candidate_id), None)
        if not row:
            return {
                "ok": False,
                "error_code": (
                    "SNAPSHOT_NOT_FOUND" if kind == "snapshot" else "DRAFT_NOT_FOUND"
                ),
            }
        if (
            not report["reference_scan_complete"]
            or row["reference_count"]
            or row.get("is_head")
        ):
            return {"ok": False, "error_code": "REFERENCE_PROTECTED"}
        if not apply:
            return {"ok": True, "action": "preview", kind: row}
        path = (
            _snapshot_path(candidate_id, root)
            if kind == "snapshot"
            else row["anchor_path"]
        )
        store.remove_private(path)
        return {"ok": True, "action": "removed", "id": candidate_id}


def prune_draft(workspace_path, draft_id, *, apply=False, root=None):
    return _prune(workspace_path, draft_id, kind="draft", apply=apply, root=root)


def prune_snapshot(workspace_path, digest, *, apply=False, root=None):
    return _prune(workspace_path, digest, kind="snapshot", apply=apply, root=root)


def migrate_legacy_anchor(workspace_path, *, root=None, claim_legacy=False):
    ws = workspace_identity(workspace_path)
    if not ws:
        raise ValueError("Workspace required")
    for cand in legacy_anchor_candidates(ws, root):
        try:
            raw, st = store.read_bytes_stat(cand, _limits()[0])
        except FileNotFoundError:
            continue
        text = raw.decode("utf-8")
        fingerprint = content_digest(raw)
        meta = parse_anchor_metadata(text)
        owner = meta.get("worktree") or meta.get("workspace_path")
        if owner and normalize_workspace_path(owner) != ws["workspace_path"]:
            return {"ok": False, "error_code": "WORKSPACE_MISMATCH"}
        if meta.get("workspace_id") and meta["workspace_id"] != ws["workspace_id"]:
            return {"ok": False, "error_code": "WORKSPACE_MISMATCH"}
        if not owner and not meta.get("workspace_id") and not claim_legacy:
            try:
                current = read_private_text(
                    anchor_path_for(ws, root=root), _HARD_READ_CAP
                )
            except FileNotFoundError:
                current = ""
            if (
                parse_anchor_metadata(current).get("legacy_source_sha256")
                != fingerprint
            ):
                return {"ok": False, "error_code": "CLAIM_REQUIRED"}
        source_time = parse_iso_ts(meta.get("updated_at"))
        result = _write_anchor(
            workspace_path,
            text,
            expected_revision=0,
            allow_missing_sections=True,
            root=root,
            migration=fingerprint,
            now_epoch=source_time if source_time is not None else st.st_mtime,
        )
        result.pop("sanitized_body", None)
        result["migrated_from"] = cand
        return result
    return {"ok": False, "error_code": "NO_LEGACY_ANCHOR"}


def _read_ref_cli(args):
    from delivery import acknowledge_reference, prepare_scoped_reference

    result, receipt = prepare_scoped_reference(
        args.digest,
        args.workspace,
        args.target_cid,
        allow_cross_workspace=args.allow_cross_workspace,
    )
    if receipt:
        # The caller may rely on this field only after the process exits successfully.
        result["acknowledged"] = True
        result["acknowledgment_requires_exit_zero"] = True
    wire = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    try:
        # No lease is held during potentially blocking pipe I/O. Unbuffered writes avoid
        # a second interpreter-shutdown flush on a broken pipe; large writes may be partial.
        sys.stdout.flush()
        with open(sys.stdout.fileno(), "wb", buffering=0, closefd=False) as out:
            pending = memoryview(wire)
            while pending:
                n = out.write(pending)
                if not n:
                    raise OSError("Output incomplete")
                pending = pending[n:]
            out.flush()
    except OSError:
        return 1
    if receipt:
        try:
            confirmed = acknowledge_reference(result, receipt)
        except (OSError, ValueError):
            confirmed = False
        if not confirmed:
            print(
                "Snapshot output delivered; recipient acknowledgment was not committed. Retry the read.",
                file=sys.stderr,
            )
            return 1
    return 0 if result.get("ok") else 1


def main():
    import argparse

    ap = argparse.ArgumentParser(
        description="Read and manage private handoff snapshots"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("path", "write", "read", "list", "migrate", "prune"):
        op = sub.add_parser(cmd)
        op.add_argument("--workspace", required=True)
        if cmd in ("path", "write", "read"):
            op.add_argument("--task", default="default")
        if cmd == "write":
            op.add_argument("--file", default="")
            op.add_argument("--expected-revision", type=int, default=None)
            op.add_argument("--source-cid", default="")
            op.add_argument("--verified-at", default="")
            op.add_argument("--allow-missing-sections", action="store_true")
        if cmd == "migrate":
            op.add_argument(
                "--claim-legacy",
                action="store_true",
                help="Confirm ownership of a legacy file lacking a worktree",
            )
        if cmd == "prune":
            target = op.add_mutually_exclusive_group(required=True)
            target.add_argument("--draft")
            target.add_argument("--snapshot")
            op.add_argument("--apply", action="store_true")
    read_ref = sub.add_parser("read-ref")
    read_ref.add_argument("digest")
    read_ref.add_argument(
        "--workspace", help="Source worktree (defaults to current directory)"
    )
    read_ref.add_argument(
        "--target-cid", help="Acknowledge this exact recipient after a verified read"
    )
    read_ref.add_argument(
        "--allow-cross-workspace",
        action="store_true",
        help="Explicitly read a snapshot belonging to another worktree",
    )
    sub.add_parser(
        "secure-root", help="Preview or apply a private mode to a recognized v1.3 store"
    ).add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if os.name == "nt":
        for _stream in (sys.stdin, sys.stdout, sys.stderr):
            if hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8")
                except Exception:
                    pass
    try:
        diagnostic = _policy.platform_diagnostic()
        if diagnostic:
            res = diagnostic
        elif args.cmd == "secure-root":
            res = store.secure_configured_root(apply=args.apply)
        elif args.cmd == "read-ref":
            return _read_ref_cli(args)
        elif args.cmd == "path":
            ws = workspace_identity(args.workspace)
            res = dict(
                ws,
                task=_existing_task_key(ws, args.task, None),
                anchor_path=anchor_path_for(ws, task=args.task),
            )
        elif args.cmd == "read":
            res = _load_current(
                args.workspace, args.task, None, None, _policy.load_policy(), True
            )
        elif args.cmd == "list":
            res = list_workspace_anchors(args.workspace)
        elif args.cmd == "prune":
            if args.snapshot:
                res = prune_snapshot(args.workspace, args.snapshot, apply=args.apply)
            else:
                res = prune_draft(args.workspace, args.draft, apply=args.apply)
        elif args.cmd == "migrate":
            res = migrate_legacy_anchor(args.workspace, claim_legacy=args.claim_legacy)
        else:
            if args.file:
                with open(args.file, encoding="utf-8") as f:
                    raw = f.read(1_048_577)
            else:
                raw = sys.stdin.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError("Anchor input exceeds 1 Mi characters")
            res = write_anchor(
                args.workspace,
                raw,
                task=args.task,
                expected_revision=args.expected_revision,
                source_cid=args.source_cid,
                verified_at=args.verified_at,
                allow_missing_sections=args.allow_missing_sections,
            )
            res.pop("sanitized_body", None)
    except (ValueError, OSError) as exc:
        if store.is_permission_denied(exc):
            res = {
                "ok": False,
                "error_code": "SANDBOX_BLOCKED",
                "hint": _registry.ERRORS["SANDBOX_BLOCKED"],
            }
        else:
            code = (
                "INVALID_INPUT"
                if isinstance(exc, ValueError)
                else "PRIVATE_STORE_UNAVAILABLE"
            )
            res = {"ok": False, "error_code": code}
            if isinstance(exc, store.UnsafePath) and exc.reason == "insecure_permissions":
                res["hint"] = (
                    "For a v1.3 root, inspect with anchor.py secure-root. Existing anchor files must be private (0600)."
                )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res.get("ok", True):
        return 0
    if res.get("conflict"):
        return 2
    if res.get("error_code") == "SANDBOX_BLOCKED":
        return 3
    return 1


if __name__ == "__main__":
    sys.exit(main())
