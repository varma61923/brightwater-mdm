from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.logging_utils import get_logger, log_event
from app.metrics import metrics
from app.models import (
    Claim,
    DeadLetterRecord,
    GoldenMember,
    IngestRun,
    MemberAlias,
    MergeAudit,
    Outcome,
    RawEvent,
    Tenant,
    utcnow,
)
from app.normalize import (
    are_first_names_equivalent,
    compute_content_hash,
    detect_member_payload_version,
    ensure_utc,
    is_canonical_first_name,
    normalize_claim_record,
    normalize_member_record,
    normalize_member_v2_record,
    parse_iso_utc,
    pick_canonical_first_name,
    snapshot_end_utc,
)
from app.schemas import ClaimRecordIn, GoldenMemberOut, MemberRecordIn, MemberRecordV2In, OutcomeIn

logger = get_logger("brightwater.merge")

STATUS_RANK: dict[str, int] = {
    "pending": 1,
    "active": 2,
    "deceased": 3,
}


def ensure_tenant(db: Session, tenant_id: str, name: str | None = None) -> None:
    existing = db.get(Tenant, tenant_id)
    if existing is None:
        db.add(Tenant(tenant_id=tenant_id, name=name or tenant_id.replace("-", " ").title()))
        db.flush()


def _record_dlq(
    db: Session,
    tenant_id: str,
    run_id: str,
    source_name: str,
    reason: str,
    detail: str,
    payload: dict[str, Any],
) -> bool:
    content_hash = compute_content_hash(payload)
    exists = db.execute(
        select(DeadLetterRecord.id).where(
            DeadLetterRecord.tenant_id == tenant_id,
            DeadLetterRecord.source_name == source_name,
            DeadLetterRecord.content_hash == content_hash,
            DeadLetterRecord.reason == reason,
        )
    ).first()
    if exists is not None:
        return False
    db.add(
        DeadLetterRecord(
            tenant_id=tenant_id,
            run_id=run_id,
            source_name=source_name,
            reason=reason,
            detail=detail,
            content_hash=content_hash,
            raw_payload_json=payload,
        )
    )
    metrics.inc("brightwater_dlq_records_total", tenant_id=tenant_id, reason=reason)
    return True


def _audit(
    db: Session,
    tenant_id: str,
    run_id: str,
    golden_id: str,
    decision: str,
    reason: str,
    field_name: str = "record",
    old_ts: datetime | None = None,
    new_ts: datetime | None = None,
) -> None:
    db.add(
        MergeAudit(
            tenant_id=tenant_id,
            run_id=run_id,
            golden_id=golden_id,
            decision=decision,
            field_name=field_name,
            old_event_time_utc=ensure_utc(old_ts),
            new_event_time_utc=ensure_utc(new_ts),
            reason=reason,
        )
    )


def compute_priority(golden: GoldenMember) -> tuple[bool, list[str], float, list[str]]:
    """Compute eligibility, suppression flags, explainable priority score, and reasons."""
    suppression: list[str] = []
    if golden.do_not_contact:
        suppression.append("do_not_contact")
    if golden.enrollment_status == "deceased":
        suppression.append("deceased")
    elif golden.enrollment_status == "pending":
        suppression.append("enrollment_pending")
    if not golden.contact_phone and not golden.contact_sms:
        suppression.append("no_allowed_channel")
    if not golden.open_gaps_json:
        suppression.append("no_open_gaps")

    contactable = len(suppression) == 0
    if not contactable:
        return False, suppression, 0.0, [f"suppressed:{r}" for r in suppression]

    reasons: list[str] = []
    risk_component = round(20.0 * float(golden.risk_score), 2)
    gap_count = len(golden.open_gaps_json or [])
    gap_component = round(15.0 * gap_count, 2)
    reasons.append(f"risk_score={golden.risk_score:.2f}(+{risk_component})")
    reasons.append(f"open_gaps={gap_count}(+{gap_component})")

    ref_utc = snapshot_end_utc(golden.snapshot_date) or datetime.now(timezone.utc)
    last_dt = ensure_utc(golden.last_contact_at)
    flags = set(golden.data_flags_json or [])

    if last_dt is None:
        if "future_last_contact_at_quarantined" in flags:
            recency_bonus = 0.0
            reasons.append("timestamp_quarantined(+0)")
        else:
            recency_bonus = 25.0
            reasons.append("never_contacted(+25)")
        days_since = None
    else:
        days_since = max(0, (ref_utc - last_dt).days)
        recency_bonus = min(25.0, round(days_since / 3.0, 2))
        reasons.append(f"days_since_contact={days_since}(+{recency_bonus})")

    channel_adj = 0.0
    outcome = (golden.last_contact_outcome or "").lower()
    if outcome == "wrong_number":
        if golden.contact_sms:
            channel_adj = -5.0
            reasons.append("wrong_number_sms_available(-5)")
        else:
            channel_adj = -15.0
            reasons.append("wrong_number_verify_phone(-15)")
    elif outcome in ("voicemail", "left_voicemail", "no_answer") and days_since is not None and days_since >= 14:
        channel_adj = 5.0
        reasons.append("follow_up_due(+5)")

    score = round(max(0.0, risk_component + gap_component + recency_bonus + channel_adj), 2)
    return True, [], score, reasons


def _refresh_golden_derived(golden: GoldenMember) -> None:
    contactable, suppression, score, reasons = compute_priority(golden)
    golden.contactable = contactable
    golden.suppression_reasons_json = suppression
    golden.priority_score = score
    golden.priority_reasons_json = reasons
    golden.updated_at = utcnow()


