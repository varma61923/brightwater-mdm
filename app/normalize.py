from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

# Bidirectional equivalence table mapped to canonical full given name.
NICKNAME_GROUPS: dict[str, str] = {
    "cliff": "clifford",
    "clifford": "clifford",
    "mike": "michael",
    "mikey": "michael",
    "michael": "michael",
    "lola": "dolores",
    "dolores": "dolores",
    "bob": "robert",
    "rob": "robert",
    "bobby": "robert",
    "robert": "robert",
    "bill": "william",
    "will": "william",
    "billy": "william",
    "william": "william",
    "liz": "elizabeth",
    "beth": "elizabeth",
    "betty": "elizabeth",
    "elizabeth": "elizabeth",
    "maggie": "margaret",
    "peggy": "margaret",
    "meg": "margaret",
    "margaret": "margaret",
    "kate": "katherine",
    "kathy": "katherine",
    "katie": "katherine",
    "katherine": "katherine",
    "alex": "alejandro",
    "alejandro": "alejandro",
    "ray": "raymond",
    "raymond": "raymond",
    "stan": "stanley",
    "stanley": "stanley",
    "jon": "jonathan",
    "jonathan": "jonathan",
    "fran": "francisco",
    "frank": "francisco",
    "francisco": "francisco",
    "curt": "curtis",
    "curtis": "curtis",
    "harry": "harold",
    "hal": "harold",
    "harold": "harold",
}

OUTCOME_ALIASES: dict[str, str] = {
    "left_voicemail": "voicemail",
}

