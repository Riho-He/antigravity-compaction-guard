"""Public configuration and diagnostic vocabulary shared by the CLI, docs and tests."""

from collections import namedtuple


Setting = namedtuple("Setting", "default description profile cap", defaults=(False, None))


SETTINGS = {
    "t_max": Setting(260000, "First context alert threshold in input plus cache-read tokens.", True),
    "t_cliff": Setting(300000, "Escalated context alert threshold in tokens.", True),
    "t_ttl_ctx": Setting(150000, "Minimum context size for the opt-in idle alert.", True),
    "ttl_sec": Setting(1800, "Idle interval in seconds before the opt-in idle alert.", True),
    "t_model_ctx": Setting(120000, "Minimum context size for the opt-in model-switch alert.", True),
    "max_ckpts": Setting(3, "First repeated-checkpoint alert.", True),
    "ckpt_escalation_step": Setting(3, "Additional checkpoints between escalation alerts.", True),
    "enable_idle_ttl_alert": Setting(False, "Enable idle alerts for sufficiently large contexts."),
    "enable_model_switch_alert": Setting(False, "Enable model-change alerts for sufficiently large contexts."),
    "session_start_load_default": Setting(False, "Offer the default workspace note to a new manual conversation."),
    "auto_relay": Setting(True, "Permit automatic idle handoff for an authorized task."),
    "auto_continue": Setting(False, "Permit automatic continuation within the user's authorized scope."),
    "default_relay_model_fallback": Setting("pro", "Model requested when no usable model is known or the host rejects it."),
    "anchor_body_max_chars": Setting(6500, "Maximum stored note characters including metadata.", cap=6500),
    "anchor_inject_max_chars": Setting(7200, "Maximum injected message or continuation length in characters.", cap=7200),
    "anchor_max_read_bytes": Setting(65536, "Maximum bytes read from a private note.", cap=65536),
    "anchor_stale_days": Setting(7.0, "Age in days after which a note carries a stale warning."),
    "state_gc_max_age_days": Setting(14.0, "Minimum age in days for collecting owned transient state."),
    "state_gc_interval_sec": Setting(3600, "Seconds between opportunistic state-collection shards."),
    "lock_timeout_sec": Setting(1.5, "Maximum wait in seconds for a hook state lock."),
    "model_overrides": Setting({}, "Threshold overrides by model, reasoning tier and host version."),
    "record_hook_events": Setting(False, "Record local invocation boundaries for opt-in measurement (manifest registers PreInvocation; paired timings also need PostInvocation)."),
}

RETIRED_SETTINGS = {
    "binding_gc_max_age_days": "Remove this retired key. Bindings and receipts persist for late receivers."
}