def _create_golden(
    db: Session,
    tenant_id: str,
    run_id: str,
    rec: dict[str, Any],
) -> GoldenMember:
    golden_id = f"GLD-{uuid.uuid4().hex[:12].upper()}"
    flags: list[str] = []
    if rec["future_timestamp_detected"]:
        flags.append("future_last_contact_at_quarantined")
    if rec["timestamp_parse_error"]:
        flags.append("invalid_last_contact_at_quarantined")
    if rec.get("channel_flags_missing"):
        flags.append("v2_channel_flags_missing")

    golden = GoldenMember(
        golden_id=golden_id,
        tenant_id=tenant_id,
        canonical_member_key=rec["member_key"],
        first_name=rec["first_name"],
        last_name=rec["last_name"],
        norm_first_name=rec["norm_first_name"],
        norm_last_name=rec["norm_last_name"],
        sex=rec["sex"],
        birth_year=rec["birth_year"],
        preferred_language=rec["preferred_language"],
        phone=rec["phone"],
        display_phone=rec["display_phone"],
        care_manager=rec["care_manager"],
        risk_score=rec["risk_score"],
        open_gaps_json=rec["open_gaps"],
        last_contact_at=rec["event_time_utc"],
        last_contact_outcome=rec["last_contact_outcome"],
        contact_phone=bool(rec["contact_phone"]) if rec["contact_phone"] is not None else False,
        contact_sms=bool(rec["contact_sms"]) if rec["contact_sms"] is not None else False,
        do_not_contact=rec["do_not_contact"],
        enrollment_status=rec["enrollment_status"],
        snapshot_date=rec["snapshot_date"],
        data_flags_json=sorted(set(flags)),
        event_time_utc=rec["event_time_utc"],
        record_updated_at_utc=rec["record_updated_at_utc"],
        last_schema_version=rec["schema_version"],
        version=1,
    )
    _refresh_golden_derived(golden)
    db.add(golden)
    db.add(
        MemberAlias(
            tenant_id=tenant_id,
            source_member_key=rec["member_key"],
            golden_id=golden_id,
            match_reason="canonical_create",
        )
    )
    _audit(
        db,
        tenant_id,
        run_id,
        golden_id,
        decision="inserted",
        reason="new_golden_record",
        new_ts=rec["event_time_utc"],
    )
    return golden


