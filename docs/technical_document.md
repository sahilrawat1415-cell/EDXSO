# Signal Stack — Technical Document

**Author:** Sahil Rawat  
**Target Stack:** Python 3.12 · Streamlit · SQLAlchemy · Groq Free-Tier LLMs · SQLite / PostgreSQL · GitHub Actions

---

## 1. System Overview & Architecture

Signal Stack is a Company Intelligence and Executive Briefing Engine that converts a company name, website, founder interview, and internal uploads into a verified, ranked **Monday Morning Brief** with traceable citations.

```text
Website URL + Search ──▶ Research (Facts vs. Assumptions) ──▶ Adaptive 10-Q Interview
                                                                         │
                                                                 Updated Profile
                                                                         │
Internal Uploads (CSV/XLSX/PDF/TXT) ──────────┐                          ▼
                                              ▼               Source Discovery (<=30)
Scheduler / Manual ─▶ Crawler (robots.txt) ─▶ De-dup ─▶ Analysis & Ranking ─▶ Monday Brief (10 Sections)
                                                                                 │
                                          Monthly Audit & Context Reassessment ◀─┘
```

### Core Modules
- `core/db.py`: SQLAlchemy ORM (`Company`, `Answer`, `Source`, `SourceEvent`, `Record`, `Brief`, `Run`) supporting local SQLite and hosted PostgreSQL (`postgres://` automatically normalized to `postgresql://`).
- `core/llm.py`: JSON-enforced Groq client (`qwen/qwen3.8-27b` primary, cooldown-aware fallback to `openai/gpt-oss-20b` and `openai/gpt-oss-120b`) with JSON fence stripping and zero-retry SDK bypass for deterministic rate-limit recovery.
- `core/research.py`: Collects homepage text (plus `/about` and `/products` fallback subpages for JS-heavy sites) and DuckDuckGo snippets (`ddgs`), separating URL-grounded `facts` from unverified `assumptions` and explicit `limitations`.
- `core/interview.py`: Adaptive 10-question founder interview covering revenue, segments, pain points, differentiation, competitors, market shifts, risks, priorities, internal data, and key decisions—supporting vague-answer follow-ups, skipping, and inline edits that trigger profile rebuilds.
- `core/sources.py`: Discovers up to 30 candidate URLs strictly validated against search results, checks `robots.txt` for Google News RSS vs. publisher RSS feeds, extracts 5–10 evidence-backed competitors, and handles **Context Change Reassessment** (recording added/removed sources and reasons in `source_events`).
- `core/crawler.py`: Polite crawler (`SignalStackBot/0.1`) enforcing `robots.txt` (`401`/`403`/`5xx`/unreachable = blocked, `404` = allow), per-domain rate limits (2s default), HTML/RSS extraction via `trafilatura` and `feedparser`, and SHA-256 + URL deduplication. Missing publication dates are preserved as `"unknown"`.
- `core/analysis.py`: Prompt-injection-hardened analyzer extracting structured signals, verbatim `evidence_quote`, and weighted ranking score.
- `core/brief.py`: Generates the 10-section Monday Morning Brief (`Executive Summary`, `Top Signals`, `Customer Voice`, `Competitor Moves`, `Market & Macro`, `Internal Feedback & Risks`, `Opportunities`, `Threats`, `Action Items & Owners`, and a Python-built `Source Appendix`), strips any non-existent `[R<id>]` citations, exports Markdown/HTML, and persists action status (`open`, `in_progress`, `done`).
- `core/internal.py`: Parses CSV, Excel, PDF, and text files into provenance-labeled chunks (`filename (row/page/section)`), clearly flags synthetic test inputs as `[SAMPLE DATA]`, and feeds extracted insights into the Signal Stack.
- `jobs/weekly.py` & `jobs/monthly_audit.py`: Automated CLI and GitHub Actions workflows for weekly brief generation (including `--check-schedule` timezone checks) and monthly source hygiene (dead URLs, `>=3` consecutive failures, canonical URL duplicates, low-score `<0.35` flags, and fresh discovery).

