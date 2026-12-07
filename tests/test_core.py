import datetime as dt
import io
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from core import analysis, brief, crawler, db, internal, interview, llm, research, sources
from jobs import monthly_audit, weekly


@pytest.fixture()
def temp_db(tmp_path):
    db_file = tmp_path / "test_signal.db"
    db.configure_engine(f"sqlite:///{db_file}")
    db.init_db()
    crawler._ROBOTS_CACHE.clear()
    crawler._LAST_FETCH.clear()
    yield db_file
    db.engine.dispose()


def test_db_url_normalization():
    assert db.normalize_db_url("postgres://u:p@h:5432/db") == "postgresql://u:p@h:5432/db"
    assert db.normalize_db_url("sqlite:///signal.db") == "sqlite:///signal.db"
    assert (
        db.normalize_db_url("postgresql://postgres.ref:P@ss#1/2@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres")
        == "postgresql://postgres.ref:P%40ss%231%2F2@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres?sslmode=require"
    )
    assert (
        db.normalize_db_url("postgresql://postgres.ref:P%40ss@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres?sslmode=require")
        == "postgresql://postgres.ref:P%40ss@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres?sslmode=require"
    )


def test_llm_extract_json_and_fallback(monkeypatch):
    assert llm._extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert llm._extract_json('Here is output: {"ok": true} done') == {"ok": True}
    with pytest.raises(ValueError):
        llm._extract_json("[1, 2, 3]")

    def fail_fn(_p):
        raise RuntimeError("boom")

    def ok_fn(_p):
        return '{"status": "recovered"}'

    monkeypatch.setattr(llm, "_provider_chain", lambda: [("primary", fail_fn), ("fallback", ok_fn)])
    assert llm.ask_json("hello", retries=1, backoff=0.0) == {"status": "recovered"}


