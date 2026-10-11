#!/usr/bin/env python3
"""PHI/PII-safe output guard shared by the healthcare / life-sciences skills.

These skills run against orgs that hold protected health information. The rule
is enforced in code, not in the prompt: scripts aggregate, and nothing that
identifies a patient ever reaches the report (and therefore never reaches the
model reading it).

  - `pseudonym(record_id)`  stable, salted, non-reversible token for a record id,
    so a row can be referenced ("P-3f9a1c") and looked up in the org by an
    authorized human, without printing a name or the raw Id.
  - `redact(text)`          scrubs free text (emails, phones, SSN/MRN-like
    numbers, dates, URLs, capitalized name pairs). Use only when free text is
    genuinely needed for classification; prefer not selecting it at all.
  - `assert_safe_fields(fields)` refuses to run a SOQL select list that contains
    a known-PHI field (Name, BirthDate, MRN, ...). Call it on every select list.
  - `small_cell(n)`         suppresses counts below a threshold (default 5) so an
    aggregate can't single out an individual ("<5").

Salt comes from PHI_GUARD_SALT (set it in the scheduler env so tokens are stable
across runs); a per-run random salt is used otherwise.

Standard library only. Copied verbatim into each healthcare skill's scripts/ —
edit the canonical copy in .shared/ and re-copy.
"""

import hashlib
import os
import re
import secrets

_SALT = os.environ.get("PHI_GUARD_SALT") or secrets.token_hex(16)

# Field-name fragments that must never appear in a select list for these skills.
# Matched case-insensitively against the last path segment (Account.Name -> Name).
PHI_FIELDS = {
    "name", "firstname", "lastname", "middlename", "suffix", "salutation",
    "personname", "personbirthdate", "birthdate", "dateofbirth", "dob",
    "email", "personemail", "phone", "mobilephone", "homephone", "personmobilephone",
    "personhomephone", "otherphone", "fax",
    "street", "mailingstreet", "billingstreet", "shippingstreet", "otherstreet",
    "personmailingstreet", "mailingpostalcode", "personmailingpostalcode",
    "ssn", "socialsecuritynumber", "medicalrecordnumber", "mrn", "patientidentifier",
    "description", "comments", "subject", "body", "textbody", "htmlbody",
}
# Substrings that also mark a custom field as PHI (e.g. Patient_DOB__c, MRN__c).
PHI_SUBSTRINGS = ("ssn", "mrn", "birth", "dob", "diagnos", "medicalrecord", "patientname")

# Fields explicitly allowed even though they match the rules above. Health Cloud
# record-type / picklist names are not PHI.
ALLOW = {"recordtype.name", "recordtype.developername", "owner.name", "createdby.name",
         "campaign.name", "carepreceptor.name", "queue.name", "profile.name"}


class PHIFieldError(ValueError):
    pass


def assert_safe_fields(fields, extra_allow=()):
    """Raise PHIFieldError if any field in `fields` looks like PHI."""
    allow = ALLOW | {a.lower() for a in extra_allow}
    bad = []
    for f in fields:
        full = f.strip().lower()
        if not full or full in allow:
            continue
        leaf = full.split(".")[-1]
        base = leaf[:-3] if leaf.endswith("__c") else leaf
        if base in PHI_FIELDS or any(s in base for s in PHI_SUBSTRINGS):
            bad.append(f)
    if bad:
        raise PHIFieldError(
            "Refusing to select PHI field(s): " + ", ".join(bad)
            + ". Aggregate instead, or add to extra_allow only if the field is "
              "provably not patient-identifying.")
    return fields


def pseudonym(record_id, prefix="P"):
    """Stable salted token for a record id. Not reversible without the org."""
    if not record_id:
        return f"{prefix}-??????"
    h = hashlib.sha256((_SALT + str(record_id)).encode()).hexdigest()[:6]
    return f"{prefix}-{h}"


_PATTERNS = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
    (re.compile(r"https?://\S+"), "[URL]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[SSN]"),
    (re.compile(r"(\+?\d[\d\s().-]{7,}\d)"), "[PHONE]"),
    (re.compile(r"\b\d{1,4}[/-]\d{1,2}[/-]\d{2,4}\b"), "[DATE]"),
    (re.compile(r"\b(?:MRN|mrn|Patient\s*ID|DOB)\s*[:#]?\s*\S+"), "[ID]"),
    (re.compile(r"\b\d{6,}\b"), "[NUM]"),
    # Two+ consecutive Capitalized words (likely a person's name). Over-redacts
    # product names too; that's the safe direction.
    (re.compile(r"\b(?:Mr|Mrs|Ms|Dr)\.?\s+[A-Z][a-z]+"), "[NAME]"),
    (re.compile(r"\b[A-Z][a-z]+\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\b"), "[NAME]"),
]


def redact(text, limit=None):
    """Best-effort scrub of free text. Not a substitute for not selecting it."""
    s = " ".join((text or "").split())
    for rx, rep in _PATTERNS:
        s = rx.sub(rep, s)
    if limit and len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def small_cell(n, threshold=None):
    """Suppress small counts so an aggregate can't single out a patient."""
    t = threshold if threshold is not None else int(os.environ.get("PHI_GUARD_MIN_CELL", "5"))
    return f"<{t}" if 0 < n < t else str(n)


PHI_BANNER = ("> PHI-safe report: patient records appear only as salted pseudonyms "
              "(P-xxxxxx); counts below the minimum cell size are suppressed. "
              "Look records up in the org to see identifying details.")
