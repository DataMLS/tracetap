"""Best-effort secret scrubbing. Not a guarantee: review data before sharing it."""

from __future__ import annotations

import re

_R = "[REDACTED]"

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), _R),
    (re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{20,}"), _R),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), _R),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"), _R),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"), _R),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), _R),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), _R),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), _R),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}"), _R),
    (re.compile(r"\b(?:rk|sk|pk)_(?:live|test)_[A-Za-z0-9]{20,}"), _R),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), _R),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-~+/]{20,}=*"), r"\1" + _R),
    (re.compile(r"(?i)(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1" + _R + r"\2"),  # user:pass@host
    (
        re.compile(
            r"(?i)\b((?:api[_-]?key|secret[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token|password|passwd)"
            r"[\"']?\s*[:=]\s*[\"']?)([^\s\"'&,;]{8,})"
        ),
        r"\1" + _R,
    ),
]


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for pat, repl in _PATTERNS:
        text = pat.sub(repl, text)
    return text
