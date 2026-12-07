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


def test_app_password_gate_and_fallback_banner(tmp_path, monkeypatch):
    db_file = tmp_path / "gate.db"
    url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_PASSWORD", "supersecret99")
    db.configure_engine(url)
    db.init_db()

    at = AppTest.from_file(APP_PATH, default_timeout=15).run()
    assert not at.exception
    # Sidebar should NOT be unlocked yet; password input & Unlock button appear
    assert len(at.sidebar.radio) == 0
    assert any("password" in ti.label.lower() for ti in at.text_input)

    # Wrong password shows error
    at.text_input[0].set_value("wrong")
    at.button[0].click().run()
    assert any("Incorrect password" in e.value for e in at.error)

    # Correct password unlocks full navigation
    at.text_input[0].set_value("supersecret99")
    at.button[0].click().run()
    assert not at.exception
    assert len(at.sidebar.radio) == 1

    # F4: Invalid Postgres connection shows sanitized error & persistent temporary SQLite banner + disables batch buttons
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.setattr("time.sleep", lambda *_a, **_kw: None)
    original_init = db.init_db

    def fail_when_primary():
        if "signalstack_fallback" not in db.engine.url.render_as_string(hide_password=False):
            raise RuntimeError("FATAL: password authentication failed for postgresql://admin:TOPSECRET@badhost/db")
        return original_init()

    monkeypatch.setattr(db, "init_db", fail_when_primary)
    at2 = AppTest.from_file(APP_PATH, default_timeout=15).run()
    assert at2.error
    assert "TOPSECRET" not in at2.error[0].value
    assert any("Use temporary local SQLite" in b.label for b in at2.button)

    # Clicking fallback button switches to temporary SQLite fallback and clears failure
    fb_btn = next(b for b in at2.button if "Use temporary local SQLite" in b.label)
    fb_btn.click().run()
    assert not at2.exception
    assert any("TEMPORARY LOCAL DATABASE" in e.value for e in at2.error)

    # Banner persists across Settings and batch trigger buttons are disabled
    at2.sidebar.radio[0].set_value("Settings").run()
    assert not at2.exception
    assert any("TEMPORARY LOCAL DATABASE" in e.value for e in at2.error)
    batch_btns = [b for b in at2.button if "Run weekly batch" in b.label]
    assert batch_btns and batch_btns[0].disabled is True
    db.engine.dispose()
