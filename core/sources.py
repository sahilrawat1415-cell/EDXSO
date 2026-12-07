from urllib.parse import quote_plus, urljoin, urlparse

import feedparser
from ddgs import DDGS

from core.crawler import allowed, discover_rss_feeds_in_html, fetch, normalize_url, web_search
from core.db import Answer, Company, Run, Session, Source, SourceEvent, now
from core.llm import ask_json

CATEGORIES = ("Customers", "Competitors", "Market")
_RELIABILITY_LABELS = {"high": 0.85, "medium": 0.65, "med": 0.65, "low": 0.35}


def _parse_reliability(val, default: float = 0.65) -> float:
    """Coerce numeric or qualitative ('high'/'medium'/'low') reliability into [0.0, 1.0]."""
    if isinstance(val, str):
        mapped = _RELIABILITY_LABELS.get(val.strip().lower())
        if mapped is not None:
            return mapped
    try:
        return round(max(0.0, min(1.0, float(val))), 2)
    except (TypeError, ValueError):
        return default


def _record_event(
    s,
    company_id: int,
    source_id: int | None,
    url: str,
    event_type: str,
    old_status: str | None,
    new_status: str | None,
    reason: str,
):
    s.add(
        SourceEvent(
            company_id=company_id,
            source_id=source_id,
            url=url,
            event_type=event_type,
            old_status=old_status,
            new_status=new_status,
            reason=reason,
        )
    )


