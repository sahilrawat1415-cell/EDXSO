import hashlib
import time
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import feedparser
import httpx
import trafilatura
from ddgs import DDGS
from lxml import html as lxml_html

from core.db import Record, Run, Session, Source, now

UA = "SignalStackBot/0.1"
_ROBOTS_CACHE: dict[str, tuple[float, RobotFileParser | None]] = {}
_LAST_FETCH: dict[str, float] = {}
_ROBOTS_TTL_SEC = 900.0


def web_search(query: str, max_results: int = 6, ddgs_cls=None) -> list[dict]:
    """Search public web across resilient ddgs backends (bing, brave, auto)."""
    cls = ddgs_cls or DDGS
    last_err = None
    for backend in ("bing", "brave", "auto"):
        try:
            try:
                rows = list(cls().text(query, max_results=max_results, backend=backend))
            except TypeError:
                rows = list(cls().text(query, max_results=max_results))
            if rows:
                return rows
        except Exception as exc:
            last_err = exc
    if last_err:
        raise last_err
    return []


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url and not urlparse(url).scheme:
        url = "https://" + url
    return url


def _domain_key(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme.lower()}://{p.netloc.lower()}"


def allowed(url: str, timeout: float = 10.0) -> bool:
    """Check whether robots.txt permits fetching this URL for SignalStackBot."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        return False

    origin = _domain_key(url)
    cached = _ROBOTS_CACHE.get(origin)
    if cached and (time.monotonic() - cached[0]) < _ROBOTS_TTL_SEC:
        rp = cached[1]
        return False if rp is None else rp.can_fetch(UA, url)

    robots_url = f"{origin}/robots.txt"
    try:
        r = httpx.get(
            robots_url,
            headers={"User-Agent": UA},
            timeout=timeout,
            follow_redirects=True,
        )
    except httpx.HTTPError:
        _ROBOTS_CACHE[origin] = (time.monotonic(), None)
        return False

    if r.status_code in (401, 403) or r.status_code >= 500:
        _ROBOTS_CACHE[origin] = (time.monotonic(), None)
        return False

    rp = RobotFileParser()
    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
    _ROBOTS_CACHE[origin] = (time.monotonic(), rp)
    return rp.can_fetch(UA, url)


def _respect_rate_limit(url: str, min_delay: float = 2.0):
    if min_delay <= 0:
        return
    origin = _domain_key(url)
    last = _LAST_FETCH.get(origin)
    if last is not None:
        elapsed = time.monotonic() - last
        if elapsed < min_delay:
            time.sleep(min_delay - elapsed)
    else:
        time.sleep(min(min_delay, 0.5))
    _LAST_FETCH[origin] = time.monotonic()


def fetch(url: str, delay: float = 2.0, timeout: float = 20.0) -> str:
    """Fetch a URL politely after verifying robots.txt and rate limits."""
    url = normalize_url(url)
    if not allowed(url):
        raise PermissionError("Blocked or unverifiable robots.txt")
    _respect_rate_limit(url, min_delay=delay)
    r = httpx.get(url, headers={"User-Agent": UA}, timeout=timeout, follow_redirects=True)
    r.raise_for_status()
    return r.text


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
    """Find RSS/Atom feed URLs advertised in an HTML page."""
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
                if href not in feeds:
                    feeds.append(href)
    except Exception:
        pass
    return feeds


def items(source: Source, delay: float = 2.0):
    """Yield (url, title, text, published_date) tuples for a Source."""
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

            # Enrich very short RSS summaries by fetching the linked article if permitted
            if len(body) < 160 and link != source.url and allowed(link):
                try:
                    full = page_text(link, delay=delay)
                    if len(full) > len(body):
                        body = full
                except Exception:
                    pass

            published = entry.get("published") or entry.get("updated") or "unknown"
            yield link, title, body, published
    else:
        html = fetch(source.url, delay=delay)
        meta = trafilatura.extract_metadata(html)
        title = (getattr(meta, "title", None) or source.url).strip()
        text = trafilatura.extract(html) or ""
        date = getattr(meta, "date", None) or "unknown"
        yield source.url, title, text, date


def compute_hash(title: str, text: str) -> str:
    normalized = " ".join(f"{title or ''} {text or ''}".split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def crawl(company_id: int, delay: float = 2.0) -> dict:
    """Crawl all approved non-upload sources for a company and de-duplicate records."""
    added = 0
    skipped = 0
    errors: list[str] = []

    with Session() as s:
        sources = (
            s.query(Source)
            .filter_by(company_id=company_id, status="approved")
            .filter(Source.kind != "upload")
            .all()
        )
        for src in sources:
            try:
                src_had_items = False
                for url, title, text, date in items(src, delay=delay):
                    if not (text or "").strip():
                        continue
                    src_had_items = True
                    h = compute_hash(title, text)
                    exists = (
                        s.query(Record)
                        .filter_by(company_id=company_id, hash=h)
                        .first()
                    )
                    if not exists and url and url != src.url:
                        exists = (
                            s.query(Record)
                            .filter_by(company_id=company_id, url=url)
                            .first()
                        )
                    if exists:
                        skipped += 1
                        continue

                    s.add(
                        Record(
                            company_id=company_id,
                            source_id=src.id,
                            url=url,
                            title=title,
                            text=text[:5000],
                            hash=h,
                            published=date or "unknown",
                            is_internal=False,
                            source_label=f"{src.category} ({src.kind})",
                        )
                    )
                    s.flush()
                    added += 1

                src.fails = 0
                src.last_ok = now()
                src.last_error = None if src_had_items else "No extractable text found"
            except Exception as exc:
                src.fails = (src.fails or 0) + 1
                src.last_error = str(exc)[:500]
                errors.append(f"{src.url}: {exc}")

        status = "success"
        if errors and added == 0 and len(errors) >= max(1, len(sources)):
            status = "failed"
        elif errors:
            status = "partial"

        log_msg = f"Crawled {len(sources)} sources: added={added}, skipped_dupes={skipped}, errors={len(errors)}"
        if errors:
            log_msg += "\n" + "\n".join(errors[:10])
        s.add(Run(company_id=company_id, job="crawl", status=status, log=log_msg))
        s.commit()

    return {"added": added, "skipped": skipped, "errors": errors, "status": status}
