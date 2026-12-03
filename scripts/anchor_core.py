"""Pure snapshot identity, revision and section decisions shared with relay planning."""

from hashlib import sha256
import re

SECTION = re.compile(r"(?m)^##[ \t]+([1-5])\.[ \t]+([^\r\n]+)\r?$")


def section_parts(text):
    matches = list(SECTION.finditer(text))
    if not matches:
        return text.strip(), []
    sections = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((match[1], match[2].strip(), text[match.end() : end].strip()))
    return text[: matches[0].start()].strip(), sections


def validate_five_sections(text):
    _, sections = section_parts(text)
    if [number for number, _, _ in sections] != list("12345"):
        return ["five unique numbered sections in order"]
    return [number for number, _, content in sections if not content]


def workspace_matches(record, workspace_key):
    """Old records have only workspace_id. Reject inconsistent copies of the two identifiers."""
    if not record:
        return True
    ids = [record[k] for k in ("workspace_key", "workspace_id") if k in record]
    return bool(ids) and all(value == workspace_key for value in ids)


def content_digest(data):
    """Content address of the exact published bytes; no newline or encoding normalization."""
    return sha256(data).hexdigest()


def revision_conflict(expected_revision, current_revision):
    return current_revision != (0 if expected_revision is None else expected_revision)
