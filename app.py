import contextlib
import datetime as dt
import hmac
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import text
from sqlalchemy.orm import load_only

with contextlib.suppress(Exception):
    st.secrets.load_if_toml_exists()

from core import db as core_db
from core.analysis import analyze_company
from core.brief import brief_to_html, generate_brief, update_action_status
from core.crawler import crawl, normalize_url
from core.db import (
    Answer,
    Brief,
    Company,
    Record,
    Run,
    Session,
    Source,
    SourceEvent,
    Usage,
    cascade_delete_company,
    configure_engine,
    init_db,
    normalize_db_url,
    now,
)
from core.internal import ingest_internal_file
from core.interview import TOTAL_QUESTIONS, get_history, next_question, save_answer, update_answer
from core.llm import LLMUnavailable, configured_providers
from core.research import rebuild_profile, research
from core.sources import (
    CATEGORIES,
    add_manual_source,
    discover_sources,
    reassess_sources_on_context_change,
    update_source_status,
)
from jobs.monthly_audit import audit_company
from jobs.weekly import run_for_company, run_weekly

logger = logging.getLogger("signalstack.app")

PAGES = [
    "Setup",
    "Profile",
    "Interview",
    "Signal Stack",
    "Source Manager",
    "Feed",
    "Monday Brief",
    "Settings",
]

st.set_page_config(
    page_title="Signal Stack",
    page_icon=":material/radar:",
    layout="wide",
)


def _get_secret(key: str) -> str:
    val = os.getenv(key, "").strip()
    if val:
        return val
    try:
        return str(st.secrets.get(key, "")).strip()
    except Exception:
        return ""


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_") or "company"


def _canonical_host_path(url: str) -> str:
    p = urlparse(normalize_url(url))
    return f"{p.netloc.lower().removeprefix('www.')}{p.path.rstrip('/').lower()}"


def _log_failed_run(company_id: int | None, job: str, exc: Exception):
    try:
        with Session() as s:
            s.add(Run(company_id=company_id, job=job, status="failed", log=f"{type(exc).__name__}: {exc}"[:500]))
            s.commit()
    except Exception:
        logger.exception("Could not record failed run for job=%s", job)


def _show_action_error(company_id: int | None, job: str, exc: Exception):
    _log_failed_run(company_id, job, exc)
    logger.exception("Action %s failed", job)
    if isinstance(exc, LLMUnavailable):
        st.error(str(exc), icon=":material/cloud_off:")
    else:
        st.error(f"{job.replace('_', ' ').title()} failed: {type(exc).__name__}. Check Settings → Run logs for details.", icon=":material/error:")


def _bump_cache():
    st.session_state["cache_epoch"] = st.session_state.get("cache_epoch", 0) + 1


# ---------------------------------------------------------------------------
# A1: Optional App Password Gate (enabled when APP_PASSWORD is set)
# ---------------------------------------------------------------------------
_app_password = _get_secret("APP_PASSWORD")
if _app_password and not st.session_state.get("authenticated"):
    with st.container(border=True):
        st.subheader("Signal Stack — Sign in", icon=":material/lock:", anchor=False)
        with st.form("login_form", border=False):
            entered_pw = st.text_input("App password", type="password", key="login_password_input")
            login_ok = st.form_submit_button("Unlock app", type="primary", icon=":material/login:")
        if login_ok:
            if hmac.compare_digest(entered_pw, _app_password):
                st.session_state["authenticated"] = True
                st.rerun()
            else:
                st.error("Incorrect password.", icon=":material/error:")
    st.stop()


# ---------------------------------------------------------------------------
# F4: Database connection with 3-try SELECT 1 backoff & safe SQLite fallback
# ---------------------------------------------------------------------------
is_fallback_db = bool(st.session_state.get("force_local_sqlite"))
_fallback_db_url = f"sqlite:///{(Path(tempfile.gettempdir()) / 'signalstack_fallback.db').as_posix()}"
target_db_url = _fallback_db_url if is_fallback_db else normalize_db_url(None)

if "[YOUR-DATABASE-PASSWORD]" in target_db_url or "[YOUR-PASSWORD]" in target_db_url:
    st.error(
        "Database configuration requires your database password in Secrets before PostgreSQL can connect.",
        icon=":material/error:",
    )
    if st.button("Use temporary local SQLite instead", type="primary"):
        st.session_state["force_local_sqlite"] = True
        st.rerun()
    st.stop()

if target_db_url != core_db.engine.url.render_as_string(hide_password=False):
    configure_engine(target_db_url)

db_ready = False
for attempt in range(3):
    try:
        with core_db.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        init_db()
        db_ready = True
        break
    except Exception:
        logger.exception("Database startup check attempt %d failed", attempt + 1)
        if attempt < 2:
            time.sleep(0.5 * (2**attempt))

if not db_ready:
    st.error(
        "Unable to connect to the configured PostgreSQL database. Check your `DATABASE_URL` credentials in Secrets or server logs.",
        icon=":material/lock:",
    )
    if st.button("Use temporary local SQLite instead", type="primary"):
        st.session_state["force_local_sqlite"] = True
        st.rerun()
    st.stop()

if is_fallback_db:
    st.error(
        "TEMPORARY LOCAL DATABASE. Data will be lost and is not shared with scheduled jobs.",
        icon=":material/warning:",
    )


@st.cache_data(ttl=60)
def _load_company_summary(company_id: int, cache_epoch: int) -> dict:
    with Session() as s:
        sources = (
            s.query(Source)
            .options(load_only(Source.id, Source.category, Source.kind, Source.status))
            .filter_by(company_id=company_id)
            .all()
        )
        records = (
            s.query(Record)
            .options(load_only(Record.id, Record.score, Record.analysis, Record.is_internal))
            .filter_by(company_id=company_id)
            .all()
        )
        answers_count = s.query(Answer).filter_by(company_id=company_id).count()
        briefs_count = s.query(Brief).filter_by(company_id=company_id).count()
    return {
        "sources": [(x.category, x.kind, x.status) for x in sources],
        "records": [(x.score, (x.analysis or {}).get("area") if isinstance(x.analysis, dict) else None, x.is_internal) for x in records],
        "answers_count": answers_count,
        "briefs_count": briefs_count,
    }


