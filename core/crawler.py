import difflib
import hashlib
import logging
import os
import socket
import time
from urllib.parse import quote_plus, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
import trafilatura
from ddgs import DDGS
from lxml import html as lxml_html

from core.db import Record, Run, Session, Source, SourceEvent, now, parse_published_date

logger = logging.getLogger("signalstack.crawler")

UA = "SignalStackBot/0.1"
_ROBOTS_CACHE: dict[str, tuple[float, RobotFileParser | None, str]] = {}
_LAST_FETCH: dict[str, float] = {}
_ROBOTS_TTL_SEC = 86400.0  # 24 hours


class FetchBlockedError(PermissionError):
    def __init__(self, message: str, error_kind: str = "robots_blocked"):
        super().__init__(message)
        self.error_kind = error_kind


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url and not urlparse(url).scheme:
        url = "https://" + url
    return url


def _domain_key(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme.lower()}://{p.netloc.lower()}"


def classify_fetch_error(exc: Exception) -> tuple[str, str]:
    """Classify crawler exceptions into structured error kinds."""
    if isinstance(exc, FetchBlockedError):
        return exc.error_kind, str(exc)
    if isinstance(exc, PermissionError):
        return "robots_blocked", str(exc)
    if isinstance(exc, httpx.TimeoutException):
        return "timeout", f"Timeout: {exc}"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else 0
        if code == 403:
            return "http_403", "HTTP 403 Forbidden"
        if code == 404:
            return "http_404", "HTTP 404 Not Found"
        if code == 410:
            return "http_410", "HTTP 410 Gone"
        if code >= 500:
            return "server_error", f"HTTP {code} Server Error"
        return "http_error", f"HTTP {code}"
    if isinstance(exc, (httpx.ConnectError, socket.gaierror)) or "getaddrinfo" in str(exc).lower() or "name or service not known" in str(exc).lower():
        return "dns", f"DNS/Connect failure: {exc}"
    return "http_error", str(exc)[:300]