def _apply_merge(
    db: Session,
    tenant_id: str,
    run_id: str,
    golden: GoldenMember,
    rec: dict[str, Any],
    is_cross_key: bool,
    match_reason: str,
) -> None:
    old_ts = ensure_utc(golden.event_time_utc)
    new_ts = ensure_utc(rec["event_time_utc"])
    old_rec_ts = ensure_utc(golden.record_updated_at_utc)
    new_rec_ts = ensure_utc(rec["record_updated_at_utc"])
    flags = set(golden.data_flags_json or [])

    if is_cross_key:
        old_canonical = golden.canonical_member_key
        golden.canonical_member_key = min(golden.canonical_member_key, rec["member_key"])
        db.add(
            MemberAlias(
                tenant_id=tenant_id,
                source_member_key=rec["member_key"],
                golden_id=golden.golden_id,
                match_reason=match_reason,
            )
        )
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="identity_merged",
            field_name="member_key",
            old_ts=old_ts,
            new_ts=new_ts,
            reason=f"{match_reason}:linked_alias_into_{golden.canonical_member_key}_from_{old_canonical}",
        )

    # 1. Hard safety overrides (fail safe against improper outreach regardless of version/time).
    if rec["do_not_contact"] and not golden.do_not_contact:
        golden.do_not_contact = True
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="safety_override_dnc",
            field_name="do_not_contact",
            old_ts=old_rec_ts or old_ts,
            new_ts=new_rec_ts or new_ts,
            reason="sticky_do_not_contact_enforced",
        )

    if rec["enrollment_status"] == "deceased" and golden.enrollment_status != "deceased":
        old_status = golden.enrollment_status
        golden.enrollment_status = "deceased"
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="safety_override_deceased",
            field_name="enrollment_status",
            old_ts=old_rec_ts or old_ts,
            new_ts=new_rec_ts or new_ts,
            reason=f"{old_status}->deceased",
        )

    # Record future/corrupt contact timestamps without letting them corrupt state.
    if rec["future_timestamp_detected"]:
        flags.add("had_future_timestamp_ignored")
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="future_timestamp_ignored",
            field_name="last_contact_at",
            old_ts=old_ts,
            new_ts=None,
            reason="event_time_after_snapshot_date",
        )
    if rec["timestamp_parse_error"]:
        flags.add("had_invalid_timestamp_ignored")

    # 2. Record-level timestamp comparison (v2 record_updated_at vs v1 snapshot export time).
    if new_rec_ts is not None and (old_rec_ts is None or new_rec_ts > old_rec_ts):
        if is_cross_key:
            best_first = pick_canonical_first_name(golden.first_name, rec["first_name"])
            if best_first != golden.first_name:
                golden.first_name = best_first
                golden.norm_first_name = (
                    rec["norm_first_name"] if best_first == rec["first_name"] else golden.norm_first_name
                )
            golden.open_gaps_json = sorted(set(golden.open_gaps_json or []) | set(rec["open_gaps"]))
            golden.risk_score = max(float(golden.risk_score), float(rec["risk_score"]))
        else:
            golden.first_name = rec["first_name"]
            golden.last_name = rec["last_name"]
            golden.norm_first_name = rec["norm_first_name"]
            golden.norm_last_name = rec["norm_last_name"]
            golden.birth_year = rec["birth_year"]
            golden.open_gaps_json = rec["open_gaps"]
            golden.risk_score = rec["risk_score"]

        if rec["sex"] != "U":
            golden.sex = rec["sex"]
        if golden.enrollment_status != "deceased":
            golden.enrollment_status = rec["enrollment_status"]

        golden.care_manager = rec["care_manager"]
        golden.preferred_language = rec["preferred_language"]
        golden.phone = rec["phone"] or golden.phone
        golden.display_phone = rec["display_phone"] or golden.display_phone

        if not rec["future_timestamp_detected"] and not rec["timestamp_parse_error"]:
            golden.last_contact_at = new_ts
            golden.event_time_utc = new_ts
            golden.last_contact_outcome = rec["last_contact_outcome"]
            flags.discard("future_last_contact_at_quarantined")
            flags.discard("invalid_last_contact_at_quarantined")

        if rec["contact_phone"] is not None:
            golden.contact_phone = bool(rec["contact_phone"])
            golden.contact_sms = bool(rec["contact_sms"])
            flags.discard("v2_channel_flags_missing")

        golden.record_updated_at_utc = new_rec_ts
        golden.last_schema_version = rec["schema_version"]
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="updated_newer_record_time",
            field_name="record",
            old_ts=old_rec_ts,
            new_ts=new_rec_ts,
            reason=f"schema_v{rec['schema_version']}_newer_record_updated_at",
        )
    elif old_rec_ts is not None and (new_rec_ts is None or new_rec_ts < old_rec_ts):
        # Backfill missing v2 metadata (sex / explicit channel flags) without overwriting newer fields.
        if golden.sex == "U" and rec["sex"] != "U":
            golden.sex = rec["sex"]
        if "v2_channel_flags_missing" in flags and rec["contact_phone"] is not None:
            golden.contact_phone = bool(rec["contact_phone"])
            golden.contact_sms = bool(rec["contact_sms"])
            flags.discard("v2_channel_flags_missing")
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="kept_newer_record_time",
            field_name="record",
            old_ts=old_rec_ts,
            new_ts=new_rec_ts,
            reason=f"existing_record_updated_at_is_newer_than_schema_v{rec['schema_version']}",
        )
    else:
        # Equal record_updated_at (e.g. same-snapshot v1 batch): Stage 2 event-time & tie-break logic.
        old_rank = STATUS_RANK.get(golden.enrollment_status, 0)
        new_rank = STATUS_RANK.get(rec["enrollment_status"], 0)
        if new_rank > old_rank and golden.enrollment_status != "deceased":
            old_status = golden.enrollment_status
            golden.enrollment_status = rec["enrollment_status"]
            _audit(
                db,
                tenant_id,
                run_id,
                golden.golden_id,
                decision="status_upgraded",
                field_name="enrollment_status",
                old_ts=old_ts,
                new_ts=new_ts,
                reason=f"{old_status}->{rec['enrollment_status']}",
            )

        best_first = pick_canonical_first_name(golden.first_name, rec["first_name"])
        if best_first != golden.first_name:
            old_canon = is_canonical_first_name(golden.first_name)
            golden.first_name = best_first
            golden.norm_first_name = (
                rec["norm_first_name"] if best_first == rec["first_name"] else golden.norm_first_name
            )
            _audit(
                db,
                tenant_id,
                run_id,
                golden.golden_id,
                decision="canonical_name_selected",
                field_name="first_name",
                reason=f"preferred_full_name_over_nickname(was_canon={old_canon})",
            )

        if new_ts is not None and (old_ts is None or new_ts > old_ts):
            golden.last_contact_at = new_ts
            golden.event_time_utc = new_ts
            golden.last_contact_outcome = rec["last_contact_outcome"]
            golden.care_manager = rec["care_manager"]
            if rec["contact_phone"] is not None:
                golden.contact_phone = bool(rec["contact_phone"])
                golden.contact_sms = bool(rec["contact_sms"])
                flags.discard("v2_channel_flags_missing")
            golden.preferred_language = rec["preferred_language"]
            golden.phone = rec["phone"] or golden.phone
            golden.display_phone = rec["display_phone"] or golden.display_phone
            flags.discard("future_last_contact_at_quarantined")
            flags.discard("invalid_last_contact_at_quarantined")
            _audit(
                db,
                tenant_id,
                run_id,
                golden.golden_id,
                decision="updated_newer_event_time",
                field_name="contact_and_routing",
                old_ts=old_ts,
                new_ts=new_ts,
                reason="incoming_utc_event_time_is_newer",
            )
        elif old_ts is not None and (new_ts is None or new_ts < old_ts):
            _audit(
                db,
                tenant_id,
                run_id,
                golden.golden_id,
                decision="kept_newer_event_time",
                field_name="contact_and_routing",
                old_ts=old_ts,
                new_ts=new_ts,
                reason="existing_utc_event_time_is_newer",
            )
        else:
            if is_cross_key:
                gld_canon = is_canonical_first_name(golden.first_name)
                inc_canon = is_canonical_first_name(rec["first_name"])
                pick_incoming = (inc_canon and not gld_canon) or (
                    inc_canon == gld_canon and rec["member_key"] == golden.canonical_member_key
                )
                if pick_incoming and golden.care_manager != rec["care_manager"]:
                    golden.care_manager = rec["care_manager"]
                    _audit(
                        db,
                        tenant_id,
                        run_id,
                        golden.golden_id,
                        decision="tie_break_care_manager",
                        field_name="care_manager",
                        reason="equal_event_time_deterministic_tie_break",
                    )
            else:
                golden.care_manager = rec["care_manager"]
                if rec["contact_phone"] is not None:
                    golden.contact_phone = bool(rec["contact_phone"])
                    golden.contact_sms = bool(rec["contact_sms"])
                    flags.discard("v2_channel_flags_missing")
                golden.preferred_language = rec["preferred_language"]
                golden.phone = rec["phone"] or golden.phone
                golden.display_phone = rec["display_phone"] or golden.display_phone
                if rec["last_contact_outcome"] is not None:
                    golden.last_contact_outcome = rec["last_contact_outcome"]
                _audit(
                    db,
                    tenant_id,
                    run_id,
                    golden.golden_id,
                    decision="updated_same_key_equal_ts",
                    field_name="record",
                    old_ts=old_ts,
                    new_ts=new_ts,
                    reason="same_member_key_updated_without_newer_ts",
                )

        if is_cross_key:
            golden.open_gaps_json = sorted(set(golden.open_gaps_json or []) | set(rec["open_gaps"]))
            golden.risk_score = max(float(golden.risk_score), float(rec["risk_score"]))
        elif new_ts is not None and (old_ts is None or new_ts >= old_ts):
            golden.open_gaps_json = rec["open_gaps"]
            golden.risk_score = rec["risk_score"]
        elif old_ts is None and new_ts is None:
            golden.open_gaps_json = rec["open_gaps"]
            golden.risk_score = rec["risk_score"]

    if rec["snapshot_date"] and (
        not golden.snapshot_date or rec["snapshot_date"] > golden.snapshot_date
    ):
        golden.snapshot_date = rec["snapshot_date"]

    golden.data_flags_json = sorted(flags)
    golden.version += 1
    _refresh_golden_derived(golden)