def _render_onboarding_checklist(comp: Company):
    summary = _load_company_summary(comp.id, st.session_state.get("cache_epoch", 0))
    srcs = summary["sources"]
    recs = summary["records"]
    steps = [
        ("Research", bool((comp.profile or {}).get("facts"))),
        ("Interview", summary["answers_count"] > 0),
        ("Discover", len(srcs) > 0),
        ("Approve", any(st_val == "approved" and kind != "upload" for _, kind, st_val in srcs)),
        ("Crawl", len(recs) > 0),
        ("Analyze", any(score is not None for score, _, _ in recs)),
        ("Brief", summary["briefs_count"] > 0),
    ]
    next_step = next((name for name, done in steps if not done), "Complete")
    pills_md = " → ".join(
        f":green-badge[:material/check: {name}]" if done else (f":blue-badge[**Next: {name}**]" if name == next_step else f":gray-badge[{name}]")
        for name, done in steps
    )
    st.markdown(pills_md)


def _source_mix_warning(company_id: int):
    with Session() as s:
        approved = (
            s.query(Source)
            .options(load_only(Source.id, Source.kind))
            .filter_by(company_id=company_id, status="approved")
            .filter(Source.kind != "upload")
            .all()
        )
    if approved:
        rss_n = sum(1 for src in approved if src.kind == "rss")
        pct = rss_n / len(approved)
        if pct < 0.30:
            st.warning(
                f"Low RSS mix: only {rss_n}/{len(approved)} ({pct:.0%}) of approved sources are RSS feeds (recommended ≥ 30% for fresh weekly signals).",
                icon=":material/rss_feed:",
            )


# ---------------------------------------------------------------------------
# Sidebar navigation & active company context
# ---------------------------------------------------------------------------
with st.sidebar:
    st.title("Signal Stack", anchor=False)
    st.caption("Company intelligence & executive briefing engine")

    with Session() as s:
        companies = s.query(Company).order_by(Company.id).all()
        latest_failed_run = s.query(Run).filter_by(status="failed").order_by(Run.id.desc()).first()

    selected_company = None
    if companies:
        company_map = {c.id: c for c in companies}
        company_ids = [c.id for c in companies]
        st.session_state.setdefault("active_company_id", company_ids[0])
        if st.session_state["active_company_id"] not in company_map:
            st.session_state["active_company_id"] = company_ids[0]
        active_id = st.selectbox(
            "Active company",
            options=company_ids,
            format_func=lambda cid: company_map[cid].name,
            key="active_company_id",
        )
        selected_company = company_map[active_id]
    else:
        st.caption("No companies added yet.")

    page = st.sidebar.radio("Navigation", PAGES, key="nav_page")

    providers = configured_providers()
    db_kind = "SQLite (temp)" if is_fallback_db else ("Postgres" if core_db.engine.url.drivername.startswith("postgres") else "SQLite")
    st.caption("System status")
    badges = []
    if providers["groq_configured"] or providers["openrouter_configured"] or providers["gemini_configured"]:
        badges.append(":green-badge[LLM ready]")
    else:
        badges.append(":red-badge[LLM unset]")
    badges.append(f":blue-badge[{db_kind}]" if not is_fallback_db else f":red-badge[{db_kind}]")
    if latest_failed_run:
        badges.append(":red-badge[Job failure logged]")
    st.markdown(" ".join(badges))


def _require_company() -> Company | None:
    if not selected_company:
        st.info("Add a company on the **Setup** page first to unlock this view.", icon=":material/info:")
        return None
    return selected_company


# ---------------------------------------------------------------------------
# Page 1: Setup
# ---------------------------------------------------------------------------
if page == "Setup":
    st.header("Company setup & initial research", icon=":material/rocket_launch:", anchor=False)
    st.caption("Enter a company name and website to run automated web research, separating verified facts from assumptions.")

    with st.container(border=True):
        with st.form("setup_company_form", border=False):
            c1, c2 = st.columns(2)
            with c1:
                comp_name = st.text_input("Company name", placeholder="e.g. MeetUniversity")
            with c2:
                comp_url = st.text_input("Website URL", placeholder="e.g. https://www.meetuniversity.com")
            submitted = st.form_submit_button("Research & create company", type="primary", icon=":material/search:")

        if submitted:
            if not comp_name.strip() or not comp_url.strip():
                st.warning("Enter both a company name and website URL.", icon=":material/warning:")
            else:
                norm_url = normalize_url(comp_url)
                canon = _canonical_host_path(norm_url)
                with Session() as s:
                    existing = next((c for c in s.query(Company).all() if _canonical_host_path(c.url) == canon), None)
                if existing:
                    st.warning(f"Company **{existing.name}** ({existing.url}) already exists. Switched active company.", icon=":material/info:")
                    st.session_state["active_company_id"] = existing.id
                else:
                    try:
                        with st.status(f"Researching {comp_name.strip()}...", expanded=True) as status:
                            st.write("Checking robots.txt and fetching public pages...")
                            profile = research(comp_name.strip(), norm_url)
                            st.write("Saving company profile to database...")
                            with Session() as s:
                                comp = Company(name=comp_name.strip(), url=norm_url, profile=profile)
                                s.add(comp)
                                s.flush()
                                s.add(
                                    Run(
                                        company_id=comp.id,
                                        job="research",
                                        status="success",
                                        log=f"Researched {comp.name} ({comp.url}): {len(profile.get('facts', []))} facts, {len(profile.get('assumptions', []))} assumptions.",
                                    )
                                )
                                s.commit()
                                new_id = comp.id
                            st.session_state["active_company_id"] = new_id
                            _bump_cache()
                            status.update(label=f"Profile created for {comp_name.strip()}", state="complete")
                        st.toast(f"Saved {comp_name.strip()}", icon=":material/check_circle:")
                        st.rerun()
                    except Exception as exc:
                        _show_action_error(None, "research", exc)

    st.subheader("Tracked companies", icon=":material/domain:", anchor=False)
    if not companies:
        st.caption("No companies tracked yet. Create your first company above.")
    else:
        with Session() as s:
            rows = []
            for c in companies:
                src_count = s.query(Source).filter_by(company_id=c.id, status="approved").count()
                rec_count = s.query(Record).filter_by(company_id=c.id).count()
                ans_count = s.query(Answer).filter_by(company_id=c.id).count()
                brief_count = s.query(Brief).filter_by(company_id=c.id).count()
                rows.append(
                    {
                        "Name": c.name,
                        "Website": c.url,
                        "Approved sources": src_count,
                        "Records": rec_count,
                        "Interview Q&As": ans_count,
                        "Briefs": brief_count,
                        "Schedule": f"{c.brief_day} {c.brief_time} ({c.brief_tz})",
                    }
                )
        st.dataframe(
            pd.DataFrame(rows),
            column_config={"Website": st.column_config.LinkColumn("Website")},
            hide_index=True,
        )


