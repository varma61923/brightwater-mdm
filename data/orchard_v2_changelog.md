# Orchard Health Systems: Member API v2 (synthetic)

**v1 deprecation:** v1 endpoints stop responding on 2026-12-17 at 06:00 US Central.
**Overlap:** until cutoff, v1 and v2 exports are both published. The same member may appear in both.

## Field mapping v1 → v2
| v1 | v2 |
|---|---|
| member_key | member_id |
| first_name / last_name | name.given / name.family |
| birth_year | birth_year (unchanged) |
| phone | contact.phone |
| preferred_language | contact.language (ISO 639-1, e.g. "es") |
| care_manager | assignment.care_manager |
| risk_score | risk.score |
| open_gaps | gaps[] of {measure, status} (status: open, closed) |
| last_contact_at / last_contact_outcome | last_contact.at / last_contact.outcome |
| contact_prefs.do_not_contact | consent.outreach ("granted" or "revoked") |
| enrollment_status | enrollment.status |
| (none) | record_updated_at (ISO 8601, UTC) |
| (none) | schema_version ("2") |

## Notes
- v2 member_id values are canonical uppercase. Some early v2 batches may not be.
- v2 omits members who have had no change since the last v1 export.