def _find_blocking_match(
    db: Session,
    tenant_id: str,
    run_id: str,
    source_name: str,
    rec: dict[str, Any],
    raw_item: dict[str, Any],
) -> tuple[GoldenMember | None, str]:
    settings = get_settings()
    if not rec["phone"] or rec["sex"] == "U":
        return None, ""

    candidates = db.execute(
        select(GoldenMember).where(
            GoldenMember.tenant_id == tenant_id,
            GoldenMember.norm_last_name == rec["norm_last_name"],
            GoldenMember.birth_year == rec["birth_year"],
            GoldenMember.sex == rec["sex"],
            GoldenMember.phone == rec["phone"],
        )
    ).scalars().all()

    for candidate in candidates:
        disposition, similarity, reason = are_first_names_equivalent(
            rec["norm_first_name"],
            candidate.norm_first_name,
            auto_threshold=settings.fuzzy_auto_merge_threshold,
            review_threshold=settings.fuzzy_review_threshold,
        )
        if disposition == "match":
            return candidate, f"{reason}({similarity})"
        if disposition == "review":
            _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="ambiguous_identity_match",
                detail=f"similarity={similarity}_held_for_steward_review",
                payload={"incoming": raw_item, "candidate_golden_id": candidate.golden_id},
            )
    return None, ""


def ingest_members_payload(
    db: Session,
    tenant_id: str,
    payload: dict[str, Any],
    source_name: str = "orchard_members_api",
) -> IngestRun:
    settings = get_settings()
    ensure_tenant(db, tenant_id)
    schema_version, raw_items, snapshot_date, generated_at_utc = detect_member_payload_version(
        payload, default_snapshot_date=settings.default_snapshot_date
    )
    if schema_version == "1" and not settings.accept_schema_v1:
        raise PermissionError("Schema v1 ingestion is disabled after cutover")
    if schema_version == "2" and not settings.accept_schema_v2:
        raise PermissionError("Schema v2 ingestion is currently disabled (rollback active)")

    run_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
    run = IngestRun(
        run_id=run_id,
        tenant_id=tenant_id,
        source_name=source_name,
        kind="members",
        schema_version=schema_version,
        snapshot_date=snapshot_date,
        received_count=len(raw_items),
    )
    db.add(run)
    db.flush()

    now_utc = utcnow()
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            if _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="non_object_record",
                detail="Expected JSON object in data/records array",
                payload={"value": str(raw_item)},
            ):
                run.quarantined_count += 1
            continue

        try:
            if schema_version == "2":
                validated = MemberRecordV2In.model_validate(raw_item).model_dump()
                rec = normalize_member_v2_record(
                    validated,
                    snapshot_date=snapshot_date,
                    generated_at_utc=generated_at_utc,
                    now_utc=now_utc,
                )
            else:
                validated = MemberRecordIn.model_validate(raw_item).model_dump()
                rec = normalize_member_record(
                    validated, snapshot_date=snapshot_date, now_utc=now_utc
                )
        except (ValidationError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                err_fields = sorted({str(e.get("loc", ("unknown",))[0]) for e in exc.errors()})
                detail = f"Invalid v{schema_version} fields: {','.join(err_fields)}"
            else:
                detail = str(exc)
            if _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="schema_validation_error",
                detail=detail,
                payload=raw_item,
            ):
                run.quarantined_count += 1
            continue

        metrics.inc(
            "brightwater_ingest_received_total",
            tenant_id=tenant_id,
            kind="members",
            schema_version=schema_version,
        )

        # Idempotency gate: exact normalized replay is a strict no-op.
        existing_raw = db.execute(
            select(RawEvent.id).where(
                RawEvent.tenant_id == tenant_id,
                RawEvent.source_name == source_name,
                RawEvent.member_key == rec["member_key"],
                RawEvent.content_hash == rec["content_hash"],
            )
        ).first()
        if existing_raw is not None:
            run.replayed_count += 1
            metrics.inc(
                "brightwater_ingest_replayed_total",
                tenant_id=tenant_id,
                kind="members",
                schema_version=schema_version,
            )
            continue

        if rec["future_timestamp_detected"]:
            if _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="future_last_contact_at",
                detail=f"last_contact_at exceeds snapshot_date={snapshot_date}",
                payload={
                    "member_key": rec["member_key"],
                    "raw_last_contact_at": rec["raw_last_contact_at"],
                    "snapshot_date": snapshot_date,
                },
            ):
                run.quarantined_count += 1
        elif rec["timestamp_parse_error"]:
            if _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="invalid_last_contact_at",
                detail="Unparseable ISO-8601 timestamp",
                payload={
                    "member_key": rec["member_key"],
                    "raw_last_contact_at": rec["raw_last_contact_at"],
                },
            ):
                run.quarantined_count += 1

        db.add(
            RawEvent(
                tenant_id=tenant_id,
                run_id=run_id,
                source_name=source_name,
                schema_version=schema_version,
                member_key=rec["member_key"],
                content_hash=rec["content_hash"],
                event_time_utc=rec["event_time_utc"],
                payload_json=raw_item,
            )
        )
        db.flush()

        # Identity resolution: alias lookup first, then deterministic blocking + nickname match.
        alias = db.execute(
            select(MemberAlias).where(
                MemberAlias.tenant_id == tenant_id,
                MemberAlias.source_member_key == rec["member_key"],
            )
        ).scalar_one_or_none()

        if alias is not None:
            golden = db.get(GoldenMember, alias.golden_id)
            assert golden is not None
            _apply_merge(db, tenant_id, run_id, golden, rec, is_cross_key=False, match_reason="exact_key")
            run.updated_count += 1
            metrics.inc(
                "brightwater_ingest_updated_total",
                tenant_id=tenant_id,
                kind="members",
                schema_version=schema_version,
            )
        else:
            matched_golden, match_reason = _find_blocking_match(
                db, tenant_id, run_id, source_name, rec, raw_item
            )
            if matched_golden is not None:
                _apply_merge(
                    db,
                    tenant_id,
                    run_id,
                    matched_golden,
                    rec,
                    is_cross_key=True,
                    match_reason=match_reason,
                )
                run.merged_count += 1
                metrics.inc(
                    "brightwater_ingest_merged_total",
                    tenant_id=tenant_id,
                    kind="members",
                    schema_version=schema_version,
                )
            else:
                _create_golden(db, tenant_id, run_id, rec)
                run.inserted_count += 1
                metrics.inc(
                    "brightwater_ingest_inserted_total",
                    tenant_id=tenant_id,
                    kind="members",
                    schema_version=schema_version,
                )
        db.flush()

    run.finished_at = utcnow()
    db.commit()

    log_event(
        logger,
        logging.INFO,
        "members_ingest_completed",
        event="members_ingest_completed",
        tenant_id=tenant_id,
        run_id=run_id,
        source_name=source_name,
        schema_version=schema_version,
        received=run.received_count,
        inserted=run.inserted_count,
        updated=run.updated_count,
        merged=run.merged_count,
        replayed=run.replayed_count,
        quarantined=run.quarantined_count,
    )
    return run


