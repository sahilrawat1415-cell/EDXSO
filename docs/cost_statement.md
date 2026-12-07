# Signal Stack — Cost Statement

**Target Monthly Operating Cost:** **$0.00 / month** (100% free-tier APIs, open-source libraries, and free-tier hosting).

---

## 1. Component Cost Breakdown

| Layer | Provider / Tool | Plan / Tier | Monthly Cost | Limits & Constraints |
|---|---|---|---|---|
| **UI Hosting** | Streamlit Community Cloud | Free Tier | $0.00 | Public GitHub repo hosting; apps sleep on inactivity; ephemeral local disk (requires external Postgres). |
| **LLM Inference** | Groq API (`qwen/qwen3.8-27b`, `openai/gpt-oss-20b`, `openai/gpt-oss-120b`) | Free Tier | $0.00 | 8,000 tokens/min and 1,000 requests/day per model observed on account; `core/llm.py` rotates across models on `429` cooldowns. |
| **Web Search** | `ddgs` (DuckDuckGo Search) | Open Source / Free | $0.00 | Unauthenticated search; rate limits apply under heavy burst queries. |
| **Crawling & Parsing** | `httpx`, `trafilatura`, `feedparser`, `pypdf`, `pandas`, `openpyxl` | Open Source | $0.00 | Runs locally or inside GitHub Actions; obeys `robots.txt` and 2s domain rate limits. |
| **Database (Local)** | SQLite (`sqlite:///signal.db`) | Built-in | $0.00 | Single-machine file storage; ideal for local development and testing. |
| **Database (Cloud)** | Neon or Supabase PostgreSQL | Free Tier | $0.00 | Neon Free (0.5 GB storage) or Supabase Free (500 MB database); sufficient for thousands of records and weekly briefs. |
| **Scheduler** | GitHub Actions (`.github/workflows/schedule.yml`) | Free for Public Repos | $0.00 | Unlimited minutes on public repositories; ~1–2 min/run (2,000 free mins/month even on private repos). |

---

## 2. Estimated Weekly Token & Execution Budget (Per Company)

Using compact profile and record payloads implemented in `core/`:

| Operation | Frequency | Avg. LLM Calls | Est. Tokens / Run |
|---|---|---|---|
| Initial Research + Profile Rebuild | Once (or on edit) | 2 | ~2,500 tokens |
| 10-Question Founder Interview | Once per company | 10 | ~6,000 tokens |
| Source Discovery | Monthly / on setup | 2 | ~3,500 tokens |
| Signal Analysis (up to 25 new records) | Weekly | 25 | ~18,000 tokens |
| Monday Morning Brief Generation | Weekly | 1 | ~2,500 tokens |
| **Steady-State Weekly Total (3 companies)** | **Weekly** | **~78 calls** | **~61,500 tokens/week (~246k/month)** |

At ~246k tokens/month across 3 companies, steady-state usage stays comfortably inside Groq's free tier without paid upgrades.

---

## 3. Operational Limitations & Mitigations
- **Free-Tier TPM Caps (8,000 TPM / 1,000 OTPM):** Prompts in `core/research.py`, `core/interview.py`, `core/sources.py`, `core/analysis.py`, and `core/brief.py` are trimmed to compact fields via `truncate_for_tokens()`, and `core/llm.py` enforces `Retry-After` cooldown rotation across Groq models plus optional OpenRouter/Gemini fallbacks while logging token usage in the `Usage` table.
- **Crawler Blocking:** Sites returning `401`/`403`/`5xx` or disallowing bots in `robots.txt` (including Google News RSS) are never bypassed; failures are surfaced in Source Manager health metrics and `Run` logs, while publisher RSS feeds are probed as compliant alternatives.
- **Database Persistence in Deployment:** Moving `DATABASE_URL` from `sqlite:///signal.db` to a hosted Neon/Supabase PostgreSQL URI prevents data loss between Streamlit Community Cloud restarts and GitHub Actions scheduled runs.
