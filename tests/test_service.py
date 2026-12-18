from __future__ import annotations

import json
import logging
from io import StringIO
from pathlib import Path

from app.logging_utils import StructuredJsonFormatter, log_event
from app.merge import seed_default_data

BRIGHTWATER_HEADERS = {"X-API-Key": "bw-demo-key-brightwater"}
PLAN_B_HEADERS = {"X-API-Key": "bw-demo-key-plan-b"}
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _load_page(num: int) -> dict:
    return json.loads((DATA_DIR / f"members_page_{num}.json").read_text(encoding="utf-8"))


def _load_claims() -> dict:
    return json.loads((DATA_DIR / "recent_claims.json").read_text(encoding="utf-8"))


def _load_v2_overlap() -> dict:
    return json.loads((DATA_DIR / "members_v2_overlap.json").read_text(encoding="utf-8"))


def test_full_dataset_dedupe_suppression_and_idempotent_replay(client, db_session):
    r1 = client.post("/v1/ingest/members", json=_load_page(1), headers=BRIGHTWATER_HEADERS)
    r2 = client.post("/v1/ingest/members", json=_load_page(2), headers=BRIGHTWATER_HEADERS)
    r3 = client.post("/v1/ingest/members", json=_load_page(3), headers=BRIGHTWATER_HEADERS)
    rc = client.post("/v1/ingest/claims", json=_load_claims(), headers=BRIGHTWATER_HEADERS)
    assert all(r.status_code == 200 for r in (r1, r2, r3, rc))
    assert r1.json()["merged"] == 1
    assert r3.json()["merged"] == 2

    status = client.get("/admin/status?format=json").json()
    bw = next(t for t in status["tenants"] if t["tenant_id"] == "brightwater")
    assert bw["raw_events"] == 115
    assert bw["v1_events"] == 115
    assert bw["v2_events"] == 0
    assert bw["golden_members"] == 112
    assert bw["callable_members"] == 98
    assert bw["dnc_suppressed"] == 7
    assert bw["deceased_suppressed"] == 3
    assert bw["pending_enrollment"] == 4
    assert bw["informational_claims"] == 4
    assert bw["dead_letter_count"] == 2

    for p in (1, 2, 3):
        rep = client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS)
        assert rep.status_code == 200
        body = rep.json()
        assert body["inserted"] == 0
        assert body["updated"] == 0
        assert body["merged"] == 0
        assert body["replayed"] == body["received"]
    rep_claims = client.post("/v1/ingest/claims", json=_load_claims(), headers=BRIGHTWATER_HEADERS)
    assert rep_claims.json()["inserted"] == 0
    assert rep_claims.json()["replayed"] == 4


