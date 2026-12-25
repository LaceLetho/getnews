"""Tracked SEC form catalogs for domestic and FPI issuers."""

from __future__ import annotations

from typing import FrozenSet

DOMESTIC_REPORT_FORMS: FrozenSet[str] = frozenset(
    {"8-K", "8-K/A", "10-Q", "10-Q/A", "10-K", "10-K/A"}
)
FPI_REPORT_FORMS: FrozenSet[str] = frozenset({"6-K", "6-K/A", "20-F", "20-F/A"})
INSIDER_FORMS: FrozenSet[str] = frozenset({"4", "4/A", "144", "144/A"})

PERIODIC_FAMILY_LIMITS = {
    "domestic": (("10-K", 2), ("10-Q", 4)),
    "fpi": (("20-F", 2),),
}
WINDOWED_FORMS = {
    "domestic": frozenset({"8-K", "8-K/A", "4", "4/A", "144", "144/A"}),
    "fpi": frozenset({"6-K", "6-K/A", "4", "4/A", "144", "144/A"}),
}


def normalize_filer_kind(filer_kind: str) -> str:
    """Return `fpi` only when the issuer is explicitly marked as such."""
    return "fpi" if str(filer_kind or "").strip().lower() == "fpi" else "domestic"


def tracked_forms_for(filer_kind: str) -> FrozenSet[str]:
    """Return the form types the poller should persist for one issuer."""
    kind = normalize_filer_kind(filer_kind)
    report_forms = FPI_REPORT_FORMS if kind == "fpi" else DOMESTIC_REPORT_FORMS
    return report_forms | INSIDER_FORMS


def is_amendment_form(form_type: str) -> bool:
    """Return True when the form type is an amendment."""
    return str(form_type).endswith("/A")


def base_form_type(form_type: str) -> str:
    """Return the original form type for an amendment, otherwise the form itself."""
    form = str(form_type)
    if form.endswith("/A"):
        return form[:-2]
    return form
