from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def _build_engine():
    settings = get_settings()
    kwargs: dict = {"pool_pre_ping": True}
    if settings.database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(settings.database_url, **kwargs)


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _apply_additive_migrations() -> None:
    """Idempotent additive schema upgrades for live Postgres/SQLite databases."""
    inspector = inspect(engine)
    dialect = engine.dialect.name
    ts_type = "TIMESTAMP WITH TIME ZONE" if dialect == "postgresql" else "DATETIME"
    additions: dict[str, list[tuple[str, str]]] = {
        "ingest_runs": [("schema_version", "VARCHAR(16) NOT NULL DEFAULT '1'")],
        "raw_events": [("schema_version", "VARCHAR(16) NOT NULL DEFAULT '1'")],
        "golden_members": [
            ("record_updated_at", f"{ts_type} NULL"),
            ("last_schema_version", "VARCHAR(16) NOT NULL DEFAULT '1'"),
        ],
    }
    with engine.begin() as conn:
        for table, cols in additions.items():
            if not inspector.has_table(table):
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for col_name, col_def in cols:
                if col_name not in existing:
                    if dialect == "postgresql":
                        conn.execute(
                            text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col_name} {col_def}")
                        )
                    else:
                        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}"))

        if inspector.has_table("golden_members"):
            gm_cols = {c["name"] for c in inspector.get_columns("golden_members")}
            if "record_updated_at_utc" in gm_cols and "record_updated_at" in gm_cols:
                conn.execute(
                    text(
                        "UPDATE golden_members SET record_updated_at = record_updated_at_utc "
                        "WHERE record_updated_at IS NULL AND record_updated_at_utc IS NOT NULL"
                    )
                )
            conn.execute(
                text(
                    "UPDATE golden_members SET record_updated_at = '2026-12-10T00:00:00+00:00' "
                    "WHERE record_updated_at IS NULL"
                )
            )
            conn.execute(
                text(
                    "UPDATE golden_members SET last_contact_outcome = 'voicemail' "
                    "WHERE last_contact_outcome = 'left_voicemail'"
                )
            )

        if inspector.has_table("raw_events") and inspector.has_table("ingest_runs"):
            # Upgrade any prior v2 seed rows logged under the old v1 source_name so
            # seed_default_data re-ingests v2 cleanly under orchard_members_v2_api once.
            legacy_v2 = conn.execute(
                text(
                    "SELECT COUNT(*) FROM raw_events "
                    "WHERE schema_version = '2' AND source_name = 'orchard_members_api'"
                )
            ).scalar()
            if legacy_v2 and legacy_v2 > 0:
                conn.execute(
                    text(
                        "DELETE FROM ingest_runs WHERE run_id IN ("
                        "SELECT DISTINCT run_id FROM raw_events "
                        "WHERE schema_version = '2' AND source_name = 'orchard_members_api')"
                    )
                )
                conn.execute(
                    text(
                        "DELETE FROM raw_events "
                        "WHERE schema_version = '2' AND source_name = 'orchard_members_api'"
                    )
                )


def init_db() -> None:
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _apply_additive_migrations()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_db_ready(db: Session) -> bool:
    try:
        db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
