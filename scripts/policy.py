"""Read and normalize the local policy. Loading a policy never writes to storage."""

import errno
import json
import math
import os
import re
import stat

from registry import RETIRED_SETTINGS, SETTINGS, platform_error

VERSION = "1.6.0"
# This number describes the on-disk scanner state, independently of the plugin version.
STATE_SCHEMA_VERSION = 4
REASON_CLIFF = "CONTEXT_CLIFF"
REASON_WATERMARK = "CONTEXT_WATERMARK"
REASON_CHECKPOINTS = "CHECKPOINTS_HIGH"
REASON_IDLE_TTL = "IDLE_TTL"
REASON_MODEL_SWITCH = "MODEL_SWITCH"
REASON_RELAY_REFRESH = "RELAY_REFRESH"

DEFAULT_POLICY = {key: setting.default for key, setting in SETTINGS.items()}
_MODEL_KEYS = frozenset(key for key, setting in SETTINGS.items() if setting.profile)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+ -]{0,127}\Z")
_MAX_POLICY_BYTES = 16384


def platform_diagnostic():
    if os.name == "posix":
        if (
            not hasattr(os, "O_NOFOLLOW")
            or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd
        ):
            return platform_error()
        try:
            from fcntl import flock
        except ImportError:
            return platform_error()
        return None if callable(flock) else platform_error()
    if os.name == "nt":
        try:
            from msvcrt import locking
        except ImportError:
            return platform_error()
        return None if callable(locking) else platform_error()
    return platform_error()


def default_anchor_root():
    path = os.environ.get("COMPACTION_GUARD_ANCHOR_ROOT") or "~/.antigravity-anchors"
    return os.path.abspath(os.path.expanduser(path))


def _valid_number(value, reference):
    if isinstance(reference, int):
        return type(value) is int and 0 < value < 2**53
    return type(value) in (int, float) and 0 < value < 2**53 and math.isfinite(value)


def _profile(raw):
    return {k: v for k, v in raw.items() if k in _MODEL_KEYS and _valid_number(v, 0)}


def _profiles(raw):
    """Reject ill-typed overrides before applying any of the user's configuration."""
    def scoped(raw_profile, hosts_allowed):
        if not isinstance(raw_profile, dict):
            raise ValueError
        children = {"tiers", "hosts"} if hosts_allowed else {"tiers"}
        values = {k: v for k, v in raw_profile.items() if k not in children}
        if _profile(values) != values:
            raise ValueError
        result = values.copy()
        if "tiers" in raw_profile:
            tiers = checked_mapping(raw_profile["tiers"])
            if any(not isinstance(v, dict) or _profile(v) != v for v in tiers.values()):
                raise ValueError
            result["tiers"] = tiers
        if "hosts" in raw_profile:
            result["hosts"] = {
                name: scoped(host, False) for name, host in checked_mapping(raw_profile["hosts"]).items()
            }
        return result

    def checked_mapping(obj):
        if not isinstance(obj, dict) or any(not _NAME.fullmatch(key) for key in obj):
            raise ValueError
        return obj

    return {key: scoped(v, True) for key, v in checked_mapping(raw).items()}


def effective_policy(pol, model_name="", reasoning_tier="", host_version=""):
    effective = pol.copy()
    overrides = pol.get("model_overrides", {}).get(str(model_name or ""), {})
    host = overrides.get("hosts", {}).get(str(host_version or ""), {})
    for profile in (overrides, host):
        effective.update(_profile(profile))
        effective.update(_profile(profile.get("tiers", {}).get(str(reasoning_tier or ""), {})))
    effective["t_cliff"] = max(effective["t_cliff"], effective["t_max"])
    return effective


class PolicyFileError(ValueError):
    """A safe message about a failed read, with no excerpts from the policy."""


def _unique_fields(items):
    result = {}
    for key, value in items:
        if key in result:
            raise PolicyFileError("Duplicate JSON object key.")
        result[key] = value
    return result


