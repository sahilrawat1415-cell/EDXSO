import datetime as dt
import os
from urllib.parse import quote, unquote
from dotenv import load_dotenv
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    JSON,
    String,
    Text,
    create_engine,
)
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()

Base = declarative_base()


def now() -> dt.datetime:
    """Return current naive UTC timestamp for consistent SQLite/Postgres storage."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def normalize_db_url(db_url: str | None) -> str:
    url = (db_url or os.getenv("DATABASE_URL") or "sqlite:///signal.db").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://") or url.startswith("postgresql+"):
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
    if url.startswith("postgresql://"):
        try:
            import psycopg  # noqa: F401
        except ImportError:
            try:
                import psycopg2  # noqa: F401

                url = "postgresql+psycopg2://" + url[len("postgresql://") :]
            except ImportError:
                pass
    return url


def _make_engine(db_url: str):
    kwargs = {"pool_pre_ping": True}
    if db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(db_url, **kwargs)


engine = _make_engine(normalize_db_url(None))
Session = sessionmaker(bind=engine, expire_on_commit=False)


def configure_engine(db_url: str | None = None):
    """Reconfigure the module-level SQLAlchemy engine and bound Session (useful for tests)."""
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

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    question = Column(Text, nullable=False)
    why = Column(Text, default="")
    answer = Column(Text, default="")
    skipped = Column(Boolean, default=False)
    created = Column(DateTime, default=now)


class Source(Base):
    __tablename__ = "sources"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    category = Column(String, default="Market")  # Customers, Competitors, Market, Internal
    url = Column(String, nullable=False)
    kind = Column(String, default="page")  # rss, page, upload
    reason = Column(Text, default="")
    reliability = Column(Float, default=0.5)
    status = Column(String, default="proposed")  # proposed, approved, removed
    fails = Column(Integer, default=0)
    last_ok = Column(DateTime)
    last_error = Column(Text)
    created = Column(DateTime, default=now)


class SourceEvent(Base):
    __tablename__ = "source_events"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    source_id = Column(Integer, index=True)
    url = Column(String, nullable=False)
    event_type = Column(String, nullable=False)  # proposed, approved, removed, restored, audit, context_change
    old_status = Column(String)
    new_status = Column(String)
    reason = Column(Text, default="")
    created = Column(DateTime, default=now)


class Record(Base):
    __tablename__ = "records"

    id = Column(Integer, primary_key=True)
    company_id = Column(Integer, index=True, nullable=False)
    source_id = Column(Integer, index=True)
    url = Column(String)
    title = Column(Text)
    text = Column(Text)
    hash = Column(String, index=True)
    published = Column(String, default="unknown")
    discovered = Column(DateTime, default=now)
    analysis = Column(JSON)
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


def init_db():
    """Create all database tables if they do not exist."""
    Base.metadata.create_all(engine)
