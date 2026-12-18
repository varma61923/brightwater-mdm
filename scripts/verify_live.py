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
        print(f"Replay page {i}:", body)
        assert body["inserted"] == 0 and body["replayed"] == body["received"]

    wl = client.get(f"{BASE_URL}/v1/worklist?limit=200", headers=BW).json()
    print(f"Worklist callable count: {wl['total']}")
    assert wl["total"] == 98

    member = client.get(f"{BASE_URL}/v1/members/SYN-M-806467", headers=BW).json()
    print("Merged Kowalczyk:", member["canonical_member_key"], member["first_name"], member["aliases"])
    assert member["first_name"] == "Clifford"

    iso = client.get(f"{BASE_URL}/v1/members/SYN-M-806467", headers=PLAN_B)
    assert iso.status_code == 404
    print("Tenant isolation OK. All live checks passed.")