def test_v2_overlap_ingest_safety_event_time_and_idempotency(client):
    for p in (1, 2, 3):
        client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS)
    client.post("/v1/ingest/claims", json=_load_claims(), headers=BRIGHTWATER_HEADERS)

    rv2 = client.post("/v2/ingest/members", json=_load_v2_overlap(), headers=BRIGHTWATER_HEADERS)
    assert rv2.status_code == 200
    body = rv2.json()
    assert body["schema_version"] == "2"
    assert body["received"] == 6
    assert body["inserted"] == 1  # SYN-M-120388 brand new
    assert body["updated"] == 5   # 4 existing keys, one (SYN-M-999374) updated twice
    assert body["quarantined"] == 0

    status = client.get("/admin/status?format=json").json()
    bw = next(t for t in status["tenants"] if t["tenant_id"] == "brightwater")
    assert bw["v1_events"] == 115
    assert bw["v2_events"] == 6
    assert bw["golden_members"] == 113
    assert bw["callable_members"] == 98
    assert bw["dnc_suppressed"] == 8
    assert bw["deceased_suppressed"] == 3
    assert bw["pending_enrollment"] == 3

    # 1. Consent revoked on SYN-M-659317 -> immediately suppressed
    m_revoked = client.get("/v1/members/SYN-M-659317", headers=BRIGHTWATER_HEADERS).json()
    assert m_revoked["contact_prefs"]["do_not_contact"] is True
    assert m_revoked["contactable"] is False

    # 2. Lowercase syn-m-771205 matched existing SYN-M-771205, closed COL-E, normalized left_voicemail & -06:00
    m_lower = client.get("/v1/members/SYN-M-771205", headers=BRIGHTWATER_HEADERS).json()
    assert m_lower["open_gaps"] == ["CBP"]
    assert m_lower["last_contact_outcome"] == "voicemail"
    assert m_lower["last_contact_at"].startswith("2026-11-20T16:00:00")
    assert m_lower["contactable"] is True

    # 3. Deceased SYN-M-231497 MUST stay deceased & suppressed despite v2 active/granted
    m_dec = client.get("/v1/members/SYN-M-231497", headers=BRIGHTWATER_HEADERS).json()
    assert m_dec["enrollment_status"] == "deceased"
    assert m_dec["contactable"] is False

    # 4. Duplicate SYN-M-999374 in v2: newer record_updated_at (Chandra P.) wins; newer v1 contact_at preserved
    m_dup = client.get("/v1/members/SYN-M-999374", headers=BRIGHTWATER_HEADERS).json()
    assert m_dup["care_manager"] == "Chandra P."
    assert m_dup["enrollment_status"] == "active"
    assert m_dup["last_contact_at"].startswith("2026-09-17T20:23:00")

    # 5. Brand-new v2-only member SYN-M-120388 added, but held non-callable until explicit channel consent
    m_new = client.get("/v1/members/SYN-M-120388", headers=BRIGHTWATER_HEADERS).json()
    assert m_new["first_name"] == "Yolanda"
    assert m_new["contact_prefs"]["phone"] is False
    assert m_new["contactable"] is False
    assert "no_allowed_channel" in m_new["suppression_reasons"]

    # 6. Worklist excludes revoked, deceased, and missing-channel v2-only SYN-M-120388
    wl = client.get("/v1/worklist?limit=200", headers=BRIGHTWATER_HEADERS).json()
    assert wl["total"] == 98
    wl_keys = {k for m in wl["data"] for k in m["aliases"]}
    assert "SYN-M-659317" not in wl_keys
    assert "SYN-M-231497" not in wl_keys
    assert "SYN-M-120388" not in wl_keys

    # 7. Replaying v2 AND v1 during overlap is strictly idempotent
    rep_v2 = client.post("/v1/ingest/members", json=_load_v2_overlap(), headers=BRIGHTWATER_HEADERS).json()
    assert rep_v2["inserted"] == 0 and rep_v2["updated"] == 0 and rep_v2["replayed"] == 6
    rep_v1 = client.post("/v1/ingest/members", json=_load_page(1), headers=BRIGHTWATER_HEADERS).json()
    assert rep_v1["inserted"] == 0 and rep_v1["updated"] == 0 and rep_v1["replayed"] == 50

    # 8. Per-version metrics exposed
    metrics_txt = client.get("/metrics").text
    assert 'brightwater_raw_events_by_version_total{schema_version="1"} 115' in metrics_txt
    assert 'brightwater_raw_events_by_version_total{schema_version="2"} 6' in metrics_txt


def test_v2_out_of_order_and_v2_before_v1_overlap(client):
    v2 = _load_v2_overlap()
    # Reverse v2 records so newer SYN-M-999374 (Chandra P.) lands BEFORE older (Ito M.)
    reversed_v2 = {**v2, "records": list(reversed(v2["records"]))}
    assert client.post("/v1/ingest/members", json=reversed_v2, headers=BRIGHTWATER_HEADERS).status_code == 200
    # Then land v1 pages after v2
    for p in (1, 2, 3):
        assert client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS).status_code == 200

    assert client.get("/v1/members/SYN-M-999374", headers=BRIGHTWATER_HEADERS).json()["care_manager"] == "Chandra P."
    assert client.get("/v1/members/SYN-M-231497", headers=BRIGHTWATER_HEADERS).json()["enrollment_status"] == "deceased"
    assert client.get("/v1/members/SYN-M-659317", headers=BRIGHTWATER_HEADERS).json()["contactable"] is False


