"""SQLAlchemy engine and session factory for local SQLite / DuckDB-compatible storage."""

from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    """Declarative base class for all Rentora ORM tables."""


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    """Create parent directory for file-backed SQLite databases if missing."""
    if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
        raw_path = database_url.removeprefix("sqlite:///")
        db_path = Path(raw_path)
        if db_path.parent and not db_path.parent.exists():
            db_path.parent.mkdir(parents=True, exist_ok=True)


def create_engine_and_sessionmaker(database_url: str):
    """Build SQLAlchemy engine and session factory for the supplied URL."""
    _ensure_sqlite_parent_dir(database_url)
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, connect_args=connect_args, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, factory


settings = get_settings()
engine, SessionLocal = create_engine_and_sessionmaker(settings.database_url)


def init_db(target_engine=None) -> None:
    """Create all database tables and apply lightweight additive SQLite migrations."""
    from sqlalchemy import inspect, text

    from app.db import models  # noqa: F401  # Ensure ORM models register on Base.metadata

    active_engine = target_engine or engine
    Base.metadata.create_all(bind=active_engine)

    # Lightweight additive column migration for existing local SQLite databases
    inspector = inspect(active_engine)
    if "silver_listings" in inspector.get_table_names():
        existing_cols = {col["name"] for col in inspector.get_columns("silver_listings")}
        migrations = {
            "concession_deal": "VARCHAR(255)",
            "effective_price_monthly": "FLOAT",
            "deal_reasoning": "TEXT",
            "home_type": "VARCHAR(32) DEFAULT 'OTHER'",
            "showing_at": "DATETIME",
            "is_favorite": "BOOLEAN DEFAULT 0",
            "contact_info": "VARCHAR(255)",
            "application_url": "VARCHAR(1024)",
            "is_furnished_only": "BOOLEAN DEFAULT 0",
            "scam_risk_score": "INTEGER DEFAULT 0",
            "scam_risk_level": "VARCHAR(16) DEFAULT 'LOW'",
            "scam_flags_json": "TEXT DEFAULT '[]'",
        }
        with active_engine.begin() as conn:
            for col_name, col_type in migrations.items():
                if col_name not in existing_cols:
                    conn.execute(
                        text(f"ALTER TABLE silver_listings ADD COLUMN {col_name} {col_type}")
                    )

    if "search_preferences" in inspector.get_table_names():
        pref_cols = {col["name"] for col in inspector.get_columns("search_preferences")}
        if "max_listings_per_source" not in pref_cols:
            with active_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE search_preferences ADD COLUMN max_listings_per_source INTEGER DEFAULT 8")
                )


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
