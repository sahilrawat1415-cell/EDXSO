from pathlib import Path
import pytest
from streamlit.testing.v1 import AppTest

from core import db

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")


@pytest.fixture()
def app_db(tmp_path, monkeypatch):
    db_file = tmp_path / "ui_test.db"
    url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", url)
    db.configure_engine(url)
    db.init_db()

    with db.Session() as s:
        comp = db.Company(
            name="TestEdu",
            url="https://testedu.example",
            profile={
                "summary": "TestEdu helps students match with universities.",
                "products": ["Matching Portal"],
                "segments": ["International Students"],
                "positioning": "AI admissions advisor",
                "facts": [{"claim": "Serves global students", "source_url": "https://testedu.example"}],
                "assumptions": ["Revenue is commission-based"],
                "competitors": [{"name": "StudyPortals", "evidence": "Global portal", "source_url": "https://testedu.example"}],
                "limitations": [],
            },
        )
        s.add(comp)
        s.flush()
        src = db.Source(
            company_id=comp.id,
            category="Market",
            url="https://ednews.example/rss",
            kind="rss",
            reason="Industry news",
            reliability=0.8,
            status="approved",
        )
        s.add(src)
        s.flush()
        rec = db.Record(
            company_id=comp.id,
            source_id=src.id,
            url="https://ednews.example/article-1",
            title="Visa caps updated for 2027",
            text="New student visa quotas announced for major study destinations.",
            hash="ui_hash_1",
            published="2026-12-01",
            analysis={
                "what_happened": "Visa quotas changed.",
                "evidence_quote": "New student visa quotas announced",
                "why_it_matters": "Impacts application volume.",
                "area": "Market",
                "type": "opportunity",
                "action": "Publish student guide.",
                "owner": "Growth",
                "verification": "verified",
            },
            score=0.84,
        )
        s.add(rec)
        s.flush()
        s.add(
            db.Brief(
                company_id=comp.id,
                body="# Monday Morning Brief — TestEdu\n\n## 1. Executive Summary\n\nVisa updates [R1].\n",
                actions=[{"action": "Publish student guide", "owner": "Growth", "area": "Market", "citation": "[R1]", "status": "open"}],
                record_ids=[rec.id],
            )
        )
        s.commit()

    yield url
    db.engine.dispose()


def test_app_navigates_all_pages_without_errors(app_db):
    at = AppTest.from_file(APP_PATH, default_timeout=15).run()
    assert not at.exception

    pages = [
        "Setup",
        "Profile",
        "Interview",
        "Signal Stack",
        "Source Manager",
        "Feed",
        "Monday Brief",
        "Settings",
    ]
    for p in pages:
        if p == "Interview":
            # Seed pending question in session_state so Interview doesn't hit live LLM
            at.session_state["pending_q_1_0"] = {
                "question": "What drives student conversion?",
                "why": "Focuses customer signal queries.",
                "topic": "segments",
            }
        at.sidebar.radio[0].set_value(p).run()
        assert not at.exception, f"Page {p} raised exception: {at.exception}"


def test_app_empty_db_renders_cleanly(tmp_path, monkeypatch):
    db_file = tmp_path / "empty.db"
    url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", url)
    db.configure_engine(url)
    db.init_db()

    at = AppTest.from_file(APP_PATH, default_timeout=15).run()
    assert not at.exception
    for p in ["Profile", "Feed", "Monday Brief", "Settings"]:
        at.sidebar.radio[0].set_value(p).run()
        assert not at.exception, f"Empty DB failed on {p}: {at.exception}"
    db.engine.dispose()
