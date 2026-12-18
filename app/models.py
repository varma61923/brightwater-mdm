from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

JsonType = JSON().with_variant(JSONB, "postgresql")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Tenant(Base):
    __tablename__ = "tenants"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class IngestRun(Base):
    __tablename__ = "ingest_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source_name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # members | claims
    schema_version: Mapped[str] = mapped_column(String(16), default="1", nullable=False)
    snapshot_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    received_count: Mapped[int] = mapped_column(Integer, default=0)
    inserted_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, default=0)
    merged_count: Mapped[int] = mapped_column(Integer, default=0)
    replayed_count: Mapped[int] = mapped_column(Integer, default=0)
    quarantined_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RawEvent(Base):
    __tablename__ = "raw_events"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "source_name",
            "member_key",
            "content_hash",
            name="uq_raw_event_idempotency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source_name: Mapped[str] = mapped_column(String(128), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(16), index=True, default="1", nullable=False)
    member_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_time_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payload_json: Mapped[dict] = mapped_column(JsonType, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GoldenMember(Base):
    __tablename__ = "golden_members"
    __table_args__ = (
        Index("ix_golden_tenant_worklist", "tenant_id", "contactable", "priority_score"),
        Index(
            "ix_golden_blocking",
            "tenant_id",
            "norm_last_name",
            "birth_year",
            "phone",
        ),
    )

    golden_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    canonical_member_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    first_name: Mapped[str] = mapped_column(String(128), nullable=False)
    last_name: Mapped[str] = mapped_column(String(128), nullable=False)
    norm_first_name: Mapped[str] = mapped_column(String(128), nullable=False)
    norm_last_name: Mapped[str] = mapped_column(String(128), nullable=False)
    sex: Mapped[str] = mapped_column(String(16), default="U", nullable=False)
    birth_year: Mapped[int] = mapped_column(Integer, nullable=False)
    preferred_language: Mapped[str] = mapped_column(String(16), default="en")
    phone: Mapped[str] = mapped_column(String(32), default="")
    display_phone: Mapped[str] = mapped_column(String(32), default="")
    care_manager: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    risk_score: Mapped[float] = mapped_column(Float, nullable=False)
    open_gaps_json: Mapped[list] = mapped_column(JsonType, default=list)
    last_contact_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_contact_outcome: Mapped[str | None] = mapped_column(String(64), nullable=True)
    contact_phone: Mapped[bool] = mapped_column(Boolean, default=True)
    contact_sms: Mapped[bool] = mapped_column(Boolean, default=False)
    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False)
    enrollment_status: Mapped[str] = mapped_column(String(32), default="active")
    snapshot_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    contactable: Mapped[bool] = mapped_column(Boolean, index=True, default=True)
    suppression_reasons_json: Mapped[list] = mapped_column(JsonType, default=list)
    data_flags_json: Mapped[list] = mapped_column(JsonType, default=list)
    priority_score: Mapped[float] = mapped_column(Float, index=True, default=0.0)
    priority_reasons_json: Mapped[list] = mapped_column(JsonType, default=list)
    event_time_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    record_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_schema_version: Mapped[str] = mapped_column(String(16), default="1", nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MemberAlias(Base):
    __tablename__ = "member_aliases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "source_member_key", name="uq_tenant_member_alias"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source_member_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    golden_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    match_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Claim(Base):
    __tablename__ = "claims"
    __table_args__ = (
        UniqueConstraint("tenant_id", "content_hash", name="uq_claim_tenant_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    member_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    golden_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    service_date: Mapped[str] = mapped_column(String(16), nullable=False)
    received_date: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str] = mapped_column(String(128), default="informational")
    closes_care_gap: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Outcome(Base):
    __tablename__ = "outcomes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_outcome_idempotency"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    golden_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    member_key: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome: Mapped[str] = mapped_column(String(64), nullable=False)
    care_manager: Mapped[str | None] = mapped_column(String(128), nullable=True)
    contacted_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DeadLetterRecord(Base):
    __tablename__ = "dead_letter_records"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "source_name", "content_hash", "reason", name="uq_dlq_dedupe"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source_name: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_payload_json: Mapped[dict] = mapped_column(JsonType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MergeAudit(Base):
    __tablename__ = "merge_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    golden_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    decision: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    field_name: Mapped[str] = mapped_column(String(64), default="record")
    old_event_time_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    new_event_time_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
