"""One central release-state classifier and draft-type contract (P1-01, P1-10).

Every callback decision (client reply vs admin triage) is derived here so that a
pipeline branch, a late mutation, or a replayed payload can never route a held
job to the client or leak a ``_QS_REVIEW_`` artefact into a client reply.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

RELEASE_READY = "READY"
RELEASE_NO_REMEDIALS = "NO_REMEDIALS_REQUIRED"
RELEASE_HOLD = "HOLD"
RELEASE_QUOTE_BLOCKED = "QUOTE_BLOCKED"

DRAFT_CLIENT = "client_reply"
DRAFT_ADMIN = "admin_triage"

# P1-10 matrix: release_state -> draft_type.
RELEASE_DRAFT_MATRIX: dict[str, str] = {
    RELEASE_READY: DRAFT_CLIENT,
    RELEASE_NO_REMEDIALS: DRAFT_CLIENT,
    RELEASE_HOLD: DRAFT_ADMIN,
    RELEASE_QUOTE_BLOCKED: DRAFT_ADMIN,
}

# Any of these markers in a storage path means the artefact is internal-only.
# Markers are deliberately narrow: a client pack for a site called
# "Internal Fire Doors" must stay releasable, so only real internal-only
# segments (``/internal/``), the internal QS artefact suffix and the
# ``_QS_REVIEW_`` / BOM / admin names are matched.
INTERNAL_PATH_MARKERS = (
    "_qs_review_",
    "qs_review",
    "_bom_",
    "/internal/",
    "_internal_qs_",
    "_admin_",
)

_RELEASE_KEYS = ("release_state", "quote_blocked", "needs_review", "delivery_status")


@dataclass(frozen=True)
class ReleaseDecision:
    """Immutable outcome of the central release classifier."""

    draft_type: str
    is_hold: bool
    release_state: str
    delivery_status: str
    internal_qs_allowed: bool
    reasons: tuple[str, ...] = ()
    legacy: bool = False

    @property
    def client_reply_allowed(self) -> bool:
        return self.draft_type == DRAFT_CLIENT


def path_is_internal(path: Any) -> bool:
    """True when a storage path names an internal-only artefact."""
    candidate = str(path or "").strip().casefold()
    if not candidate:
        return False
    return any(marker in candidate for marker in INTERNAL_PATH_MARKERS)


def _has_release_signals(payload: Mapping[str, Any]) -> bool:
    return any(key in payload for key in _RELEASE_KEYS)


def is_hold_variant(state: str) -> bool:
    """True for ``HOLD`` and every specific ``HOLD_*`` operator state."""
    candidate = str(state or "").strip().upper()
    return candidate == RELEASE_HOLD or candidate.startswith("HOLD_")


def _canonical_hold_state(state: str, quote_blocked: bool) -> str:
    if is_hold_variant(state):
        return state
    if quote_blocked:
        return RELEASE_QUOTE_BLOCKED
    if state == RELEASE_QUOTE_BLOCKED:
        return state
    return RELEASE_HOLD


def classify_release_payload(
    payload: Mapping[str, Any] | None,
    *,
    allow_legacy: bool = True,
) -> ReleaseDecision:
    """Classify one callback payload into the canonical release contract.

    Fail-closed rules (P1-01): unknown ``release_state``, ``quote_blocked``,
    ``needs_review``, ``delivery_status == "held"`` or an internal artefact path
    all force the admin-triage HOLD route.
    """
    data: Mapping[str, Any] = payload or {}
    raw_state = data.get("release_state")
    state = str(raw_state or "").strip().upper()
    quote_blocked = data.get("quote_blocked") is True
    needs_review = data.get("needs_review") is True
    delivery_status = str(data.get("delivery_status") or "").strip().lower()
    include_internal_qs = data.get("include_internal_qs") is True
    leaked_paths = sorted(
        str(path) for path in (data.get("pdf_path"), data.get("xlsx_path")) if path_is_internal(path)
    )

    if not leaked_paths and not _has_release_signals(data) and allow_legacy:
        # Payloads that carry no release outcome at all (for example job_failed
        # events or a bare transport probe) keep their historical expectation.
        return ReleaseDecision(
            draft_type=DRAFT_CLIENT,
            is_hold=False,
            release_state="",
            delivery_status=delivery_status,
            internal_qs_allowed=False,
            reasons=("legacy_payload_without_release_signals",),
            legacy=True,
        )

    reasons: list[str] = []
    force_hold = False
    if not state:
        force_hold = True
        reasons.append("release_state_missing")
    elif is_hold_variant(state):
        force_hold = True
        reasons.append(f"hold_state:{state}")
    elif state not in RELEASE_DRAFT_MATRIX:
        force_hold = True
        reasons.append(f"unrecognised_release_state:{state}")
    if quote_blocked:
        force_hold = True
        reasons.append("quote_blocked")
    if needs_review:
        force_hold = True
        reasons.append("needs_review")
    if delivery_status == "held":
        force_hold = True
        reasons.append("delivery_status_held")
    if leaked_paths:
        force_hold = True
        reasons.append("internal_artefact_path_in_client_payload")

    if force_hold:
        draft_type = DRAFT_ADMIN
        canonical_state = _canonical_hold_state(state, quote_blocked)
        resolved_delivery = "held"
    else:
        draft_type = RELEASE_DRAFT_MATRIX[state]
        canonical_state = state
        resolved_delivery = delivery_status or "pending_callback"

    internal_qs_allowed = bool(
        include_internal_qs and state == RELEASE_READY and not force_hold
    )
    return ReleaseDecision(
        draft_type=draft_type,
        is_hold=draft_type == DRAFT_ADMIN,
        release_state=canonical_state,
        delivery_status=resolved_delivery,
        internal_qs_allowed=internal_qs_allowed,
        reasons=tuple(reasons),
    )


def apply_release_contract(
    payload: Mapping[str, Any] | None,
    *,
    allow_legacy: bool = True,
) -> tuple[dict[str, Any], ReleaseDecision]:
    """Return a copied payload with the canonical release contract applied."""
    decision = classify_release_payload(payload, allow_legacy=allow_legacy)
    resolved = dict(payload or {})
    if decision.legacy:
        resolved["draft_type"] = decision.draft_type
        return resolved, decision
    resolved["release_state"] = decision.release_state
    resolved["delivery_status"] = decision.delivery_status
    resolved["draft_type"] = decision.draft_type
    resolved["quote_blocked"] = bool(resolved.get("quote_blocked") is True or decision.is_hold)
    resolved["needs_review"] = bool(resolved.get("needs_review") is True or decision.is_hold)
    resolved["include_internal_qs"] = decision.internal_qs_allowed
    if decision.is_hold:
        # Internal artefacts stay on the admin triage route only.
        resolved["client_reply_blocked"] = True
    return resolved, decision


def expected_draft_type(payload: Mapping[str, Any] | None, *, allow_legacy: bool = True) -> str:
    """Draft type Apps Script must acknowledge for this payload."""
    return classify_release_payload(payload, allow_legacy=allow_legacy).draft_type