# ---------------------------------------------------------------------------
# Page 2: Profile
# ---------------------------------------------------------------------------
elif page == "Profile":
    comp = _require_company()
    if comp:
        with Session() as s:
            comp = s.get(Company, comp.id)
        _render_onboarding_checklist(comp)
        profile = comp.profile or {}
        if profile.get("incomplete"):
            st.warning("Research incomplete: fewer than 3 public sources were retrieved. Complete the founder interview or add sources manually.", icon=":material/warning:")

        facts = profile.get("facts") or []
        assumptions = profile.get("assumptions") or []
        competitors = profile.get("competitors") or []
        limitations = profile.get("limitations") or []

        with st.container(horizontal=True, vertical_alignment="center"):
            st.header(comp.name, icon=":material/business:", anchor=False)
            st.badge(comp.url, color="blue", icon=":material/link:")

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Verified facts", len(facts))
        m2.metric("Assumptions", len(assumptions))
        m3.metric("Competitors", len(competitors))
        m4.metric("Crawl limitations", len(limitations))

        if st.button("Rebuild profile from interview", icon=":material/refresh:", type="secondary"):
            try:
                with st.spinner("Updating profile from founder answers..."):
                    rebuild_profile(comp.id)
                _bump_cache()
                st.toast("Profile rebuilt from interview answers", icon=":material/check_circle:")
                st.rerun()
            except Exception as exc:
                _show_action_error(comp.id, "rebuild_profile", exc)

        with st.container(border=True):
            st.subheader("Overview & positioning", icon=":material/article:", anchor=False)
            st.write(profile.get("summary") or "No summary generated yet.")
            c1, c2, c3 = st.columns(3)
            with c1:
                st.caption("Positioning")
                st.write(profile.get("positioning") or "Not specified")
            with c2:
                st.caption("Products / services")
                for p in profile.get("products") or ["None listed"]:
                    st.markdown(f"- {p}")
            with c3:
                st.caption("Customer segments")
                for seg in profile.get("segments") or ["None listed"]:
                    st.markdown(f"- {seg}")

        col_facts, col_assumptions = st.columns(2)
        with col_facts, st.container(border=True):
            st.subheader("Grounded facts", icon=":material/verified:", anchor=False)
            if not facts:
                st.caption("No grounded facts recorded.")
            for f in facts:
                if isinstance(f, dict):
                    src_u = f.get("source_url") or ""
                    if src_u == "founder_interview":
                        st.markdown(f"- {f.get('claim', '')} :green-badge[Founder interview]")
                    elif src_u.startswith("http"):
                        st.markdown(f"- {f.get('claim', '')} ([source]({src_u}))")
                    else:
                        st.markdown(f"- {f.get('claim', '')}")
        with col_assumptions, st.container(border=True):
            st.subheader("Assumptions to verify", icon=":material/help:", anchor=False)
            if not assumptions:
                st.caption("No outstanding assumptions.")
            for a in assumptions:
                st.markdown(f"- :orange-badge[Assumption] {a}")

        with st.container(border=True):
            st.subheader("Identified competitors", icon=":material/groups:", anchor=False)
            if not competitors:
                st.caption("Run Source Discovery on the Signal Stack page to identify 5–10 competitors with evidence.")
            else:
                comp_df = pd.DataFrame(
                    [
                        {
                            "Competitor": c.get("name", "") if isinstance(c, dict) else str(c),
                            "Evidence": c.get("evidence", "") if isinstance(c, dict) else "",
                            "Source": c.get("source_url", "") if isinstance(c, dict) else "",
                        }
                        for c in competitors
                    ]
                )
                st.dataframe(
                    comp_df,
                    column_config={"Source": st.column_config.LinkColumn("Source")},
                    hide_index=True,
                )

        if limitations:
            st.warning("Research limitations observed:\n" + "\n".join(f"- {lim}" for lim in limitations), icon=":material/warning:")


# ---------------------------------------------------------------------------
# Page 3: Interview
# ---------------------------------------------------------------------------
elif page == "Interview":
    comp = _require_company()
    if comp:
        with Session() as s:
            comp = s.get(Company, comp.id)
        history = get_history(comp.id)
        answered_count = sum(1 for h in history if not h["skipped"])
        skipped_count = sum(1 for h in history if h["skipped"])

        st.header(f"Adaptive founder interview — {comp.name}", icon=":material/forum:", anchor=False)
        st.progress(min(1.0, len(history) / TOTAL_QUESTIONS), text=f"Question {min(len(history), TOTAL_QUESTIONS)} of {TOTAL_QUESTIONS} ({answered_count} answered, {skipped_count} skipped)")

        if len(history) < TOTAL_QUESTIONS:
            q_state_key = f"pending_q_{comp.id}_{len(history)}"
            if q_state_key not in st.session_state:
                try:
                    with st.spinner("Generating tailored question..."):
                        st.session_state[q_state_key] = next_question(comp.profile or {}, history)
                except Exception as exc:
                    _show_action_error(comp.id, "interview_question", exc)
                    st.stop()
            q_obj = st.session_state[q_state_key]

            with st.container(border=True):
                st.caption(f"Question {len(history) + 1} of {TOTAL_QUESTIONS}")
                st.subheader(q_obj["question"], anchor=False)
                if q_obj.get("why"):
                    st.caption(f"Why this matters: {q_obj['why']}")

                ans_text = st.text_area(
                    "Your answer",
                    placeholder="Share concrete metrics, customer segments, competitors, or upcoming decisions...",
                    key=f"ans_input_{comp.id}_{len(history)}",
                )
                with st.container(horizontal=True):
                    if st.button("Submit answer", type="primary", icon=":material/send:"):
                        if not ans_text.strip():
                            st.warning("Enter an answer or choose Skip question.", icon=":material/warning:")
                        else:
                            save_answer(comp.id, q_obj["question"], q_obj.get("why", ""), ans_text, skipped=False)
                            st.session_state.pop(q_state_key, None)
                            _bump_cache()
                            if len(history) + 1 >= TOTAL_QUESTIONS:
                                try:
                                    with st.spinner("Rebuilding profile with completed interview..."):
                                        rebuild_profile(comp.id)
                                except Exception as exc:
                                    _show_action_error(comp.id, "rebuild_profile", exc)
                            st.toast("Answer saved", icon=":material/check:")
                            st.rerun()

                    if st.button("Skip question", icon=":material/skip_next:"):
                        save_answer(comp.id, q_obj["question"], q_obj.get("why", ""), "", skipped=True)
                        st.session_state.pop(q_state_key, None)
                        _bump_cache()
                        st.toast("Question skipped", icon=":material/fast_forward:")
                        st.rerun()
        else:
            st.success("All 10 interview questions completed! Edit any response below to refine the profile.", icon=":material/task_alt:")
            if st.button("Rebuild profile from final answers", type="primary", icon=":material/refresh:"):
                try:
                    with st.spinner("Rebuilding profile..."):
                        rebuild_profile(comp.id)
                    _bump_cache()
                    st.toast("Company profile updated", icon=":material/check_circle:")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(comp.id, "rebuild_profile", exc)

        if history:
            st.subheader("Interview responses (edit anytime)", icon=":material/edit_note:", anchor=False)
            for idx, item in enumerate(history, start=1):
                badge_txt = "Skipped" if item["skipped"] else "Answered"
                with st.expander(f"Q{idx}: {item['question']} [{badge_txt}]"):
                    if item["why"]:
                        st.caption(item["why"])
                    edited_val = st.text_area("Edit answer", value=item["answer"], key=f"edit_ans_{item['id']}")
                    skip_flag = st.checkbox("Mark skipped", value=item["skipped"], key=f"edit_skip_{item['id']}")
                    if st.button("Save & rebuild profile", key=f"save_edit_{item['id']}", icon=":material/save:"):
                        try:
                            with st.spinner("Updating answer and rebuilding profile..."):
                                update_answer(item["id"], edited_val, skipped=skip_flag, rebuild=True)
                            _bump_cache()
                            st.toast(f"Updated Q{idx} and rebuilt profile", icon=":material/check_circle:")
                            st.rerun()
                        except Exception as exc:
                            _show_action_error(comp.id, "update_answer", exc)


