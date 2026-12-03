"""Secret redaction and untrusted-evidence prompt boundaries."""

from __future__ import annotations

import re
from typing import Any

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("bearer_token", re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{20,}")),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY)\s*[=:]\s*['\"]?)([^\s'\",;]{12,})"
        ),
    ),
)


def redact_text(text: str) -> str:
    """Redact common credential shapes before text enters prompts, logs, or memory."""
    if not text:
        return text
    redacted = text
    for name, pattern in _SECRET_PATTERNS:
        if name in {"bearer_token", "kv_secret"}:
            redacted = pattern.sub(rf"\1[REDACTED:{name}]", redacted)
        else:
            redacted = pattern.sub(f"[REDACTED:{name}]", redacted)
    return redacted


def redact_value(value: Any) -> Any:
    """Recursively redact strings inside JSON-like structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value


def wrap_untrusted_evidence(tag: str, body: str, *, attrs: dict[str, str] | None = None) -> str:
    """Wrap untrusted retrieved memory or tool output in an escaped XML data fence."""
    safe_tag = re.sub(r"[^a-zA-Z0-9_:-]", "_", tag)
    escaped = redact_text(body).replace(f"</{safe_tag}>", f"&lt;/{safe_tag}&gt;")
    attr_str = ""
    if attrs:
        attr_str = " " + " ".join(
            f'{re.sub(r"[^a-zA-Z0-9_:-]", "_", k)}="{redact_text(str(v)).replace(chr(34), "&quot;")}"'
            for k, v in attrs.items()
        )
    return f"<{safe_tag}{attr_str}>\n{escaped}\n</{safe_tag}>"