def ingest_claims_payload(
    db: Session,
    tenant_id: str,
    payload: dict[str, Any],
    source_name: str = "orchard_claims_api",
) -> IngestRun:
    ensure_tenant(db, tenant_id)
    run_id = f"CLM-{uuid.uuid4().hex[:10].upper()}"
    raw_items = payload.get("data")
    if not isinstance(raw_items, list):
        raise ValueError("Payload must include a 'data' array")

    run = IngestRun(
        run_id=run_id,
        tenant_id=tenant_id,
        source_name=source_name,
        kind="claims",
        received_count=len(raw_items),
    )
    db.add(run)
    db.flush()

    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            if _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="non_object_claim",
                detail="Expected JSON object in claims data array",
                payload={"value": str(raw_item)},
            ):
                run.quarantined_count += 1
            continue

        try:
            validated = ClaimRecordIn.model_validate(raw_item).model_dump()
        except ValidationError as exc:
            err_fields = sorted({str(e.get("loc", ("unknown",))[0]) for e in exc.errors()})
            if _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="claim_schema_validation_error",
                detail=f"Invalid fields: {','.join(err_fields)}",
                payload=raw_item,
            ):
                run.quarantined_count += 1
            continue

        norm = normalize_claim_record(validated)
        exists = db.execute(
            select(Claim.id).where(
                Claim.tenant_id == tenant_id,
                Claim.content_hash == norm["content_hash"],
            )
        ).first()
        if exists is not None:
            run.replayed_count += 1
            continue

        alias = db.execute(
            select(MemberAlias).where(
                MemberAlias.tenant_id == tenant_id,
                MemberAlias.source_member_key == norm["member_key"],
            )
        ).scalar_one_or_none()
        golden_id = alias.golden_id if alias else None
        if golden_id is None:
            _record_dlq(
                db,
                tenant_id,
                run_id,
                source_name,
                reason="orphan_claim_unknown_member",
                detail="Claim stored but no matching golden member yet",
                payload=raw_item,
            )

        db.add(
            Claim(
                tenant_id=tenant_id,
                member_key=norm["member_key"],
                golden_id=golden_id,
                code=norm["code"],
                service_date=norm["service_date"],
                received_date=norm["received_date"],
                note=norm["note"],
                closes_care_gap=norm["closes_care_gap"],
                content_hash=norm["content_hash"],
            )
        )
        run.inserted_count += 1

    run.finished_at = utcnow()
    db.commit()

    log_event(
        logger,
        logging.INFO,
        "claims_ingest_completed",
        event="claims_ingest_completed",
        tenant_id=tenant_id,
        run_id=run_id,
        source_name=source_name,
        received=run.received_count,
        claims_inserted=run.inserted_count,
        claims_replayed=run.replayed_count,
        quarantined=run.quarantined_count,
    )
    return run