# ---------------------------------------------------------------------------
# Page 4: Signal Stack
# ---------------------------------------------------------------------------
elif page == "Signal Stack":
    comp = _require_company()
    if comp:
        st.header(f"Signal Stack — {comp.name}", icon=":material/layers:", anchor=False)
        _render_onboarding_checklist(comp)
        _source_mix_warning(comp.id)

        summary = _load_company_summary(comp.id, st.session_state.get("cache_epoch", 0))
        srcs = summary["sources"]
        recs = summary["records"]

        pillar_cols = st.columns(4)
        for col, pillar in zip(pillar_cols, ["Customers", "Competitors", "Market", "Internal"], strict=True):
            approved_n = sum(1 for cat, _, st_val in srcs if cat == pillar and st_val == "approved")
            proposed_n = sum(1 for cat, _, st_val in srcs if cat == pillar and st_val == "proposed")
            pillar_scores = [
                sc for sc, area, is_int in recs
                if area == pillar or (pillar == "Internal" and is_int)
            ]
            scored_vals = [sc for sc in pillar_scores if sc is not None]
            avg_s = sum(scored_vals) / len(scored_vals) if scored_vals else 0.0
            with col.container(border=True):
                st.metric(pillar, f"{len(pillar_scores)} signals", delta=f"{approved_n} active / {proposed_n} proposed")
                st.caption(f"Avg score: {avg_s:.2f}")

        col_disc, col_ctx = st.columns(2)
        with col_disc, st.container(border=True):
            st.subheader("Source discovery", icon=":material/travel_explore:", anchor=False)
            st.write("Search public web & RSS feeds using your profile and interview answers to propose up to 30 justified sources.")
            if st.button("Run source discovery", type="primary", icon=":material/search:"):
                try:
                    with st.status("Discovering candidate sources...", expanded=True) as status:
                        res = discover_sources(comp.id, max_sources=30)
                        _bump_cache()
                        status.update(
                            label=f"Proposed {len(res['added'])} new sources from {res['candidates_checked']} candidates",
                            state="complete",
                        )
                    st.toast(f"Added {len(res['added'])} proposed sources", icon=":material/check_circle:")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(comp.id, "discover_sources", exc)

        with col_ctx, st.container(border=True):
            st.subheader("Context change reassessment", icon=":material/sync_alt:", anchor=False)
            st.write("Reassess active sources when your business strategy, target market, or interview answers change.")
            with st.form("context_change_form", border=False):
                change_note = st.text_input(
                    "What changed in the company context?",
                    placeholder="e.g. Shifting focus to B2B enterprise partnerships in Europe",
                )
                reassess_clicked = st.form_submit_button("Reassess sources", icon=":material/compare_arrows:")

            if reassess_clicked:
                note = change_note.strip() or "Updated company profile and founder priorities"
                try:
                    with st.spinner("Reassessing source stack for new context..."):
                        diff = reassess_sources_on_context_change(comp.id, change_note=note)
                    st.session_state[f"last_diff_{comp.id}"] = diff
                    _bump_cache()
                    st.toast("Context reassessment complete", icon=":material/check_circle:")
                except Exception as exc:
                    _show_action_error(comp.id, "context_change", exc)

        diff = st.session_state.get(f"last_diff_{comp.id}")
        if diff:
            with st.container(border=True):
                st.subheader("Latest context-change diff", icon=":material/difference:", anchor=False)
                st.write(diff.get("summary", ""))
                d1, d2 = st.columns(2)
                with d1:
                    st.markdown("**Added (proposed) sources**")
                    if not diff["added"]:
                        st.caption("No new sources added.")
                    for item in diff["added"]:
                        st.markdown(f"- :green-badge[Added] [{item['category']}] {item['url']} — *{item['reason']}*")
                with d2:
                    st.markdown("**Removed sources**")
                    if not diff["removed"]:
                        st.caption("No existing sources removed.")
                    for item in diff["removed"]:
                        st.markdown(f"- :red-badge[Removed] [{item['category']}] {item['url']} — *{item['reason']}*")

        with st.container(border=True):
            st.subheader("Internal uploads (CSV, Excel, PDF, TXT)", icon=":material/upload_file:", anchor=False)
            st.caption("Upload sales notes, lost-deal logs, support tickets, or strategy docs. All findings keep file + row/page provenance.")
            uploaded = st.file_uploader(
                "Upload internal file",
                type=["csv", "xlsx", "xls", "pdf", "txt", "md"],
                key="internal_file_uploader",
            )
            is_sample = st.checkbox("Label extracted insights as sample/demo data", value=False, key="upload_sample_flag")
            if uploaded is not None and st.button("Extract & ingest internal insights", type="primary", icon=":material/bolt:"):
                try:
                    with st.spinner(f"Processing {uploaded.name}..."):
                        res = ingest_internal_file(
                            comp.id,
                            uploaded.name,
                            uploaded.getvalue(),
                            is_sample=is_sample,
                            analyze_now=True,
                        )
                    _bump_cache()
                    st.success(
                        f"Ingested {res['added']} insights from {res['chunks']} chunks in {res['filename']} (skipped {res['skipped']} duplicates).",
                        icon=":material/check_circle:",
                    )
                    if res.get("summary"):
                        st.write(res["summary"])
                except Exception as exc:
                    _show_action_error(comp.id, "upload", exc)


