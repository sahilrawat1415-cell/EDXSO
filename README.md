# Signal Stack: Company Intelligence and Executive Briefing Engine

Enter a company name and website. Signal Stack researches the company, interviews the founder, builds a justified source list, monitors it and produces a Monday Morning Brief with traceable evidence.

> Status: implemented and verified (12 automated `pytest` + Streamlit `AppTest` checks passing; live multi-company runs verified across MeetUniversity, Zerodha, and PostHog).

## Features
- [x] Company setup and initial research (facts separated from assumptions)
- [x] Adaptive 10-question interview with follow-ups, skip and edit
- [x] Signal Stack: Customers, Competitors, Market, Internal
- [x] Source manager: add, remove, approve, health, history
- [x] Crawler with robots.txt checks, rate limits and de-duplication
- [x] Analysis and ranking engine
- [x] Intelligence feed with filters
- [x] Monday Morning Brief with history, action tracking and export
- [x] Internal uploads: CSV, Excel, PDF, text
- [x] Weekly brief and monthly source audit
- [x] Context change: reassess sources and explain differences

## Architecture
```
Website URL -> Research -> Interview -> Company Profile
                                            |
                                     Source Discovery -> User approval
                                            |
Scheduler -> Crawler -> De-duplication -> Analysis -> Ranking -> Brief
Uploads ------------------------------------^
```

## Tech stack
| Layer | Tool |
|---|---|
| UI | Streamlit |
| Logic | Python 3.11 / 3.12 |
| LLM | Groq API (free tier, multi-model cooldown fallback) |
| Database | SQLite locally, PostgreSQL (Neon or Supabase) when deployed |
| Search | ddgs, publisher RSS discovery |
| Crawling | httpx, trafilatura, feedparser |
| Files | pandas, openpyxl, pypdf |
| Scheduler | GitHub Actions |

## Project structure
```
signal-stack/
├── app.py
├── core/
│   ├── db.py
│   ├── llm.py
│   ├── research.py
│   ├── interview.py
│   ├── sources.py
│   ├── crawler.py
│   ├── analysis.py
│   ├── brief.py
│   └── internal.py
├── jobs/
│   ├── weekly.py
│   └── monthly_audit.py
├── tests/
│   ├── test_core.py
│   └── test_app.py
├── .github/workflows/schedule.yml
├── .streamlit/config.toml
├── docs/
│   ├── technical_document.md
│   └── cost_statement.md
├── samples/
│   ├── meetuniversity_monday_brief.md
│   ├── meetuniversity_monday_brief.html
│   ├── zerodha_monday_brief.md
│   ├── zerodha_monday_brief.html
│   ├── posthog_monday_brief.md
│   └── posthog_monday_brief.html
├── requirements.txt
├── .env.example
└── README.md
```

## Setup
```bash
git clone https://github.com/sahilrawat1415-cell/EDXSO.git
cd EDXSO
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # set GROQ_API_KEY and DATABASE_URL
python -c "from core.db import init_db; init_db()"
streamlit run app.py
```

### Environment variables
| Name | Purpose |
|---|---|
| GROQ_API_KEY | Primary Groq LLM API key (free tier) |
| GROQ_MODEL | Groq model (default: `qwen/qwen3.8-27b`; auto-falls back to `openai/gpt-oss-20b` and `openai/gpt-oss-120b`) |
| DATABASE_URL | `sqlite:///signal.db` locally, or a hosted PostgreSQL URL (`postgresql://...`) when deployed |

### How to use `DATABASE_URL` (Local vs. Deployed)
1. **Local development (default):** Keep `DATABASE_URL=sqlite:///signal.db` in `.env`. SQLAlchemy creates and reads a local `signal.db` file with zero external setup.
2. **Deployed (Streamlit Community Cloud + GitHub Actions):** SQLite files on Streamlit Cloud reset on restarts and are not shared with GitHub Actions runners. Use a free hosted PostgreSQL database instead:
   - Create a free database on **Neon** (`neon.tech`) or **Supabase** (`supabase.com`) and copy the PostgreSQL connection URI:
     ```text
     postgresql://USER:PASSWORD@HOST:5432/DBNAME?sslmode=require
     ```
     *(If a provider gives `postgres://...`, `core/db.py` automatically converts it to `postgresql://...` for SQLAlchemy.)*
   - Add it to **Streamlit Community Cloud** → App Settings → **Secrets**:
     ```toml
     GROQ_API_KEY = "gsk_..."
     GROQ_MODEL = "qwen/qwen3.8-27b"
     DATABASE_URL = "postgresql://USER:PASSWORD@HOST:5432/DBNAME?sslmode=require"
     ```
   - Add `GROQ_API_KEY`, `GROQ_MODEL`, and the exact same `DATABASE_URL` to **GitHub Repo Settings → Secrets and variables → Actions** so `jobs/weekly.py` and `jobs/monthly_audit.py` write directly to the live database.

## Usage
1. Add a company on **Setup** (demo: `MeetUniversity`, `https://www.meetuniversity.com`)
2. Review separated facts and assumptions on **Profile**
3. Complete, skip, or edit answers in the 10-question **Interview**
4. Discover and approve monitoring sources across the **Signal Stack** & **Source Manager**
5. Run a crawl and analyze signals in **Feed** (or upload CSV/Excel/PDF/TXT internal notes)
6. Generate, track actions, and export Markdown/HTML on **Monday Brief**

## Scheduled jobs
| Job | Schedule | Command |
|---|---|---|
| Weekly brief | Monday 07:00 IST (`30 1 * * 1` UTC) | `python -m jobs.weekly` |
| Custom-time check | Optional hourly cron | `python -m jobs.weekly --check-schedule` |
| Source audit | 1st of month, 08:00 IST (`30 2 1 * *` UTC) | `python -m jobs.monthly_audit` |

## Testing
```bash
pytest -v
```

## Ranking
| Factor | Weight |
|---|---|
| Relevance | 25% |
| Business impact | 20% |
| Urgency | 15% |
| Source credibility | 15% |
| Recency | 15% |
| Novelty | 10% |

Source reliability, evidence strength and strategic relevance are stored separately. A model's confidence is not proof that an event happened.

## Responsible crawling
Public sources only. `robots.txt` is respected, requests are rate limited, and no login or technical protection is bypassed.

## Cost and limitations
Uses only free or open-source tools ($0/month; see [docs/cost_statement.md](docs/cost_statement.md) and [docs/technical_document.md](docs/technical_document.md)). LLM and hosting free tiers have rate limits that can change. Some sites block crawlers, and some pages have no publication date; these are shown as `unknown`.

## Demo
- Sample briefs: [samples/](samples/)
- Technical & cost docs: [docs/technical_document.md](docs/technical_document.md), [docs/cost_statement.md](docs/cost_statement.md)
- Live URL: _add after Streamlit Community Cloud deploy_
- Video: _add_

## Author
Sahil Rawat
