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


def init_db() -> None:
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    _ensure_v2_columns()


def _ensure_v2_columns() -> None:
    """Idempotently add v2 schema columns if upgrading an existing Stage 2 database."""
    inspector = inspect(engine)
    ts_type = "TIMESTAMPTZ" if engine.dialect.name == "postgresql" else "DATETIME"
    migrations = [
        ("ingest_runs", "schema_version", "VARCHAR(16) DEFAULT '1'"),
        ("raw_events", "schema_version", "VARCHAR(16) DEFAULT '1'"),
        ("golden_members", "record_updated_at_utc", f"{ts_type}"),
        ("golden_members", "last_schema_version", "VARCHAR(16) DEFAULT '1'"),
    ]
    with engine.begin() as conn:
        for table, column, col_def in migrations:
            if not inspector.has_table(table):
                continue
            existing = {col["name"] for col in inspector.get_columns(table)}
            if column not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"))
        if inspector.has_table("golden_members"):
            conn.execute(
                text(
                    "UPDATE golden_members SET record_updated_at_utc = '2026-12-10T00:00:00+00:00' "
                    "WHERE record_updated_at_utc IS NULL"
                )
            )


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
