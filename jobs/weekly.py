import argparse
import datetime as dt
from zoneinfo import ZoneInfo

from core.analysis import analyze_company
from core.brief import generate_brief
from core.crawler import crawl
from core.db import Company, Run, Session, init_db


def is_company_due(company: Company, utc_now: dt.datetime | None = None) -> bool:
    """Return True if current time in company's timezone matches its configured brief day and hour."""
    now_utc = utc_now or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    tz_name = company.brief_tz or "Asia/Kolkata"
    try:
        local_dt = now_utc.astimezone(ZoneInfo(tz_name))
    except Exception:
        local_dt = now_utc
    target_day = (company.brief_day or "Monday").strip().lower()
    current_day = local_dt.strftime("%A").lower()
    target_hour = int((company.brief_time or "07:00").split(":")[0])
    return current_day == target_day and local_dt.hour == target_hour


def run_for_company(company_id: int) -> dict:
    crawl_res = crawl(company_id)
    analyze_res = analyze_company(company_id)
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

    for comp in companies:
        if check_schedule and not is_company_due(comp):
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
            err_msg = f"{comp.name} (id={comp.id}): {exc}"
            errors.append(err_msg)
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
    parser = argparse.ArgumentParser(description="Run Signal Stack weekly crawl, analysis, and brief job.")
    parser.add_argument("--company-id", type=int, default=None, help="Run for a single company ID")
    parser.add_argument(
        "--check-schedule",
        action="store_true",
        help="Only run companies whose configured briefing day/hour matches current time",
    )
    args = parser.parse_args()
    out = run_weekly(company_id=args.company_id, check_schedule=args.check_schedule)
    print(f"Weekly job completed for {len(out)} company(s).")
