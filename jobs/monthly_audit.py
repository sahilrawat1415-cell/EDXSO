import argparse
from urllib.parse import urlparse

import httpx

from core.crawler import UA, allowed
from core.db import Company, Record, Run, Session, Source, SourceEvent, init_db, now
from core.sources import discover_sources


def _canonical_url_key(url: str) -> str:
    p = urlparse((url or "").strip().lower())
    host = p.netloc.removeprefix("www.")
    path = p.path.rstrip("/")
    query = f"?{p.query}" if p.query else ""
    return f"{host}{path}{query}"


def _check_url_alive(url: str) -> tuple[bool, str]:
    try:
        if not allowed(url):
            return False, "Disallowed or unverifiable robots.txt"
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=10.0, follow_redirects=True)
        if r.status_code >= 400:
            return False, f"HTTP {r.status_code}"
        return True, "ok"
    except Exception as exc:
        return False, str(exc)[:200]


def audit_company(company_id: int, run_discovery: bool = True, check_live_urls: bool = True) -> dict:
    """Audit approved sources for dead URLs, >=3 failures, duplicates, low scores, and new suggestions."""
    dead_removed: list[str] = []
    failing_removed: list[str] = []
    duplicates_flagged: list[str] = []
    low_score_flagged: list[str] = []
    added_suggestions: list[dict] = []

    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")

        sources = (
            s.query(Source)
            .filter(Source.company_id == company_id, Source.status == "approved")
            .order_by(Source.id)
            .all()
        )
        seen_canonical: dict[str, int] = {}

        for src in sources:
            if src.kind == "upload":
                continue

            # 1. Check 3+ failures
            if (src.fails or 0) >= 3:
                src.status = "removed"
                reason = f"Monthly audit: removed after {src.fails} consecutive crawl failures ({src.last_error or 'unknown error'})."
                s.add(
                    SourceEvent(
                        company_id=company_id,
                        source_id=src.id,
                        url=src.url,
                        event_type="audit",
                        old_status="approved",
                        new_status="removed",
                        reason=reason,
                    )
                )
                failing_removed.append(src.url)
                continue

            # 2. Check duplicate canonical URLs
            canon = _canonical_url_key(src.url)
            if canon in seen_canonical:
                src.status = "removed"
                reason = f"Monthly audit: duplicate canonical URL of source #{seen_canonical[canon]}."
                s.add(
                    SourceEvent(
                        company_id=company_id,
                        source_id=src.id,
                        url=src.url,
                        event_type="audit",
                        old_status="approved",
                        new_status="removed",
                        reason=reason,
                    )
                )
                duplicates_flagged.append(src.url)
                continue
            seen_canonical[canon] = src.id

            # 3. Check dead URL reachability
            if check_live_urls:
                alive, detail = _check_url_alive(src.url)
                if not alive:
                    src.fails = (src.fails or 0) + 1
                    src.last_error = detail
                    src.status = "removed"
                    reason = f"Monthly audit: dead or unreachable URL ({detail})."
                    s.add(
                        SourceEvent(
                            company_id=company_id,
                            source_id=src.id,
                            url=src.url,
                            event_type="audit",
                            old_status="approved",
                            new_status="removed",
                            reason=reason,
                        )
                    )
                    dead_removed.append(src.url)
                    continue

            # 4. Check low average record scores
            scored_records = (
                s.query(Record)
                .filter(Record.source_id == src.id, Record.score.is_not(None))
                .all()
            )
            if len(scored_records) >= 3:
                avg_score = sum(r.score for r in scored_records) / len(scored_records)
                if avg_score < 0.35:
                    reason = f"Monthly audit flag: low average signal score ({avg_score:.2f} across {len(scored_records)} records)."
                    s.add(
                        SourceEvent(
                            company_id=company_id,
                            source_id=src.id,
                            url=src.url,
                            event_type="audit",
                            old_status="approved",
                            new_status="approved",
                            reason=reason,
                        )
                    )
                    low_score_flagged.append(f"{src.url} (avg={avg_score:.2f})")

        s.commit()

    # 5. Re-run discovery to suggest fresh candidate sources
    if run_discovery:
        try:
            disc = discover_sources(company_id, max_sources=10)
            added_suggestions = disc.get("added", [])
        except Exception:
            added_suggestions = []

    log = (
        f"Audit complete: dead_removed={len(dead_removed)}, "
        f"failing_removed={len(failing_removed)}, "
        f"duplicates_removed={len(duplicates_flagged)}, "
        f"low_score_flagged={len(low_score_flagged)}, "
        f"new_proposed={len(added_suggestions)}"
    )
    with Session() as s:
        s.add(Run(company_id=company_id, job="monthly_audit", status="success", log=log))
        s.commit()

    return {
        "company_id": company_id,
        "dead_removed": dead_removed,
        "failing_removed": failing_removed,
        "duplicates_removed": duplicates_flagged,
        "low_score_flagged": low_score_flagged,
        "new_proposed": added_suggestions,
        "log": log,
    }


def run_monthly_audit(company_id: int | None = None, run_discovery: bool = True, check_live_urls: bool = True) -> list[dict]:
    init_db()
    results: list[dict] = []
    errors: list[str] = []

    with Session() as s:
        q = s.query(Company)
        if company_id is not None:
            q = q.filter(Company.id == company_id)
        company_ids = [c.id for c in q.order_by(Company.id).all()]

    for cid in company_ids:
        try:
            results.append(audit_company(cid, run_discovery=run_discovery, check_live_urls=check_live_urls))
        except Exception as exc:
            err = f"Company {cid}: {exc}"
            errors.append(err)
            with Session() as s:
                s.add(Run(company_id=cid, job="monthly_audit", status="failed", log=err))
                s.commit()

    if errors:
        with Session() as s:
            s.add(
                Run(
                    company_id=company_id,
                    job="monthly_audit_batch",
                    status="partial" if results else "failed",
                    log="\n".join(errors),
                )
            )
            s.commit()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Signal Stack monthly source health audit.")
    parser.add_argument("--company-id", type=int, default=None, help="Audit a single company ID")
    parser.add_argument("--no-discovery", action="store_true", help="Skip proposing new sources")
    args = parser.parse_args()
    out = run_monthly_audit(company_id=args.company_id, run_discovery=not args.no_discovery)
    print(f"Monthly audit finished for {len(out)} company(s).")
