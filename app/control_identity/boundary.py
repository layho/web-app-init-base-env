"""Web response boundary for the isolated W02 app.

CSP always names script-src. HSTS is added only for HTTPS. Credential-shaped
strings are scrubbed before they leave the process. Issued lease_token and
session_id values are returned unchanged so the caller can present them again.
"""

from __future__ import annotations

import json
import re

CSP = "default-src 'none'; script-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'"
HSTS = "max-age=31536000"

_SECRET = re.compile(
    r"github_pat_[A-Za-z0-9_]+"
    r"|ghp_[A-Za-z0-9]+"
    r"|gho_[A-Za-z0-9]+"
    r"|AKIA[0-9A-Z]{16}"
    r"|sk-[A-Za-z0-9]{8,}"
    r"|Bearer\s+[A-Za-z0-9._\-+/=]+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|APP_[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD)[A-Z0-9_]*=\S+",
    re.IGNORECASE | re.DOTALL,
)


def redact(value: str) -> str:
    return _SECRET.sub("[redacted]", value)


# Server-issued values the caller must present again. Scrubbing them makes
# the next request fail the lease or session check.
PRESERVED_RESPONSE_FIELDS = frozenset({"lease_token", "session_id"})


def scrub_value(value):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in PRESERVED_RESPONSE_FIELDS and (item is None or isinstance(item, str)):
                cleaned[key] = item
            else:
                cleaned[key] = scrub_value(item)
        return cleaned
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    if isinstance(value, str):
        return redact(value)
    return value


def scrub_response(text: str) -> str:
    """Scrub credential-shaped text without rewriting echoed protocol secrets."""

    try:
        document = json.loads(text)
    except (json.JSONDecodeError, UnicodeError):
        return redact(text)
    if not isinstance(document, (dict, list)):
        return redact(text)
    return json.dumps(scrub_value(document), ensure_ascii=False, separators=(",", ":"))


def response_acceptable(csp: str, body: str, *, https: bool, hsts: str) -> bool:
    if "script-src" not in (csp or ""):
        return False
    lowered = body or ""
    if "github_pat_" in lowered or "BEGIN PRIVATE KEY" in lowered or "ghp_" in lowered:
        return False
    if https:
        return "max-age" in (hsts or "")
    return not hsts
