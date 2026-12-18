# Brightwater Member Ingest & Merge Service

Backend MDM service that ingests paginated Orchard Health Systems member exports (**both v1 and v2 schemas during overlap**) and claims exports, resolves duplicate identities into golden member records using event-time survivorship, strictly suppresses opted-out and deceased members, and exposes a tenant-isolated outreach API with PHI-free structured logging.

## Stack & Auth Choices
- **FastAPI + Pydantic v2 + SQLAlchemy 2 + PostgreSQL** (SQLite fallback for local tests): ACID transactions keep golden records, idempotency keys, aliases, DLQ rows, and audit entries consistent; composite indexes serve `<200 ms` p95 lookups at low monthly cost.
- **Auth**: Tenant-scoped `X-API-Key` or `Authorization: Bearer <token>` header resolved to a single `tenant_id` (plus mismatch rejection if `X-Tenant-ID` disagrees).
  - Synthetic demo keys (enabled only when `ALLOW_DEMO_KEYS=true`):
    - `brightwater`: `bw-demo-key-brightwater`
    - `demo-plan-b`: `bw-demo-key-plan-b`
  - `/healthz`, `/readyz`, `/metrics`, and aggregate-only `/admin/status` contain zero PHI.

## Run Locally
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -v
uvicorn app.main:app --reload
```
Open `http://localhost:8000/admin/status` or `http://localhost:8000/docs`.

### Docker
```bash
docker build -t brightwater-mdm .
docker run -p 8000:8000 brightwater-mdm
```

## Orchard v2 Schema Migration & Overlap Handling
- **Dual-version ingestion:** `POST /v1/ingest/members` (auto-detecting `schema_version="2"` / `records[]`) and `POST /v2/ingest/members` adapt v2 nested payloads (`member_id`, `name.{given,family}`, `contact.{phone,language}`, `assignment.care_manager`, `risk.score`, `gaps[{measure,status}]`, `last_contact.{at,outcome}`, `consent.outreach`, `enrollment.status`, `record_updated_at`) into the canonical merge pipeline while preserving v1 ingestion until cutoff (`2026-12-17 06:00 US Central`).
- **Overlap safeguards:**
  - Case-normalizes early lowercase v2 IDs (`syn-m-771205` -> `SYN-M-771205`).
  - Separates record-level freshness (`record_updated_at`) from outreach contact freshness (`last_contact_at`) so duplicate v2 updates (`SYN-M-999374`) converge deterministically regardless of arrival order without clobbering newer outreach timestamps.
  - Enforces sticky `do_not_contact` (`consent.outreach="revoked"` on `SYN-M-659317`) and sticky `deceased` (`SYN-M-231497` stays suppressed even when a stale v2 row says `active`/`granted`).
  - Filters `gaps[]` to `status=="open"` (`COL-E` closed on `SYN-M-771205`), maps `left_voicemail -> voicemail`, preserves v1 `sex` and `contact_prefs.phone/sms` when v2 omits them, defaults missing channel flags on new v2-only members to `false` (never assuming outreach permission from a missing flag), and keeps all unchanged v1 members intact.
- **Observability & Rollback:** Per-version counts appear in `/admin/status` and `/metrics` (`brightwater_raw_events_by_version_total{schema_version="1"|"2"}`). If v2 is bad, `POST /v1/admin/rollback/v2` halts v2 ingestion (`503`) and rebuilds golden records cleanly from immutable `schema_version="1"` `raw_events`.

## API Endpoints
- `GET /healthz`, `GET /readyz`, `GET /metrics`, `GET /admin/status` (`?format=json`)
- `POST /v1/ingest/members` & `POST /v2/ingest/members` — ingest v1 or v2 member exports
- `POST /v1/ingest/claims` — ingest claims (`recent_claims.json`)
- `POST /v1/outcomes` — persist outreach outcomes idempotently
- `GET /v1/members/{member_key}` — lookup golden record by canonical key or merged alias
- `GET /v1/members` — filter by `care_manager`, `gap`, `preferred_language`, `enrollment_status`
- `GET /v1/worklist` — prioritised callable outreach list (`priority_score DESC`, excludes DNC/deceased/pending)
- `POST /v1/admin/rollback/v2` & `POST /v1/admin/v2/enable` — halt v2 and rebuild from v1 raw events
- `GET /v1/admin/dead-letters` & `GET /v1/admin/audit` — tenant-scoped DLQ and merge audit trail

## Data Issues Found & How Handled
1. **v1 Cross-key nickname duplicates** (`115 -> 112` golden): `Cliff/Clifford Kowalczyk`, `Michael/Mike Kimura`, `Lola/Dolores Quinones` merged via nickname map + deterministic blocking.
2. **Future-dated v1 timestamps relative to `snapshot_date` (`2026-12-10`)**: `SYN-M-952097` and `SYN-M-093175` quarantined in DLQ while preserving members.
3. **Contradictory DNC flags & deceased suppression**: `do_not_contact` and `deceased` hard-override channel flags and active status.
4. **v2 overlap issues (`members_v2_overlap.json`)**: lowercase `syn-m-771205`, `gaps[].status="closed"`, `left_voicemail`, `-06:00` offset, omitted `sex` & channel flags, revoked consent (`SYN-M-659317`), stale `active` row for deceased `SYN-M-231497`, two conflicting rows for `SYN-M-999374`, and net-new `SYN-M-120388`.
5. **Informational claims**: 4 claims attached for context without closing `CBP`/`COL-E` gaps.
