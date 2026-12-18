from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

# Explicit allowlist so member-identifying fields (PHI) cannot leak into logs.
_ALLOWED_LOG_FIELDS = frozenset(
    {
        "event",
        "request_id",
        "tenant_id",
        "run_id",
        "source_name",
        "schema_version",
        "method",
        "route",
        "status_code",
        "duration_ms",
        "received",
        "inserted",
        "updated",
        "merged",
        "replayed",
        "quarantined",
        "reason",
        "error_type",
        "seeded_tenants",
        "golden_count",
        "claims_inserted",
        "claims_replayed",
        "rebuilt_golden_count",
        "v1_events_replayed",
    }
)


class StructuredJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "safe_fields", None)
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key in _ALLOWED_LOG_FIELDS:
                    payload[key] = value
        return json.dumps(payload, separators=(",", ":"), default=str)


def get_logger(name: str = "brightwater") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(StructuredJsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_event(logger: logging.Logger, level: int, message: str, **fields: Any) -> None:
    safe_fields = {k: v for k, v in fields.items() if k in _ALLOWED_LOG_FIELDS}
    logger.log(level, message, extra={"safe_fields": safe_fields})