def test_v2_rollback_rebuilds_clean_v1_state_and_halts_v2(client):
    for p in (1, 2, 3):
        client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS)
    client.post("/v2/ingest/members", json=_load_v2_overlap(), headers=BRIGHTWATER_HEADERS)
    assert client.get("/v1/worklist?limit=200", headers=BRIGHTWATER_HEADERS).json()["total"] == 98

    rb = client.post("/v1/admin/rollback/v2", headers=BRIGHTWATER_HEADERS)
    assert rb.status_code == 200
    rb_body = rb.json()
    assert rb_body["golden_members"] == 112
    assert rb_body["callable_members"] == 98
    assert rb_body["v2_ingest_enabled"] is False
    assert client.get("/v1/members/SYN-M-120388", headers=BRIGHTWATER_HEADERS).status_code == 404

    # Subsequent v2 ingest is blocked while rolled back
    blocked = client.post("/v2/ingest/members", json=_load_v2_overlap(), headers=BRIGHTWATER_HEADERS)
    assert blocked.status_code == 503


def test_nickname_alias_lookup_and_future_timestamp_guard(client):
    for p in (1, 2, 3):
        client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS)

    a = client.get("/v1/members/SYN-M-806467", headers=BRIGHTWATER_HEADERS).json()
    b = client.get("/v1/members/SYN-M-093175", headers=BRIGHTWATER_HEADERS).json()
    assert a["golden_id"] == b["golden_id"]
    assert a["first_name"] == "Clifford"
    assert a["enrollment_status"] == "active"
    assert a["care_manager"] == "Chandra P."
    assert a["last_contact_at"].startswith("2026-09-03T20:40:00")
    assert set(a["aliases"]) == {"SYN-M-806467", "SYN-M-093175"}

    q1 = client.get("/v1/members/SYN-M-100476", headers=BRIGHTWATER_HEADERS).json()
    q2 = client.get("/v1/members/SYN-M-647456", headers=BRIGHTWATER_HEADERS).json()
    assert q1["golden_id"] == q2["golden_id"]
    assert q1["first_name"] == "Dolores"

    k1 = client.get("/v1/members/SYN-M-068097", headers=BRIGHTWATER_HEADERS).json()
    k2 = client.get("/v1/members/SYN-M-088177", headers=BRIGHTWATER_HEADERS).json()
    assert k1["golden_id"] == k2["golden_id"]
    assert k1["first_name"] == "Michael"

    darnell = client.get("/v1/members/SYN-M-952097", headers=BRIGHTWATER_HEADERS).json()
    assert darnell["last_contact_at"] is None
    assert "future_last_contact_at_quarantined" in darnell["data_flags"]
    assert darnell["contactable"] is True


def test_merge_order_independence(client):
    p1 = _load_page(1)
    reversed_p1 = {**p1, "data": list(reversed(p1["data"]))}
    client.post("/v1/ingest/members", json=reversed_p1, headers=BRIGHTWATER_HEADERS)

    merged = client.get("/v1/members/SYN-M-806467", headers=BRIGHTWATER_HEADERS).json()
    assert merged["first_name"] == "Clifford"
    assert merged["enrollment_status"] == "active"
    assert merged["care_manager"] == "Chandra P."
    assert merged["last_contact_at"].startswith("2026-09-03T20:40:00")


