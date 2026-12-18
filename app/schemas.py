from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ContactPrefsIn(BaseModel):
    phone: bool = False
    sms: bool = False
    do_not_contact: bool = False


class MemberRecordIn(BaseModel):
    """Orchard Member API v1 record shape."""

    member_key: str = Field(..., min_length=3, max_length=64)
    first_name: str = Field(..., min_length=1, max_length=128)
    last_name: str = Field(..., min_length=1, max_length=128)
    sex: str = Field(default="U", min_length=1, max_length=16)
    birth_year: int = Field(..., ge=1900, le=2026)
    preferred_language: str = Field(default="en", min_length=2, max_length=16)
    phone: str = Field(default="", max_length=32)
    care_manager: str = Field(..., min_length=1, max_length=128)
    risk_score: float = Field(..., ge=0.0, le=50.0)
    open_gaps: list[str] = Field(default_factory=list)
    last_contact_at: str | None = None
    last_contact_outcome: str | None = None
    contact_prefs: ContactPrefsIn
    enrollment_status: Literal["active", "pending", "deceased"]


class V2NameIn(BaseModel):
    given: str = Field(..., min_length=1, max_length=128)
    family: str = Field(..., min_length=1, max_length=128)


class V2ContactIn(BaseModel):
    phone: str = Field(default="", max_length=32)
    language: str = Field(default="en", min_length=2, max_length=16)


class V2AssignmentIn(BaseModel):
    care_manager: str = Field(..., min_length=1, max_length=128)


class V2RiskIn(BaseModel):
    score: float = Field(..., ge=0.0, le=50.0)


class V2GapIn(BaseModel):
    measure: str = Field(..., min_length=1, max_length=32)
    status: Literal["open", "closed"]


class V2LastContactIn(BaseModel):
    at: str | None = None
    outcome: str | None = None


class V2ConsentIn(BaseModel):
    outreach: Literal["granted", "revoked"]


class V2EnrollmentIn(BaseModel):
    status: Literal["active", "pending", "deceased"]


class MemberRecordV2In(BaseModel):
    """Orchard Member API v2 record shape."""

    member_id: str = Field(..., min_length=3, max_length=64)
    name: V2NameIn
    birth_year: int = Field(..., ge=1900, le=2026)
    sex: str | None = Field(default=None, min_length=1, max_length=16)
    contact: V2ContactIn
    assignment: V2AssignmentIn
    risk: V2RiskIn
    gaps: list[V2GapIn] = Field(default_factory=list)
    last_contact: V2LastContactIn = Field(default_factory=V2LastContactIn)
    consent: V2ConsentIn
    enrollment: V2EnrollmentIn
    record_updated_at: str
    schema_version: str | None = "2"


class ClaimRecordIn(BaseModel):
    member_key: str = Field(..., min_length=3, max_length=64)
    code: str = Field(..., min_length=1, max_length=64)
    service_date: str = Field(..., min_length=8, max_length=16)
    received_date: str = Field(..., min_length=8, max_length=16)
    note: str = Field(default="informational", max_length=128)


class OutcomeIn(BaseModel):
    member_key: str = Field(..., min_length=3, max_length=64)
    outcome: Literal[
        "reached",
        "voicemail",
        "no_answer",
        "wrong_number",
        "opt_out",
        "do_not_contact",
        "scheduled_screening",
    ]
    contacted_at: str
    care_manager: str | None = None
    idempotency_key: str | None = None
    notes: str | None = None


class ClaimOut(BaseModel):
    code: str
    service_date: str
    received_date: str
    note: str
    closes_care_gap: bool


class OutcomeOut(BaseModel):
    outcome: str
    care_manager: str | None
    contacted_at_utc: datetime
    notes: str | None


class GoldenMemberOut(BaseModel):
    golden_id: str
    tenant_id: str
    canonical_member_key: str
    aliases: list[str]
    first_name: str
    last_name: str
    sex: str
    birth_year: int
    preferred_language: str
    phone: str
    care_manager: str
    risk_score: float
    open_gaps: list[str]
    last_contact_at: datetime | None
    last_contact_outcome: str | None
    contact_prefs: dict[str, bool]
    effective_channels: dict[str, bool]
    enrollment_status: str
    contactable: bool
    suppression_reasons: list[str]
    data_flags: list[str]
    priority_score: float
    priority_reasons: list[str]
    version: int
    snapshot_date: str | None
    record_updated_at: datetime | None = None
    last_schema_version: str = "1"
    informational_claims: list[ClaimOut] = Field(default_factory=list)
    recent_outcomes: list[OutcomeOut] = Field(default_factory=list)


class IngestSummaryOut(BaseModel):
    run_id: str
    tenant_id: str
    source_name: str
    schema_version: str = "1"
    received: int
    inserted: int
    updated: int
    merged: int
    replayed: int
    quarantined: int
