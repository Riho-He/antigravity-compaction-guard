"""Bounded, loopback-only JSON transport for the local ConversationService."""

import errno
import http.client
import ipaddress
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from registry import ERRORS

MAX_RESPONSE = 256 * 1024
METHODS = {
    "GetConversation",
    "CreateConversation",
    "ListConversations",
    "UpdateConversation",
}


class ConversationServiceError(Exception):
    def __init__(self, code, message=None, http_status=0):
        # A peer's error body may contain input or credentials. Publish only our own vocabulary.
        self.code = code
        self.message = ERRORS.get(
            code, "Local conversation service operation failed."
        )
        self.http_status = http_status
        super().__init__(self.message)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise ConversationServiceError("REDIRECT_REFUSED", http_status=code)


def _validate_loopback_address(raw_addr):
    addr = (raw_addr or "").strip()
    if not addr:
        raise ConversationServiceError("NOT_CONFIGURED")
    try:
        u = urllib.parse.urlsplit(addr if "://" in addr else "http://" + addr)
        if (
            not u.hostname
            or u.scheme not in ("http", "https")
            or u.username is not None
            or u.password is not None
            or u.path not in ("", "/")
            or u.query
            or u.fragment
        ):
            raise ValueError()
        port = u.port
        host = u.hostname.lower()
        if host == "localhost":
            host = "127.0.0.1"
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise ConversationServiceError("NON_LOOPBACK_REFUSED")
        if not ip.is_loopback or "%" in host:
            raise ConversationServiceError("NON_LOOPBACK_REFUSED")
        netloc = f"[{ip}]" if ip.version == 6 else str(ip)
        return f"{u.scheme}://{netloc}" + (f":{port}" if port is not None else "")
    except (TypeError, ValueError):
        raise ConversationServiceError("INVALID_ADDRESS") from None


def _error_code(error):
    status = error.code
    if 300 <= status < 400:
        return "REDIRECT_REFUSED"
    if status != 400:
        return {
            401: "AUTH_REQUIRED",
            403: "FORBIDDEN",
            404: "NOT_FOUND",
            412: "STALE_METADATA",
        }.get(status, "HTTP_ERROR")
    try:
        obj = json.loads(error.read(4097))
        detail = obj.get("error", obj)
        if isinstance(detail, dict):
            code = str(detail.get("reason") or detail.get("code") or "").upper()
            message = str(detail.get("message", ""))
        else:
            code, message = "", str(detail)
        if code in (
            "INVALID_MODEL",
            "MODEL_NOT_FOUND",
            "UNSUPPORTED_MODEL",
        ) or re.match(
            r"^(invalid|unknown|unsupported) model(?: id)?(?:\s*:|$)", message, re.I
        ):
            return "INVALID_MODEL"
    except (OSError, TypeError, ValueError, RecursionError, AttributeError):
        pass
    return "HTTP_ERROR"


def call_conversation_service(
    method, body, *, ls_address=None, csrf_token=None, timeout_sec=6.0, if_match=None
):
    if method not in METHODS:
        raise ValueError("Unknown RPC method")
    address = _validate_loopback_address(
        ls_address if ls_address is not None else os.getenv("ANTIGRAVITY_LS_ADDRESS")
    )
    credential = (
        csrf_token if csrf_token is not None else os.getenv("ANTIGRAVITY_CSRF_TOKEN")
    )
    if not credential or any(ord(c) < 32 or ord(c) > 126 for c in credential):
        raise ConversationServiceError("AUTH_REQUIRED")
    auth_header = "x-antigravity-csrf-token"
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
    if if_match:
        if len(if_match) > 256 or any(ord(c) < 32 or ord(c) > 126 for c in if_match):
            raise ConversationServiceError("STALE_METADATA")
        headers["If-Match"] = if_match
    req = urllib.request.Request(
        address + "/product.v1.ConversationService/" + method,
        data=json.dumps(body, ensure_ascii=False, allow_nan=False).encode(),
        headers=headers,
        method="POST",
    )
    req.add_unredirected_header(auth_header, credential)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            if 300 <= getattr(resp, "status", 200) < 400:
                raise ConversationServiceError("REDIRECT_REFUSED")
            data = resp.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise ConversationServiceError("INVALID_RESPONSE")
            parsed = json.loads(data) if data.strip() else {}
            if not isinstance(parsed, dict):
                raise ConversationServiceError("INVALID_RESPONSE")
            if method == "GetConversation" and isinstance(
                parsed.get("conversation"), dict
            ):
                etag = getattr(resp, "headers", {}).get("ETag")
                if etag:
                    parsed["conversation"]["etag"] = etag
            return parsed
    except urllib.error.HTTPError as error:
        try:
            raise ConversationServiceError(
                _error_code(error), http_status=error.code
            ) from None
        finally:
            error.close()
    except (ValueError, UnicodeError, RecursionError):
        raise ConversationServiceError("INVALID_RESPONSE") from None
    except http.client.HTTPException:
        raise ConversationServiceError("TRANSPORT_UNKNOWN") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as error:
        cause = getattr(error, "reason", error)
        code = {
            errno.ECONNREFUSED: "SERVICE_OFFLINE",
            errno.EACCES: "SANDBOX_BLOCKED",
            errno.EPERM: "SANDBOX_BLOCKED",
        }.get(getattr(cause, "errno", None), "TRANSPORT_UNKNOWN")
        raise ConversationServiceError(code) from None