ERRORS = {
    "ANCHOR_OWNER_MISMATCH": "The stored task belongs to another workspace or task.",
    "DRAFT_NOT_ABANDONABLE": "Only a pre-dispatch draft can be safely abandoned.",
    "INVALID_SECTIONS": "Supply five nonempty numbered sections in order.",
    "NO_PENDING_DRAFT": "There is no matching pending draft.",
    "OPERATION_MISMATCH": "The operation identity does not match the request.",
    "AUTH_REQUIRED": "The local service requires authentication.",
    "AUTOMATION_DISABLED": "Local policy disables this automatic action.",
    "BASE_REVISION_REQUIRED": "Supply a valid nonnegative base revision.",
    "BINDING_CONFLICT": "A different operation already owns this target binding.",
    "BINDING_MISSING": "The expected target binding is missing.",
    "CLAIM_REQUIRED": "Explicit ownership confirmation is required for this legacy note.",
    "CONTINUATION_INPUT_REQUIRED": "Resupply the original current instruction to resume this prepared continuation.",
    "CREATE_UNKNOWN": "The host may have created a target. Reconcile the operation before dispatching again.",
    "DRAFT_NOT_FOUND": "The specified draft is absent from this workspace.",
    "EXPECTED_REVISION_REQUIRED": "Supply the revision of the task you edited.",
    "FORBIDDEN": "The service denied this operation.",
    "HTTP_ERROR": "The local service returned an error.",
    "INVALID_ADDRESS": "Invalid local service address.",
    "INVALID_ARGUMENT": "One or more request arguments are invalid.",
    "INVALID_INPUT": "The supplied input is invalid.",
    "INVALID_INPUT_OR_RECORD": "The request or a stored operation record is invalid.",
    "INVALID_MODEL": "The selected model is invalid or the host rejected it.",
    "INVALID_PROJECT": "The supplied project identifier is invalid.",
    "INVALID_PROMPT": "Supply a valid current task instruction.",
    "INVALID_RESPONSE": "The service returned an invalid or oversized reply.",
    "INVALID_WORKSPACE": "The workspace cannot be recorded safely.",
    "NON_LOOPBACK_REFUSED": "The conversation service must use loopback.",
    "NOT_CONFIGURED": "Local conversation service address is missing.",
    "NOT_FOUND": "The requested conversation was not found.",
    "NO_LEGACY_ANCHOR": "No eligible legacy note was found.",
    "NO_PENDING_CREATE": "There is no matching pending creation to recover.",
    "NO_RELAY": "There is no matching outgoing relay.",
    "OPERATION_KEY_CONFLICT": "The supplied operation key already names another request.",
    "PENDING_CREATE": "Reconcile the earlier creation before requesting another target.",
    "PENDING_DRAFT": "A previous draft requires recovery or abandonment.",
    "PENDING_REFRESH": "A previous refresh requires recovery.",
    "PRIVATE_STORE_UNAVAILABLE": "Private storage is unavailable. Check its ownership and permissions.",
    "PROJECT_MISMATCH": "The request does not match the source conversation's project.",
    "PROJECT_REQUIRED": "The host did not confirm a project for the source.",
    "PROMPT_TOO_LONG": "Shorten the continuation instruction to fit the configured total prompt budget.",
    "REDIRECT_REFUSED": "Local RPC redirects are disabled.",
    "REFERENCE_PROTECTED": "The record is referenced or its ownership cannot be safely established.",
    "REVISION_CONFLICT": "The task head advanced. Read the current revision before merging.",
    "SANDBOX_BLOCKED": "Permission denied accessing the private anchor store or local loopback service. Retry outside the sandbox or check directory permissions.",
    "SERVICE_OFFLINE": "The local service is not listening at its configured address.",
    "SNAPSHOT_NOT_FOUND": "The specified snapshot was not found.",
    "SOURCE_ID_REQUIRED": "A source conversation is required for dispatch.",
    "STALE_METADATA": "Conversation metadata changed before the update.",
    "STORE_BUSY": "The private store is busy. Retry the operation.",
    "STORE_UNAVAILABLE": "The private store is unavailable.",
    "TARGET_ARCHIVED": "The target conversation is archived.",
    "TARGET_BINDING_MISMATCH": "The receiving conversation does not match this binding.",
    "TARGET_DELETED": "The target conversation no longer exists.",
    "TARGET_EXISTS": "The destination already contains a different task revision.",
    "TARGET_MISMATCH": "The target identity does not match the recorded operation.",
    "TRANSPORT_UNKNOWN": "The service reply was not received.",
    "UNRECOGNIZED_ROOT": "The directory is not a recognized private store.",
    "UNSAFE_ROOT_OWNER_OR_WRITERS": "The storage owner or writable permission bits are unsafe.",
    "UNSUPPORTED_PLATFORM": "Private storage requires POSIX directory descriptors, no-follow opens and flock, or Windows msvcrt file locking.",
    "WORKSPACE_MISMATCH": "This reference belongs to another workspace.",
    "WORKSPACE_REQUIRED": "A workspace is required for this operation.",
    "WORKSPACE_UNCONFIRMED": "The source workspace could not be verified.",
}


def platform_error():
    return {
        "ok": False,
        "error_code": "UNSUPPORTED_PLATFORM",
        "hint": ERRORS["UNSUPPORTED_PLATFORM"],
    }
