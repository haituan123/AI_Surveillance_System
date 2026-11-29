"""Canonical semantics for detector and action events.

Event names are legacy-compatible storage identifiers; this module prevents
them or stale metadata from escalating presence/heuristics into verified acts.
"""

PRESENCE_EVENT_TYPES = frozenset({
    "knife_threat", "knife_present", "weapon_drawn", "weapon_present",
})
POSSIBLE_INTERACTION_EVENT_TYPES = frozenset({
    "theft", "possible_theft", "robbery_backpack", "robbery_phone",
    "robbery_motorbike",
})
SUSPICIOUS_BEHAVIOR_EVENT_TYPES = frozenset({
    "shooting", "fighting", "violence",
})
ALLOWED_NON_VERIFIED_SEMANTICS = frozenset({
    "presence", "possible_interaction", "suspicious_behavior",
})


def has_verified_actor(value: object) -> bool:
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if not normalized or normalized in {
            "0", "-1", "false", "null", "none", "unknown", "n/a", "na",
        }:
            return False
        try:
            numeric = float(normalized)
        except ValueError:
            return True
        return numeric > 0 and numeric not in (float("inf"), float("nan"))
    if isinstance(value, int) and not isinstance(value, bool):
        return value > 0
    return False


def is_explicitly_verified(metadata: dict | None) -> bool:
    metadata = metadata if isinstance(metadata, dict) else {}
    return (
        metadata.get("verification_status") == "verified"
        and has_verified_actor(metadata.get("verified_by"))
    )


def semantic_for_event(event_type: str, metadata: dict | None = None) -> str | None:
    metadata = metadata if isinstance(metadata, dict) else {}
    # Presence and interaction candidate types can never be promoted into an
    # action by metadata, even when a legacy producer attached verification
    # fields. A reviewer may verify that an object/candidate exists; that does
    # not prove a person held/used it or committed theft.
    if event_type in PRESENCE_EVENT_TYPES:
        return "presence"
    if event_type in POSSIBLE_INTERACTION_EVENT_TYPES:
        return "possible_interaction"
    if event_type in SUSPICIOUS_BEHAVIOR_EVENT_TYPES:
        if is_explicitly_verified(metadata):
            return "verified_action"
        return "suspicious_behavior"
    # Unknown legacy event names never establish a verified action.
    declared = metadata.get("event_semantics") or metadata.get("semantic_level")
    return declared if declared in ALLOWED_NON_VERIFIED_SEMANTICS else None


def normalize_event_metadata(event_type: str, metadata: dict | None = None) -> dict:
    """Return metadata whose verification fields agree with canonical semantics."""
    normalized = dict(metadata) if isinstance(metadata, dict) else {}
    semantic = semantic_for_event(event_type, normalized)
    if semantic is not None:
        normalized["event_semantics"] = semantic
        normalized["semantic_level"] = semantic

    if semantic in {"presence", "possible_interaction"}:
        normalized["verification_status"] = "not_verified"
        normalized.pop("verified_by", None)
    elif semantic == "suspicious_behavior":
        normalized["verification_status"] = "suspected"
        normalized.pop("verified_by", None)
    elif semantic == "verified_action":
        normalized["verification_status"] = "verified"
    else:
        # Unknown event types and stale declared verified_action metadata must
        # not survive as a verified semantic label in persisted/API payloads.
        normalized["event_semantics"] = "detected_threat"
        normalized["semantic_level"] = "detected_threat"
        if normalized.get("verification_status") == "verified":
            normalized["verification_status"] = "not_verified"
        normalized.pop("verified_by", None)
    return normalized