def _probe_publisher_rss(page_url: str) -> list[str]:
    """Check HTML <link rel='alternate'> or common RSS paths if permitted by robots.txt."""
    discovered: list[str] = []
    try:
        html = fetch(page_url, delay=0.5, timeout=10.0)
        for feed_url in discover_rss_feeds_in_html(html, page_url):
            if allowed(feed_url):
                discovered.append(feed_url)
    except Exception:
        pass

    if not discovered:
        parsed = urlparse(page_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        for suffix in ("/feed", "/rss.xml", "/feed.xml"):
            candidate = urljoin(origin, suffix)
            try:
                if allowed(candidate):
                    xml_text = fetch(candidate, delay=0.5, timeout=8.0)
                    parsed_feed = feedparser.parse(xml_text)
                    if parsed_feed.entries:
                        discovered.append(candidate)
                        break
            except Exception:
                continue
    return discovered


def _collect_candidates(profile: dict, answers: list[dict], company_name: str, company_url: str = "") -> tuple[list[dict], list[str], list[dict]]:
    compact_profile = {
        "summary": profile.get("summary", ""),
        "products": profile.get("products", [])[:6],
        "segments": profile.get("segments", [])[:6],
        "positioning": profile.get("positioning", ""),
    }
    compact_answers = [{"q": a["question"], "a": (a["answer"] or "")[:180]} for a in answers]
    q_data = ask_json(
        f"""Company: {company_name}
Profile: {compact_profile}
Founder answers: {compact_answers}

Generate targeted intelligence discovery queries across Customers, Competitors, and Market.
Return a JSON object with keys:
- queries: 12 items, each {{"category": "Customers"|"Competitors"|"Market", "query": "..."}}
- news_queries: 3-4 concise industry/competitor news keywords
- competitors: 5-10 competitor names with brief rationale, each {{"name": "...", "reason": "..."}}"""
    )

    found: list[dict] = []
    seen_urls: set[str] = set()
    rss_candidates: list[dict] = []

    for item in (q_data.get("queries") or [])[:12]:
        cat = item.get("category", "Market")
        if cat not in CATEGORIES:
            cat = "Market"
        query = (item.get("query") or "").strip()
        if not query:
            continue
        try:
            for r in web_search(query, max_results=6, ddgs_cls=DDGS):
                href = normalize_url(r.get("href") or "")
                if not href or href in seen_urls:
                    continue
                seen_urls.add(href)
                found.append(
                    {
                        "category": cat,
                        "url": href,
                        "title": (r.get("title") or "")[:120],
                        "snippet": (r.get("body") or "")[:220],
                    }
                )
        except Exception:
            continue

    # Check Google News RSS per Step 5; fall back to publishers' own RSS feeds if disallowed by robots.txt.
    news_queries = q_data.get("news_queries") or [f"{company_name} industry news"]
    google_rss_allowed = False
    for nq in news_queries[:4]:
        g_url = f"https://news.google.com/rss/search?q={quote_plus(str(nq))}&hl=en-US&gl=US&ceid=US:en"
        if allowed(g_url):
            google_rss_allowed = True
            if g_url not in seen_urls:
                seen_urls.add(g_url)
                rss_candidates.append(
                    {
                        "category": "Market",
                        "url": g_url,
                        "kind": "rss",
                        "reason": f"Google News RSS feed for '{nq}' (robots.txt permitted).",
                        "reliability": 0.75,
                    }
                )

    if not google_rss_allowed:
        # Discover publishers' own RSS feeds from top Market/Competitors candidates (cap probes for speed)
        probed_hosts: set[str] = set()
        for cand in found:
            if len(rss_candidates) >= 6:
                break
            host = urlparse(cand["url"]).netloc.lower()
            if not host or host in probed_hosts:
                continue
            probed_hosts.add(host)
            if len(probed_hosts) > 10:
                break
            for feed_url in _probe_publisher_rss(cand["url"]):
                if feed_url not in seen_urls:
                    seen_urls.add(feed_url)
                    rss_candidates.append(
                        {
                            "category": cand["category"],
                            "url": feed_url,
                            "kind": "rss",
                            "reason": f"Publisher RSS feed discovered from {host} (Google News RSS blocked by robots.txt).",
                            "reliability": 0.75,
                        }
                    )
        if company_url:
            for feed_url in _probe_publisher_rss(company_url):
                if feed_url not in seen_urls:
                    seen_urls.add(feed_url)
                    rss_candidates.append(
                        {
                            "category": "Market",
                            "url": feed_url,
                            "kind": "rss",
                            "reason": f"Official site RSS feed discovered at {company_url}.",
                            "reliability": 0.85,
                        }
                    )
        hn_url = f"https://hnrss.org/newest?q={quote_plus(company_name)}"
        if hn_url not in seen_urls and allowed(hn_url):
            seen_urls.add(hn_url)
            rss_candidates.append(
                {
                    "category": "Market",
                    "url": hn_url,
                    "kind": "rss",
                    "reason": f"Hacker News RSS feed monitoring '{company_name}' mentions.",
                    "reliability": 0.7,
                }
            )

    return found, q_data.get("competitors") or [], rss_candidates


def discover_sources(company_id: int, max_sources: int = 30) -> dict:
    """Discover proposed monitoring sources and extract 5-10 competitors with evidence."""
    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")
        profile = dict(company.profile or {})
        answers = [
            {"question": a.question, "answer": a.answer}
            for a in s.query(Answer).filter_by(company_id=company_id, skipped=False).all()
            if (a.answer or "").strip()
        ]
        existing_urls = {src.url for src in s.query(Source).filter_by(company_id=company_id).all()}

    found, llm_competitors, rss_candidates = _collect_candidates(profile, answers, company.name, company.url)

    selected: list[dict] = []
    comp_list: list[dict] = []
    if found:
        pick_cap = min(max_sources, 20)
        compact_found = [
            {"category": f["category"], "url": f["url"], "snippet": f["snippet"][:100]}
            for f in found[:35]
        ]
        try:
            picked = ask_json(
                f"""Company: {company.name}
Profile summary: {profile.get('summary', '')[:250]} | Segments: {profile.get('segments', [])[:4]}
Candidate URLs from live web search:
{compact_found}

Select up to {pick_cap} high-value monitoring sources strictly using ONLY URLs present in Candidate URLs.
Keep each 'reason' short (max 10 words) and aim for balanced coverage across Customers, Competitors, and Market.
Return a JSON object with:
- sources: list of {{"url": "...", "category": "Customers"|"Competitors"|"Market", "kind": "rss"|"page", "reason": "...", "reliability": 0.0-1.0}}
- competitors: list of 5-10 competitors supported by candidate snippets, each {{"name": "...", "evidence": "...", "source_url": "..."}}"""
            )
        except Exception:
            picked = {
                "sources": [
                    {
                        "url": f["url"],
                        "category": f["category"],
                        "kind": "page",
                        "reason": f"Search candidate: {f.get('title') or f['category']}",
                        "reliability": 0.6,
                    }
                    for f in found[:pick_cap]
                ],
                "competitors": [],
            }

        valid_urls = {f["url"] for f in found}
        for item in picked.get("sources") or []:
            u = normalize_url(item.get("url") or "")
            if u in valid_urls:
                cat = item.get("category", "Market")
                kind = item.get("kind", "page")
                rel = _parse_reliability(item.get("reliability"), default=0.6)
                selected.append(
                    {
                        "url": u,
                        "category": cat if cat in CATEGORIES else "Market",
                        "kind": kind if kind in ("rss", "page") else "page",
                        "reason": (item.get("reason") or "Relevant to company signal stack.").strip(),
                        "reliability": rel,
                    }
                )

        # Merge evidence-backed competitors (5-10)
        seen_names = set()
        for c in picked.get("competitors") or []:
            cname = (c.get("name") or "").strip() if isinstance(c, dict) else ""
            if cname and cname.lower() not in seen_names:
                seen_names.add(cname.lower())
                src_u = normalize_url(c.get("source_url") or "")
                comp_list.append(
                    {
                        "name": cname,
                        "evidence": (c.get("evidence") or "").strip(),
                        "source_url": src_u if src_u in valid_urls else "",
                    }
                )
        for c in llm_competitors:
            cname = (c.get("name") or "").strip() if isinstance(c, dict) else ""
            if len(comp_list) >= 10:
                break
            if cname and cname.lower() not in seen_names:
                seen_names.add(cname.lower())
                comp_list.append(
                    {
                        "name": cname,
                        "evidence": (c.get("reason") or "").strip(),
                        "source_url": "",
                    }
                )
    else:
        comp_list = []

    # Include discovered publisher RSS feeds
    selected_urls = {x["url"] for x in selected}
    for rss in rss_candidates:
        if rss["url"] not in selected_urls:
            selected.append(rss)
            selected_urls.add(rss["url"])

    added = []
    with Session() as s:
        company = s.get(Company, company_id)
        if comp_list:
            updated_profile = dict(company.profile or {})
            updated_profile["competitors"] = comp_list[:10]
            company.profile = updated_profile
            company.updated = now()

        for src_data in selected:
            if src_data["url"] in existing_urls:
                continue
            existing_urls.add(src_data["url"])
            src = Source(
                company_id=company_id,
                category=src_data["category"],
                url=src_data["url"],
                kind=src_data["kind"],
                reason=src_data["reason"],
                reliability=src_data["reliability"],
                status="proposed",
            )
            s.add(src)
            s.flush()
            _record_event(
                s,
                company_id=company_id,
                source_id=src.id,
                url=src.url,
                event_type="proposed",
                old_status=None,
                new_status="proposed",
                reason=src.reason,
            )
            added.append({"id": src.id, "url": src.url, "category": src.category, "reason": src.reason})

        s.add(
            Run(
                company_id=company_id,
                job="discover_sources",
                status="success",
                log=f"Proposed {len(added)} new sources ({len(found)} search candidates, {len(rss_candidates)} RSS feeds).",
            )
        )
        s.commit()

    return {"added": added, "candidates_checked": len(found), "competitors": comp_list[:10]}


def reassess_sources_on_context_change(company_id: int, change_note: str = "Company context updated") -> dict:
    """Reassess active sources after a profile/interview change, returning added and removed sources with reasons."""
    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")
        profile = dict(company.profile or {})
        answers = [
            {"question": a.question, "answer": a.answer}
            for a in s.query(Answer).filter_by(company_id=company_id, skipped=False).all()
            if (a.answer or "").strip()
        ]
        active_sources = (
            s.query(Source)
            .filter(
                Source.company_id == company_id,
                Source.kind != "upload",
                Source.status.in_(["proposed", "approved"]),
            )
            .all()
        )
        src_payload = [
            {
                "id": src.id,
                "url": src.url,
                "category": src.category,
                "reason": (src.reason or "")[:90],
            }
            for src in active_sources[:35]
        ]
        compact_profile = {
            "summary": profile.get("summary", ""),
            "products": profile.get("products", [])[:5],
            "segments": profile.get("segments", [])[:5],
            "positioning": profile.get("positioning", ""),
        }
        compact_answers = [{"q": a["question"], "a": (a["answer"] or "")[:180]} for a in answers]

    assessment = ask_json(
        f"""The company context has changed: "{change_note}".
Updated profile: {compact_profile}
Founder interview answers: {compact_answers}

Existing active sources:
{src_payload}

1. Identify any existing sources that are now low-relevance or misaligned with the updated context and should be REMOVED (include source id and specific reason).
2. Propose 4 targeted search queries to find new sources matching the updated context.

Return a JSON object with keys:
- remove: list of {{"id": <int>, "reason": "..."}}
- new_queries: list of {{"category": "Customers"|"Competitors"|"Market", "query": "..."}}
- summary: concise 1-2 sentence explanation of how the monitoring focus shifted"""
    )

    removed_ids = {}
    for item in assessment.get("remove") or []:
        if isinstance(item, dict) and item.get("id") is not None:
            try:
                removed_ids[int(item["id"])] = (item.get("reason") or "Misaligned with updated context.").strip()
            except (TypeError, ValueError):
                continue

    # Run search for new context queries
    new_candidates: list[dict] = []
    seen_urls: set[str] = set()
    for q_item in (assessment.get("new_queries") or [])[:4]:
        q = (q_item.get("query") or "").strip() if isinstance(q_item, dict) else ""
        cat = q_item.get("category", "Market") if isinstance(q_item, dict) else "Market"
        if not q:
            continue
        try:
            for r in web_search(q, max_results=5, ddgs_cls=DDGS):
                href = normalize_url(r.get("href") or "")
                if not href or href in seen_urls:
                    continue
                seen_urls.add(href)
                new_candidates.append(
                    {
                        "category": cat if cat in CATEGORIES else "Market",
                        "url": href,
                        "snippet": (r.get("body") or "")[:200],
                    }
                )
        except Exception:
            continue

    picked_additions: list[dict] = []
    if new_candidates:
        picked = ask_json(
            f"""Updated profile: {compact_profile}
Context change: {change_note}
Candidates: {new_candidates[:20]}
Pick up to 6 genuinely additive sources strictly using Candidate URLs.
Return JSON with key 'sources': list of {{"url", "category", "kind", "reason", "reliability"}}."""
        )
        valid_urls = {c["url"] for c in new_candidates}
        for s_item in picked.get("sources") or []:
            u = normalize_url(s_item.get("url") or "")
            if u in valid_urls:
                picked_additions.append(
                    {
                        "url": u,
                        "category": s_item.get("category") if s_item.get("category") in CATEGORIES else "Market",
                        "kind": s_item.get("kind") if s_item.get("kind") in ("rss", "page") else "page",
                        "reason": (s_item.get("reason") or f"Added for context shift: {change_note}").strip(),
                        "reliability": _parse_reliability(s_item.get("reliability"), default=0.65),
                    }
                )

    removed_out = []
    added_out = []
    kept_count = 0

    with Session() as s:
        existing_urls = {src.url for src in s.query(Source).filter_by(company_id=company_id).all()}
        for src in (
            s.query(Source)
            .filter(Source.company_id == company_id, Source.status.in_(["proposed", "approved"]))
            .all()
        ):
            if src.id in removed_ids:
                old_st = src.status
                src.status = "removed"
                reason = removed_ids[src.id]
                _record_event(
                    s,
                    company_id=company_id,
                    source_id=src.id,
                    url=src.url,
                    event_type="context_change",
                    old_status=old_st,
                    new_status="removed",
                    reason=reason,
                )
                removed_out.append({"id": src.id, "url": src.url, "category": src.category, "reason": reason})
            else:
                kept_count += 1

        for add_item in picked_additions:
            if add_item["url"] in existing_urls:
                continue
            existing_urls.add(add_item["url"])
            new_src = Source(
                company_id=company_id,
                category=add_item["category"],
                url=add_item["url"],
                kind=add_item["kind"],
                reason=add_item["reason"],
                reliability=add_item["reliability"],
                status="proposed",
            )
            s.add(new_src)
            s.flush()
            _record_event(
                s,
                company_id=company_id,
                source_id=new_src.id,
                url=new_src.url,
                event_type="context_change",
                old_status=None,
                new_status="proposed",
                reason=new_src.reason,
            )
            added_out.append(
                {
                    "id": new_src.id,
                    "url": new_src.url,
                    "category": new_src.category,
                    "reason": new_src.reason,
                }
            )

        summary = (assessment.get("summary") or f"Context reassessment: +{len(added_out)} proposed, -{len(removed_out)} removed.").strip()
        s.add(
            Run(
                company_id=company_id,
                job="context_change",
                status="success",
                log=f"{summary} (added={len(added_out)}, removed={len(removed_out)}, kept={kept_count})",
            )
        )
        s.commit()

    return {
        "added": added_out,
        "removed": removed_out,
        "kept_count": kept_count,
        "summary": summary,
    }


def update_source_status(source_id: int, new_status: str, reason: str = "") -> Source:
    """Approve, remove, or restore a source with an audit event."""
    if new_status not in ("proposed", "approved", "removed"):
        raise ValueError(f"Invalid source status: {new_status}")
    with Session() as s:
        src = s.get(Source, source_id)
        if not src:
            raise ValueError(f"Source {source_id} not found")
        old_status = src.status
        src.status = new_status
        _record_event(
            s,
            company_id=src.company_id,
            source_id=src.id,
            url=src.url,
            event_type=new_status if old_status != "removed" else "restored",
            old_status=old_status,
            new_status=new_status,
            reason=reason or f"Status changed from {old_status} to {new_status}",
        )
        s.commit()
        return src


def add_manual_source(
    company_id: int,
    url: str,
    category: str = "Market",
    kind: str = "page",
    reason: str = "Manually added by user",
    reliability: float = 0.7,
    status: str = "approved",
) -> Source:
    url = normalize_url(url)
    with Session() as s:
        existing = s.query(Source).filter_by(company_id=company_id, url=url).first()
        if existing:
            old = existing.status
            existing.status = status
            existing.category = category
            existing.kind = kind
            existing.reason = reason
            existing.reliability = reliability
            _record_event(s, company_id, existing.id, url, "manual_update", old, status, reason)
            s.commit()
            return existing

        src = Source(
            company_id=company_id,
            url=url,
            category=category,
            kind=kind,
            reason=reason,
            reliability=reliability,
            status=status,
        )
        s.add(src)
        s.flush()
        _record_event(s, company_id, src.id, url, "manual_add", None, status, reason)
        s.commit()
        return src
