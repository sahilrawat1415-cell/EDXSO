import datetime as dt
import io
from types import SimpleNamespace

import pandas as pd
import pytest
from pydantic import BaseModel
from sqlalchemy import text

from core import analysis, brief, crawler, db, internal, interview, llm, research, sources
from jobs import monthly_audit, weekly


@pytest.fixture()
def temp_db(tmp_path):
    db_file = tmp_path / "test_signal.db"
    db.configure_engine(f"sqlite:///{db_file}")
    db.init_db()
    crawler._ROBOTS_CACHE.clear()
    crawler._LAST_FETCH.clear()
    llm._MODEL_COOLDOWNS.clear()
    yield db_file
    db.engine.dispose()


def test_db_url_normalization():
    assert db.normalize_db_url("postgres://u:p@h:5432/db") == "postgresql+psycopg://u:p@h:5432/db"
    assert db.normalize_db_url("sqlite:///signal.db") == "sqlite:///signal.db"
    assert (
        db.normalize_db_url("postgresql://postgres.ref:P@ss#1/2@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres")
        == "postgresql+psycopg://postgres.ref:P%40ss%231%2F2@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres?sslmode=require"
    )
    assert (
        db.normalize_db_url("postgresql://postgres.ref:P%40ss@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres?sslmode=require")
        == "postgresql+psycopg://postgres.ref:P%40ss@aws-0-ap-northeast-2.pooler.supabase.com:5432/postgres?sslmode=require"
    )


def test_llm_extract_json_and_fallback(monkeypatch):
    assert llm._extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert llm._extract_json('Here is output: {"ok": true} done') == {"ok": True}
    with pytest.raises(ValueError):
        llm._extract_json("[1, 2, 3]")

    def fail_fn(_p):
        raise RuntimeError("boom")

    def ok_fn(_p):
        return '{"status": "recovered"}', 10, 5

    monkeypatch.setattr(
        llm,
        "_provider_chain",
        lambda: [("groq:p", "groq", "p", fail_fn), ("openrouter:f", "openrouter", "f", ok_fn)],
    )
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
    monkeypatch.setattr(crawler, "web_search", lambda *a, **kw: [])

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
        assert recs[0].published is None
        assert recs[0].published_date is None