def allowed_with_reason(url: str, timeout: float = 10.0) -> tuple[bool, str]:
    """Check whether robots.txt permits fetching this URL, caching for 24h with 1 retry on transient error."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return False, "robots_blocked"

    origin = _domain_key(url)
    cached = _ROBOTS_CACHE.get(origin)
    if cached and (time.monotonic() - cached[0]) < _ROBOTS_TTL_SEC:
        rp, kind = cached[1], cached[2]
        if rp is None:
            return False, kind
        ok = rp.can_fetch(UA, url)
        return ok, ("ok" if ok else "robots_blocked")

    robots_url = f"{origin}/robots.txt"
    r = None
    last_kind = "robots_blocked"
    for attempt in range(2):
        try:
            r = httpx.get(
                robots_url,
                headers={"User-Agent": UA},
                timeout=timeout,
                follow_redirects=True,
            )
            if r.status_code in (401, 403):
                _ROBOTS_CACHE[origin] = (time.monotonic(), None, "robots_blocked")
                return False, "robots_blocked"
            if r.status_code >= 500:
                last_kind = "server_error"
                if attempt == 0:
                    time.sleep(0.5)
                    continue
                _ROBOTS_CACHE[origin] = (time.monotonic(), None, "server_error")
                return False, "server_error"
            break
        except httpx.TimeoutException:
            last_kind = "timeout"
            if attempt == 0:
                time.sleep(0.5)
                continue
            _ROBOTS_CACHE[origin] = (time.monotonic(), None, "timeout")
            return False, "timeout"
        except httpx.HTTPError as exc:
            kind, _ = classify_fetch_error(exc)
            _ROBOTS_CACHE[origin] = (time.monotonic(), None, kind)
            return False, kind

    if r is None:
        _ROBOTS_CACHE[origin] = (time.monotonic(), None, last_kind)
        return False, last_kind

    rp = RobotFileParser()
    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
    _ROBOTS_CACHE[origin] = (time.monotonic(), rp, "ok")
    ok = rp.can_fetch(UA, url)
    return ok, ("ok" if ok else "robots_blocked")


def allowed(url: str, timeout: float = 10.0) -> bool:
    """Return True if robots.txt permits SignalStackBot to fetch this URL."""
    ok, _ = allowed_with_reason(url, timeout=timeout)
    return ok


def _respect_rate_limit(url: str, min_delay: float = 2.0):
    if min_delay <= 0:
        return
    origin = _domain_key(url)
    last = _LAST_FETCH.get(origin)
    if last is not None:
        elapsed = time.monotonic() - last
        if elapsed < min_delay:
            time.sleep(min_delay - elapsed)
    _LAST_FETCH[origin] = time.monotonic()


def fetch(url: str, delay: float = 2.0, timeout: float = 20.0) -> str:
    """Fetch a URL politely after verifying robots.txt and per-domain rate limits."""
    url = normalize_url(url)
    ok, reason_kind = allowed_with_reason(url)
    if not ok:
        raise FetchBlockedError(f"Blocked or unverifiable robots.txt ({reason_kind})", error_kind=reason_kind)
    _respect_rate_limit(url, min_delay=delay)
    r = httpx.get(url, headers={"User-Agent": UA}, timeout=timeout, follow_redirects=True)
    r.raise_for_status()
    return r.text


def web_search(query: str, max_results: int = 6, ddgs_cls=None) -> list[dict]:
    """Search public web across ddgs backends (duckduckgo, brave, auto), optional Brave API, and Google News RSS."""
    cls = ddgs_cls or DDGS
    last_err = None
    for backend in ("duckduckgo", "brave", "auto"):
        try:
            try:
                rows = list(cls().text(query, max_results=max_results, backend=backend))
            except TypeError:
                rows = list(cls().text(query, max_results=max_results))
            if rows:
                return rows
        except Exception as exc:
            last_err = exc

    brave_key = os.getenv("BRAVE_API_KEY", "").strip()
    if brave_key:
        try:
            r = httpx.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={"X-Subscription-Token": brave_key, "Accept": "application/json"},
                params={"q": query, "count": max_results},
                timeout=12.0,
            )
            r.raise_for_status()
            items = r.json().get("web", {}).get("results", [])
            if items:
                return [
                    {"title": it.get("title", ""), "href": it.get("url", ""), "body": it.get("description", "")}
                    for it in items
                    if it.get("url")
                ]
        except Exception as exc:
            last_err = exc

    g_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    if allowed(g_url):
        try:
            parsed = feedparser.parse(fetch(g_url, delay=0.5, timeout=10.0))
            if parsed.entries:
                return [
                    {
                        "title": e.get("title", ""),
                        "href": e.get("link", ""),
                        "body": clean_html_text(e.get("summary", "")),
                    }
                    for e in parsed.entries[:max_results]
                    if e.get("link")
                ]
        except Exception as exc:
            last_err = exc

    if last_err:
        logger.debug("web_search exhausted for '%s': %s", query, last_err)
    return []


def clean_html_text(raw: str) -> str:
    """Convert raw HTML fragments (e.g., RSS summaries) into readable plain text."""
    if not raw:
        return ""
    if "<" not in raw:
        return " ".join(raw.split())
    try:
        doc = lxml_html.fromstring(raw)
        return " ".join(doc.text_content().split())
    except Exception:
        return " ".join(raw.split())


def page_text(url: str, delay: float = 2.0) -> str:
    """Fetch a web page and extract clean main text."""
    html = fetch(url, delay=delay)
    return trafilatura.extract(html) or ""


def discover_rss_feeds_in_html(html: str, base_url: str) -> list[str]:
    """Find RSS/Atom feed URLs advertised in an HTML page (skipping comment/tag feeds)."""
    if not html:
        return []
    feeds = []
    try:
        doc = lxml_html.fromstring(html)
        for link in doc.xpath("//link[@rel and @href]"):
            rel = (link.get("rel") or "").lower()
            typ = (link.get("type") or "").lower()
            if "alternate" in rel and ("rss" in typ or "atom" in typ or "xml" in typ):
                href = urljoin(base_url, link.get("href"))
                lower = href.lower()
                if any(bad in lower for bad in ("/comments/feed", "oembed", "wp-json/oembed")):
                    continue
                if href not in feeds:
                    feeds.append(href)
    except Exception:
        pass
    return feeds


def discover_rss_for_url(page_url: str, delay: float = 0.5) -> list[str]:
    """Probe HTML link tags and common RSS paths for a URL, honoring robots.txt."""
    discovered: list[str] = []
    try:
        html = fetch(page_url, delay=delay, timeout=10.0)
        for feed_url in discover_rss_feeds_in_html(html, page_url):
            if allowed(feed_url):
                discovered.append(feed_url)
    except Exception:
        pass

    if not discovered:
        parsed = urlparse(page_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        for suffix in ("/feed", "/rss", "/rss.xml", "/atom.xml", "/feed.xml"):
            candidate = urljoin(origin, suffix)
            try:
                if allowed(candidate):
                    xml_text = fetch(candidate, delay=delay, timeout=8.0)
                    parsed_feed = feedparser.parse(xml_text)
                    if parsed_feed.entries:
                        discovered.append(candidate)
                        break
            except Exception:
                continue
    return discovered


def items(source: Source, delay: float = 2.0):
    """Yield (url, title, text, published_raw) tuples for a Source."""
    if source.kind == "rss":
        xml_text = fetch(source.url, delay=delay)
        parsed = feedparser.parse(xml_text)
        for entry in parsed.entries[:10]:
            link = entry.get("link") or source.url
            title = (entry.get("title") or link).strip()
            raw_content = ""
            if entry.get("content"):
                raw_content = entry["content"][0].get("value", "")
            summary = entry.get("summary") or entry.get("description") or ""
            body = clean_html_text(raw_content if len(raw_content) > len(summary) else summary)

            if len(body) < 160 and link != source.url and allowed(link):
                try:
                    full = page_text(link, delay=delay)
                    if len(full) > len(body):
                        body = full
                except Exception:
                    pass

            published = entry.get("published") or entry.get("updated")
            yield link, title, body, published
    else:
        html = fetch(source.url, delay=delay)
        meta = trafilatura.extract_metadata(html, default_url=source.url)
        title = (getattr(meta, "title", None) or source.url).strip()
        text = trafilatura.extract(html) or ""
        date = getattr(meta, "date", None)
        yield source.url, title, text, date


def compute_hash(title: str, text: str) -> str:
    normalized = " ".join(f"{title or ''} {text or ''}".split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_text_hash(text: str) -> str:
    return hashlib.sha256(" ".join((text or "").split()).encode("utf-8")).hexdigest()


def _summarize_diff(old_text: str, new_text: str) -> str:
    old_lines = [ln.strip() for ln in (old_text or "").splitlines() if ln.strip()]
    new_lines = [ln.strip() for ln in (new_text or "").splitlines() if ln.strip()]
    diff = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=1))
    added_lines = [ln[1:].strip() for ln in diff if ln.startswith("+") and not ln.startswith("+++")]
    if added_lines:
        return "Page changed. New/updated lines: " + " | ".join(added_lines[:4])[:600]
    return "Page content changed since previous crawl."


def _try_blocked_fallbacks(s, company_id: int, src: Source, err_kind: str) -> tuple[int, int]:
    """Attempt compliant RSS or snippet fallback when a page source is blocked."""
    extra_added = 0
    rss_created = 0

    if err_kind in ("robots_blocked", "http_403"):
        for feed_url in discover_rss_for_url(src.url, delay=0.5):
            if not s.query(Source).filter_by(company_id=company_id, url=feed_url).first():
                new_src = Source(
                    company_id=company_id,
                    category=src.category,
                    url=feed_url,
                    kind="rss",
                    source_type="news" if src.source_type == "news" else src.source_type,
                    reason=f"Compliant RSS alternative for blocked source {src.url}",
                    reliability=src.reliability,
                    status="proposed",
                )
                s.add(new_src)
                s.flush()
                s.add(
                    SourceEvent(
                        company_id=company_id,
                        source_id=new_src.id,
                        url=feed_url,
                        event_type="rss_replacement",
                        old_status=None,
                        new_status="proposed",
                        reason=f"Proposed RSS alternative for {err_kind} source {src.url}",
                    )
                )
                rss_created += 1

        if rss_created == 0:
            try:
                hits = web_search(src.url, max_results=1)
                if hits and (hits[0].get("body") or "").strip():
                    title = (hits[0].get("title") or src.url).strip()
                    snippet = f"[snippet only] {hits[0]['body'].strip()}"
                    h = compute_hash(title, snippet)
                    if not s.query(Record).filter_by(company_id=company_id, hash=h).first():
                        s.add(
                            Record(
                                company_id=company_id,
                                source_id=src.id,
                                url=src.url,
                                title=title,
                                text=snippet[:5000],
                                hash=h,
                                published=None,
                                published_date=None,
                                is_internal=False,
                                source_label=f"{src.category} (snippet only)",
                            )
                        )
                        s.flush()
                        extra_added += 1
            except Exception:
                pass

    return extra_added, rss_created


def crawl(
    company_id: int,
    delay: float = 2.0,
    time_budget_sec: float = 45.0,
    auto_analyze: bool = False,
) -> dict:
    """Crawl approved non-upload sources with time budget, page diffs, and structured error handling."""
    started = time.monotonic()
    added = 0
    skipped = 0
    rss_proposed = 0
    errors: list[str] = []
    timed_out_budget = False

    with Session() as s:
        sources = (
            s.query(Source)
            .filter_by(company_id=company_id, status="approved")
            .filter(Source.kind != "upload")
            .order_by(Source.id)
            .all()
        )
        crawl_today = now().date()

        for src in sources:
            if time_budget_sec and (time.monotonic() - started) > time_budget_sec:
                timed_out_budget = True
                break
            try:
                src_had_items = False
                for url, title, text, raw_date in items(src, delay=delay):
                    clean_txt = (text or "").strip()
                    if len(clean_txt) < 40:
                        continue
                    src_had_items = True

                    iso_pub, pub_date = parse_published_date(raw_date, today=crawl_today)
                    if src.kind == "page" and pub_date == crawl_today:
                        iso_pub, pub_date = None, None

                    if src.kind == "page":
                        t_hash = compute_text_hash(clean_txt)
                        if src.last_text_hash and src.last_text_hash == t_hash:
                            skipped += 1
                            continue
                        prev_rec = (
                            s.query(Record)
                            .filter_by(company_id=company_id, url=url)
                            .order_by(Record.id.desc())
                            .first()
                        )
                        if prev_rec:
                            if compute_text_hash(prev_rec.text or "") == t_hash:
                                src.last_text_hash = t_hash
                                skipped += 1
                                continue
                            diff_summary = _summarize_diff(prev_rec.text or "", clean_txt)
                            title = f"Page updated: {title}"
                            clean_txt = f"{diff_summary}\n\n{clean_txt[:4200]}"
                        src.last_text_hash = t_hash

                    h = compute_hash(title, clean_txt)
                    exists = s.query(Record).filter_by(company_id=company_id, hash=h).first()
                    if not exists and src.kind == "rss" and url and url != src.url:
                        exists = s.query(Record).filter_by(company_id=company_id, url=url).first()
                    if exists:
                        skipped += 1
                        continue

                    s.add(
                        Record(
                            company_id=company_id,
                            source_id=src.id,
                            url=url,
                            title=title,
                            text=clean_txt[:5000],
                            hash=h,
                            published=iso_pub,
                            published_date=pub_date,
                            is_internal=False,
                            source_label=f"{src.category} ({src.kind})",
                        )
                    )
                    s.flush()
                    added += 1

                if not src_had_items and src.kind == "page":
                    src.last_error_kind = "empty_text"
                    src.last_error = "needs_js (no extractable static text)"
                else:
                    src.fails = 0
                    src.last_ok = now()
                    src.last_error = None
                    src.last_error_kind = None
            except Exception as exc:
                err_kind, err_msg = classify_fetch_error(exc)
                src.last_error_kind = err_kind
                src.last_error = err_msg[:500]
                if err_kind not in ("robots_blocked", "http_403"):
                    src.fails = (src.fails or 0) + 1
                errors.append(f"{src.url} [{err_kind}]: {err_msg}")
                fb_added, fb_rss = _try_blocked_fallbacks(s, company_id, src, err_kind)
                added += fb_added
                rss_proposed += fb_rss

        status = "success"
        if errors and added == 0 and len(errors) >= max(1, len(sources)):
            status = "failed"
        elif errors or timed_out_budget:
            status = "partial"

        log_msg = (
            f"Crawled {len(sources)} sources: added={added}, skipped_dupes={skipped}, "
            f"rss_alternatives={rss_proposed}, errors={len(errors)}"
        )
        if timed_out_budget:
            log_msg += " (time budget reached)"
        if errors:
            log_msg += "\n" + "\n".join(errors[:10])
        s.add(Run(company_id=company_id, job="crawl", status=status, log=log_msg))
        s.commit()

    result = {
        "added": added,
        "skipped": skipped,
        "rss_proposed": rss_proposed,
        "errors": errors,
        "status": status,
        "timed_out": timed_out_budget,
    }
    if auto_analyze:
        from core.analysis import analyze_company

        result["analyze"] = analyze_company(company_id)
    return result