# ---------------------------------------------------------------------------
# Page 5: Source Manager
# ---------------------------------------------------------------------------
elif page == "Source Manager":
    comp = _require_company()
    if comp:
        st.header(f"Source Manager — {comp.name}", icon=":material/dns:", anchor=False)
        _source_mix_warning(comp.id)

        with st.expander("Add source manually", icon=":material/add_link:"), st.form("manual_source_form", border=False):
            m1, m2, m3 = st.columns([3, 1, 1])
            with m1:
                m_url = st.text_input("Source URL", placeholder="https://example.com/blog/feed")
            with m2:
                m_cat = st.selectbox("Category", list(CATEGORIES))
            with m3:
                m_kind = st.selectbox("Kind", ["page", "rss"])
            m_reason = st.text_input("Justification", value="Manually added priority source")
            m_rel = st.slider("Initial reliability", 0.0, 1.0, 0.75, 0.05)
            if st.form_submit_button("Add & approve source", type="primary"):
                if not m_url.strip():
                    st.warning("Enter a URL.")
                else:
                    add_manual_source(
                        comp.id,
                        m_url.strip(),
                        category=m_cat,
                        kind=m_kind,
                        reason=m_reason.strip(),
                        reliability=m_rel,
                        status="approved",
                    )
                    _bump_cache()
                    st.toast("Source added and approved", icon=":material/check_circle:")
                    st.rerun()

        with Session() as s:
            all_sources = s.query(Source).filter_by(company_id=comp.id).order_by(Source.id.desc()).all()
            events = (
                s.query(SourceEvent)
                .filter_by(company_id=comp.id)
                .order_by(SourceEvent.id.desc())
                .limit(100)
                .all()
            )

        c_status, c_cat, c_bulk = st.columns([2, 2, 1])
        with c_status:
            status_filter = st.pills(
                "Status",
                ["proposed", "approved", "removed"],
                selection_mode="multi",
                default=["proposed", "approved"],
                key="src_status_filter",
            )
        with c_cat:
            cat_filter = st.pills(
                "Category",
                ["Customers", "Competitors", "Market", "Internal"],
                selection_mode="multi",
                default=["Customers", "Competitors", "Market", "Internal"],
                key="src_cat_filter",
            )
        with c_bulk:
            proposed_ids = [src.id for src in all_sources if src.status == "proposed"]
            if proposed_ids and st.button(f"Approve all ({len(proposed_ids)})", type="primary", icon=":material/done_all:"):
                for sid in proposed_ids:
                    update_source_status(sid, "approved", reason="Bulk approved in Source Manager")
                _bump_cache()
                st.toast(f"Approved {len(proposed_ids)} proposed sources", icon=":material/check_circle:")
                st.rerun()

        filtered = [
            src
            for src in all_sources
            if (not status_filter or src.status in status_filter)
            and (not cat_filter or src.category in cat_filter)
        ]

        tab_manage, tab_health, tab_history = st.tabs(["Manage sources", "Health overview", "Change history"])

        with tab_manage:
            if not filtered:
                st.caption("No sources match the active filters.")
            for src in filtered:
                with st.container(border=True):
                    top_l, top_r = st.columns([4, 2])
                    with top_l:
                        st.markdown(f"**{src.url}**")
                        st.caption(f"{src.category} · {src.kind} ({src.source_type or 'page'}) · Reliability {src.reliability:.2f} · Status: {src.status}")
                        if src.reason:
                            st.write(src.reason)
                        if src.last_error_kind in ("robots_blocked", "http_403"):
                            st.caption(":orange[Blocked by site (kept for RSS/snippet fallback)]")
                        elif src.last_error_kind == "empty_text":
                            st.caption(":gray[JS-only page (needs_js, skipped)]")
                        elif src.last_error:
                            st.caption(f":red[Last error ({src.fails} fails): {src.last_error}]")
                    with top_r, st.container(horizontal=True, horizontal_alignment="right"):
                        if src.status != "approved" and st.button("Approve", key=f"app_{src.id}", icon=":material/check:"):
                            update_source_status(src.id, "approved", reason="Approved in Source Manager")
                            _bump_cache()
                            st.rerun()
                        if src.status != "removed" and st.button("Remove", key=f"rem_{src.id}", icon=":material/delete:"):
                            update_source_status(src.id, "removed", reason="Removed in Source Manager")
                            _bump_cache()
                            st.rerun()

        with tab_health:
            if not all_sources:
                st.caption("No sources yet.")
            else:
                def _health_label(src: Source) -> str:
                    if src.last_error_kind in ("robots_blocked", "http_403"):
                        return "blocked by site"
                    if src.last_error_kind == "empty_text":
                        return "needs_js"
                    if src.last_error_kind:
                        return src.last_error_kind
                    return "healthy" if src.last_ok else "pending"

                health_df = pd.DataFrame(
                    [
                        {
                            "ID": src.id,
                            "Category": src.category,
                            "Kind": src.kind,
                            "Type": src.source_type or "vendor_blog",
                            "Status": src.status,
                            "Health": _health_label(src),
                            "URL": src.url,
                            "Reliability": float(src.reliability or 0.0),
                            "Fails": int(src.fails or 0),
                            "Last OK": src.last_ok,
                            "Last Error": src.last_error or "",
                        }
                        for src in all_sources
                    ]
                )
                st.dataframe(
                    health_df,
                    column_config={
                        "URL": st.column_config.LinkColumn("URL"),
                        "Reliability": st.column_config.ProgressColumn(
                            "Reliability", min_value=0.0, max_value=1.0, format="%.2f", color="auto"
                        ),
                        "Last OK": st.column_config.DatetimeColumn("Last OK", format="YYYY-MM-DD HH:mm"),
                    },
                    hide_index=True,
                )

        with tab_history:
            if not events:
                st.caption("No source lifecycle events recorded yet.")
            else:
                ev_df = pd.DataFrame(
                    [
                        {
                            "Timestamp": ev.created,
                            "Event": ev.event_type,
                            "Transition": f"{ev.old_status or 'new'} -> {ev.new_status or ''}",
                            "URL": ev.url,
                            "Reason": ev.reason,
                        }
                        for ev in events
                    ]
                )
                st.dataframe(
                    ev_df,
                    column_config={
                        "Timestamp": st.column_config.DatetimeColumn("Timestamp", format="YYYY-MM-DD HH:mm"),
                    },
                    hide_index=True,
                )


