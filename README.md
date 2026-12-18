# Brightwater Member Ingest & Merge Service

Backend MDM service that ingests paginated Orchard Health Systems member and claims exports, resolves duplicate identities into golden member records using event-time survivorship, strictly suppresses opted-out and deceased members, and exposes a tenant-isolated outreach API with PHI-free structured logging.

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

### Vercel
`vercel.json` and `api/index.py` route all paths to the FastAPI ASGI app. Attach a managed PostgreSQL database (e.g., Neon via Vercel Marketplace) so `DATABASE_URL` / `POSTGRES_URL` is set across serverless invocations; if unset on Vercel, the app falls back to `/tmp/brightwater.db` (ephemeral per instance). Set `AUTO_SEED_ON_STARTUP=true`, `ALLOW_DEMO_KEYS=true`, and `DEFAULT_SNAPSHOT_DATE=2026-12-10` in Vercel Environment Variables.

## API Endpoints
- `GET /healthz`, `GET /readyz`, `GET /metrics`, `GET /admin/status` (`?format=json` supported)
- `POST /v1/ingest/members` — ingest a paginated member export (supports both v1 `data[]` and v2 `records[]` payloads during overlap)
- `POST /v1/ingest/claims` — ingest claims (`recent_claims.json` shape)
- `POST /v1/outcomes` — persist outreach outcomes idempotently (implements the endpoint noted in `metadata.json`)
- `GET /v1/members/{member_key}` — lookup golden record by canonical key or merged alias
- `GET /v1/members` — search/filter by `care_manager`, `gap`, `preferred_language`, `enrollment_status` (`include_suppressed=false`, `include_pending=false` by default)
- `GET /v1/worklist` — prioritised callable outreach list (`priority_score DESC`, excludes DNC/deceased/pending)
- `GET /v1/admin/dead-letters` — tenant-scoped quarantine / DLQ records
- `GET /v1/admin/audit` — tenant-scoped merge decision audit trail
- `POST /v1/admin/rollback-v2` — rebuild tenant golden records from v1 raw events + local outcomes (pair with `ACCEPT_SCHEMA_V2=false`)

## Assumptions
- Freshness target: 15-minute micro-batch; `<200 ms` p95 lookups for 21 care managers (~546 calls/day).
- Cost target: ~$150/month single managed PostgreSQL instance with read replica headroom (to confirm with Finance).
- Compliance: strict `do_not_contact` and `deceased` suppression by default with no one-time override (to confirm channel-specific rules and retention with Colleen Thorne).
- Identity matching: deterministic blocking on `(last_name, birth_year, sex, phone)` plus nickname equivalence map; fuzzy similarity `>=0.90` auto-merges, `0.75–0.89` quarantines to DLQ for steward review.
- Claims: records labeled `"informational"` attach for context and never auto-close `CBP` or `COL-E` gaps (to confirm clinical closure codes with Quality Ops).

## Data Issues Found & How Handled
1. **3 cross-key nickname duplicates** (`115 raw -> 112 golden`):
   - `SYN-M-806467` (`Cliff Kowalczyk`, `active`, `Chandra P.`, `2026-09-03`) ↔ `SYN-M-093175` (`Clifford Kowalczyk`, `pending`, `Ito M.`, `2026-12-15` future): merged via nickname map + blocking key; valid timestamp and `active` status win; canonical name `Clifford` kept.
   - `SYN-M-068097` (`Michael Kimura`, `Brooks T.`) ↔ `SYN-M-088177` (`Mike Kimura`, `Gomez L.`): merged; deterministic order-independent tie-break selects `Michael` + `Brooks T.`.
   - `SYN-M-100476` (`Lola Quinones`) ↔ `SYN-M-647456` (`Dolores Quinones`): merged (edit distance alone misses `Lola`/`Dolores`).
2. **Future-dated timestamps relative to `snapshot_date` (`2026-12-10`)**: `SYN-M-952097` (`2026-12-12T06:00:00Z`) and `SYN-M-093175` (`2026-12-15T06:00:00Z`). Compared against `snapshot_date` rather than wall clock; quarantined in DLQ while keeping members intact and ignoring future timestamps during merge ordering.
3. **Contradictory `contact_prefs` on DNC records**: `SYN-M-423710` sets `phone: true` with `do_not_contact: true`; 3 others set `sms: true` with `do_not_contact: true`. `do_not_contact` hard-overrides channel flags (7 DNC + 3 deceased + 4 pending suppressed → 98 callable).
4. **Mixed UTC offsets & DST mismatch**: 23 timestamps use `-05:00` or `-06:00` (including offsets inconsistent with Central DST dates); parsed via explicit offset into UTC.
5. **Unordered `open_gaps` arrays**: `["CBP", "COL-E"]` vs `["COL-E", "CBP"]` sorted before SHA-256 hashing so reordering never triggers false updates.
6. **Shared phone numbers & same-name non-duplicates**: unrelated members share numbers like `(216) 555-0123`, `0124`, `0172`, and names like `Darnell Huang` (1948 vs 1974). Strict blocking avoids false PHI merges.
7. **Informational claims**: 4 claims (`AWV`, `FLU`, two `A1C-LAB`, including one for DNC member `SYN-M-844448`) attached for context without closing `CBP`/`COL-E` gaps.
8. **Synthetic quirks**: non-`en`/`es` languages (`ht`, `zh`, `vi`) preserved for routing; fictional `(216) 555-01xx` phones and name/sex mismatches accepted without rejection.

## Priority Scoring
For callable (`active`, non-DNC, open gaps) members:
`score = 20 * risk_score + 15 * len(open_gaps) + recency_bonus + channel_adj`
- `recency_bonus`: `+25` if never contacted (`null`, unquarantined); `0` if timestamp quarantined; else `min(25, days_since_contact / 3)`.
- `channel_adj`: `-15` for `wrong_number` without SMS (`-5` if SMS allowed); `+5` for `voicemail`/`no_answer` after `>=14` days.

## Cut List (Deferred Past Stage 2)
- Async Kafka/SQS queue workers and S3 raw landing layer (see architecture note).
- Steward UI for reviewing DLQ matches, manual merge/unmerge splits.
- Source API puller honoring `5 req/s` rate limiting and HTTP `429` `Retry-After` headers.
- PostgreSQL row-level security (RLS) policies and KMS-backed field-level encryption / key rotation.
- Clinical gap-closure rule engine for real HEDIS claims value sets and voids/reversals.
- Multi-region HA, automated DB migrations (Alembic), and OIDC/SSO for care managers.