_NON_ALPHA_RE = re.compile(r"[^a-z]+")
_NON_DIGIT_RE = re.compile(r"\D+")


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize aware or SQLite-naive datetimes into timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse ISO-8601 strings honoring explicit Z / -05:00 / -06:00 offsets into UTC."""
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    return ensure_utc(dt)


def snapshot_start_utc(snapshot_date: str | None) -> datetime | None:
    if not snapshot_date:
        return None
    return datetime.fromisoformat(f"{snapshot_date.strip()[:10]}T00:00:00+00:00")


def snapshot_end_utc(snapshot_date: str | None) -> datetime | None:
    if not snapshot_date:
        return None
    return datetime.fromisoformat(f"{snapshot_date.strip()[:10]}T23:59:59.999999+00:00")


def normalize_name(value: str) -> str:
    return _NON_ALPHA_RE.sub("", value.strip().lower())


def is_canonical_first_name(raw_name: str) -> bool:
    norm = normalize_name(raw_name)
    canon = NICKNAME_GROUPS.get(norm)
    return canon is None or canon == norm


def pick_canonical_first_name(name_a: str, name_b: str) -> str:
    """Order-independent selector preferring full canonical names over nicknames."""
    canon_a = is_canonical_first_name(name_a)
    canon_b = is_canonical_first_name(name_b)
    if canon_a and not canon_b:
        return name_a.strip()
    if canon_b and not canon_a:
        return name_b.strip()
    clean_a, clean_b = name_a.strip(), name_b.strip()
    if len(clean_a) != len(clean_b):
        return clean_a if len(clean_a) > len(clean_b) else clean_b
    return min(clean_a, clean_b)


def are_first_names_equivalent(
    norm_a: str,
    norm_b: str,
    auto_threshold: float = 0.90,
    review_threshold: float = 0.75,
) -> tuple[str, float, str]:
    """Returns (disposition, similarity, reason): 'match' | 'review' | 'different'."""
    if not norm_a or not norm_b:
        return "different", 0.0, "missing_name"
    if norm_a == norm_b:
        return "match", 1.0, "exact_name"

    group_a = NICKNAME_GROUPS.get(norm_a)
    group_b = NICKNAME_GROUPS.get(norm_b)
    similarity = round(SequenceMatcher(None, norm_a, norm_b).ratio(), 3)
    if group_a and group_b and group_a == group_b:
        return "match", similarity, "nickname_match"

    if similarity >= auto_threshold:
        return "match", similarity, "fuzzy_high_confidence"
    if similarity >= review_threshold:
        return "review", similarity, "ambiguous_identity_match"
    return "different", similarity, "below_threshold"


def normalize_phone(raw: str | None) -> str:
    digits = _NON_DIGIT_RE.sub("", raw or "")
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return digits


def normalize_gaps(gaps: list[str] | None) -> list[str]:
    if not gaps:
        return []
    return sorted({g.strip().upper() for g in gaps if isinstance(g, str) and g.strip()})


def normalize_outcome(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    return OUTCOME_ALIASES.get(cleaned, cleaned)


def compute_content_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def detect_payload_version(payload: dict[str, Any]) -> tuple[str, list[Any], str | None]:
    """Detect v1 vs v2 envelope and return (schema_version, items, snapshot_date)."""
    version_raw = payload.get("schema_version")
    if str(version_raw or "").strip() == "2" or "records" in payload:
        items = payload.get("records")
        if items is None and "data" in payload:
            items = payload.get("data")
        if not isinstance(items, list):
            raise ValueError("v2 payload must include a 'records' array")
        gen = payload.get("generated_at")
        snap = str(gen).strip()[:10] if gen else None
        return "2", items, snap

    items = payload.get("data")
    if not isinstance(items, list):
        raise ValueError("Payload must include a 'data' (v1) or 'records' (v2) array")
    snap = payload.get("snapshot_date")
    return "1", items, (str(snap).strip()[:10] if snap else None)


def adapt_v2_to_canonical_input(validated_v2: dict[str, Any]) -> dict[str, Any]:
    """Translate validated Orchard v2 payload into canonical internal input dict."""
    consent_revoked = validated_v2["consent"]["outreach"] == "revoked"
    open_gaps = [
        g["measure"]
        for g in (validated_v2.get("gaps") or [])
        if str(g.get("status", "")).lower() == "open"
    ]
    last_contact = validated_v2.get("last_contact") or {}
    return {
        "member_key": validated_v2["member_id"],
        "first_name": validated_v2["name"]["given"],
        "last_name": validated_v2["name"]["family"],
        "sex": validated_v2.get("sex") or "U",
        "birth_year": validated_v2["birth_year"],
        "preferred_language": validated_v2["contact"]["language"],
        "phone": validated_v2["contact"]["phone"],
        "care_manager": validated_v2["assignment"]["care_manager"],
        "risk_score": validated_v2["risk"]["score"],
        "open_gaps": open_gaps,
        "last_contact_at": last_contact.get("at"),
        "last_contact_outcome": last_contact.get("outcome"),
        "contact_prefs": {
            # v2 omits phone/sms channel flags; never assume permission from a missing flag.
            "phone": False,
            "sms": False,
            "do_not_contact": consent_revoked,
        },
        "enrollment_status": validated_v2["enrollment"]["status"],
        "record_updated_at": validated_v2.get("record_updated_at"),
        "has_channel_prefs": False,
        "schema_version": "2",
    }


def normalize_member_record(
    validated: dict[str, Any],
    snapshot_date: str | None,
    now_utc: datetime | None = None,
    schema_version: str = "1",
    generated_at_utc: datetime | None = None,
) -> dict[str, Any]:
    """Normalize v1 or adapted v2 fields, convert offsets to UTC, and guard future timestamps."""
    norm_gaps = normalize_gaps(validated.get("open_gaps"))
    norm_phone = normalize_phone(validated.get("phone"))
    raw_last_contact = validated.get("last_contact_at")
    parsed_dt: datetime | None = None
    future_flag = False
    parse_error = False

    if raw_last_contact is not None:
        try:
            parsed_dt = parse_iso_utc(raw_last_contact)
        except ValueError:
            parse_error = True
            parsed_dt = None

    cutoff = (
        ensure_utc(generated_at_utc)
        or snapshot_end_utc(snapshot_date)
        or (ensure_utc(now_utc) or datetime.now(timezone.utc))
    )
    if parsed_dt is not None and parsed_dt > cutoff:
        future_flag = True

    effective_dt = None if (future_flag or parse_error) else parsed_dt

    # Parse record_updated_at (explicit in v2; falls back to snapshot_date start in v1).
    raw_rec_updated = validated.get("record_updated_at")
    rec_updated_utc: datetime | None = None
    rec_updated_future = False
    if raw_rec_updated is not None:
        try:
            parsed_rec = parse_iso_utc(raw_rec_updated)
            if parsed_rec is not None and parsed_rec > cutoff:
                rec_updated_future = True
            else:
                rec_updated_utc = parsed_rec
        except ValueError:
            rec_updated_utc = None
    if rec_updated_utc is None and not rec_updated_future:
        rec_updated_utc = snapshot_start_utc(snapshot_date) or effective_dt

    prefs = validated["contact_prefs"]
    has_channel_prefs = validated.get("has_channel_prefs", schema_version == "1")
    norm_outcome = normalize_outcome(validated.get("last_contact_outcome"))

    norm_record = {
        "schema_version": str(validated.get("schema_version") or schema_version),
        "member_key": validated["member_key"].strip().upper(),
        "first_name": validated["first_name"].strip(),
        "last_name": validated["last_name"].strip(),
        "norm_first_name": normalize_name(validated["first_name"]),
        "norm_last_name": normalize_name(validated["last_name"]),
        "sex": (validated.get("sex") or "U").strip().upper(),
        "birth_year": int(validated["birth_year"]),
        "preferred_language": validated["preferred_language"].strip().lower(),
        "phone": norm_phone,
        "display_phone": (validated.get("phone") or "").strip(),
        "care_manager": validated["care_manager"].strip(),
        "risk_score": round(float(validated["risk_score"]), 4),
        "open_gaps": norm_gaps,
        "event_time_utc": effective_dt,
        "record_updated_at": rec_updated_utc,
        "raw_last_contact_at": raw_last_contact,
        "last_contact_outcome": norm_outcome,
        "contact_phone": bool(prefs["phone"]),
        "contact_sms": bool(prefs["sms"]),
        "do_not_contact": bool(prefs["do_not_contact"]),
        "has_channel_prefs": bool(has_channel_prefs),
        "enrollment_status": validated["enrollment_status"].strip().lower(),
        "snapshot_date": snapshot_date,
        "future_timestamp_detected": future_flag,
        "timestamp_parse_error": parse_error,
    }

    hash_basis = {
        "schema_version": norm_record["schema_version"],
        "member_key": norm_record["member_key"],
        "first_name": norm_record["first_name"],
        "last_name": norm_record["last_name"],
        "sex": norm_record["sex"],
        "birth_year": norm_record["birth_year"],
        "preferred_language": norm_record["preferred_language"],
        "phone": norm_record["phone"],
        "care_manager": norm_record["care_manager"],
        "risk_score": norm_record["risk_score"],
        "open_gaps": norm_record["open_gaps"],
        "last_contact_at_utc": effective_dt.isoformat() if effective_dt else None,
        "record_updated_at_utc": rec_updated_utc.isoformat() if rec_updated_utc else None,
        "raw_last_contact_at": raw_last_contact if (future_flag or parse_error) else None,
        "last_contact_outcome": norm_record["last_contact_outcome"],
        "contact_phone": norm_record["contact_phone"],
        "contact_sms": norm_record["contact_sms"],
        "do_not_contact": norm_record["do_not_contact"],
        "enrollment_status": norm_record["enrollment_status"],
    }
    norm_record["content_hash"] = compute_content_hash(hash_basis)
    return norm_record


def normalize_claim_record(validated: dict[str, Any]) -> dict[str, Any]:
    note = validated.get("note", "informational").strip().lower()
    record = {
        "member_key": validated["member_key"].strip().upper(),
        "code": validated["code"].strip().upper(),
        "service_date": validated["service_date"].strip(),
        "received_date": validated["received_date"].strip(),
        "note": note,
        "closes_care_gap": False,
    }
    record["content_hash"] = compute_content_hash(record)
    return record
