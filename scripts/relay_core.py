"""Pure relay decisions. Files, credentials, clocks, host lookups and locks belong to the caller."""

from dataclasses import dataclass
import json
import re
from typing import Optional

from anchor_core import (
    SECTION as SECTION,
    content_digest,
    revision_conflict,
    section_parts as section_parts,
    validate_five_sections,
    workspace_matches as workspace_matches,
)

_OPERATION_KEY = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
_CID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,159}\Z")


class InvalidRequest(ValueError):
    """Stable local diagnostic safe to return from CLI and Hooks."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details


@dataclass(frozen=True)
class RelayRequest:
    workspace_path: str
    anchor_markdown: str
    mode: str = "idle"
    title: str = ""
    continue_prompt: str = ""
    model: str = ""
    task: str = ""
    refresh: bool = False
    force_new: bool = False
    expected_revision: Optional[int] = None
    verified_at: str = ""
    source_cid: str = ""
    operation_id: str = ""
    recover_target: str = ""
    automatic: bool = False
    dry_run: bool = False


@dataclass(frozen=True)
class ValidatedRelayPlan:
    request: RelayRequest
    intent: str
    instruction: str
    budget: int


def render_prompt(instruction, reference, budget):
    if not instruction.strip():
        raise InvalidRequest("INVALID_PROMPT")
    prompt = reference + "\n继续已授权的步骤：\n" + instruction.strip()
    if len(prompt) > budget:
        raise InvalidRequest("PROMPT_TOO_LONG")
    return prompt


def intent_hash(*parts):
    return content_digest(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    )


def validate_structure(request):
    if request.mode not in ("idle", "continue") or (
        request.force_new and request.refresh
    ):
        raise InvalidRequest("INVALID_ARGUMENT")
    if request.operation_id and not _OPERATION_KEY.fullmatch(request.operation_id):
        raise InvalidRequest("INVALID_ARGUMENT")
    if request.recover_target and not _CID.fullmatch(request.recover_target):
        raise InvalidRequest("INVALID_ARGUMENT")
    if request.expected_revision is not None and (
        type(request.expected_revision) is not int or request.expected_revision < 0
    ):
        raise InvalidRequest("INVALID_ARGUMENT")
    if not isinstance(request.anchor_markdown, str) or validate_five_sections(
        request.anchor_markdown
    ):
        raise InvalidRequest("INVALID_SECTIONS")


def validate_instruction(request, instruction, reference, budget, suspicious=False):
    if request.mode == "continue":
        if suspicious:
            raise InvalidRequest("INVALID_PROMPT")
        render_prompt(instruction, reference, budget)


def validate_request(
    request,
    *,
    workspace_key,
    reference,
    budget,
    sanitized_instruction=None,
    suspicious_instruction=False,
):
    validate_structure(request)
    instruction = (
        request.continue_prompt
        if sanitized_instruction is None
        else sanitized_instruction
    ).strip()
    validate_instruction(
        request, instruction, reference, budget, suspicious_instruction
    )
    return make_plan(request, workspace_key, instruction, budget)


def make_plan(request, workspace_key, instruction, budget):
    # Match 1.4 operation keys so an interrupted publication can be resumed in place.
    intent = intent_hash(
        "v1",
        request.source_cid,
        workspace_key,
        request.mode,
        request.anchor_markdown,
        request.continue_prompt,
        request.task,
        request.title,
        request.model,
        request.verified_at,
        request.force_new,
        request.refresh,
        request.expected_revision,
        request.operation_id,
    )
    return ValidatedRelayPlan(request, intent, instruction, budget)


def pending_action(phase, *, same_intent, same_refresh, force_new):
    """Choose what may be replayed before any transport or publication side effect."""
    if phase in ("dispatching", "created"):
        return "recover_create" if same_intent else "PENDING_CREATE"
    if phase in ("writing_refresh", "refreshing"):
        return phase if same_refresh else "PENDING_REFRESH"
    if phase in ("writing", "prepared") and not same_intent:
        return "abandon_draft" if force_new else "PENDING_DRAFT"
    return "proceed"


def may_abandon(phase):
    # dispatching may already have started a remote worker. An uncertain create must remain blocked.
    return phase in ("writing", "prepared", "writing_refresh")


def branch_decision(base, observed, *, allow_fork):
    if not revision_conflict(base, observed):
        return "resume"
    return "fork" if allow_fork else "conflict"
