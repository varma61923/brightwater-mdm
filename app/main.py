from __future__ import annotations

import html
import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import SessionLocal, check_db_ready, get_db, init_db
from app.logging_utils import get_logger, log_event
from app.merge import (
    get_golden_by_key,
    get_status_summary,
    ingest_claims_payload,
    ingest_members_payload,
    record_outcome,
    rollback_v2_to_v1,
    seed_default_data,
    serialize_golden,
    set_v2_enabled,
)
from app.metrics import metrics
from app.models import DeadLetterRecord, GoldenMember, MergeAudit, RawEvent
from app.schemas import GoldenMemberOut, IngestSummaryOut, OutcomeIn

logger = get_logger("brightwater.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if get_settings().auto_seed_on_startup:
        with SessionLocal() as db:
            seed_default_data(db)
    yield


app = FastAPI(
    title="Brightwater Member Ingest & Merge Service",
    version=get_settings().service_version,
    description=(
        "Tenant-isolated, idempotent golden-record service supporting Orchard v1 & v2 overlap "
        "ingestion, event-time merging, strict opt-out/deceased suppression, rollback, DLQ, and audit."
    ),
    lifespan=lifespan,
)


@app.middleware("http")
async def structured_logging_middleware(request: Request, call_next):
    request_id = uuid.uuid4().hex[:12]
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = request_id
        return response
    finally:
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        route = request.scope.get("route")
        route_template = getattr(route, "path", "unmatched")
        metrics.inc(
            "brightwater_http_requests_total",
            method=request.method,
            route=route_template,
            status=str(status_code),
        )
        log_event(
            logger,
            logging.INFO,
            "http_request",
            event="http_request",
            request_id=request_id,
            method=request.method,
            route=route_template,
            status_code=status_code,
            duration_ms=duration_ms,
        )


def resolve_tenant(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    x_tenant_id: str | None = Header(default=None),
) -> str:
    token: str | None = None
    if x_api_key:
        token = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()

    if not token:
        raise HTTPException(status_code=401, detail="Missing API key or Bearer token")

    tenant_id = get_settings().tenant_api_keys.get(token)
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if x_tenant_id and x_tenant_id.strip() != tenant_id:
        raise HTTPException(status_code=403, detail="Tenant header does not match credential scope")
    return tenant_id


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/admin/status", status_code=302)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
def readyz(response: Response, db: Session = Depends(get_db)) -> dict[str, str]:
    if not check_db_ready(db):
        response.status_code = 503
        return {"status": "not_ready"}
    return {"status": "ready"}


@app.get("/metrics", response_class=PlainTextResponse)
def get_metrics(db: Session = Depends(get_db)) -> str:
    v1_count = db.scalar(select(func.count(RawEvent.id)).where(RawEvent.schema_version == "1")) or 0
    v2_count = db.scalar(select(func.count(RawEvent.id)).where(RawEvent.schema_version == "2")) or 0
    gauges = {
        "brightwater_golden_members_total": db.scalar(select(func.count(GoldenMember.golden_id)))
        or 0,
        "brightwater_raw_events_total": db.scalar(select(func.count(RawEvent.id))) or 0,
        'brightwater_raw_events_by_version_total{schema_version="1"}': v1_count,
        'brightwater_raw_events_by_version_total{schema_version="2"}': v2_count,
        "brightwater_dlq_total": db.scalar(select(func.count(DeadLetterRecord.id))) or 0,
        "brightwater_audit_total": db.scalar(select(func.count(MergeAudit.id))) or 0,
    }
    return metrics.render_prometheus(db_gauges=gauges)


@app.get("/admin/status", response_model=None)
def admin_status(
    request: Request,
    output_format: str | None = Query(default=None, alias="format"),
    db: Session = Depends(get_db),
) -> Any:
    summary = get_status_summary(db)
    accept = request.headers.get("accept", "")
    wants_json = output_format == "json" or (
        "application/json" in accept and "text/html" not in accept
    )
    if wants_json:
        return summary

    rows = []
    for t in summary["tenants"]:
        v2_badge = "on" if t["v2_ingest_enabled"] else "halted"
        rows.append(
            "<tr>"
            f"<td><strong>{html.escape(t['tenant_id'])}</strong><br><small>{html.escape(t['name'])}</small></td>"
            f"<td>{t['v1_events']} / {t['v2_events']} ({v2_badge})</td>"
            f"<td>{t['golden_members']}</td>"
            f"<td>{t['callable_members']}</td>"
            f"<td>{t['dnc_suppressed']}</td>"
            f"<td>{t['deceased_suppressed']}</td>"
            f"<td>{t['pending_enrollment']}</td>"
            f"<td>{t['informational_claims']}</td>"
            f"<td>{t['dead_letter_count']}</td>"
            f"<td>{t['audit_entries']}</td>"
            "</tr>"
        )

    run_rows = []
    for r in summary["recent_runs"]:
        run_rows.append(
            "<tr>"
            f"<td>{html.escape(r['run_id'])}</td>"
            f"<td>{html.escape(r['tenant_id'])}</td>"
            f"<td>{html.escape(r['kind'])} (v{html.escape(r['schema_version'])})</td>"
            f"<td>{r['received']}</td>"
            f"<td>{r['inserted']}</td>"
            f"<td>{r['updated']}</td>"
            f"<td>{r['merged']}</td>"
            f"<td>{r['replayed']}</td>"
            f"<td>{r['quarantined']}</td>"
            "</tr>"
        )

    page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Brightwater MDM — Admin Status</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 2rem; color: #1a202c; background: #f8fafc; }}
    h1 {{ margin-bottom: 0.25rem; }}
    .sub {{ color: #4a5568; margin-bottom: 1.5rem; }}
    table {{ border-collapse: collapse; width: 100%; background: #fff; margin: 1rem 0 2rem; box-shadow: 0 1px 2px rgba(0,0,0,0.06); }}
    th, td {{ border: 1px solid #e2e8f0; padding: 0.55rem 0.75rem; text-align: left; font-size: 0.9rem; }}
    th {{ background: #edf2f7; }}
    a {{ color: #2b6cb0; text-decoration: none; margin-right: 1rem; }}
    .badge {{ display: inline-block; padding: 0.15rem 0.5rem; background: #c6f6d5; color: #22543d; border-radius: 999px; font-size: 0.8rem; }}
  </style>
</head>
<body>
  <h1>Brightwater Member Ingest &amp; Merge <span class="badge">v1 + v2 ready</span></h1>
  <p class="sub">Aggregate non-PHI operational status · v{html.escape(summary['version'])} ·
    <a href="/docs">OpenAPI Docs</a>
    <a href="/admin/status?format=json">JSON Status</a>
    <a href="/metrics">Metrics</a>
    <a href="/readyz">Readiness</a>
  </p>
  <h2>Tenant Summary</h2>
  <table>
    <thead>
      <tr>
        <th>Tenant</th><th>Raw Events (v1 / v2)</th><th>Golden</th><th>Callable</th>
        <th>DNC</th><th>Deceased</th><th>Pending</th><th>Claims</th><th>DLQ</th><th>Audit</th>
      </tr>
    </thead>
    <tbody>{''.join(rows) or '<tr><td colspan="10">No tenants yet.</td></tr>'}</tbody>
  </table>
  <h2>Recent Ingest Runs</h2>
  <table>
    <thead>
      <tr>
        <th>Run ID</th><th>Tenant</th><th>Kind / Schema</th><th>Received</th>
        <th>Inserted</th><th>Updated</th><th>Merged</th><th>Replayed</th><th>DLQ</th>
      </tr>
    </thead>
    <tbody>{''.join(run_rows) or '<tr><td colspan="9">No runs yet.</td></tr>'}</tbody>
  </table>
</body>
</html>"""
    return HTMLResponse(content=page)


def _handle_member_ingest(
    payload: dict[str, Any],
    source_name: str | None,
    tenant_id: str,
    db: Session,
) -> IngestSummaryOut:
    try:
        run = ingest_members_payload(db, tenant_id=tenant_id, payload=payload, source_name=source_name)
    except PermissionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return IngestSummaryOut(
        run_id=run.run_id,
        tenant_id=run.tenant_id,
        source_name=run.source_name,
        schema_version=run.schema_version,
        received=run.received_count,
        inserted=run.inserted_count,
        updated=run.updated_count,
        merged=run.merged_count,
        replayed=run.replayed_count,
        quarantined=run.quarantined_count,
    )


@app.post("/v1/ingest/members", response_model=IngestSummaryOut)
def ingest_members_v1_or_v2(
    payload: dict[str, Any],
    source_name: str | None = Query(default=None, max_length=128),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> IngestSummaryOut:
    return _handle_member_ingest(payload, source_name, tenant_id, db)


@app.post("/v2/ingest/members", response_model=IngestSummaryOut)
def ingest_members_v2(
    payload: dict[str, Any],
    source_name: str | None = Query(default=None, max_length=128),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> IngestSummaryOut:
    return _handle_member_ingest(payload, source_name, tenant_id, db)


@app.post("/v1/admin/rollback/v2")
def admin_rollback_v2(
    disable_v2: bool = Query(default=True),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return rollback_v2_to_v1(db, tenant_id=tenant_id, disable_v2=disable_v2)


@app.post("/v1/admin/v2/enable")
def admin_enable_v2(
    enabled: bool = Query(default=True),
    tenant_id: str = Depends(resolve_tenant),
) -> dict[str, Any]:
    set_v2_enabled(tenant_id, enabled)
    return {"tenant_id": tenant_id, "v2_ingest_enabled": enabled}


@app.post("/v1/ingest/claims", response_model=IngestSummaryOut)
def ingest_claims(
    payload: dict[str, Any],
    source_name: str = Query(default="orchard_claims_api", max_length=128),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> IngestSummaryOut:
    try:
        run = ingest_claims_payload(db, tenant_id=tenant_id, payload=payload, source_name=source_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return IngestSummaryOut(
        run_id=run.run_id,
        tenant_id=run.tenant_id,
        source_name=run.source_name,
        schema_version=run.schema_version,
        received=run.received_count,
        inserted=run.inserted_count,
        updated=run.updated_count,
        merged=run.merged_count,
        replayed=run.replayed_count,
        quarantined=run.quarantined_count,
    )


@app.post("/v1/outcomes")
def submit_outcome(
    body: OutcomeIn,
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        golden, replayed = record_outcome(db, tenant_id=tenant_id, data=body)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"replayed": replayed, "member": serialize_golden(db, golden)}


@app.get("/v1/members/{member_key}", response_model=GoldenMemberOut)
def lookup_member(
    member_key: str,
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> GoldenMemberOut:
    golden = get_golden_by_key(db, tenant_id=tenant_id, member_key=member_key)
    if golden is None:
        raise HTTPException(status_code=404, detail="Member not found")
    return serialize_golden(db, golden)


@app.get("/v1/members")
def search_members(
    care_manager: str | None = Query(default=None),
    enrollment_status: str | None = Query(default=None),
    gap: str | None = Query(default=None),
    preferred_language: str | None = Query(default=None),
    include_suppressed: bool = Query(default=False),
    include_pending: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(GoldenMember).where(GoldenMember.tenant_id == tenant_id)
    if care_manager:
        stmt = stmt.where(func.lower(GoldenMember.care_manager).contains(care_manager.strip().lower()))
    if enrollment_status:
        stmt = stmt.where(GoldenMember.enrollment_status == enrollment_status.strip().lower())
    if preferred_language:
        stmt = stmt.where(GoldenMember.preferred_language == preferred_language.strip().lower())
    if not include_suppressed:
        stmt = stmt.where(GoldenMember.do_not_contact.is_(False))
        stmt = stmt.where(GoldenMember.enrollment_status != "deceased")
    if not include_pending and not enrollment_status:
        stmt = stmt.where(GoldenMember.enrollment_status != "pending")

    rows = db.execute(
        stmt.order_by(GoldenMember.priority_score.desc(), GoldenMember.canonical_member_key.asc())
    ).scalars().all()

    if gap:
        target_gap = gap.strip().upper()
        rows = [r for r in rows if target_gap in (r.open_gaps_json or [])]

    total = len(rows)
    page_rows = rows[offset : offset + limit]
    return {
        "tenant_id": tenant_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "data": [serialize_golden(db, r).model_dump(mode="json") for r in page_rows],
    }


@app.get("/v1/worklist")
def get_worklist(
    care_manager: str | None = Query(default=None),
    gap: str | None = Query(default=None),
    preferred_language: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(GoldenMember).where(
        GoldenMember.tenant_id == tenant_id,
        GoldenMember.contactable.is_(True),
    )
    if care_manager:
        stmt = stmt.where(func.lower(GoldenMember.care_manager).contains(care_manager.strip().lower()))
    if preferred_language:
        stmt = stmt.where(GoldenMember.preferred_language == preferred_language.strip().lower())

    rows = db.execute(
        stmt.order_by(GoldenMember.priority_score.desc(), GoldenMember.canonical_member_key.asc())
    ).scalars().all()

    if gap:
        target_gap = gap.strip().upper()
        rows = [r for r in rows if target_gap in (r.open_gaps_json or [])]

    total = len(rows)
    page_rows = rows[offset : offset + limit]
    return {
        "tenant_id": tenant_id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "data": [serialize_golden(db, r).model_dump(mode="json") for r in page_rows],
    }


@app.get("/v1/admin/dead-letters")
def list_dead_letters(
    reason: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(DeadLetterRecord).where(DeadLetterRecord.tenant_id == tenant_id)
    if reason:
        stmt = stmt.where(DeadLetterRecord.reason == reason.strip())
    rows = db.execute(stmt.order_by(DeadLetterRecord.created_at.desc()).limit(limit)).scalars().all()
    return {
        "tenant_id": tenant_id,
        "total": len(rows),
        "data": [
            {
                "id": r.id,
                "run_id": r.run_id,
                "source_name": r.source_name,
                "reason": r.reason,
                "detail": r.detail,
                "raw_payload": r.raw_payload_json,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@app.get("/v1/admin/audit")
def list_audit(
    golden_id: str | None = Query(default=None),
    decision: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    tenant_id: str = Depends(resolve_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(MergeAudit).where(MergeAudit.tenant_id == tenant_id)
    if golden_id:
        stmt = stmt.where(MergeAudit.golden_id == golden_id.strip())
    if decision:
        stmt = stmt.where(MergeAudit.decision == decision.strip())
    rows = db.execute(stmt.order_by(MergeAudit.id.desc()).limit(limit)).scalars().all()
    return {
        "tenant_id": tenant_id,
        "total": len(rows),
        "data": [
            {
                "id": r.id,
                "run_id": r.run_id,
                "golden_id": r.golden_id,
                "decision": r.decision,
                "field_name": r.field_name,
                "old_event_time_utc": r.old_event_time_utc.isoformat() if r.old_event_time_utc else None,
                "new_event_time_utc": r.new_event_time_utc.isoformat() if r.new_event_time_utc else None,
                "reason": r.reason,
            }
            for r in rows
        ],
    }