def test_research_separates_facts_and_assumptions(temp_db, monkeypatch):
    monkeypatch.setattr(research, "page_text", lambda *a, **kw: "")
    monkeypatch.setattr(research, "fetch", lambda *a, **kw: "")

    class FakeDDGS:
        def text(self, query, max_results=6, **kwargs):
            return [
                {"title": "Acme Co", "href": "https://evidence.example/1", "body": "Acme builds cloud software for universities."},
            ]

    monkeypatch.setattr(research, "DDGS", FakeDDGS)
    monkeypatch.setattr(
        research,
        "ask_json",
        lambda prompt, **kwargs: {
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
        lambda p, **kwargs: {"question": "What is your primary revenue model?", "why": "Weights pricing news.", "topic": "revenue"},
    )
    q = interview.next_question({"summary": "Initial"}, [{"question": "Who buys?", "answer": "B2B", "skipped": False}])
    assert "revenue" in q["question"].lower()

    aid1 = interview.save_answer(cid, q["question"], q["why"], "B2B annual SaaS", skipped=False)
    interview.save_answer(cid, "Biggest competitor?", "Track rivals", "", skipped=True)

    hist = interview.get_history(cid)
    assert len(hist) == 2
    assert hist[1]["skipped"] is True

    monkeypatch.setattr(
        research,
        "ask_json",
        lambda p, **kwargs: {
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
        def text(self, query, max_results=6, **kwargs):
            return [
                {"title": "EdTech News", "href": "https://ednews.example/story", "body": "EdTech market grows 18%."},
                {"title": "Rival", "href": "https://rival.example/blog", "body": "Rival launches student portal."},
            ]

    monkeypatch.setattr(sources, "DDGS", FakeDDGS)
    monkeypatch.setattr(sources, "allowed", lambda url: False)  # simulate Google News RSS blocked

    def fake_ask(prompt, **kwargs):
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
        lambda p, **kwargs: {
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
    assert a1["llm_claim"] == "verified"
    assert a1["verification"] == "single_source"
    expected = round(0.22 * 0.8 + 0.18 * 0.8 + 0.15 * 0.6 + 0.13 * 0.6 + 0.12 * 1.0 + 0.10 * 0.5 + 0.10 * 0.8, 3)
    assert score1 == expected

    # Missing quote -> downgraded to unverified with -0.10 penalty
    monkeypatch.setattr(
        analysis,
        "ask_json",
        lambda p, **kwargs: {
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
    a2, score2 = analysis.analyse({}, rec, reliability=0.9, independent_source_count=3)
    assert a2["verification"] == "unverified"
    assert a2["quote_verified"] is False
    expected_unverified = round(
        0.22 * 0.5 + 0.18 * 0.5 + 0.15 * 0.5 + 0.13 * 0.9 + 0.12 * 1.0 + 0.10 * 0.5 + 0.10 * 0.5 - 0.10,
        3,
    )
    assert score2 == expected_unverified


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
        lambda p, **kwargs: {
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
    monday_ist_7am = dt.datetime(2026, 12, 7, 1, 30, tzinfo=dt.UTC)
    tuesday_ist_7am = dt.datetime(2026, 12, 8, 1, 30, tzinfo=dt.UTC)
    with db.Session() as s:
        c = s.get(db.Company, cid)
        assert weekly.is_company_due(c, utc_now=monday_ist_7am) is True
        assert weekly.is_company_due(c, utc_now=tuesday_ist_7am) is False

    audit = monthly_audit.audit_company(cid, run_discovery=False, check_live_urls=False)
    assert len(audit["failing_removed"]) == 1
    assert len(audit["duplicates_removed"]) == 1
    assert len(audit["low_score_flagged"]) == 1


# ---------------------------------------------------------------------------
# Fix-Plan Regression Tests (P0-2..P0-5, F1..F5, Q1..Q6, A4)
# ---------------------------------------------------------------------------


def test_parse_published_date_and_migration(temp_db):
    today = dt.date(2026, 12, 8)
    assert db.parse_published_date("2000-01-01", today=today) == (None, None)
    assert db.parse_published_date("1970-01-01", today=today) == (None, None)
    assert db.parse_published_date("2099-01-01", today=today) == (None, None)
    assert db.parse_published_date("unknown", today=today) == (None, None)
    assert db.parse_published_date("Wed, 30 Aug 2023 08:49:59 +0000", today=today) == (
        "2023-08-30",
        dt.date(2023, 8, 30),
    )

    with db.Session() as s:
        c = db.Company(name="DateCo", url="https://dateco.example", profile={})
        s.add(c)
        s.flush()
        disc = dt.datetime(2026, 12, 7, 10, 0, 0)
        s.add_all(
            [
                db.Record(
                    company_id=c.id,
                    url="https://dateco.example/1",
                    title="Sentinel",
                    text="Old sentinel row",
                    hash="dh1",
                    published="2000-01-01",
                    discovered=disc,
                ),
                db.Record(
                    company_id=c.id,
                    url="https://dateco.example/2",
                    title="Crawl fallback",
                    text="Bad crawl date fallback",
                    hash="dh2",
                    published="2026-12-07",
                    discovered=disc,
                ),
                db.Record(
                    company_id=c.id,
                    url="https://dateco.example/3",
                    title="Valid RFC2822",
                    text="Valid article",
                    hash="dh3",
                    published="Wed, 30 Aug 2023 08:49:59 +0000",
                    discovered=disc,
                ),
            ]
        )
        s.commit()

    # Running init_db triggers _migrate_existing_dates()
    db.init_db()
    with db.Session() as s:
        bad_rows = s.execute(
            text("SELECT published FROM records WHERE published LIKE '2000-%' OR published = date(discovered)")
        ).fetchall()
        assert bad_rows == []
        r3 = s.query(db.Record).filter_by(hash="dh3").first()
        assert r3.published == "2023-08-30"
        assert r3.published_date == dt.date(2023, 8, 30)


def test_llm_unavailable_schema_retry_and_cooldown(temp_db, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(llm, "_get_env_or_secret", lambda k, d="": "")
    with pytest.raises(llm.LLMUnavailable):
        llm.ask_json("hello", retries=1, backoff=0.0)

    class SimpleSchema(BaseModel):
        answer: int

    attempts = {"count": 0}

    def flaky_schema(_prompt):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return '{"wrong_key": "oops"}', 5, 5
        return '{"answer": 42}', 5, 5

    monkeypatch.setattr(llm, "_provider_chain", lambda: [("groq:m1", "groq", "m1", flaky_schema)])
    out = llm.ask_json("give answer", retries=2, backoff=0.0, schema=SimpleSchema)
    assert out == {"answer": 42}
    assert attempts["count"] == 2

    def dead_provider(_prompt):
        raise RuntimeError("401 Invalid API Key")

    monkeypatch.setattr(llm, "_provider_chain", lambda: [("groq:dead", "groq", "dead", dead_provider)])
    with pytest.raises(llm.LLMUnavailable):
        llm.ask_json("fail all", retries=1, backoff=0.0)


def test_web_search_fallback_and_incomplete_research(temp_db, monkeypatch):
    class BrokenDDGS:
        def text(self, query, max_results=6, **kwargs):
            return []

    def fake_httpx_get(url, headers=None, params=None, timeout=12.0, **kwargs):
        if "api.search.brave.com" in url:
            return SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {
                    "web": {
                        "results": [
                            {"title": "Brave Hit", "url": "https://brave.example/news", "description": "Brave summary"}
                        ]
                    }
                },
            )
        raise AssertionError(f"Unexpected httpx.get({url})")

    monkeypatch.setenv("BRAVE_API_KEY", "test_brave_key")
    monkeypatch.setattr(crawler.httpx, "get", fake_httpx_get)
    hits = crawler.web_search("nvidia competitors", max_results=2, ddgs_cls=BrokenDDGS)
    assert len(hits) == 1
    assert hits[0]["href"] == "https://brave.example/news"

    # Without Brave key, fall back to Google News RSS
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.setattr(crawler, "allowed", lambda url: True)
    monkeypatch.setattr(
        crawler,
        "fetch",
        lambda url, delay=0.5, timeout=10.0: (
            "<rss><channel><item><title>GNews Item</title><link>https://gnews.example/a</link>"
            "<description>News snippet</description></item></channel></rss>"
        ),
    )
    g_hits = crawler.web_search("nvidia company", max_results=2, ddgs_cls=BrokenDDGS)
    assert len(g_hits) == 1
    assert g_hits[0]["href"] == "https://gnews.example/a"

    # Incomplete research flag when fewer than 3 total evidence items exist
    monkeypatch.setattr(research, "page_text", lambda *a, **kw: "")
    monkeypatch.setattr(research, "fetch", lambda *a, **kw: "")
    monkeypatch.setattr(
        research,
        "web_search",
        lambda *a, **kw: [{"title": "One", "href": "https://one.example/p", "body": "Only 1 source"}],
    )
    monkeypatch.setattr(
        research,
        "ask_json",
        lambda *a, **kw: {
            "summary": "Limited info.",
            "products": [],
            "segments": [],
            "positioning": "",
            "facts": [{"claim": "One claim", "source_url": "https://one.example/p"}],
            "assumptions": ["Gap remains"],
            "competitors": [],
            "limitations": [],
        },
    )
    prof = research.research("TinyCo", "https://tinyco.example")
    assert prof["incomplete"] is True


def test_crawler_page_diff_robots_cache_and_blocked_rss(temp_db, monkeypatch):
    monkeypatch.setattr(crawler, "web_search", lambda *a, **kw: [])
    with db.Session() as s:
        comp = db.Company(name="DiffCo", url="https://diffco.example", profile={})
        s.add(comp)
        s.flush()
        src_page = db.Source(company_id=comp.id, category="Market", url="https://diffco.example/pricing", kind="page", status="approved")
        src_403 = db.Source(company_id=comp.id, category="Market", url="https://wall.example/article", kind="page", status="approved")
        s.add_all([src_page, src_403])
        s.commit()
        cid, page_sid, blk_sid = comp.id, src_page.id, src_403.id

    state = {"version": 1, "robots_calls": 0}

    def fake_get(url, headers=None, timeout=10, follow_redirects=True):
        if url == "https://diffco.example/robots.txt":
            state["robots_calls"] += 1
            if state["robots_calls"] == 1:
                raise crawler.httpx.TimeoutException("transient timeout")
            return SimpleNamespace(status_code=200, text="User-agent: *\nAllow: /\n", raise_for_status=lambda: None)
        if url == "https://wall.example/robots.txt":
            return SimpleNamespace(status_code=200, text="User-agent: *\nAllow: /\n", raise_for_status=lambda: None)
        if url == "https://diffco.example/pricing":
            body = (
                "Starter plan costs $19 per month for campus teams and includes dashboards."
                if state["version"] == 1
                else "Starter plan costs $29 per month for campus teams and includes AI analytics."
            )
            return SimpleNamespace(
                status_code=200,
                text=f"<html><head><title>Pricing</title></head><body><article><p>{body}</p></article></body></html>",
                raise_for_status=lambda: None,
            )
        if url == "https://wall.example/article":
            return crawler.httpx.Response(
                403,
                text="Forbidden",
                request=crawler.httpx.Request("GET", url),
            )
        if url == "https://wall.example/feed":
            return crawler.httpx.Response(
                200,
                text="<rss><channel><item><title>Hi</title><link>https://wall.example/1</link></item></channel></rss>",
                request=crawler.httpx.Request("GET", url),
            )
        if url.startswith("https://wall.example/"):
            return crawler.httpx.Response(
                404,
                text="Not Found",
                request=crawler.httpx.Request("GET", url),
            )
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(crawler.httpx, "get", fake_get)

    # First crawl: robots retry succeeds + cached, page stored, 403 proposes /feed RSS alternative without bumping fails
    res1 = crawler.crawl(cid, delay=0.0)
    assert res1["added"] == 1
    assert res1["rss_proposed"] >= 1
    assert state["robots_calls"] == 2

    # Second crawl with identical page text: 24h robots cache hit (no extra robots GETs) + skipped page duplicate
    res2 = crawler.crawl(cid, delay=0.0)
    assert res2["added"] == 0
    assert res2["skipped"] >= 1
    assert state["robots_calls"] == 2

    # Third crawl with modified page text: emits "Page updated:" record with diff summary
    state["version"] = 2
    res3 = crawler.crawl(cid, delay=0.0)
    assert res3["added"] == 1
    with db.Session() as s:
        recs = s.query(db.Record).filter_by(company_id=cid, source_id=page_sid).order_by(db.Record.id).all()
        assert len(recs) == 2
        assert recs[1].title.startswith("Page updated:")
        blk = s.get(db.Source, blk_sid)
        assert blk.last_error_kind == "http_403"
        assert blk.fails == 0
        proposed_rss = s.query(db.Source).filter_by(company_id=cid, kind="rss", status="proposed").all()
        assert any(r.url == "https://wall.example/feed" for r in proposed_rss)


def test_crawler_auto_analyze_and_resumable_batch(temp_db, monkeypatch):
    with db.Session() as s:
        comp = db.Company(name="BatchCo", url="https://batchco.example", profile={"summary": "AI"})
        s.add(comp)
        s.flush()
        for i in range(12):
            s.add(
                db.Record(
                    company_id=comp.id,
                    url=f"https://news.example/{i}",
                    title=f"Signal {i}",
                    text=f"Signal {i} body text mentioning verifiable fact number {i}.",
                    hash=f"bh_{i}",
                )
            )
        s.commit()
        cid = comp.id

    def selective_llm(prompt, **kwargs):
        if "Signal 5" in prompt:
            raise RuntimeError("Malformed record error")
        return {
            "what_happened": "Event occurred.",
            "evidence_quote": "verifiable fact number",
            "why_it_matters": "Matters.",
            "area": "Market",
            "type": "opportunity",
            "action": "Act now",
            "owner": "CEO",
            "verification": "single_source",
            "relevance": 0.7,
            "impact": 0.7,
            "urgency": 0.6,
            "novelty": 0.5,
            "evidence_strength": 0.7,
        }

    monkeypatch.setattr(analysis, "ask_json", selective_llm)
    res = analysis.analyze_company(cid, batch_size=10)
    assert res["analyzed"] == 11
    assert len(res["errors"]) == 1
    assert res["status"] == "partial"

    with db.Session() as s:
        unscored = s.query(db.Record).filter(db.Record.company_id == cid, db.Record.score.is_(None)).all()
        assert len(unscored) == 1
        assert "Malformed record error" in (unscored[0].analysis_error or "")


def test_python_verification_and_fuzzy_quote_matching(temp_db, monkeypatch):
    today = dt.date.today()
    today_iso = today.isoformat()

    # Smart quotes / em-dash / Unicode normalization + fuzzy SequenceMatcher (>0.90)
    body = "NVIDIA’s CEO announced — on Tuesday — next-gen Blackwell ultra-scale GPUs for enterprise clusters."
    assert analysis.quote_in_text("NVIDIA's CEO announced - on Tuesday - next-gen Blackwell ultra-scale GPUs", body) is True

    r_official = db.Record(
        id=1,
        company_id=1,
        url="https://nvidia.com/blog/blackwell-launch",
        title="NVIDIA launches Blackwell cluster",
        text=body,
        published=today_iso,
        published_date=today,
    )
    assert (
        analysis.compute_verification(
            r_official,
            company_name="NVIDIA",
            company_url="https://www.nvidia.com",
            quote_ok=True,
            peer_records=[],
        )
        == "verified"
    )

    r_news1 = db.Record(
        id=2,
        company_id=1,
        url="https://reuters.com/tech/nvidia-blackwell-launch",
        title="NVIDIA unveils Blackwell cluster systems for data centers",
        text="NVIDIA unveiled Blackwell cluster systems for data centers today.",
        published=today_iso,
        published_date=today,
    )
    r_news2 = db.Record(
        id=3,
        company_id=1,
        url="https://bloomberg.com/news/nvidia-blackwell",
        title="NVIDIA unveils Blackwell cluster systems in data centers",
        text="NVIDIA unveiled Blackwell cluster systems for data centers across cloud partners.",
        published=(today - dt.timedelta(days=2)).isoformat(),
        published_date=today - dt.timedelta(days=2),
    )
    assert (
        analysis.compute_verification(
            r_news1,
            company_name="NVIDIA",
            company_url="https://www.nvidia.com",
            quote_ok=True,
            peer_records=[r_news1, r_news2],
        )
        == "verified"
    )


def test_source_quality_classification_and_low_value_filter():
    assert sources.is_low_value_feed("https://example.com/comments/feed/") is True
    assert sources.is_low_value_feed("https://example.com/tag/ai/feed/") is True
    assert sources.is_low_value_feed("https://example.com/news/rss.xml") is False
    assert sources.classify_source_type("https://rival.com/blog", "Competitors", "https://acme.com") == "vendor_blog"
    assert sources._parse_reliability(0.95, source_type="vendor_blog") <= 0.55


def test_brief_dedup_carried_over_domain_cap_sample_and_xss(temp_db, monkeypatch):
    now_dt = db.now()
    with db.Session() as s:
        comp = db.Company(name="BriefCo", url="https://briefco.example", profile={"summary": "SaaS"})
        s.add(comp)
        s.flush()
        # 6 recent scored records from week 1 (4 share same domain to test domain cap <= 3)
        recs = []
        for i in range(6):
            dom = "same.example" if i < 4 else f"other{i}.example"
            recs.append(
                db.Record(
                    company_id=comp.id,
                    url=f"https://{dom}/story/{i}",
                    title=f"Week1 Story {i}",
                    text=f"Detailed signal text {i} from {dom}.",
                    hash=f"w1_{i}",
                    discovered=now_dt - dt.timedelta(days=1),
                    published=now_dt.date().isoformat(),
                    published_date=now_dt.date(),
                    analysis={
                        "area": "Market",
                        "type": "opportunity",
                        "verification": "verified" if i == 0 else "single_source",
                        "what_happened": f"Event {i}",
                    },
                    score=0.90 - i * 0.02,
                )
            )
        # 1 unscored record (must be excluded) + 1 sample record (excluded by default)
        rec_unscored = db.Record(
            company_id=comp.id,
            url="https://unscored.example/1",
            title="Unscored",
            text="No score yet",
            hash="unscored_1",
            discovered=now_dt,
            score=None,
            analysis=None,
        )
        rec_sample = db.Record(
            company_id=comp.id,
            url="internal://demo.csv",
            title="Demo Upload",
            text="Demo note",
            hash="sample_1",
            discovered=now_dt,
            is_internal=True,
            analysis={"area": "Internal", "type": "neutral", "verification": "verified", "sample_data": True},
            score=0.99,
        )
        s.add_all([*recs, rec_unscored, rec_sample])
        s.commit()
        cid = comp.id
        first_id = recs[0].id

    def stub_brief_ask(prompt, **kwargs):
        # Extract first valid [R#] from payload in prompt
        ids = brief.CITATION_RE.findall(prompt)
        rid = ids[0] if ids else str(first_id)
        bullets = [f"- Point {k} <script>alert(1)</script> is confirmed [R{rid}]." for k in range(7)]
        return {
            "sections": {
                "Executive Summary": "\n".join(bullets),
                "Top Signals": [f"- Signal [R{rid}]"],
                "Customer Voice": "No meaningful development this week.",
                "Competitor Moves": "No meaningful development this week.",
                "Market & Macro": "No meaningful development this week.",
                "Internal Feedback & Risks": "No meaningful development this week.",
                "Opportunities": "No meaningful development this week.",
                "Threats": "No meaningful development this week.",
                "Action Items & Owners": f"- Do action [R{rid}]",
            },
            "actions": [
                {"action": "High score action", "owner": "CEO", "area": "Market", "citation": f"[R{rid}]"}
            ],
        }

    monkeypatch.setattr(brief, "ask_json", stub_brief_ask)

    b1 = brief.generate_brief(cid, include_sample=False)
    # Unscored and sample excluded; domain cap limits same.example to max 3
    assert rec_unscored.id not in b1.record_ids
    assert rec_sample.id not in b1.record_ids
    assert len(b1.record_ids) == 5  # 3 from same.example + 2 from other4/other5
    # Section bullets capped at 5
    exec_section = b1.body.split("## 1. Executive Summary")[1].split("## 2. Top Signals")[0]
    assert exec_section.count("- Point ") == 5
    # XSS script tag escaped in HTML output
    html_out = brief.brief_to_html(b1.body, "XSS Test")
    assert "<script>" not in html_out
    assert "&lt;script&gt;" in html_out

    # Add 1 low-score new record (not enough to hit MIN_WEEKLY_RECORDS=5) -> carries over older records with label
    with db.Session() as s:
        low_new = db.Record(
            company_id=cid,
            url="https://fresh.example/new",
            title="Fresh Signal",
            text="New weak signal.",
            hash="fresh_low",
            discovered=now_dt,
            published=now_dt.date().isoformat(),
            published_date=now_dt.date(),
            analysis={"area": "Market", "type": "neutral", "verification": "single_source", "what_happened": "Minor."},
            score=0.30,  # below MIN_ACTION_SCORE 0.45
        )
        s.add(low_new)
        s.commit()

    # In b2, fewer than 5 unused records exist -> carries over older records with explicit label
    b2 = brief.generate_brief(cid, include_sample=False)
    assert "Carried over from earlier weeks" in b2.body

    # Low-score record cannot populate action items when only unverified/low-score items are selected
    assert brief._enforce_confirmed_rule(f"Revenue dropped confirmed [R{low_new.id}].", verified_ids={first_id}) == (
        f"Revenue dropped reported [R{low_new.id}]."
    )

    # When sample_data IS included, sample citations carry [SAMPLE]
    b3 = brief.generate_brief(cid, include_sample=True)
    assert "[SAMPLE]" in b3.body

    # Dict-item lists and inline bullet formatting render cleanly without Python dict repr
    formatted_dict = brief._format_section_value(
        [{"action": "Ship integration", "owner": "Product", "area": "Market", "citation": "[R1]"}]
    )
    assert formatted_dict == "- [Product] Ship integration (Market) [R1]"
    assert "{" not in formatted_dict
    assert brief._format_section_value("• First [R1] • Second [R2]") == "- First [R1]\n- Second [R2]"


def test_weekly_scheduler_iso_week_idempotency_and_catchup(temp_db):
    comp = db.Company(name="SchedCo", url="https://sched.example", profile={}, brief_day="Monday", brief_time="07:00", brief_tz="Asia/Kolkata")
    monday_ist_7am = dt.datetime(2026, 12, 7, 1, 30, tzinfo=dt.UTC)
    # Same ISO week brief already generated earlier on Monday -> skipped (idempotent)
    same_week_brief = dt.datetime(2026, 12, 7, 0, 30, tzinfo=dt.UTC)
    assert weekly.is_company_due(comp, utc_now=monday_ist_7am, last_brief_created=same_week_brief) is False
    # >8 days since last brief -> catch-up triggers immediately even on Tuesday
    tuesday_utc = dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.UTC)
    stale_brief = dt.datetime(2026, 11, 25, 1, 30, tzinfo=dt.UTC)
    assert weekly.is_company_due(comp, utc_now=tuesday_utc, last_brief_created=stale_brief) is True


def test_audit_preserves_blocked_sources_and_cascade_delete(temp_db):
    with db.Session() as s:
        comp = db.Company(name="KeepBlocked", url="https://keepblocked.example", profile={})
        s.add(comp)
        s.flush()
        s_robots = db.Source(
            company_id=comp.id,
            url="https://robots-deny.example/page",
            status="approved",
            fails=5,
            last_error_kind="robots_blocked",
            last_error="Blocked",
        )
        s_403 = db.Source(
            company_id=comp.id,
            url="https://cf-deny.example/page",
            status="approved",
            fails=5,
            last_error_kind="http_403",
            last_error="HTTP 403",
        )
        s_404 = db.Source(
            company_id=comp.id,
            url="https://gone.example/404",
            status="approved",
            fails=3,
            last_error_kind="http_404",
            last_error="HTTP 404",
        )
        s.add_all([s_robots, s_403, s_404])
        s.commit()
        cid, r_id, f403_id = comp.id, s_robots.id, s_403.id

    audit = monthly_audit.audit_company(cid, run_discovery=False, check_live_urls=False)
    assert audit["failing_removed"] == ["https://gone.example/404"]

    with db.Session() as s:
        assert s.get(db.Source, r_id).status == "approved"
        assert s.get(db.Source, f403_id).status == "approved"

    assert db.cascade_delete_company(cid) is True
    with db.Session() as s:
        assert s.get(db.Company, cid) is None
        assert s.query(db.Source).filter_by(company_id=cid).count() == 0
