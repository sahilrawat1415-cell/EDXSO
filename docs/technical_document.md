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
- `core/db.py`: SQLAlchemy ORM (`Company`, `Answer`, `Source`, `SourceEvent`, `Record`, `Brief`, `Run`, `Usage`) supporting local SQLite and hosted PostgreSQL via `psycopg[binary]` (`postgres://` normalized to `postgresql+psycopg://` with password URL-encoding, `published_date DATE` migration, and `cascade_delete_company`).
- `core/llm.py`: Multi-provider JSON client (`qwen/qwen3.8-27b` primary, validated against Groq's live models list, cooldown fallback across `openai/gpt-oss-20b` and `openai/gpt-oss-120b`, plus optional OpenRouter/Gemini backups), `Retry-After` backoff with jitter, schema validation retry, `LLMUnavailable` error handling, and `Usage` token logging.
- `core/research.py`: Collects homepage text (plus `/about`, `/about-us`, `/pricing`, `/products`, `/solutions`, `/blog`, and `sitemap.xml` fallbacks for JS-heavy sites) and multi-backend web search (`ddgs` -> optional Brave API -> Google News RSS), separating URL-grounded `facts` from `assumptions` and flagging `incomplete` profiles (`< 3` evidence sources).
- `core/interview.py`: Adaptive 10-question founder interview covering revenue, segments, pain points, differentiation, competitors, market shifts, risks, priorities, internal data, and key decisions—supporting vague-answer follow-ups, skipping, and inline edits that trigger profile rebuilds.
- `core/sources.py`: Discovers up to 30 candidate URLs strictly validated against search results, classifies `source_type` (`official`, `news`, `vendor_blog`, `forum`, etc.) with reliability caps, filters low-value `/comments/feed` / `/tag/` / `/archive/` feeds, extracts 5–10 evidence-backed competitors, and handles **Context Change Reassessment** (recording added/removed sources in `source_events`).
- `core/crawler.py`: Polite crawler (`SignalStackBot/0.1`) enforcing `robots.txt` (24h cache, 1 retry on timeout/5xx, `401`/`403` blocked), per-domain 2s rate limits, 45s run budget, page text-hash change diff summaries, RSS/snippet fallbacks for blocked pages, normalized ISO/`NULL` `published` dates (rejecting sentinel/future/crawl dates), and optional `auto_analyze`.
- `core/analysis.py`: Prompt-injection-hardened (`<article>` delimiters) analyzer running in resumable batches of 10 (`analysis_error` per record), NFKC + fuzzy quote verification (`SequenceMatcher > 0.90`), Python-computed `verification`, and calibrated weighted scoring.
- `core/brief.py`: Generates the 10-section Monday Morning Brief selecting fresh 7-day/unused records (falling back to `"Carried over from earlier weeks"` when `< 5` new records exist), excluding `score IS NULL` and `sample_data` by default, capping domains at 3/brief and sections at 5 bullets, gating `"confirmed"` to `verified` records, enforcing `MIN_ACTION_SCORE = 0.45`, stripping invalid `[R<id>]` citations, and exporting XSS-escaped HTML.
- `core/internal.py`: Parses CSV, Excel, PDF, and text files into provenance-labeled chunks (`filename (row/page/section)`), clearly flags synthetic test inputs as `[SAMPLE DATA]`, and feeds extracted insights into the Signal Stack.
- `jobs/weekly.py` & `jobs/monthly_audit.py`: Hourly `--check-schedule` scheduler (idempotent per ISO week with `> 8d` catch-up) and monthly source audit (removing only `>= 3` `dns`/`http_404`/`http_410` or duplicate canonical URLs while keeping `robots_blocked`/`http_403` and proposing RSS replacements).

---

## 2. Scoring, Grounding & Verification Safeguards

### Weighted Ranking Formula
Each analyzed record receives a deterministic composite score in `[0.0, 1.0]`:

$$\text{Score} = 0.22(\text{Relevance}) + 0.18(\text{Impact}) + 0.15(\text{Urgency}) + 0.13(\text{Reliability}) + 0.12(\text{Recency}) + 0.10(\text{Novelty}) + 0.10(\text{EvidenceStrength}) + \text{VerAdj}$$

where `Recency = max(0, 1 - age_days / 90)` for parseable dates (`0.30` when `published` is `NULL`), `VerAdj = +0.05` for `verified`, `0.0` for `single_source`, and `-0.10` for `unverified`, followed by duplicate-story clustering penalties and rank calibration across `[0.1, 0.98]`.

### Hallucination & Trust Controls
1. **Strict URL Grounding:** Research facts and discovered sources are rejected or moved to `assumptions` if their URL does not appear in retrieved evidence/search results.
2. **Normalized Verbatim Quote Verification:** Quotes are checked after Unicode NFKC, smart-quote, and whitespace normalization (plus `SequenceMatcher > 0.90`); missing quotes force `verification = "unverified"`.
3. **Python Verification Computation:** `verification` is computed deterministically in Python (`verified` when from the company's own domain, a regulator/exchange domain, internal data, or corroborated by `>= 2` distinct domains on the same entity/event within 14 days; `single_source` otherwise), preserving the LLM's claim separately as `llm_claim`.
4. **Brief Citation & Safety Enforcement:** Regex validation (`[R(\d+)]`) strips any ID outside the selected records, gates the word `"confirmed"` to `verified` records, excludes `sample_data` by default (tagging `[SAMPLE]` when included), and escapes HTML in `brief_to_html()`.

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

### Automated Tests (`pytest` + Streamlit `AppTest` + `ruff`)
- **23 / 23 tests passing** (`tests/test_core.py` and `tests/test_app.py`) and **`ruff` clean**, covering `postgresql+psycopg://` URL normalization, `parse_published_date()` and sentinel/crawl-date migration, `LLMUnavailable` & schema validation retry, `robots.txt` 24h cache + page diff summaries + blocked RSS fallback, resumable 10-record batch `analyze_company()` with per-record `analysis_error`, Python verification & fuzzy Unicode quote matching, `web_search()` fallbacks & `incomplete` flag, low-value feed filtering, 7-day/carried-over/domain-capped/XSS-safe brief generation, ISO-week idempotent + `>8d` catch-up scheduling, `APP_PASSWORD` login gate, temporary SQLite fallback banner/disabled triggers, and cascade company deletion.

### Live End-to-End Multi-Industry Run
Verified across three distinct industries using live web search, live HTTP/RSS crawling, and live Groq inference (plus live NVIDIA research verification):
- **MeetUniversity** (EdTech / Study Abroad): `22` approved sources (after context change + monthly audit), `5` competitors, `10` interview answers, `56` records (`0` unscored, `0` bad dates), and regenerated non-overlapping brief (`0%` overlap with previous brief).
- **Zerodha** (FinTech / Retail Brokerage): `17` approved sources, `6` competitors, `5` interview answers, `16` records (`0` unscored), and regenerated brief demonstrating `"Carried over from earlier weeks"` fallback.
- **PostHog** (Developer Tools / Analytics SaaS): `27` approved sources, `9` competitors, `5` interview answers, `61` records (`0` unscored, `19` Python-verified records), and regenerated non-overlapping brief (`0%` overlap).
- **Totals:** `133` records (`0` `score IS NULL`, `0` sentinel/crawl-date `published` rows) across 3 industries; regenerated Markdown/HTML briefs exported to `samples/`.