---

## 2. Scoring, Grounding & Verification Safeguards

### Weighted Ranking Formula
Each analyzed record receives a deterministic composite score in `[0.0, 1.0]`:

$$\text{Score} = 0.25(\text{Relevance}) + 0.20(\text{Impact}) + 0.15(\text{Urgency}) + 0.15(\text{Reliability}) + 0.15(\text{Recency}) + 0.10(\text{Novelty})$$

where `Recency = max(0, 1 - age_days / 90)` for parseable dates and `0.30` when publication date is missing or `"unknown"`.

### Hallucination & Trust Controls
1. **Strict URL Grounding:** Research facts and discovered sources are rejected or moved to `assumptions` if their URL does not appear in retrieved evidence/search results.
2. **Verbatim Quote Verification:** If the LLM's `evidence_quote` is not a normalized substring of the crawled article text, `verification` is downgraded to `unverified`.
3. **Multi-Source Corroboration:** A signal cannot retain `verified` status unless supported by a high-reliability official source (`reliability >= 0.80`), internal evidence, or `>= 2` independent domains; otherwise it is downgraded to `single_source`.
4. **Brief Citation Enforcement:** Regex validation (`[R(\d+)]`) strips any citation ID outside the top-30 DB records included in the brief, and Section 10 (`Source Appendix`) is constructed deterministically in Python from SQLAlchemy rows.

---

## 3. Database Portability (`DATABASE_URL`)

Signal Stack uses SQLAlchemy (`core/db.py`), switching seamlessly between local SQLite and hosted PostgreSQL via `DATABASE_URL`:

| Environment | `DATABASE_URL` Setting | Persistence & Notes |
|---|---|---|
| **Local development** | `sqlite:///signal.db` | Zero setup; stores all tables in a local file (gitignored). |
| **Streamlit Community Cloud** | `postgresql://user:pass@host/db?sslmode=require` | Set inside Streamlit App Settings → **Secrets** (`DATABASE_URL = "..."`); required because local SQLite resets on container restarts. |
| **GitHub Actions Scheduler** | Same Postgres URL in repo **Secrets** | Allows Monday weekly runs and monthly audits to write directly to the same database read by the Streamlit UI. |

---

## 4. Verification Summary

### Automated Tests (`pytest` + Streamlit `AppTest`)
- **12 / 12 tests passing** (`tests/test_core.py` and `tests/test_app.py`), covering URL normalization, LLM JSON extraction/fallback, `robots.txt` blocking & hash deduplication, fact/assumption separation, interview skip/edit/rebuild, context-change source diffs, exact scoring & quote downgrading, 10-section brief citation rejection, CSV/Excel internal uploads, weekly schedule matching, monthly audit removal rules, and full 8-page Streamlit navigation on both populated and empty databases.

### Live End-to-End Multi-Industry Run
Verified across three distinct industries using live web search, live HTTP/RSS crawling, and live Groq inference:
- **MeetUniversity** (EdTech / Study Abroad): `22` approved sources (after context change + monthly audit), `5` competitors, `10` interview answers, `53` real crawled external records + `3` clearly labeled `[SAMPLE DATA]` internal CRM insights, and context-change reassessment (`+4` UK/Germany/Ireland STEM sources added, `7` off-focus/noisy feeds removed with reasons).
- **Zerodha** (FinTech / Retail Brokerage): `17` approved sources, `6` competitors, `5` interview answers, `16` real crawled records, and end-to-end `jobs.weekly` execution.
- **PostHog** (Developer Tools / Analytics SaaS): `27` approved sources, `9` competitors, `5` interview answers, `61` real crawled records.
- **Totals:** `130` real external records crawled across 3 industries; `24` logged `Run` entries including visible `partial` crawl failures on sites enforcing `robots.txt` disallows or HTTP `403` blocks; 3 formatted briefs exported to `samples/`.
