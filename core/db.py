import datetime as dt
import logging
import os
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote

from dotenv import load_dotenv
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()
logger = logging.getLogger("signalstack.db")

Base = declarative_base()

_SENTINEL_DATES = {dt.date(2000, 1, 1), dt.date(1970, 1, 1)}


def now() -> dt.datetime:
    """Return current naive UTC timestamp for consistent SQLite/Postgres storage."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def parse_published_date(
    raw: str | dt.date | dt.datetime | None,
    today: dt.date | None = None,
) -> tuple[str | None, dt.date | None]:
    """Normalize a raw published string into (ISO YYYY-MM-DD, date) or (None, None)."""
    if raw is None:
        return None, None
    if isinstance(raw, dt.datetime):
        d = raw.date()
    elif isinstance(raw, dt.date):
        d = raw
    else:
        s = str(raw).strip()
        if not s or s.lower() in ("unknown", "none", "null", "n/a", "na"):
            return None, None
        d = None
        try:
            d = dt.date.fromisoformat(s[:10])
        except ValueError:
            try:
                d = parsedate_to_datetime(s).date()
            except Exception:
                try:
                    import dateparser

                    parsed = dateparser.parse(s)
                    if parsed:
                        d = parsed.date()
                except Exception:
                    d = None
    if d is None:
        return None, None

    ref_today = today or dt.date.today()
    if d in _SENTINEL_DATES or d.year < 2005 or d > ref_today:
        return None, None
    return d.isoformat(), d


def normalize_db_url(db_url: str | None) -> str:
    """Normalize SQLite or PostgreSQL connection URLs for psycopg (v3) and cloud TLS."""
    url = (db_url or os.getenv("DATABASE_URL") or "sqlite:///signal.db").strip()
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]

    if url.startswith("postgresql+"):
        scheme, rest = url.split("://", 1)
        if "@" in rest:
            creds, host_and_path = rest.rsplit("@", 1)
            if ":" in creds:
                user, raw_pw = creds.split(":", 1)
                encoded_pw = quote(unquote(raw_pw), safe="")
                creds = f"{user}:{encoded_pw}"
            if ("supabase." in host_and_path or "neon.tech" in host_and_path) and "sslmode=" not in host_and_path:
                sep = "&" if "?" in host_and_path else "?"
                host_and_path = f"{host_and_path}{sep}sslmode=require"
            url = f"{scheme}://{creds}@{host_and_path}"
    return url


def _make_engine(db_url: str):
    kwargs = {"pool_pre_ping": True}
    if db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(db_url, **kwargs)


engine = _make_engine(normalize_db_url(None))
Session = sessionmaker(bind=engine, expire_on_commit=False)


def configure_engine(db_url: str | None = None):
    """Reconfigure the module-level SQLAlchemy engine and bound Session."""
    global engine
    engine = _make_engine(normalize_db_url(db_url))
    Session.configure(bind=engine)
    return engine


class Company(Base):
    __tablename__ = "companies"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    url = Column(String, nullable=False)
    profile = Column(JSON, default=dict)
    brief_day = Column(String, default="Monday")
    brief_time = Column(String, default="07:00")
    brief_tz = Column(String, default="Asia/Kolkata")
    created = Column(DateTime, default=now)
    updated = Column(DateTime, default=now, onupdate=now)


class Answer(Base):
    __tablename__ = "answers"
    __table_args__ = (Index("ix_answers_company_id", "company_id"),)

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, nullable=False)
    question = Column(Text, nullable=False)
    why = Column(Text, default="")
    answer = Column(Text, default="")
    skipped = Column(Boolean, default=False)
    created = Column(DateTime, default=now)


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (Index("ix_sources_company_status", "company_id", "status"),)

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    category = Column(String, default="Market")  # Customers, Competitors, Market, Internal
    url = Column(String, nullable=False)
    kind = Column(String, default="page")  # rss, page, upload
    source_type = Column(String, default="vendor_blog")  # news, official, vendor_blog, forum, social, directory
    reason = Column(Text, default="")
    reliability = Column(Float, default=0.5)
    status = Column(String, default="proposed")  # proposed, approved, removed
    fails = Column(Integer, default=0)
    last_ok = Column(DateTime)
    last_error = Column(Text)
    last_error_kind = Column(String)  # robots_blocked, http_403, timeout, dns, empty_text, server_error, http_error
    last_text_hash = Column(String)
    created = Column(DateTime, default=now)


class SourceEvent(Base):
    __tablename__ = "source_events"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    source_id = Column(Integer, index=True)
    url = Column(String, nullable=False)
    event_type = Column(String, nullable=False)
    old_status = Column(String)
    new_status = Column(String)
    reason = Column(Text, default="")
    created = Column(DateTime, default=now)


class Record(Base):
    __tablename__ = "records"
    __table_args__ = (
        Index("ix_records_company_hash", "company_id", "hash"),
        Index("ix_records_company_discovered", "company_id", "discovered"),
    )

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    source_id = Column(Integer, index=True)
    url = Column(String)
    title = Column(Text)
    text = Column(Text)
    hash = Column(String, index=True)
    published = Column(String)
    published_date = Column(Date)
    discovered = Column(DateTime, default=now)
    analysis = Column(JSON)
    analysis_error = Column(Text)
    score = Column(Float)
    is_internal = Column(Boolean, default=False)
    source_label = Column(String, default="")


class Brief(Base):
    __tablename__ = "briefs"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    body = Column(Text, nullable=False)
    actions = Column(JSON, default=list)
    record_ids = Column(JSON, default=list)
    created = Column(DateTime, default=now)


class Run(Base):
    __tablename__ = "runs"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True)
    job = Column(String, nullable=False)
    status = Column(String, nullable=False)  # success, partial, failed
    log = Column(Text, default="")
    created = Column(DateTime, default=now)


class Usage(Base):
    __tablename__ = "usage"

    id = Column(Integer, primary_key=True)
    provider = Column(String, nullable=False)
    model = Column(String, nullable=False)
    day = Column(String, index=True, nullable=False)
    calls = Column(Integer, default=0)
    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    created = Column(DateTime, default=now)


def _run_migrations(target_engine):
    """Apply idempotent column/index additions and migrate existing published dates."""
    dialect = target_engine.dialect.name
    column_specs = {
        "sources": [
            ("source_type", "VARCHAR DEFAULT 'vendor_blog'"),
            ("last_error_kind", "VARCHAR"),
            ("last_text_hash", "VARCHAR"),
        ],
        "records": [
            ("published_date", "DATE"),
            ("analysis_error", "TEXT"),
        ],
    }

    with target_engine.begin() as conn:
        for table, cols in column_specs.items():
            if dialect == "sqlite":
                existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
                for col_name, col_def in cols:
                    if col_name not in existing:
                        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}"))
            else:
                for col_name, col_def in cols:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col_name} {col_def}"))

        for idx_sql in (
            "CREATE INDEX IF NOT EXISTS ix_answers_company_id ON answers (company_id)",
            "CREATE INDEX IF NOT EXISTS ix_sources_company_status ON sources (company_id, status)",
            "CREATE INDEX IF NOT EXISTS ix_records_company_hash ON records (company_id, hash)",
            "CREATE INDEX IF NOT EXISTS ix_records_company_discovered ON records (company_id, discovered)",
        ):
            try:
                conn.execute(text(idx_sql))
            except Exception as exc:
                logger.debug("Index creation skipped (%s): %s", idx_sql, exc)


def _migrate_existing_dates():
    """Normalize legacy published strings, clear sentinel/crawl dates, and populate published_date."""
    with Session() as s:
        rows = (
            s.query(Record)
            .filter(
                (Record.published.is_not(None) & Record.published_date.is_(None))
                | (Record.published == "unknown")
                | (Record.published.like("2000-%"))
                | (Record.is_internal.is_(True) & Record.published.is_not(None))
            )
            .all()
        )
        changed = False
        for rec in rows:
            if rec.is_internal:
                rec.published = None
                rec.published_date = None
                changed = True
                continue
            ref_today = rec.discovered.date() if rec.discovered else dt.date.today()
            iso_str, d_obj = parse_published_date(rec.published, today=ref_today)
            if rec.discovered and d_obj == rec.discovered.date():
                # Clear suspected crawl-date fallback
                iso_str, d_obj = None, None
            if rec.published != iso_str or rec.published_date != d_obj:
                rec.published = iso_str
                rec.published_date = d_obj
                changed = True
        if changed:
            s.commit()


def cascade_delete_company(company_id: int) -> bool:
    """Delete a company and all associated rows."""
    with Session() as s:
        comp = s.get(Company, company_id)
        if not comp:
            return False
        for model in (Record, SourceEvent, Source, Answer, Brief, Run):
            s.query(model).filter_by(company_id=company_id).delete(synchronize_session=False)
        s.delete(comp)
        s.commit()
        return True


def init_db():
    """Create tables, run schema migrations, and normalize legacy record dates."""
    Base.metadata.create_all(engine)
    _run_migrations(engine)
    _migrate_existing_dates()
