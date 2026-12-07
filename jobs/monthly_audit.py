import argparse
import logging
from urllib.parse import urlparse

import httpx

from core.crawler import UA, allowed_with_reason, classify_fetch_error, discover_rss_for_url
from core.db import Company, Record, Run, Session, Source, SourceEvent, init_db
from core.sources import discover_sources

logger = logging.getLogger("signalstack.monthly_audit")
DEAD_ERROR_KINDS = {"dns", "http_404", "http_410"}


def _canonical_url_key(url: str) -> str:
    p = urlparse((url or "").strip().lower())
    host = p.netloc.removeprefix("www.")
    path = p.path.rstrip("/")
    query = f"?{p.query}" if p.query else ""
    return f"{host}{path}{query}"


def _check_url_alive(url: str) -> tuple[bool, str, str]:
    ok, rkind = allowed_with_reason(url)
    if not ok:
        return False, rkind, f"Blocked or unverifiable robots.txt ({rkind})"
    try:
        r = httpx.get(url, headers={"User-Agent": UA}, timeout=10.0, follow_redirects=True)
        r.raise_for_status()
        return True, "ok", "ok"
    except Exception as exc:
        kind, msg = classify_fetch_error(exc)
        return False, kind, msg


def audit_company(company_id: int, run_discovery: bool = True, check_live_urls: bool = True) -> dict:
    """Audit approved sources: remove >=3 dns/404/410 failures & duplicates, replace blocked with RSS."""
    dead_removed: list[str] = []
    failing_removed: list[str] = []
    duplicates_flagged: list[str] = []
    low_score_flagged: list[str] = []
    blocked_kept: list[str] = []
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

            # 1. Remove only on >=3 consecutive dead/DNS/404/410 failures (never treat robots/403/needs_js as dead)
            err_kind = src.last_error_kind or ""
            if (src.fails or 0) >= 3 and (not err_kind or err_kind in DEAD_ERROR_KINDS):
                src.status = "removed"
                reason = f"Monthly audit: removed after {src.fails} consecutive {err_kind or 'dead'} failures ({src.last_error or 'unknown error'})."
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

            # 3. Check live URL reachability & classify appropriately
            if check_live_urls:
                alive, kind, detail = _check_url_alive(src.url)
                if not alive:
                    src.last_error_kind = kind
                    src.last_error = detail
                    if kind in DEAD_ERROR_KINDS:
                        src.fails = (src.fails or 0) + 1
                        if src.fails >= 3:
                            src.status = "removed"
                            reason = f"Monthly audit: removed dead URL after {src.fails} {kind} failures ({detail})."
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
                    elif kind in ("robots_blocked", "http_403"):
                        blocked_kept.append(src.url)
                        for feed_url in discover_rss_for_url(src.url, delay=0.5):
                            if not s.query(Source).filter_by(company_id=company_id, url=feed_url).first():
                                rss_src = Source(
                                    company_id=company_id,
                                    category=src.category,
                                    url=feed_url,
                                    kind="rss",
                                    source_type=src.source_type,
                                    reason=f"Audit RSS replacement for blocked source {src.url}",
                                    reliability=src.reliability,
                                    status="proposed",
                                )
                                s.add(rss_src)
                                s.flush()
                                s.add(
                                    SourceEvent(
                                        company_id=company_id,
                                        source_id=rss_src.id,
                                        url=feed_url,
                                        event_type="rss_replacement",
                                        old_status=None,
                                        new_status="proposed",
                                        reason=f"Proposed RSS replacement during monthly audit for {kind}",
                                    )
                                )
                        continue

            # 4. Flag low average record scores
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

    if run_discovery:
        try:
            disc = discover_sources(company_id, max_sources=10)
            added_suggestions = disc.get("added", [])
        except Exception as exc:
            logger.warning("Audit discovery failed for company %s: %s", company_id, exc)
            added_suggestions = []

    log = (
        f"Audit complete: dead_removed={len(dead_removed)}, "
        f"failing_removed={len(failing_removed)}, "
        f"duplicates_removed={len(duplicates_flagged)}, "
        f"blocked_kept={len(blocked_kept)}, "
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
        "blocked_kept": blocked_kept,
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
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Run Signal Stack monthly source health audit.")
    parser.add_argument("--company-id", type=int, default=None, help="Audit a single company ID")
    parser.add_argument("--no-discovery", action="store_true", help="Skip proposing new sources")
    args = parser.parse_args()
    out = run_monthly_audit(company_id=args.company_id, run_discovery=not args.no_discovery)
    logger.info("Monthly audit finished for %d company(s).", len(out))