# ---------------------------------------------------------------------------
# Page 6: Feed
# ---------------------------------------------------------------------------
elif page == "Feed":
    comp = _require_company()
    if comp:
        with Session() as s:
            pending_count = (
                s.query(Record)
                .filter(Record.company_id == comp.id, Record.score.is_(None))
                .count()
            )
            total_count = s.query(Record).filter_by(company_id=comp.id).count()

        with st.container(horizontal=True, vertical_alignment="center"):
            st.header(f"Intelligence feed — {comp.name}", icon=":material/dynamic_feed:", anchor=False)
            if pending_count > 0:
                st.badge(f"{pending_count} pending", color="orange", icon=":material/pending:")

        with st.container(horizontal=True):
            if st.button("Run crawl now", type="primary", icon=":material/cloud_download:"):
                try:
                    with st.status("Crawling approved sources and analyzing new signals...", expanded=True) as status:
                        c_res = crawl(comp.id, time_budget_sec=45.0, auto_analyze=True)
                        _bump_cache()
                        analyzed_n = (c_res.get("analyze") or {}).get("analyzed", 0)
                        status.update(
                            label=f"Crawl {c_res['status']}: added {c_res['added']}, analyzed {analyzed_n}, RSS alternatives {c_res.get('rss_proposed', 0)}",
                            state="complete" if c_res["status"] != "failed" else "error",
                        )
                    st.toast(f"Crawled {c_res['added']} new records", icon=":material/check_circle:")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(comp.id, "crawl", exc)

            if st.button("Analyze pending records", icon=":material/psychology:"):
                try:
                    with st.status("Analyzing pending records in batches of 10...", expanded=True) as status:
                        a_res = analyze_company(comp.id, limit=None, batch_size=10)
                        _bump_cache()
                        status.update(
                            label=f"Analyzed {a_res['analyzed']}/{a_res['pending']} pending records",
                            state="complete" if a_res["status"] != "failed" else "error",
                        )
                    st.toast(f"Analyzed {a_res['analyzed']} records", icon=":material/check_circle:")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(comp.id, "analyze", exc)

        with st.container(border=True):
            f1, f2, f3 = st.columns(3)
            with f1:
                area_filter = st.pills(
                    "Area",
                    ["Customers", "Competitors", "Market", "Internal"],
                    selection_mode="multi",
                    default=["Customers", "Competitors", "Market", "Internal"],
                    key="feed_area_filter",
                )
            with f2:
                type_filter = st.pills(
                    "Signal type",
                    ["opportunity", "threat", "neutral"],
                    selection_mode="multi",
                    default=["opportunity", "threat", "neutral"],
                    key="feed_type_filter",
                )
            with f3:
                ver_filter = st.pills(
                    "Verification",
                    ["verified", "single_source", "unverified"],
                    selection_mode="multi",
                    default=["verified", "single_source", "unverified"],
                    key="feed_ver_filter",
                )

            f4, f5, f6 = st.columns([2, 2, 1])
            with f4:
                keyword = st.text_input("Keyword filter", placeholder="Filter title, summary, or quote...")
            with f5:
                min_score = st.slider("Minimum score", 0.0, 1.0, 0.0, 0.05)
            with f6:
                show_sample = st.toggle("Show sample data", value=True)

        with Session() as s:
            feed_meta = (
                s.query(Record)
                .options(
                    load_only(
                        Record.id,
                        Record.url,
                        Record.title,
                        Record.published,
                        Record.discovered,
                        Record.analysis,
                        Record.analysis_error,
                        Record.score,
                        Record.is_internal,
                        Record.source_label,
                    )
                )
                .filter_by(company_id=comp.id)
                .order_by(Record.score.desc(), Record.id.desc())
                .all()
            )

        visible_ids = []
        kw = keyword.strip().lower()
        for rec in feed_meta:
            a = rec.analysis if isinstance(rec.analysis, dict) else {}
            if not show_sample and a.get("sample_data"):
                continue
            area = a.get("area") or ("Internal" if rec.is_internal else "Market")
            sig_type = a.get("type", "neutral")
            ver = a.get("verification", "unverified")
            score_val = rec.score if rec.score is not None else 0.0

            if area_filter and area not in area_filter:
                continue
            if type_filter and sig_type not in type_filter:
                continue
            if ver_filter and ver not in ver_filter:
                continue
            if rec.score is not None and score_val < min_score:
                continue
            if rec.score is None and min_score > 0:
                continue
            if kw:
                haystack = f"{rec.title or ''} {a.get('what_happened', '')} {a.get('evidence_quote', '')}".lower()
                if kw not in haystack:
                    continue
            visible_ids.append(rec.id)

        st.caption(f"Showing {len(visible_ids)} of {total_count} records")
        if min_score > 0 and pending_count:
            st.info(
                f"{pending_count} pending record(s) are hidden because Minimum score is {min_score:.2f}. "
                "Click **Analyze pending records** or lower Minimum score to 0.00.",
                icon=":material/info:",
            )

        scored_vis = [r for r in feed_meta if r.id in set(visible_ids) and r.score is not None and isinstance(r.analysis, dict)]
        if scored_vis:
            chart_df = pd.DataFrame(
                [
                    {
                        "Area": r.analysis.get("area", "Market"),
                        "Type": r.analysis.get("type", "neutral"),
                        "Score": r.score,
                    }
                    for r in scored_vis
                ]
            )
            chart = (
                alt.Chart(chart_df)
                .mark_bar()
                .encode(
                    x=alt.X("Area:N", title="Signal pillar"),
                    y=alt.Y("mean(Score):Q", title="Average score", scale=alt.Scale(domain=[0, 1])),
                    color=alt.Color("Type:N", title="Signal type"),
                    tooltip=["Area", "Type", "mean(Score):Q", "count()"],
                )
                .properties(height=220)
            )
            st.altair_chart(chart)

        per_page = 50
        num_pages = max(1, (len(visible_ids) + per_page - 1) // per_page)
        page_num = 1
        if num_pages > 1:
            page_num = int(st.number_input("Page", min_value=1, max_value=num_pages, value=1, step=1, key="feed_page_num"))
        page_ids = visible_ids[(page_num - 1) * per_page : page_num * per_page]

        if page_ids:
            with Session() as s:
                id_map = {r.id: r for r in s.query(Record).filter(Record.id.in_(page_ids)).all()}
            page_records = [id_map[rid] for rid in page_ids if rid in id_map]
        else:
            page_records = []

        for rec in page_records:
            a = rec.analysis if isinstance(rec.analysis, dict) else {}
            area = a.get("area") or ("Internal" if rec.is_internal else "Market")
            sig_type = a.get("type", "neutral")
            ver = a.get("verification", "unverified")
            type_color = {"opportunity": "green", "threat": "red", "neutral": "gray"}.get(sig_type, "gray")
            ver_color = {"verified": "green", "single_source": "blue", "unverified": "orange"}.get(ver, "gray")

            with st.container(border=True):
                h_l, h_r = st.columns([4, 1])
                with h_l:
                    st.markdown(f"**[R{rec.id}] {rec.title or rec.url}**")
                    badges_md = f":blue-badge[{area}] :{type_color}-badge[{sig_type}] :{ver_color}-badge[{ver}]"
                    if a.get("sample_data"):
                        badges_md += " :orange-badge[SAMPLE DATA]"
                    st.markdown(badges_md)
                with h_r:
                    score_txt = f"{rec.score:.3f}" if rec.score is not None else "Pending"
                    st.metric("Score", score_txt)

                if a:
                    st.write(a.get("what_happened", ""))
                    if a.get("evidence_quote"):
                        st.caption(f'Evidence quote: "{a["evidence_quote"]}"')
                    if a.get("why_it_matters"):
                        st.write(f"**Why it matters:** {a['why_it_matters']}")
                    if a.get("action"):
                        st.write(f"**Action ({a.get('owner', 'Team')}):** {a['action']}")
                else:
                    st.write((rec.text or "")[:350])
                    if rec.analysis_error:
                        st.caption(f":red[Analysis error: {rec.analysis_error}]")

                src_disp = f"[{rec.url}]({rec.url})" if (rec.url or "").startswith("http") else (rec.source_label or rec.url)
                pub_disp = rec.published or "NULL"
                disc_disp = rec.discovered.strftime("%Y-%m-%d") if rec.discovered else "NULL"
                st.caption(f"Source: {src_disp} · Published: {pub_disp} · Discovered: {disc_disp}")


# ---------------------------------------------------------------------------
# Page 7: Monday Brief
# ---------------------------------------------------------------------------
elif page == "Monday Brief":
    comp = _require_company()
    if comp:
        st.header(f"Monday Morning Brief — {comp.name}", icon=":material/newspaper:", anchor=False)

        with Session() as s:
            pending_count = (
                s.query(Record)
                .filter(Record.company_id == comp.id, Record.score.is_(None))
                .count()
            )
            briefs = s.query(Brief).filter_by(company_id=comp.id).order_by(Brief.id.desc()).all()

        if pending_count > 0:
            st.warning(
                f"{pending_count} record(s) are still unanalyzed (`score IS NULL`) and excluded from briefs. "
                "Analyze them on the **Feed** page first for complete coverage.",
                icon=":material/warning:",
            )

        with st.container(horizontal=True, vertical_alignment="center"):
            include_sample = st.checkbox("Include [SAMPLE DATA] records", value=False, key=f"brief_inc_sample_{comp.id}")
            if st.button("Generate Monday Morning Brief", type="primary", icon=":material/auto_awesome:"):
                try:
                    with st.status("Drafting 10-section brief with grounded citations...", expanded=True) as status:
                        brief = generate_brief(comp.id, include_sample=include_sample)
                        _bump_cache()
                        status.update(label=f"Brief #{brief.id} generated", state="complete")
                    st.toast(f"Generated Brief #{brief.id}", icon=":material/check_circle:")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(comp.id, "brief", exc)

        if not briefs:
            st.info("No briefs generated yet. Crawl and analyze records, then click Generate Monday Morning Brief.", icon=":material/info:")
        else:
            brief_map = {b.id: b for b in briefs}
            selected_brief_id = st.selectbox(
                "Brief history",
                options=[b.id for b in briefs],
                format_func=lambda bid: f"Brief #{bid} — {brief_map[bid].created.strftime('%Y-%m-%d %H:%M UTC')} ({len(brief_map[bid].record_ids or [])} signals)",
                key=f"brief_select_{comp.id}",
            )
            brief = brief_map[selected_brief_id]
            html_export = brief_to_html(brief.body, title=f"Monday Morning Brief - {comp.name}")
            slug = _slugify(comp.name)

            with st.container(horizontal=True):
                st.download_button(
                    "Download Markdown (.md)",
                    data=brief.body,
                    file_name=f"{slug}_brief_{brief.id}.md",
                    mime="text/markdown",
                    icon=":material/download:",
                )
                st.download_button(
                    "Download HTML (.html)",
                    data=html_export,
                    file_name=f"{slug}_brief_{brief.id}.html",
                    mime="text/html",
                    icon=":material/html:",
                )

            if brief.actions:
                with st.expander(f"Action tracking ({len(brief.actions)} items)", expanded=True, icon=":material/checklist:"):
                    for idx, act in enumerate(brief.actions):
                        a_col1, a_col2 = st.columns([4, 1])
                        with a_col1:
                            cit = act.get("citation", "")
                            st.markdown(f"**{act.get('owner', 'Owner')}** ({act.get('area', 'Strategy')}) {cit}: {act.get('action', '')}")
                        with a_col2:
                            cur = act.get("status", "open")
                            new_st = st.selectbox(
                                "Status",
                                ["open", "in_progress", "done"],
                                index=["open", "in_progress", "done"].index(cur) if cur in ("open", "in_progress", "done") else 0,
                                key=f"act_st_{brief.id}_{idx}",
                                label_visibility="collapsed",
                            )
                            if new_st != cur:
                                update_action_status(brief.id, idx, new_st)
                                st.toast("Action status saved", icon=":material/check:")
                                st.rerun()

            with st.container(border=True):
                st.markdown(brief.body)


# ---------------------------------------------------------------------------
# Page 8: Settings
# ---------------------------------------------------------------------------
elif page == "Settings":
    st.header("Settings, automation & run logs", icon=":material/settings:", anchor=False)

    if selected_company:
        with Session() as s:
            comp = s.get(Company, selected_company.id)
        with st.container(border=True):
            st.subheader(f"Briefing schedule — {comp.name}", icon=":material/schedule:", anchor=False)
            with st.form("schedule_settings_form", border=False):
                s1, s2, s3 = st.columns(3)
                days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
                with s1:
                    b_day = st.selectbox("Brief day", days, index=days.index(comp.brief_day) if comp.brief_day in days else 0)
                with s2:
                    b_time = st.text_input("Brief time (HH:MM 24h)", value=comp.brief_time or "07:00")
                with s3:
                    b_tz = st.text_input("Timezone (IANA)", value=comp.brief_tz or "Asia/Kolkata")
                if st.form_submit_button("Save schedule", type="primary", icon=":material/save:"):
                    try:
                        parsed_t = dt.time.fromisoformat(b_time.strip())
                        ZoneInfo(b_tz.strip())
                    except Exception:
                        st.error("Invalid time (use HH:MM, e.g. 07:00) or invalid IANA timezone (e.g. Asia/Kolkata).", icon=":material/error:")
                    else:
                        with Session() as s:
                            c = s.get(Company, comp.id)
                            c.brief_day = b_day
                            c.brief_time = parsed_t.strftime("%H:%M")
                            c.brief_tz = b_tz.strip()
                            c.updated = now()
                            s.commit()
                        st.toast("Schedule saved", icon=":material/check_circle:")
                        st.rerun()

    with st.container(border=True):
        st.subheader("Manual job execution", icon=":material/play_circle:", anchor=False)
        if is_fallback_db:
            st.caption("Weekly & batch triggers are disabled while running on a temporary local SQLite fallback.")
        with st.container(horizontal=True):
            if selected_company and st.button(
                "Run weekly pipeline (active company)",
                type="primary",
                icon=":material/play_arrow:",
                disabled=is_fallback_db,
            ):
                try:
                    with st.status(f"Running weekly pipeline for {selected_company.name}...", expanded=True) as status:
                        res = run_for_company(selected_company.id)
                        with Session() as s:
                            s.add(
                                Run(
                                    company_id=selected_company.id,
                                    job="weekly_manual",
                                    status="success",
                                    log=f"Manual weekly run: crawled={res['crawl']['added']}, analyzed={res['analyze']['analyzed']}, brief={res['brief_id']}",
                                )
                            )
                            s.commit()
                        _bump_cache()
                        status.update(label="Weekly pipeline completed", state="complete")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(selected_company.id, "weekly_manual", exc)

            if st.button("Run weekly batch (all companies)", icon=":material/playlist_play:", disabled=is_fallback_db):
                try:
                    with st.status("Running weekly batch across all companies...", expanded=True) as status:
                        out = run_weekly()
                        _bump_cache()
                        status.update(label=f"Batch complete ({len(out)} companies)", state="complete")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(None, "weekly_batch", exc)

            if selected_company and st.button(
                "Run weekly in background",
                icon=":material/bolt:",
                disabled=is_fallback_db,
            ):
                cid_bg = selected_company.id
                threading.Thread(target=run_weekly, kwargs={"company_id": cid_bg}, daemon=True).start()
                st.toast("Started weekly job in background — refresh logs below in ~30s", icon=":material/schedule:")

            if selected_company and st.button(
                "Run monthly source audit",
                icon=":material/fact_check:",
                disabled=is_fallback_db,
            ):
                try:
                    with st.status(f"Auditing sources for {selected_company.name}...", expanded=True) as status:
                        audit_res = audit_company(selected_company.id, run_discovery=True)
                        _bump_cache()
                        status.update(label=audit_res["log"], state="complete")
                    st.rerun()
                except Exception as exc:
                    _show_action_error(selected_company.id, "monthly_audit", exc)

    with st.container(border=True):
        st.subheader("Job run history & failures", icon=":material/history:", anchor=False)
        with Session() as s:
            runs = s.query(Run).order_by(Run.id.desc()).limit(50).all()
            comp_names = {c.id: c.name for c in s.query(Company).all()}
            usage_rows = s.query(Usage).order_by(Usage.day.desc(), Usage.calls.desc()).limit(30).all()
        if not runs:
            st.caption("No jobs have run yet.")
        else:
            run_df = pd.DataFrame(
                [
                    {
                        "Timestamp": r.created,
                        "Company": comp_names.get(r.company_id, "All") if r.company_id else "All",
                        "Job": r.job,
                        "Status": r.status,
                        "Log": r.log,
                    }
                    for r in runs
                ]
            )
            st.dataframe(
                run_df,
                column_config={"Timestamp": st.column_config.DatetimeColumn("Timestamp", format="YYYY-MM-DD HH:mm")},
                hide_index=True,
            )

    with st.container(border=True):
        st.subheader("LLM cost & quota usage", icon=":material/token:", anchor=False)
        if not usage_rows:
            st.caption("No LLM usage logged yet.")
        else:
            u_df = pd.DataFrame(
                [
                    {
                        "Day": u.day,
                        "Provider": u.provider,
                        "Model": u.model,
                        "Calls": u.calls,
                        "Prompt tokens": u.prompt_tokens,
                        "Completion tokens": u.completion_tokens,
                    }
                    for u in usage_rows
                ]
            )
            st.dataframe(u_df, hide_index=True)

    with st.container(border=True):
        st.subheader("Runtime configuration", icon=":material/tune:", anchor=False)
        if not _app_password:
            st.caption("Tip: Set `APP_PASSWORD` in Streamlit Secrets to protect this app with a login gate.")
        st.table(
            {
                "Groq API": "Configured" if providers["groq_configured"] else "Not configured",
                "Primary Model": providers["groq_model"],
                "Fallback Models": ", ".join(providers["fallback_models"]),
                "OpenRouter Backup": "Configured" if providers["openrouter_configured"] else "Not configured",
                "Gemini Backup": "Configured" if providers["gemini_configured"] else "Not configured",
                "Database Backend": db_kind,
            },
            border="horizontal",
            width="content",
        )

    if selected_company:
        with st.expander(f"Danger zone — Delete {selected_company.name}", icon=":material/delete_forever:"):
            confirm_del = st.checkbox(
                f"Confirm permanent deletion of {selected_company.name} and all its sources, records, and briefs",
                key=f"confirm_del_{selected_company.id}",
            )
            if st.button("Delete company permanently", type="secondary", disabled=not confirm_del):
                cascade_delete_company(selected_company.id)
                st.session_state.pop("active_company_id", None)
                _bump_cache()
                st.toast(f"Deleted {selected_company.name}", icon=":material/delete:")
                st.rerun()