def test_crawler_robots_and_dedup(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(name="Acme", url="https://acme.example", profile={})
        s.add(comp)
        s.flush()
        s1 = db.Source(company_id=comp.id, category="Market", url="https://good.example/post", kind="page", status="approved")
        s2 = db.Source(company_id=comp.id, category="Market", url="https://blocked.example/secret", kind="page", status="approved")
        s.add_all([s1, s2])
        s.commit()
        cid = comp.id

    def fake_get(url, headers=None, timeout=10, follow_redirects=True):
        if url == "https://good.example/robots.txt":
            return SimpleNamespace(status_code=200, text="User-agent: *\nAllow: /\n", raise_for_status=lambda: None)
        if url == "https://blocked.example/robots.txt":
            return SimpleNamespace(status_code=200, text="User-agent: *\nDisallow: /\n", raise_for_status=lambda: None)
        if url == "https://good.example/post":
            html = "<html><head><title>Good Post</title></head><body><article><p>Acme launched a major AI product update today for enterprise schools.</p></article></body></html>"
            return SimpleNamespace(status_code=200, text=html, raise_for_status=lambda: None)
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(crawler.httpx, "get", fake_get)

    assert crawler.allowed("https://good.example/post") is True
    assert crawler.allowed("https://blocked.example/secret") is False
    with pytest.raises(PermissionError):
        crawler.fetch("https://blocked.example/secret", delay=0.0)

    res1 = crawler.crawl(cid, delay=0.0)
    assert res1["added"] == 1
    assert len(res1["errors"]) == 1  # blocked source counted safely
    assert res1["status"] == "partial"

    # Second crawl must deduplicate identical content
    res2 = crawler.crawl(cid, delay=0.0)
    assert res2["added"] == 0
    assert res2["skipped"] == 1

    with db.Session() as s:
        recs = s.query(db.Record).filter_by(company_id=cid).all()
        assert len(recs) == 1
        assert recs[0].published == "unknown"


def test_research_separates_facts_and_assumptions(temp_db, monkeypatch):
    monkeypatch.setattr(research, "page_text", lambda url: "")

    class FakeDDGS:
        def text(self, query, max_results=6):
            return [
                {"title": "Acme Co", "href": "https://evidence.example/1", "body": "Acme builds cloud software for universities."},
            ]

    monkeypatch.setattr(research, "DDGS", FakeDDGS)
    monkeypatch.setattr(
        research,
        "ask_json",
        lambda prompt: {
            "summary": "Acme provides cloud software.",
            "products": ["Campus Cloud"],
            "segments": ["Universities"],
            "positioning": "Higher-ed SaaS",
            "facts": [
                {"claim": "Acme builds cloud software for universities.", "source_url": "https://evidence.example/1"},
                {"claim": "Acme has $50M ARR.", "source_url": "https://hallucinated.example/fake"},
            ],
            "assumptions": ["Pricing is annual subscription."],
            "competitors": [{"name": "EduRival", "evidence": "Mentioned in search", "source_url": "https://evidence.example/1"}],
            "limitations": [],
        },
    )

    prof = research.research("Acme", "https://acme.example")
    assert len(prof["facts"]) == 1
    assert prof["facts"][0]["source_url"] == "https://evidence.example/1"
    assert any("Unverified claim" in a for a in prof["assumptions"])
    assert any("sparse/empty" in lim for lim in prof["limitations"])


def test_interview_skip_edit_and_rebuild(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(name="Acme", url="https://acme.example", profile={"summary": "Initial"})
        s.add(comp)
        s.commit()
        cid = comp.id

    monkeypatch.setattr(
        interview,
        "ask_json",
        lambda p: {"question": "What is your primary revenue model?", "why": "Weights pricing news.", "topic": "revenue"},
    )
    q = interview.next_question({"summary": "Initial"}, [{"question": "Who buys?", "answer": "B2B", "skipped": False}])
    assert "revenue" in q["question"].lower()

    aid1 = interview.save_answer(cid, q["question"], q["why"], "B2B annual SaaS", skipped=False)
    aid2 = interview.save_answer(cid, "Biggest competitor?", "Track rivals", "", skipped=True)

    hist = interview.get_history(cid)
    assert len(hist) == 2
    assert hist[1]["skipped"] is True

    monkeypatch.setattr(
        research,
        "ask_json",
        lambda p: {
            "summary": "Updated with founder pricing.",
            "products": ["SaaS"],
            "segments": ["Enterprise"],
            "positioning": "B2B SaaS",
            "facts": [{"claim": "Charges $10k/yr B2B SaaS", "source_url": "founder_interview"}],
            "assumptions": [],
            "competitors": [],
            "limitations": [],
        },
    )
    updated = interview.update_answer(aid1, "Enterprise annual SaaS at $10k/yr", skipped=False, rebuild=True)
    assert "Updated with founder pricing" in updated["summary"]


def test_source_discovery_and_context_change(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(name="Acme", url="https://acme.example", profile={"summary": "EdTech"})
        s.add(comp)
        s.commit()
        cid = comp.id

    class FakeDDGS:
        def text(self, query, max_results=6):
            return [
                {"title": "EdTech News", "href": "https://ednews.example/story", "body": "EdTech market grows 18%."},
                {"title": "Rival", "href": "https://rival.example/blog", "body": "Rival launches student portal."},
            ]

    monkeypatch.setattr(sources, "DDGS", FakeDDGS)
    monkeypatch.setattr(sources, "allowed", lambda url: False)  # simulate Google News RSS blocked

    def fake_ask(prompt):
        if "Generate targeted intelligence discovery queries" in prompt:
            return {
                "queries": [{"category": "Market", "query": "edtech trends"}],
                "news_queries": ["edtech"],
                "competitors": [{"name": "RivalCo", "reason": "Same space"}],
            }
        if "Select up to" in prompt:
            return {
                "sources": [
                    {"url": "https://ednews.example/story", "category": "Market", "kind": "page", "reason": "Industry coverage", "reliability": 0.8},
                    {"url": "https://invented.example/fake", "category": "Market", "kind": "page", "reason": "Hallucinated", "reliability": 0.9},
                ],
                "competitors": [{"name": "RivalCo", "evidence": "Portal launch", "source_url": "https://rival.example/blog"}],
            }
        if "context has changed" in prompt:
            return {
                "remove": [{"id": 1, "reason": "Shifted away from old B2C segment"}],
                "new_queries": [{"category": "Customers", "query": "b2b university procurement"}],
                "summary": "Shifted monitoring from B2C to B2B procurement.",
            }
        return {
            "sources": [
                {"url": "https://rival.example/blog", "category": "Customers", "kind": "page", "reason": "B2B buyer insights", "reliability": "high"}
            ]
        }

    monkeypatch.setattr(sources, "ask_json", fake_ask)

    disc = sources.discover_sources(cid)
    urls = [a["url"] for a in disc["added"]]
    assert "https://ednews.example/story" in urls
    assert "https://invented.example/fake" not in urls

    sources.update_source_status(disc["added"][0]["id"], "approved", reason="User approved")
    diff = sources.reassess_sources_on_context_change(cid, "Pivot to B2B universities")
    assert len(diff["removed"]) == 1
    assert diff["removed"][0]["id"] == disc["added"][0]["id"]
    assert len(diff["added"]) == 1
    assert diff["added"][0]["url"] == "https://rival.example/blog"


def test_analysis_scoring_and_verification_rules(temp_db, monkeypatch):
    today_iso = dt.date.today().isoformat()
    assert analysis.recency(None) == 0.3
    assert analysis.recency("unknown") == 0.3
    assert analysis.recency(today_iso) == 1.0

    rec = db.Record(
        company_id=1,
        url="https://news.example/1",
        title="Rival raises Series B",
        text="RivalCo announced a $20M Series B round to expand into Indian universities.",
        published=today_iso,
    )

    # Quote present, single source, reliability 0.6 -> cannot be "verified", becomes "single_source"
    monkeypatch.setattr(
        analysis,
        "ask_json",
        lambda p: {
            "what_happened": "RivalCo raised $20M.",
            "evidence_quote": "RivalCo announced a $20M Series B round",
            "why_it_matters": "More ad competition.",
            "area": "Competitors",
            "type": "threat",
            "action": "Audit positioning.",
            "owner": "CEO",
            "verification": "verified",
            "relevance": 0.8,
            "impact": 0.8,
            "urgency": 0.6,
            "novelty": 0.5,
            "evidence_strength": 0.8,
        },
    )
    a1, score1 = analysis.analyse({}, rec, reliability=0.6, independent_source_count=1)
    assert a1["verification"] == "single_source"
    expected = round(0.25 * 0.8 + 0.20 * 0.8 + 0.15 * 0.6 + 0.15 * 0.6 + 0.15 * 1.0 + 0.10 * 0.5, 3)
    assert score1 == expected

    # Missing quote -> downgraded to unverified
    monkeypatch.setattr(
        analysis,
        "ask_json",
        lambda p: {
            "what_happened": "Something else.",
            "evidence_quote": "Completely fabricated quote not in article",
            "why_it_matters": "Test",
            "area": "Market",
            "type": "neutral",
            "action": "None",
            "owner": "Ops",
            "verification": "verified",
            "relevance": 0.5,
            "impact": 0.5,
            "urgency": 0.5,
            "novelty": 0.5,
            "evidence_strength": 0.5,
        },
    )
    a2, _ = analysis.analyse({}, rec, reliability=0.9, independent_source_count=3)
    assert a2["verification"] == "unverified"


def test_brief_10_sections_and_citation_rejection(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(name="Acme", url="https://acme.example", profile={"summary": "SaaS"})
        s.add(comp)
        s.flush()
        rec = db.Record(
            company_id=comp.id,
            url="https://news.example/1",
            title="University AI adoption rises",
            text="Higher education institutions increased AI admissions tooling by 40%.",
            hash="h1",
            published="2026-12-01",
            analysis={"area": "Market", "type": "opportunity", "verification": "single_source", "what_happened": "AI adoption rose."},
            score=0.82,
        )
        s.add(rec)
        s.commit()
        cid, rid = comp.id, rec.id

    monkeypatch.setattr(
        brief,
        "ask_json",
        lambda p: {
            "sections": {
                "Executive Summary": f"Adoption rose strongly [R{rid}]. Hallucinated point [R9999].",
                "Top Signals": [f"AI tooling adoption up 40% [R{rid}]."],
                "Customer Voice": "",
                "Competitor Moves": "No meaningful development this week.",
                "Market & Macro": f"Admissions shift [R{rid}].",
                "Internal Feedback & Risks": "No meaningful development this week.",
                "Opportunities": f"Launch admissions toolkit [R{rid}].",
                "Threats": "No meaningful development this week.",
                "Action Items & Owners": f"Growth team to run webinar [R{rid}].",
            },
            "actions": [
                {"action": "Launch admissions campaign", "owner": "Growth", "area": "Market", "citation": f"[R{rid}]"}
            ],
        },
    )

    b = brief.generate_brief(cid)
    for idx, sec in enumerate(brief.REQUIRED_SECTIONS, start=1):
        assert f"## {idx}. {sec}" in b.body
    assert f"[R{rid}]" in b.body
    assert "[R9999]" not in b.body
    assert "No meaningful development this week." in b.body
    assert "University AI adoption rises" in b.body

    html_doc = brief.brief_to_html(b.body, "Acme Brief")
    assert "<!DOCTYPE html>" in html_doc
    assert "<h2>10. Source Appendix</h2>" in html_doc

    updated = brief.update_action_status(b.id, 0, "done")
    assert updated.actions[0]["status"] == "done"


def test_internal_uploads_csv_excel_and_sample_label(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(name="Acme", url="https://acme.example", profile={})
        s.add(comp)
        s.commit()
        cid = comp.id

    monkeypatch.setattr(
        internal,
        "ask_json",
        lambda p: {
            "summary": "Customers cited onboarding speed and SSO.",
            "items": [
                {
                    "category": "objection",
                    "label": "calls.csv (row 1)",
                    "title": "SSO requirement delays close",
                    "detail": "Prospect asked for SAML SSO before signing.",
                }
            ],
        },
    )
    monkeypatch.setattr(
        internal,
        "analyse",
        lambda **kwargs: ({"area": "Internal", "type": "threat", "verification": "verified", "what_happened": "SSO objection"}, 0.78),
    )

    csv_bytes = b"account,note\nUniA,Asked for SAML SSO before signing\n"
    res = internal.ingest_internal_file(cid, "calls.csv", csv_bytes, is_sample=True)
    assert res["added"] == 1

    with db.Session() as s:
        rec = s.query(db.Record).filter_by(company_id=cid).first()
        assert rec.is_internal is True
        assert "[SAMPLE DATA]" in rec.source_label
        assert rec.analysis.get("sample_data") is True

    # Excel parsing check
    df = pd.DataFrame({"deal": ["D1"], "reason": ["Lost on price"]})
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    xl_chunks = internal.extract_chunks("lost_deals.xlsx", buf.getvalue())
    assert len(xl_chunks) == 1
    assert "lost_deals.xlsx" in xl_chunks[0]["label"]


def test_jobs_weekly_schedule_and_monthly_audit(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(
            name="Acme",
            url="https://acme.example",
            profile={},
            brief_day="Monday",
            brief_time="07:00",
            brief_tz="Asia/Kolkata",
        )
        s.add(comp)
        s.flush()
        # 1 failing source (>=3 fails), 2 duplicate canonical URLs, 1 low-score source
        s_fail = db.Source(company_id=comp.id, url="https://broken.example", status="approved", fails=3, last_error="HTTP 500")
        s_dup1 = db.Source(company_id=comp.id, url="https://www.dup.example/feed/", status="approved", fails=0)
        s_dup2 = db.Source(company_id=comp.id, url="https://dup.example/feed", status="approved", fails=0)
        s_low = db.Source(company_id=comp.id, url="https://noisy.example/blog", status="approved", fails=0)
        s.add_all([s_fail, s_dup1, s_dup2, s_low])
        s.flush()
        for i in range(3):
            s.add(db.Record(company_id=comp.id, source_id=s_low.id, title=f"Noise {i}", text="x", hash=f"nh{i}", score=0.2))
        s.commit()
        cid = comp.id

    # 07:00 IST == 01:30 UTC on Monday 2026-12-07
    monday_ist_7am = dt.datetime(2026, 12, 7, 1, 30, tzinfo=dt.timezone.utc)
    tuesday_ist_7am = dt.datetime(2026, 12, 8, 1, 30, tzinfo=dt.timezone.utc)
    with db.Session() as s:
        c = s.get(db.Company, cid)
        assert weekly.is_company_due(c, utc_now=monday_ist_7am) is True
        assert weekly.is_company_due(c, utc_now=tuesday_ist_7am) is False

    audit = monthly_audit.audit_company(cid, run_discovery=False, check_live_urls=False)
    assert len(audit["failing_removed"]) == 1
    assert len(audit["duplicates_removed"]) == 1
    assert len(audit["low_score_flagged"]) == 1