def record_outcome(
    db: Session,
    tenant_id: str,
    data: OutcomeIn,
) -> tuple[GoldenMember, bool]:
    """Persist care-manager outreach outcome idempotently and update golden record by event time."""
    member_key = data.member_key.strip().upper()
    alias = db.execute(
        select(MemberAlias).where(
            MemberAlias.tenant_id == tenant_id,
            MemberAlias.source_member_key == member_key,
        )
    ).scalar_one_or_none()
    if alias is None:
        raise KeyError("Member not found")

    golden = db.get(GoldenMember, alias.golden_id)
    assert golden is not None

    contacted_utc = parse_iso_utc(data.contacted_at)
    if contacted_utc is None:
        raise ValueError("contacted_at must be a valid ISO-8601 timestamp")

    idem_key = data.idempotency_key or compute_content_hash(
        {
            "member_key": member_key,
            "outcome": data.outcome,
            "contacted_at": contacted_utc.isoformat(),
            "care_manager": data.care_manager,
        }
    )
    existing = db.execute(
        select(Outcome.id).where(
            Outcome.tenant_id == tenant_id,
            Outcome.idempotency_key == idem_key,
        )
    ).first()
    if existing is not None:
        return golden, True

    run_id = f"OUT-{uuid.uuid4().hex[:8].upper()}"
    db.add(
        Outcome(
            tenant_id=tenant_id,
            golden_id=golden.golden_id,
            member_key=member_key,
            idempotency_key=idem_key,
            outcome=data.outcome,
            care_manager=data.care_manager,
            contacted_at_utc=contacted_utc,
            notes=data.notes,
        )
    )

    if data.outcome in ("opt_out", "do_not_contact") and not golden.do_not_contact:
        golden.do_not_contact = True
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="safety_override_dnc",
            field_name="do_not_contact",
            old_ts=golden.event_time_utc,
            new_ts=contacted_utc,
            reason=f"outcome={data.outcome}",
        )

    old_ts = ensure_utc(golden.event_time_utc)
    if old_ts is None or contacted_utc > old_ts:
        golden.last_contact_at = contacted_utc
        golden.event_time_utc = contacted_utc
        golden.last_contact_outcome = data.outcome
        if data.care_manager:
            golden.care_manager = data.care_manager.strip()
        old_rec_ts = ensure_utc(golden.record_updated_at_utc)
        if old_rec_ts is None or contacted_utc > old_rec_ts:
            golden.record_updated_at_utc = contacted_utc
        flags = set(golden.data_flags_json or [])
        flags.discard("future_last_contact_at_quarantined")
        golden.data_flags_json = sorted(flags)
        golden.version += 1
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="outcome_applied",
            field_name="last_contact_at",
            old_ts=old_ts,
            new_ts=contacted_utc,
            reason=f"outcome={data.outcome}",
        )
    else:
        _audit(
            db,
            tenant_id,
            run_id,
            golden.golden_id,
            decision="outcome_kept_newer",
            field_name="last_contact_at",
            old_ts=old_ts,
            new_ts=contacted_utc,
            reason="existing_event_time_is_newer",
        )

    _refresh_golden_derived(golden)
    db.commit()
    return golden, False


def serialize_golden(db: Session, golden: GoldenMember) -> GoldenMemberOut:
    aliases = (
        db.execute(
            select(MemberAlias.source_member_key)
            .where(
                MemberAlias.tenant_id == golden.tenant_id,
                MemberAlias.golden_id == golden.golden_id,
            )
            .order_by(MemberAlias.source_member_key)
        )
        .scalars()
        .all()
    )
    claims = (
        db.execute(
            select(Claim)
            .where(
                Claim.tenant_id == golden.tenant_id,
                Claim.member_key.in_(aliases),
            )
            .order_by(Claim.service_date.desc())
        )
        .scalars()
        .all()
    )
    outcomes = (
        db.execute(
            select(Outcome)
            .where(
                Outcome.tenant_id == golden.tenant_id,
                Outcome.golden_id == golden.golden_id,
            )
            .order_by(Outcome.contacted_at_utc.desc())
            .limit(10)
        )
        .scalars()
        .all()
    )
    active_and_allowed = golden.enrollment_status == "active" and not golden.do_not_contact
    return GoldenMemberOut(
        golden_id=golden.golden_id,
        tenant_id=golden.tenant_id,
        canonical_member_key=golden.canonical_member_key,
        aliases=list(aliases),
        first_name=golden.first_name,
        last_name=golden.last_name,
        sex=golden.sex,
        birth_year=golden.birth_year,
        preferred_language=golden.preferred_language,
        phone=golden.display_phone or golden.phone,
        care_manager=golden.care_manager,
        risk_score=golden.risk_score,
        open_gaps=list(golden.open_gaps_json or []),
        last_contact_at=ensure_utc(golden.last_contact_at),
        last_contact_outcome=golden.last_contact_outcome,
        contact_prefs={
            "phone": golden.contact_phone,
            "sms": golden.contact_sms,
            "do_not_contact": golden.do_not_contact,
        },
        effective_channels={
            "phone": bool(golden.contact_phone and active_and_allowed),
            "sms": bool(golden.contact_sms and active_and_allowed),
        },
        enrollment_status=golden.enrollment_status,
        contactable=golden.contactable,
        suppression_reasons=list(golden.suppression_reasons_json or []),
        data_flags=list(golden.data_flags_json or []),
        priority_score=golden.priority_score,
        priority_reasons=list(golden.priority_reasons_json or []),
        version=golden.version,
        snapshot_date=golden.snapshot_date,
        record_updated_at=ensure_utc(golden.record_updated_at_utc),
        last_schema_version=golden.last_schema_version or "1",
        informational_claims=[
            {
                "code": c.code,
                "service_date": c.service_date,
                "received_date": c.received_date,
                "note": c.note,
                "closes_care_gap": c.closes_care_gap,
            }
            for c in claims
        ],
        recent_outcomes=[
            {
                "outcome": o.outcome,
                "care_manager": o.care_manager,
                "contacted_at_utc": ensure_utc(o.contacted_at_utc),
                "notes": o.notes,
            }
            for o in outcomes
        ],
    )