def test_event_time_beats_arrival_time_and_offset_normalization(client):
    newer = {
        "snapshot_date": "2026-12-10",
        "data": [
            {
                "member_key": "SYN-M-900001",
                "first_name": "Elena",
                "last_name": "Vance",
                "sex": "F",
                "birth_year": 1970,
                "preferred_language": "en",
                "phone": "(216) 555-0199",
                "care_manager": "Gomez L.",
                "risk_score": 2.5,
                "open_gaps": ["COL-E", "CBP"],
                "last_contact_at": "2026-11-10T12:00:00-06:00",
                "last_contact_outcome": "reached",
                "contact_prefs": {"phone": True, "sms": False, "do_not_contact": False},
                "enrollment_status": "active",
            }
        ],
    }
    older_late = {
        "snapshot_date": "2026-12-10",
        "data": [
            {
                **newer["data"][0],
                "care_manager": "Ito M.",
                "open_gaps": ["CBP", "COL-E"],
                "last_contact_at": "2026-11-10T12:00:00-05:00",
                "last_contact_outcome": "voicemail",
            }
        ],
    }
    client.post("/v1/ingest/members", json=newer, headers=BRIGHTWATER_HEADERS)
    client.post("/v1/ingest/members", json=older_late, headers=BRIGHTWATER_HEADERS)

    rec = client.get("/v1/members/SYN-M-900001", headers=BRIGHTWATER_HEADERS).json()
    assert rec["care_manager"] == "Gomez L."
    assert rec["last_contact_outcome"] == "reached"
    assert rec["last_contact_at"].startswith("2026-11-10T18:00:00")


def test_unordered_gaps_do_not_trigger_false_update(client):
    payload_a = {
        "snapshot_date": "2026-12-10",
        "data": [
            {
                "member_key": "SYN-M-900002",
                "first_name": "Sam",
                "last_name": "Patel",
                "sex": "M",
                "birth_year": 1965,
                "preferred_language": "en",
                "phone": "(216) 555-0188",
                "care_manager": "Ito M.",
                "risk_score": 1.2,
                "open_gaps": ["CBP", "COL-E"],
                "last_contact_at": None,
                "last_contact_outcome": None,
                "contact_prefs": {"phone": True, "sms": False, "do_not_contact": False},
                "enrollment_status": "active",
            }
        ],
    }
    payload_b = {
        **payload_a,
        "data": [{**payload_a["data"][0], "open_gaps": ["COL-E", "CBP"]}],
    }
    assert client.post("/v1/ingest/members", json=payload_a, headers=BRIGHTWATER_HEADERS).json()["inserted"] == 1
    assert client.post("/v1/ingest/members", json=payload_b, headers=BRIGHTWATER_HEADERS).json()["replayed"] == 1


def test_dnc_and_deceased_suppressed_and_claims_do_not_close_gaps(client):
    for p in (1, 2, 3):
        client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS)
    client.post("/v1/ingest/claims", json=_load_claims(), headers=BRIGHTWATER_HEADERS)

    worklist = client.get("/v1/worklist?limit=200", headers=BRIGHTWATER_HEADERS).json()
    assert worklist["total"] == 98
    keys_on_list = {k for m in worklist["data"] for k in m["aliases"]}
    assert "SYN-M-423710" not in keys_on_list
    assert "SYN-M-844448" not in keys_on_list
    assert "SYN-M-231497" not in keys_on_list

    abernathy = client.get("/v1/members/SYN-M-423710", headers=BRIGHTWATER_HEADERS).json()
    assert abernathy["contact_prefs"]["phone"] is True
    assert abernathy["effective_channels"]["phone"] is False
    assert abernathy["contactable"] is False

    darnell = client.get("/v1/members/SYN-M-302672", headers=BRIGHTWATER_HEADERS).json()
    assert len(darnell["informational_claims"]) == 1
    assert darnell["informational_claims"][0]["code"] == "A1C-LAB"
    assert darnell["informational_claims"][0]["closes_care_gap"] is False
    assert set(darnell["open_gaps"]) == {"CBP", "COL-E"}


