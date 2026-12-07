import argparse
import datetime as dt
import logging
from zoneinfo import ZoneInfo

from core.analysis import analyze_company
from core.brief import generate_brief
from core.crawler import crawl
from core.db import Brief, Company, Run, Session, init_db

logger = logging.getLogger("signalstack.weekly")


def is_company_due(
    company: Company,
    utc_now: dt.datetime | None = None,
    last_brief_created: dt.datetime | None = None,
) -> bool:
    """Return True if company is due in its local timezone (idempotent per ISO week, with >8d catch-up)."""
    now_utc = utc_now or dt.datetime.now(dt.UTC)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.UTC)
    tz_name = company.brief_tz or "Asia/Kolkata"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = dt.UTC

    local_now = now_utc.astimezone(tz)

    # Idempotent: skip if already briefed in the current ISO week in company timezone
    if last_brief_created is not None:
        lb_utc = (
            last_brief_created.replace(tzinfo=dt.UTC)
            if last_brief_created.tzinfo is None
            else last_brief_created.astimezone(dt.UTC)
        )
        lb_local = lb_utc.astimezone(tz)
        if lb_local.isocalendar()[:2] == local_now.isocalendar()[:2]:
            return False
        # Catch-up rule: if >8 days since last brief, run immediately on next hourly check
        if (now_utc - lb_utc) > dt.timedelta(days=8):
            return True

    target_day = (company.brief_day or "Monday").strip().lower()
    current_day = local_now.strftime("%A").lower()
    try:
        target_hour = dt.time.fromisoformat((company.brief_time or "07:00").strip()).hour
    except ValueError:
        target_hour = 7
    return current_day == target_day and local_now.hour == target_hour


def run_for_company(company_id: int) -> dict:
    crawl_res = crawl(company_id, auto_analyze=False)
    analyze_res = analyze_company(company_id, limit=None)
    brief = generate_brief(company_id)
    return {
        "company_id": company_id,
        "crawl": crawl_res,
        "analyze": analyze_res,
        "brief_id": brief.id,
    }


def run_weekly(company_id: int | None = None, check_schedule: bool = False) -> list[dict]:
    init_db()
    results: list[dict] = []
    errors: list[str] = []

    with Session() as s:
        q = s.query(Company)
        if company_id is not None:
            q = q.filter(Company.id == company_id)
        companies = q.order_by(Company.id).all()
        last_brief_map = {}
        for c in companies:
            latest = (
                s.query(Brief)
                .filter_by(company_id=c.id)
                .order_by(Brief.created.desc())
                .first()
            )
            last_brief_map[c.id] = latest.created if latest else None

    for comp in companies:
        if check_schedule and not is_company_due(comp, last_brief_created=last_brief_map.get(comp.id)):
            continue
        try:
            res = run_for_company(comp.id)
            results.append(res)
            with Session() as s:
                s.add(
                    Run(
                        company_id=comp.id,
                        job="weekly",
                        status="success",
                        log=(
                            f"Weekly run OK for {comp.name}: "
                            f"crawled={res['crawl']['added']}, "
                            f"analyzed={res['analyze']['analyzed']}, "
                            f"brief_id={res['brief_id']}"
                        ),
                    )
                )
                s.commit()
        except Exception as exc:
            err_msg = f"{comp.name} (id={comp.id}): {type(exc).__name__}: {exc}"
            errors.append(err_msg)
            logger.error("Weekly run failed: %s", err_msg)
            with Session() as s:
                s.add(Run(company_id=comp.id, job="weekly", status="failed", log=err_msg))
                s.commit()

    overall_status = "success"
    if errors and not results:
        overall_status = "failed"
    elif errors:
        overall_status = "partial"

    with Session() as s:
        s.add(
            Run(
                company_id=company_id,
                job="weekly_batch",
                status=overall_status,
                log=f"Processed {len(results)} companies; errors={len(errors)}"
                + (("\n" + "\n".join(errors)) if errors else ""),
            )
        )
        s.commit()

    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Run Signal Stack weekly crawl, analysis, and brief job.")
    parser.add_argument("--company-id", type=int, default=None, help="Run for a single company ID")
    parser.add_argument(
        "--check-schedule",
        action="store_true",
        help="Only run companies whose configured briefing day/hour matches current time",
    )
    args = parser.parse_args()
    out = run_weekly(company_id=args.company_id, check_schedule=args.check_schedule)
    logger.info("Weekly job completed for %d company(s).", len(out))