def get_golden_by_key(db: Session, tenant_id: str, member_key: str) -> GoldenMember | None:
    key = member_key.strip().upper()
    alias = db.execute(
        select(MemberAlias).where(
            MemberAlias.tenant_id == tenant_id,
            MemberAlias.source_member_key == key,
        )
    ).scalar_one_or_none()
    if alias is not None:
        return db.get(GoldenMember, alias.golden_id)
    return db.execute(
        select(GoldenMember).where(
            GoldenMember.tenant_id == tenant_id,
            GoldenMember.golden_id == key,
        )
    ).scalar_one_or_none()


def get_status_summary(db: Session) -> dict[str, Any]:
    tenants = db.execute(select(Tenant).order_by(Tenant.tenant_id)).scalars().all()
    tenant_stats: list[dict[str, Any]] = []
    for t in tenants:
        tid = t.tenant_id
        raw_total = db.scalar(select(func.count(RawEvent.id)).where(RawEvent.tenant_id == tid)) or 0
        v1_raw_total = (
            db.scalar(
                select(func.count(RawEvent.id)).where(
                    RawEvent.tenant_id == tid, RawEvent.schema_version == "1"
                )
            )
            or 0
        )
        v2_raw_total = (
            db.scalar(
                select(func.count(RawEvent.id)).where(
                    RawEvent.tenant_id == tid, RawEvent.schema_version == "2"
                )
            )
            or 0
        )
        golden_total = (
            db.scalar(select(func.count(GoldenMember.golden_id)).where(GoldenMember.tenant_id == tid))
            or 0
        )
        callable_total = (
            db.scalar(
                select(func.count(GoldenMember.golden_id)).where(
                    GoldenMember.tenant_id == tid, GoldenMember.contactable.is_(True)
                )
            )
            or 0
        )
        dnc_total = (
            db.scalar(
                select(func.count(GoldenMember.golden_id)).where(
                    GoldenMember.tenant_id == tid, GoldenMember.do_not_contact.is_(True)
                )
            )
            or 0
        )
        deceased_total = (
            db.scalar(
                select(func.count(GoldenMember.golden_id)).where(
                    GoldenMember.tenant_id == tid, GoldenMember.enrollment_status == "deceased"
                )
            )
            or 0
        )
        pending_total = (
            db.scalar(
                select(func.count(GoldenMember.golden_id)).where(
                    GoldenMember.tenant_id == tid, GoldenMember.enrollment_status == "pending"
                )
            )
            or 0
        )
        claims_total = db.scalar(select(func.count(Claim.id)).where(Claim.tenant_id == tid)) or 0
        dlq_total = (
            db.scalar(select(func.count(DeadLetterRecord.id)).where(DeadLetterRecord.tenant_id == tid))
            or 0
        )
        audit_total = (
            db.scalar(select(func.count(MergeAudit.id)).where(MergeAudit.tenant_id == tid)) or 0
        )
        tenant_stats.append(
            {
                "tenant_id": tid,
                "name": t.name,
                "raw_events": raw_total,
                "v1_raw_events": v1_raw_total,
                "v2_raw_events": v2_raw_total,
                "golden_members": golden_total,
                "callable_members": callable_total,
                "dnc_suppressed": dnc_total,
                "deceased_suppressed": deceased_total,
                "pending_enrollment": pending_total,
                "informational_claims": claims_total,
                "dead_letter_count": dlq_total,
                "audit_entries": audit_total,
            }
        )

    recent_runs = (
        db.execute(select(IngestRun).order_by(IngestRun.started_at.desc()).limit(10))
        .scalars()
        .all()
    )
    return {
        "service": "brightwater-mdm",
        "version": get_settings().service_version,
        "tenants": tenant_stats,
        "recent_runs": [
            {
                "run_id": r.run_id,
                "tenant_id": r.tenant_id,
                "source_name": r.source_name,
                "kind": r.kind,
                "schema_version": r.schema_version,
                "received": r.received_count,
                "inserted": r.inserted_count,
                "updated": r.updated_count,
                "merged": r.merged_count,
                "replayed": r.replayed_count,
                "quarantined": r.quarantined_count,
                "finished_at": ensure_utc(r.finished_at).isoformat() if r.finished_at else None,
            }
            for r in recent_runs
        ],
    }


def seed_default_data(
    db: Session,
    data_dir: Path | None = None,
    include_v2: bool = False,
) -> int:
    ensure_tenant(db, "brightwater", "Brightwater Community Health Plan")
    ensure_tenant(db, "demo-plan-b", "Demo Medicaid Plan B (Isolation Tenant)")
    db.commit()

    base = data_dir or Path(__file__).resolve().parent.parent / "data"
    existing_v1 = (
        db.scalar(
            select(func.count(RawEvent.id)).where(
                RawEvent.tenant_id == "brightwater",
                RawEvent.schema_version == "1",
            )
        )
        or 0
    )
    if existing_v1 == 0:
        for page_num in (1, 2, 3):
            page_path = base / f"members_page_{page_num}.json"
            if page_path.exists():
                payload = json.loads(page_path.read_text(encoding="utf-8"))
                ingest_members_payload(
                    db,
                    tenant_id="brightwater",
                    payload=payload,
                    source_name="orchard_members_api",
                )

        claims_path = base / "recent_claims.json"
        if claims_path.exists():
            claims_payload = json.loads(claims_path.read_text(encoding="utf-8"))
            ingest_claims_payload(
                db,
                tenant_id="brightwater",
                payload=claims_payload,
                source_name="orchard_claims_api",
            )

    if include_v2 and get_settings().accept_schema_v2:
        existing_v2 = (
            db.scalar(
                select(func.count(RawEvent.id)).where(
                    RawEvent.tenant_id == "brightwater",
                    RawEvent.schema_version == "2",
                )
            )
            or 0
        )
        v2_path = base / "members_v2_overlap.json"
        if existing_v2 == 0 and v2_path.exists():
            v2_payload = json.loads(v2_path.read_text(encoding="utf-8"))
            ingest_members_payload(
                db,
                tenant_id="brightwater",
                payload=v2_payload,
                source_name="orchard_members_api",
            )

    final_count = (
        db.scalar(
            select(func.count(GoldenMember.golden_id)).where(
                GoldenMember.tenant_id == "brightwater"
            )
        )
        or 0
    )
    log_event(
        logger,
        logging.INFO,
        "startup_seed_completed",
        event="startup_seed_completed",
        tenant_id="brightwater",
        golden_count=final_count,
    )
    return final_count