def test_priority_ordering_and_outcome_persistence(client):
    for p in (1, 2, 3):
        client.post("/v1/ingest/members", json=_load_page(p), headers=BRIGHTWATER_HEADERS)

    wl = client.get("/v1/worklist?limit=200", headers=BRIGHTWATER_HEADERS).json()["data"]
    scores = [m["priority_score"] for m in wl]
    assert scores == sorted(scores, reverse=True)

    chandra = client.get("/v1/worklist?care_manager=Chandra", headers=BRIGHTWATER_HEADERS).json()["data"]
    assert len(chandra) > 0
    assert all("Chandra" in m["care_manager"] for m in chandra)

    top_key = wl[0]["canonical_member_key"]
    out = client.post(
        "/v1/outcomes",
        json={
            "member_key": top_key,
            "outcome": "opt_out",
            "contacted_at": "2026-12-10T20:00:00Z",
            "idempotency_key": "idem-opt-out-1",
        },
        headers=BRIGHTWATER_HEADERS,
    )
    assert out.status_code == 200
    assert out.json()["member"]["contactable"] is False

    replay_out = client.post(
        "/v1/outcomes",
        json={
            "member_key": top_key,
            "outcome": "opt_out",
            "contacted_at": "2026-12-10T20:00:00Z",
            "idempotency_key": "idem-opt-out-1",
        },
        headers=BRIGHTWATER_HEADERS,
    )
    assert replay_out.json()["replayed"] is True


def test_tenant_isolation_and_dlq_partial_ingest(client):
    mixed = {
        "snapshot_date": "2026-12-10",
        "data": [
            {"member_key": "BAD", "first_name": "Oops"},
            {
                "member_key": "SYN-M-777001",
                "first_name": "Ada",
                "last_name": "Lovelace",
                "sex": "F",
                "birth_year": 1970,
                "preferred_language": "en",
                "phone": "(216) 555-0100",
                "care_manager": "Ito M.",
                "risk_score": 2.0,
                "open_gaps": ["CBP"],
                "last_contact_at": None,
                "last_contact_outcome": None,
                "contact_prefs": {"phone": True, "sms": False, "do_not_contact": False},
                "enrollment_status": "active",
            },
        ],
    }
    res = client.post("/v1/ingest/members", json=mixed, headers=BRIGHTWATER_HEADERS).json()
    assert res["inserted"] == 1
    assert res["quarantined"] == 1

    assert client.get("/v1/members/SYN-M-777001", headers=PLAN_B_HEADERS).status_code == 404
    assert client.get("/v1/worklist", headers=PLAN_B_HEADERS).json()["total"] == 0
    assert client.get("/v1/admin/dead-letters", headers=PLAN_B_HEADERS).json()["total"] == 0

    bad_hdr = {**PLAN_B_HEADERS, "X-Tenant-ID": "brightwater"}
    assert client.get("/v1/worklist", headers=bad_hdr).status_code == 403
    assert client.get("/v1/worklist").status_code == 401


def test_structured_logs_exclude_phi():
    stream = StringIO()
    logger = logging.getLogger("test_phi_filter")
    logger.handlers.clear()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(StructuredJsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    log_event(
        logger,
        logging.INFO,
        "ingest_done",
        tenant_id="brightwater",
        received=50,
        schema_version="2",
        first_name="Gloria",
        phone="(216) 555-0126",
        member_key="SYN-M-740498",
    )
    output = stream.getvalue()
    assert "brightwater" in output
    assert "Gloria" not in output
    assert "555-0126" not in output
    assert "SYN-M-740498" not in output


def test_health_ready_metrics_and_seed(client, db_session):
    assert seed_default_data(db_session, data_dir=DATA_DIR, include_v2=True) == 113
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert "brightwater_golden_members_total 113" in metrics_resp.text
