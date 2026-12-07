from urllib.parse import urljoin

from ddgs import DDGS

from core.crawler import normalize_url, page_text, web_search
from core.db import Answer, Company, Session, now
from core.llm import ask_json

FALLBACK_PATHS = ["/about", "/about-us", "/company", "/products", "/solutions", "/services"]


def _collect_website_evidence(url: str) -> tuple[list[dict], list[str]]:
    evidence: list[dict] = []
    limitations: list[str] = []

    home_text = ""
    try:
        home_text = page_text(url)
    except Exception as exc:
        limitations.append(f"Homepage crawl skipped ({url}): {exc}")

    if home_text:
        evidence.append({"url": url, "text": home_text[:2500]})

    # If homepage text is empty or sparse (e.g. JS-rendered SPA), try About and product pages.
    if len(home_text.strip()) < 300:
        limitations.append(
            f"Homepage at {url} returned sparse/empty static text (likely JavaScript-rendered or restricted); "
            "checked About/product subpages and public search results."
        )
        for path in FALLBACK_PATHS:
            sub_url = urljoin(url.rstrip("/") + "/", path.lstrip("/"))
            if sub_url == url:
                continue
            try:
                sub_text = page_text(sub_url)
                if sub_text and len(sub_text.strip()) >= 80:
                    evidence.append({"url": sub_url, "text": sub_text[:1500]})
            except Exception:
                continue

    return evidence, limitations


def _search_evidence(name: str, url: str) -> tuple[list[dict], list[str]]:
    evidence: list[dict] = []
    limitations: list[str] = []
    seen_urls: set[str] = set()

    queries = [
        f"{name} company",
        f"{name} products customers competitors",
    ]
    for q in queries:
        try:
            for r in web_search(q, max_results=6, ddgs_cls=DDGS):
                href = (r.get("href") or "").strip()
                body = (r.get("body") or "").strip()
                title = (r.get("title") or "").strip()
                if not href or href in seen_urls:
                    continue
                seen_urls.add(href)
                evidence.append({"url": href, "text": f"{title}: {body}"[:400]})
        except Exception as exc:
            limitations.append(f"Search query failed ({q}): {exc}")

    return evidence, limitations


def _sanitize_profile(raw: dict, valid_urls: set[str], limitations: list[str]) -> dict:
    facts = []
    extra_assumptions = list(raw.get("assumptions") or [])
    for item in raw.get("facts") or []:
        if not isinstance(item, dict):
            continue
        claim = (item.get("claim") or "").strip()
        src = (item.get("source_url") or "").strip()
        if not claim:
            continue
        if src in valid_urls or src == "founder_interview":
            facts.append({"claim": claim, "source_url": src})
        else:
            extra_assumptions.append(f"Unverified claim (missing source match): {claim}")

    competitors = []
    for comp in raw.get("competitors") or []:
        if isinstance(comp, dict) and comp.get("name"):
            src = (comp.get("source_url") or "").strip()
            competitors.append(
                {
                    "name": comp["name"].strip(),
                    "evidence": (comp.get("evidence") or "").strip(),
                    "source_url": src if src in valid_urls else "",
                }
            )
        elif isinstance(comp, str) and comp.strip():
            competitors.append({"name": comp.strip(), "evidence": "", "source_url": ""})

    return {
        "summary": (raw.get("summary") or "").strip(),
        "products": [str(x).strip() for x in (raw.get("products") or []) if str(x).strip()],
        "segments": [str(x).strip() for x in (raw.get("segments") or []) if str(x).strip()],
        "positioning": (raw.get("positioning") or "").strip(),
        "facts": facts,
        "assumptions": [str(a).strip() for a in extra_assumptions if str(a).strip()],
        "competitors": competitors[:10],
        "limitations": list(dict.fromkeys(limitations + [str(x) for x in (raw.get("limitations") or []) if x])),
    }


def research(name: str, url: str) -> dict:
    """Research a company from its website and public web search, separating facts from assumptions."""
    url = normalize_url(url)
    site_evidence, site_limitations = _collect_website_evidence(url)
    search_evidence, search_limitations = _search_evidence(name, url)

    evidence = site_evidence + search_evidence
    limitations = site_limitations + search_limitations

    if not evidence:
        return {
            "summary": f"No accessible public text could be collected for {name} ({url}).",
            "products": [],
            "segments": [],
            "positioning": "Unknown — requires founder interview.",
            "facts": [],
            "assumptions": [f"{name} operates at {url} (unverified due to crawl/search limits)."],
            "competitors": [],
            "limitations": limitations or ["No public evidence retrieved."],
        }

    valid_urls = {item["url"] for item in evidence}
    prompt = f"""You are a rigorous company intelligence analyst.
Build a factual profile of "{name}" (website: {url}) using ONLY the evidence below.
Do NOT invent facts not supported by the evidence. Clearly separate verifiable facts from assumptions/hypotheses that need founder confirmation.

Evidence:
{evidence}

Return a JSON object with keys:
- summary: concise 2-4 sentence factual overview
- products: list of products/services evidenced
- segments: list of target customer segments
- positioning: short positioning description
- facts: list of objects {{"claim": "...", "source_url": "..."}} where source_url MUST exactly match a URL from Evidence
- assumptions: list of unconfirmed assumptions or gaps to verify with the founder
- competitors: list of 5-10 competitors if evidenced, each {{"name": "...", "evidence": "...", "source_url": "..."}}
- limitations: list of any data gaps observed"""

    raw = ask_json(prompt)
    return _sanitize_profile(raw, valid_urls, limitations)


def rebuild_profile(company_id: int) -> dict:
    """Rebuild a company's profile incorporating non-skipped founder interview answers."""
    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")
        answers = (
            s.query(Answer)
            .filter_by(company_id=company_id, skipped=False)
            .order_by(Answer.id)
            .all()
        )
        qa_list = [{"question": a.question, "answer": a.answer} for a in answers if (a.answer or "").strip()]
        existing_profile = company.profile or {}

        if not qa_list:
            return existing_profile

        valid_urls = {
            f.get("source_url", "")
            for f in existing_profile.get("facts", [])
            if isinstance(f, dict) and f.get("source_url")
        }
        valid_urls.add("founder_interview")

        compact_existing = {
            "summary": existing_profile.get("summary", ""),
            "products": existing_profile.get("products", [])[:6],
            "segments": existing_profile.get("segments", [])[:6],
            "positioning": existing_profile.get("positioning", ""),
            "facts": existing_profile.get("facts", [])[:12],
            "assumptions": existing_profile.get("assumptions", [])[:10],
            "competitors": existing_profile.get("competitors", [])[:10],
        }
        compact_qa = [{"q": x["question"], "a": x["answer"][:220]} for x in qa_list]
        prompt = f"""Update the company profile for "{company.name}" ({company.url}) by combining the existing researched profile with the founder's interview answers.
Keep source URLs intact for web-sourced facts. For facts provided directly by the founder, set "source_url": "founder_interview".
Remove assumptions that the founder answered clearly, and add any new assumptions or gaps.

Existing profile:
{compact_existing}

Founder interview answers:
{compact_qa}

Return a JSON object with keys:
summary, products, segments, positioning, facts (list of {{claim, source_url}}), assumptions (list), competitors (list of {{name, evidence, source_url}}), limitations (list)."""

        raw = ask_json(prompt)
        updated = _sanitize_profile(
            raw,
            valid_urls,
            list(existing_profile.get("limitations") or []),
        )
        company.profile = updated
        company.updated = now()
        s.commit()
        return updated
