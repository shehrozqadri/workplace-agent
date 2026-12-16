"""Sanitisation helpers. Defence-in-depth only: the hard controls live in tools.py
(allowlist, approval bound to a payload hash, idempotency, audit)."""
import hashlib
import html
import json
import re
import unicodedata

from bs4 import BeautifulSoup, Comment

_DROP_TAGS = ["script", "style", "head", "title", "template", "noscript",
              "iframe", "object", "embed", "svg", "meta", "link"]
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|max-height\s*:\s*0"
    r"|opacity\s*:\s*0(?:\.0+)?\b|color\s*:\s*(?:#fff(?:fff)?|white)\b", re.I)
_FIELD = re.compile(r"^[a-z_]{1,32}$")

_SECRETS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_SECRET]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "[REDACTED_SECRET]"),
]
_KV_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token)\s*[:=]\s*\S+")
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE = re.compile(r"(?<!\d)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\d)")


def _luhn_ok(digits: str) -> bool:
    total, double = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if double:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        double = not double
    return total % 10 == 0


def _redact_card(m: re.Match) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    return "[REDACTED_CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)


def scrub_secrets_and_pii(text: str) -> str:
    """Best-effort redaction. Extend the patterns for your jurisdiction; this is not a DLP product."""
    for pattern, repl in _SECRETS:
        text = pattern.sub(repl, text)
    text = _KV_SECRET.sub(r"\1=[REDACTED]", text)
    text = _CARD.sub(_redact_card, text)
    text = _SSN.sub("[REDACTED_SSN]", text)
    return _PHONE.sub("[REDACTED_PHONE]", text)


def strip_invisible(text: str) -> str:
    """NFKC-normalise and drop format/control/private-use characters (zero-width, bidi, tag chars)."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(c for c in text
                   if c in "\n\t " or unicodedata.category(c) not in {"Cf", "Cc", "Co", "Cs", "Cn"})


def html_to_text(raw: str) -> str:
    soup = BeautifulSoup(raw or "", "html.parser")
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for tag in soup(_DROP_TAGS):
        tag.decompose()
    for tag in soup.find_all(True):
        if getattr(tag, "decomposed", False):
            continue
        style = tag.get("style") or ""
        if tag.has_attr("hidden") or tag.get("aria-hidden") == "true" or _HIDDEN_STYLE.search(style):
            tag.decompose()
    return soup.get_text(separator=" ")


def wrap_untrusted(value: str, *, field: str, max_chars: int = 2500) -> str:
    """Return third-party text as inert data: stripped, scrubbed, truncated, entity-escaped,
    and enclosed in a tag the system prompt declares non-executable."""
    if not _FIELD.match(field):
        raise ValueError("bad field name")
    text = strip_invisible(html_to_text(value or ""))
    text = " ".join(scrub_secrets_and_pii(text).split())[:max_chars]
    return f"<untrusted_{field}>{html.escape(text, quote=False)}</untrusted_{field}>"


def reject_control_chars(value: str, *, allow_newlines: bool = False) -> str:
    for c in value:
        if c == "\n" and allow_newlines:
            continue
        if unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"}:
            raise ValueError("control or line-separator characters are not allowed")
    return value


def sha256_json(obj) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
