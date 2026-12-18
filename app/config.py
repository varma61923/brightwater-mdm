from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache


def normalize_database_url(url: str) -> str:
    """Ensure SQLAlchemy uses the psycopg v3 driver for PostgreSQL URLs."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _load_api_keys() -> dict[str, str]:
    raw = os.getenv("TENANT_API_KEYS", "").strip()
    if raw:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("TENANT_API_KEYS must be a JSON object mapping api_key -> tenant_id")
        return {str(k): str(v) for k, v in parsed.items()}

    if os.getenv("ALLOW_DEMO_KEYS", "true").lower() in ("1", "true", "yes"):
        return {
            "bw-demo-key-brightwater": "brightwater",
            "bw-demo-key-plan-b": "demo-plan-b",
        }
    return {}


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: normalize_database_url(
            os.getenv("DATABASE_URL", "sqlite:///./brightwater.db")
        )
    )
    default_snapshot_date: str = field(
        default_factory=lambda: os.getenv("DEFAULT_SNAPSHOT_DATE", "2026-12-10")
    )
    auto_seed_on_startup: bool = field(
        default_factory=lambda: os.getenv("AUTO_SEED_ON_STARTUP", "true").lower()
        in ("1", "true", "yes")
    )
    auto_seed_v2_on_startup: bool = field(
        default_factory=lambda: os.getenv("AUTO_SEED_V2_ON_STARTUP", "true").lower()
        in ("1", "true", "yes")
    )
    enable_v2_ingest: bool = field(
        default_factory=lambda: os.getenv("ENABLE_V2_INGEST", "true").lower()
        in ("1", "true", "yes")
    )
    fuzzy_auto_merge_threshold: float = field(
        default_factory=lambda: float(os.getenv("FUZZY_AUTO_MERGE_THRESHOLD", "0.90"))
    )
    fuzzy_review_threshold: float = field(
        default_factory=lambda: float(os.getenv("FUZZY_REVIEW_THRESHOLD", "0.75"))
    )
    tenant_api_keys: dict[str, str] = field(default_factory=_load_api_keys)
    service_version: str = "1.1.0"


@lru_cache
def get_settings() -> Settings:
    return Settings()