def rollback_v2_for_tenant(db: Session, tenant_id: str) -> dict[str, Any]:
    """Rebuild golden records for a tenant using only schema v1 raw events and local outcomes."""
    ensure_tenant(db, tenant_id)
    run_id = f"RBK-{uuid.uuid4().hex[:10].upper()}"
    settings = get_settings()

    v1_rows = (
        db.execute(
            select(RawEvent, IngestRun.snapshot_date)
            .join(IngestRun, RawEvent.run_id == IngestRun.run_id)
            .where(RawEvent.tenant_id == tenant_id, RawEvent.schema_version == "1")
            .order_by(RawEvent.id.asc())
        )
        .all()
    )

    db.execute(delete(MemberAlias).where(MemberAlias.tenant_id == tenant_id))
    db.execute(delete(GoldenMember).where(GoldenMember.tenant_id == tenant_id))
    db.flush()

    replayed_v1 = 0
    for raw_ev, snap_date in v1_rows:
        validated = MemberRecordIn.model_validate(raw_ev.payload_json).model_dump()
        rec = normalize_member_record(
            validated,
            snapshot_date=snap_date or settings.default_snapshot_date,
            now_utc=raw_ev.ingested_at,
        )
        alias = db.execute(
            select(MemberAlias).where(
                MemberAlias.tenant_id == tenant_id,
                MemberAlias.source_member_key == rec["member_key"],
            )
        ).scalar_one_or_none()
        if alias is not None:
            golden = db.get(GoldenMember, alias.golden_id)
            assert golden is not None
            _apply_merge(db, tenant_id, run_id, golden, rec, is_cross_key=False, match_reason="rollback_replay")
        else:
            matched_golden, match_reason = _find_blocking_match(
                db, tenant_id, run_id, raw_ev.source_name, rec, raw_ev.payload_json
            )
            if matched_golden is not None:
                _apply_merge(
                    db, tenant_id, run_id, matched_golden, rec, is_cross_key=True, match_reason=match_reason
                )
            else:
                _create_golden(db, tenant_id, run_id, rec)
        replayed_v1 += 1
        db.flush()

    # Re-link existing claims and re-apply local outcomes on top of restored v1 golden state.
    claims = db.execute(select(Claim).where(Claim.tenant_id == tenant_id)).scalars().all()
    for claim in claims:
        alias = db.execute(
            select(MemberAlias).where(
                MemberAlias.tenant_id == tenant_id,
                MemberAlias.source_member_key == claim.member_key,
            )
        ).scalar_one_or_none()
        claim.golden_id = alias.golden_id if alias else None

    outcomes = (
        db.execute(
            select(Outcome)
            .where(Outcome.tenant_id == tenant_id)
            .order_by(Outcome.contacted_at_utc.asc())
        )
        .scalars()
        .all()
    )
    reapplied_outcomes = 0
    for out in outcomes:
        alias = db.execute(
            select(MemberAlias).where(
                MemberAlias.tenant_id == tenant_id,
                MemberAlias.source_member_key == out.member_key,
            )
        ).scalar_one_or_none()
        if alias is None:
            continue
        golden = db.get(GoldenMember, alias.golden_id)
        if golden is None:
            continue
        out.golden_id = golden.golden_id
        if out.outcome in ("opt_out", "do_not_contact"):
            golden.do_not_contact = True
        contacted_utc = ensure_utc(out.contacted_at_utc)
        old_ts = ensure_utc(golden.event_time_utc)
        if contacted_utc is not None and (old_ts is None or contacted_utc > old_ts):
            golden.last_contact_at = contacted_utc
            golden.event_time_utc = contacted_utc
            golden.last_contact_outcome = out.outcome
            if out.care_manager:
                golden.care_manager = out.care_manager.strip()
        old_rec_ts = ensure_utc(golden.record_updated_at_utc)
        if contacted_utc is not None and (old_rec_ts is None or contacted_utc > old_rec_ts):
            golden.record_updated_at_utc = contacted_utc
        _refresh_golden_derived(golden)
        reapplied_outcomes += 1

    golden_count = (
        db.scalar(select(func.count(GoldenMember.golden_id)).where(GoldenMember.tenant_id == tenant_id))
        or 0
    )
    db.commit()
    log_event(
        logger,
        logging.INFO,
        "v2_rollback_completed",
        event="v2_rollback_completed",
        tenant_id=tenant_id,
        run_id=run_id,
        replayed=replayed_v1,
        golden_count=golden_count,
    )
    return {
        "run_id": run_id,
        "tenant_id": tenant_id,
        "replayed_v1_events": replayed_v1,
        "reapplied_outcomes": reapplied_outcomes,
        "golden_members": golden_count,
    }
