"""Claim context: short, source-grounded metadata stored next to a verbatim quote.

A claim is a verbatim sentence and is often unreadable alone (no subject, act or country). The extraction
model MAY also return a ``context`` object with four optional fields. Each field must itself be a short
verbatim span of the same source excerpt, so context is grounded like a quote. It is metadata, never
evidence: it never decides whether a claim is accepted and the report never validates names against it.

This module owns the field rules, the (de)serialisation and the column probe. Nothing here issues DDL:
``hive_claims.claim_context`` is created by src/behive/migrations/20261130_claim_context.sql, applied by hand.
"""
from __future__ import annotations

import json
import logging
import re

log = logging.getLogger(__name__)

CONTEXT_KEYS = ("subject", "document", "jurisdiction", "period")
MIN_FIELD_CHARS = 2
MAX_FIELD_CHARS = 120
MIGRATION_FILE = "src/behive/migrations/20261130_claim_context.sql"

_TLDS = ("com|org|net|pl|eu|uk|de|fr|it|es|nl|se|no|dk|fi|cz|sk|ua|ru|cn|jp|kr|us|ca|au|ch|at|be|io|gov|edu|"
         "info|biz|co|int|pt|gr|ro|bg|hu|lt|lv|ee|ie|tr|il|br|mx|ai|app|dev|tech|news|online|site")
_URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:[a-z0-9-]+\.)+(?:" + _TLDS + r")\b)", re.I)
_COLUMN_SQL = ("SELECT 1 FROM pg_catalog.pg_attribute WHERE attrelid = to_regclass('hive_claims') "
               "AND attname = 'claim_context' AND NOT attisdropped")
_LABELS = {
    "pl": {"subject": "podmiot", "document": "dokument", "jurisdiction": "jurysdykcja", "period": "okres"},
    "en": {"subject": "subject", "document": "document", "jurisdiction": "jurisdiction", "period": "period"},
}


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ---- validation (extraction) ---------------------------------------------------------------------------

def _grounded_field(value, source: str, folded_source: str, claim_key: str) -> str | None:
    """Return the accepted text of one field, or None when it fails any rule."""
    if not isinstance(value, str) or "".join(value.splitlines()) != value:
        return None  # not a string, or it contains a line break
    text = _normalized(value)
    if not MIN_FIELD_CHARS <= len(text) <= MAX_FIELD_CHARS or _URL.search(text):
        return None
    folded = text.casefold()
    if folded == claim_key:
        return None
    start = folded_source.find(folded)
    if start < 0:
        return None
    # Store the source's own spelling when the casefolded offsets line up with the source.
    if len(folded_source) == len(source):
        span = source[start:start + len(folded)]
        if span.casefold() == folded:
            return span
    return text


def validate_context(raw, source: str, claim: str) -> tuple[dict | None, int, int]:
    """Validate a model ``context`` object against the source excerpt.

    Returns (context or None, fields accepted, fields dropped). Every known field is judged on its own;
    unknown keys are ignored without being counted and a non-dict ``raw`` yields (None, 0, 0). Never raises.
    """
    if not isinstance(raw, dict):
        return None, 0, 0
    source = _normalized(source) if isinstance(source, str) else ""
    folded_source = source.casefold()
    claim_key = _normalized(claim).casefold() if isinstance(claim, str) else ""
    context: dict[str, str] = {}
    dropped = 0
    for key in CONTEXT_KEYS:
        if key not in raw:
            continue
        text = _grounded_field(raw[key], source, folded_source, claim_key)
        if text is None:
            dropped += 1
        else:
            context[key] = text
    return (context or None), len(context), dropped


# ---- serialisation (persistence and report) ------------------------------------------------------------

def parse(value) -> dict | None:
    """Read a stored value (jsonb dict or JSON text) defensively: known keys, short non-empty strings only."""
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    result = {}
    for key in CONTEXT_KEYS:
        item = value.get(key)
        if isinstance(item, str) and MIN_FIELD_CHARS <= len(item.strip()) <= MAX_FIELD_CHARS:
            result[key] = item.strip()
    return result or None


def serialize(context) -> str | None:
    """JSON text for the jsonb column; None when there is nothing valid to store."""
    cleaned = parse(context)
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else None


def format_context(context, polish: bool = False) -> str:
    """Human-readable single-line form for report listings, e.g. 'subject: X; period: Y'."""
    cleaned = parse(context)
    if not cleaned:
        return ""
    labels = _LABELS["pl" if polish else "en"]
    return "; ".join(f"{labels[key]}: {cleaned[key]}" for key in CONTEXT_KEYS if key in cleaned)


# ---- column probe (no DDL, ever) -----------------------------------------------------------------------

def has_column(cur) -> bool:
    """Does hive_claims (as resolved by the caller's search_path) have the claim_context column?"""
    cur.execute(_COLUMN_SQL)
    return cur.fetchone() is not None


_writer_column: bool | None = None
_warned = False


def reset_column_cache() -> None:
    """Forget the cached probe and the one-time warning (tests and long-lived processes after a migration)."""
    global _writer_column, _warned
    _writer_column = None
    _warned = False


def writer_column_available(cur) -> bool:
    """Probe once per process for the writer; warn once, naming the migration, when the column is absent."""
    global _writer_column, _warned
    if _writer_column is None:
        _writer_column = has_column(cur)
    if not _writer_column and not _warned:
        _warned = True
        log.warning("hive_claims.claim_context is missing: claim context is not stored. "
                    "Apply %s (not applied automatically).", MIGRATION_FILE)
    return _writer_column
