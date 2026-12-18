from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

BASE_URL = sys.argv[1].rstrip("/")
BW = {"X-API-Key": "bw-demo-key-brightwater"}
PLAN_B = {"X-API-Key": "bw-demo-key-plan-b"}
DATA = Path(__file__).resolve().parent.parent / "data"

with httpx.Client(timeout=30.0) as client:
    assert client.get(f"{BASE_URL}/healthz").status_code == 200
    assert client.get(f"{BASE_URL}/readyz").status_code == 200

    for i in (1, 2, 3):
        payload = json.loads((DATA / f"members_page_{i}.json").read_text(encoding="utf-8"))
        r = client.post(f"{BASE_URL}/v1/ingest/members", json=payload, headers=BW)
        r.raise_for_status()
        body = r.json()
        print(f"Replay v1 page {i}:", body)
        assert body["inserted"] == 0 and body["replayed"] == body["received"]

    v2_payload = json.loads((DATA / "members_v2_overlap.json").read_text(encoding="utf-8"))
    r_v2 = client.post(f"{BASE_URL}/v1/ingest/members", json=v2_payload, headers=BW)
    r_v2.raise_for_status()
    v2_body = r_v2.json()
    print("Replay v2 overlap:", v2_body)
    assert v2_body["inserted"] == 0 and v2_body["replayed"] == v2_body["received"]

    wl = client.get(f"{BASE_URL}/v1/worklist?limit=200", headers=BW).json()
    print(f"Worklist callable count: {wl['total']}")
    assert wl["total"] == 98

    member = client.get(f"{BASE_URL}/v1/members/SYN-M-806467", headers=BW).json()
    print("Merged Kowalczyk:", member["canonical_member_key"], member["first_name"], member["aliases"])
    assert member["first_name"] == "Clifford"

    revoked = client.get(f"{BASE_URL}/v1/members/SYN-M-659317", headers=BW).json()
    assert revoked["contact_prefs"]["do_not_contact"] is True
    assert revoked["contactable"] is False

    deceased = client.get(f"{BASE_URL}/v1/members/SYN-M-231497", headers=BW).json()
    assert deceased["enrollment_status"] == "deceased"
    assert deceased["contactable"] is False

    v2_only = client.get(f"{BASE_URL}/v1/members/SYN-M-120388", headers=BW).json()
    assert v2_only["contactable"] is False

    iso = client.get(f"{BASE_URL}/v1/members/SYN-M-806467", headers=PLAN_B)
    assert iso.status_code == 404
    print("Tenant isolation OK. All live v1+v2 checks passed.")