def _read_file(path):
    # The store helper pins each ancestor and handles the macOS /tmp and /var aliases.
    # Local import lets private_store ask for the configured root without an import cycle.
    from private_store import directory_fd

    directory, name = os.path.split(os.path.abspath(path))
    if os.name == "nt":
        from private_store import _windows_is_reparse_or_link

        with directory_fd(directory) as parent:
            full = os.path.join(parent, name)
            lst = os.lstat(full)
            if _windows_is_reparse_or_link(full, lst):
                raise PolicyFileError("Policy file is a symbolic link.")
            if not stat.S_ISREG(lst.st_mode):
                raise PolicyFileError("Expected a regular file.")
            fd = os.open(full, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise PolicyFileError("Expected a regular file.")
                if not os.path.samestat(lst, st):
                    raise PolicyFileError("Policy file changed during read.")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    data = stream.read(_MAX_POLICY_BYTES + 1)
            finally:
                os.close(fd)
    else:
        with directory_fd(directory) as parent:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise PolicyFileError("Expected a regular file.")
                if st.st_uid != os.getuid() or st.st_mode & 0o022:
                    raise PolicyFileError("File ownership or writable permission bits are unsafe.")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    data = stream.read(_MAX_POLICY_BYTES + 1)
            finally:
                os.close(fd)
    if len(data) > _MAX_POLICY_BYTES:
        raise PolicyFileError("Policy file exceeds 16 KiB.")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except json.JSONDecodeError as exc:
        raise PolicyFileError(f"Invalid JSON at line {exc.lineno}, column {exc.colno}.") from None
    except UnicodeDecodeError:
        raise PolicyFileError("Policy must use UTF-8.") from None
    if not isinstance(raw, dict):
        raise PolicyFileError("Expected a JSON object.")
    return raw


def _normalize(key, value, setting):
    if key == "model_overrides":
        return _profiles(value)
    default = setting.default
    if type(default) is bool and type(value) is bool:
        return value
    if type(default) in (int, float) and _valid_number(value, default):
        return min(value, setting.cap) if setting.cap is not None else value
    if type(default) is str and type(value) is str and _NAME.fullmatch(value):
        return value
    raise ValueError


def load_policy():
    pol = dict(
        DEFAULT_POLICY,
        model_overrides={},
        safe_mode=False,
        store_access_denied=False,
        policy_issues=[],
        policy_diagnostics=[],
    )
    path = os.environ.get("COMPACTION_GUARD_POLICY_FILE") or os.path.join(default_anchor_root(), "policy.json")

    def diagnose(code, message, hint, *, disable=False):
        pol["policy_diagnostics"].append({"code": code, "message": message, "hint": hint})
        if code not in pol["policy_issues"]:
            pol["policy_issues"].append(code)
        if disable:
            pol["safe_mode"] = True

    unsupported = platform_diagnostic()
    if unsupported:
        diagnose("unreadable_policy", unsupported["hint"], "Use a supported POSIX or Windows storage backend.", disable=True)
        pol["auto_relay"] = pol["auto_continue"] = False
        return pol
    try:
        raw = _read_file(path)
    except FileNotFoundError:
        # A missing default file represents a first run. An explicit override names a required file.
        if not os.environ.get("COMPACTION_GUARD_POLICY_FILE"):
            return pol
        raw = {}
        diagnose("unreadable_policy", "Configured policy file is missing.",
                 "Restore the configured file or remove the policy file override.", disable=True)
    except (OSError, ValueError, RecursionError) as exc:
        from private_store import is_permission_denied

        raw = {}
        if is_permission_denied(exc):
            pol["store_access_denied"] = True
            code_name = errno.errorcode.get(exc.errno, "EPERM")
            diagnose(
                "store_permission_denied",
                f"Permission denied accessing private store ({code_name}).",
                "Sandbox or directory permissions blocked access to the private anchor store. Retry outside the sandbox or check directory permissions.",
                disable=True,
            )
        else:
            if isinstance(exc, PolicyFileError):
                reason = str(exc)
            elif isinstance(exc, OSError) and exc.errno == errno.ELOOP:
                reason = "Policy file is a symbolic link."
            elif isinstance(exc, OSError):
                reason = "Policy read failed (" + errno.errorcode.get(exc.errno, "IO") + ")."
            else:
                reason = "Policy could not be decoded within the supported limits."
            diagnose("unreadable_policy", reason,
                     "Restore valid UTF-8 policy.json as a regular file owned by you with mode 0600.", disable=True)

    for key, value in raw.items():
        if key in RETIRED_SETTINGS:
            diagnose("retired_setting", "A retired setting is ignored.", RETIRED_SETTINGS[key])
            continue
        if key not in SETTINGS:
            diagnose("unknown_setting", "Unrecognized policy key.",
                     "Compare the keys with the policy reference and correct the spelling.", disable=True)
            continue
        try:
            normalized = _normalize(key, value, SETTINGS[key])
        except (ValueError, TypeError):
            diagnose(key, "Invalid setting: " + key + ".",
                     "Use the type and allowed values in the policy reference.", disable=True)
            continue
        pol[key] = normalized
        if SETTINGS[key].cap is not None and value != normalized:
            diagnose(key, key + " exceeds its hard cap.", "Lower this setting to " + str(normalized) + ".")
    if pol["t_cliff"] < pol["t_max"]:
        pol["t_cliff"] = pol["t_max"]
        diagnose("t_cliff", "Escalation threshold is below the first threshold.", "Set t_cliff >= t_max.")
    if pol["safe_mode"]:
        pol["auto_relay"] = pol["auto_continue"] = False
    pol["policy_issues"].sort()
    return pol
