import contextlib
import datetime as dt
import html as html_lib
import logging
import re
from collections import defaultdict
from urllib.parse import urlparse

from core.db import Brief, Company, Record, Run, Session, now
from core.llm import ask_json

logger = logging.getLogger("signalstack.brief")

REQUIRED_SECTIONS = [
    "Executive Summary",
    "Top Signals",
    "Customer Voice",
    "Competitor Moves",
    "Market & Macro",
    "Internal Feedback & Risks",
    "Opportunities",
    "Threats",
    "Action Items & Owners",
    "Source Appendix",
]

LLM_SECTIONS = REQUIRED_SECTIONS[:-1]
CITATION_RE = re.compile(r"\[R(\d+)\]")
MIN_ACTION_SCORE = 0.45
MIN_WEEKLY_RECORDS = 5
MAX_PER_DOMAIN = 3
MAX_SECTION_BULLETS = 5


def _domain_of(url: str) -> str:
    return urlparse(url or "").netloc.lower().removeprefix("www.") or "internal"


def _sanitize_citations(text: str, valid_ids: set[int], sample_ids: set[int] | None = None) -> tuple[str, list[int]]:
    """Strip non-existent [R<id>] citations and tag any sample-data citations with [SAMPLE]."""
    invalid: list[int] = []
    sample_set = sample_ids or set()

    def _repl(match: re.Match) -> str:
        rid = int(match.group(1))
        if rid not in valid_ids:
            invalid.append(rid)
            return ""
        if rid in sample_set:
            return f"[R{rid}] [SAMPLE]"
        return match.group(0)

    cleaned = CITATION_RE.sub(_repl, text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([.,;:])", r"\1", cleaned)
    return cleaned.strip(), invalid


def _enforce_confirmed_rule(text: str, verified_ids: set[int]) -> str:
    """Allow the word 'confirmed' only when a bullet/line cites a verified record."""
    out_lines = []
    for line in (text or "").splitlines():
        if "confirmed" in line.lower():
            cited = {int(m) for m in CITATION_RE.findall(line)}
            if not (cited & verified_ids):
                line = re.sub(r"\bconfirmed\b", "reported", line, flags=re.IGNORECASE)
        out_lines.append(line)
    return "\n".join(out_lines)


def _cap_section_bullets(text: str, max_bullets: int = MAX_SECTION_BULLETS) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) <= max_bullets:
        return "\n".join(lines)
    return "\n".join(lines[:max_bullets])


def _format_section_value(val) -> str:
    """Normalize LLM list/dict/inline-bullet section values cleanly into Markdown lines."""
    if isinstance(val, list):
        items: list[str] = []
        for item in val:
            if isinstance(item, dict):
                act = str(item.get("action") or item.get("summary") or item.get("text") or "").strip()
                owner = str(item.get("owner") or "").strip()
                area = str(item.get("area") or "").strip()
                cit = str(item.get("citation") or "").strip()
                if act:
                    prefix = f"[{owner}] " if owner else ""
                    suffix = f" ({area})" if area else ""
                    txt = f"{prefix}{act}{suffix} {cit}".strip()
                else:
                    txt = " — ".join(f"{k}: {v}" for k, v in item.items() if v)
            else:
                txt = str(item or "").strip()
            if txt:
                items.append(txt if txt.startswith(("- ", "* ")) else f"- {txt}")
        return "\n".join(items)
    content = str(val or "").strip()
    if "•" in content:
        parts = [p.strip() for p in content.split("•") if p.strip()]
        if len(parts) >= 2:
            return "\n".join(p if p.startswith(("- ", "* ")) else f"- {p}" for p in parts)
    return content


def _section_needs_citation_fix(sec_name: str, text: str) -> bool:
    t = (text or "").strip()
    if not t or t == "No meaningful development this week.":
        return False
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    return any(not CITATION_RE.search(ln) for ln in lines)


def _build_source_appendix(records: list[Record]) -> str:
    """Build Section 10 Source Appendix directly from database records."""
    if not records:
        return "No meaningful development this week."

    lines = [
        "| ID | Title | Source / Link | Published | Discovered | Verification | Score | Snippet |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for rec in records:
        a = rec.analysis if isinstance(rec.analysis, dict) else {}
        is_sample = bool(a.get("sample_data"))
        rid = f"[R{rec.id}]" + (" [SAMPLE]" if is_sample else "")
        title = (rec.title or "Untitled").replace("|", "/").replace("\n", " ").strip()[:80]
        url = (rec.url or "").strip()
        if url.startswith("http"):
            link_md = f"[{url[:45]}...]({url})" if len(url) > 48 else f"[{url}]({url})"
        else:
            link_md = (rec.source_label or url or "Internal upload").replace("|", "/")
        published = (rec.published or "NULL").replace("|", "/")[:20]
        discovered = rec.discovered.strftime("%Y-%m-%d") if rec.discovered else "NULL"
        verification = a.get("verification", "unverified")
        score = f"{rec.score:.3f}" if rec.score is not None else "n/a"
        snippet = " ".join((rec.text or "").split())[:130].replace("|", "/")
        if len(rec.text or "") > 130:
            snippet += "..."
        lines.append(
            f"| {rid} | {title} | {link_md} | {published} | {discovered} | {verification} | {score} | {snippet} |"
        )
    return "\n".join(lines)


def _apply_domain_cap(records: list[Record], max_per_domain: int = MAX_PER_DOMAIN, limit: int = 30) -> list[Record]:
    counts: dict[str, int] = defaultdict(int)
    selected: list[Record] = []
    for rec in records:
        dom = _domain_of(rec.url or "")
        if counts[dom] >= max_per_domain:
            continue
        counts[dom] += 1
        selected.append(rec)
        if len(selected) >= limit:
            break
    return selected


def _select_weekly_records(
    s,
    company_id: int,
    limit: int = 30,
    include_sample: bool = False,
) -> tuple[list[Record], bool]:
    """Select fresh weekly scored records excluding prior briefs; fallback to older if < 5 new."""
    prior_briefs = s.query(Brief).filter_by(company_id=company_id).all()
    used_ids: set[int] = set()
    for b in prior_briefs:
        for rid in (b.record_ids or []):
            with contextlib.suppress(TypeError, ValueError):
                used_ids.add(int(rid))

    all_scored = (
        s.query(Record)
        .filter(
            Record.company_id == company_id,
            Record.score.is_not(None),
            Record.analysis.is_not(None),
        )
        .order_by(Record.score.desc(), Record.id.desc())
        .all()
    )

    eligible: list[Record] = []
    for rec in all_scored:
        a = rec.analysis if isinstance(rec.analysis, dict) else {}
        if not include_sample and a.get("sample_data"):
            continue
        if a.get("quote_verified") is False:
            continue
        eligible.append(rec)

    cutoff = now() - dt.timedelta(days=7)
    fresh_unused = [
        r for r in eligible
        if r.discovered and r.discovered >= cutoff and r.id not in used_ids
    ]
    fresh_capped = _apply_domain_cap(fresh_unused, max_per_domain=MAX_PER_DOMAIN, limit=limit)
    if len(fresh_capped) >= MIN_WEEKLY_RECORDS or not eligible:
        return fresh_capped, False

    # Fewer than 5 fresh unused records -> fall back to top older unused, then older used
    older_unused = [r for r in eligible if r.id not in {x.id for x in fresh_capped} and r.id not in used_ids]
    older_used = [r for r in eligible if r.id not in {x.id for x in fresh_capped} and r.id in used_ids]
    combined = fresh_capped + older_unused + older_used
    final_records = _apply_domain_cap(combined, max_per_domain=MAX_PER_DOMAIN, limit=limit)
    carried_over = any(r.id in used_ids or not r.discovered or r.discovered < cutoff for r in final_records)
    return final_records, carried_over


def generate_brief(
    company_id: int,
    limit: int = 30,
    include_sample: bool = False,
) -> Brief:
    """Generate and persist a 10-section Monday Morning Brief with strict citation & verification enforcement."""
    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")

        records, carried_over = _select_weekly_records(
            s,
            company_id,
            limit=limit,
            include_sample=include_sample,
        )
        valid_ids = {rec.id for rec in records}
        verified_ids = {
            rec.id
            for rec in records
            if isinstance(rec.analysis, dict) and rec.analysis.get("verification") == "verified"
        }
        sample_ids = {
            rec.id
            for rec in records
            if isinstance(rec.analysis, dict) and rec.analysis.get("sample_data")
        }

        if not records:
            sections_text = {sec: "No meaningful development this week." for sec in LLM_SECTIONS}
            validated_actions = []
            rejected_ids = []
        else:
            payload = []
            for rec in records[:15]:
                a = rec.analysis or {}
                payload.append(
                    {
                        "id": f"R{rec.id}",
                        "title": (rec.title or "")[:70],
                        "area": a.get("area", "Market"),
                        "type": a.get("type", "neutral"),
                        "score": rec.score,
                        "verification": a.get("verification", "unverified"),
                        "what_happened": (a.get("what_happened") or "")[:120],
                        "action": (a.get("action") or "")[:80],
                        "owner": a.get("owner", ""),
                    }
                )

            compact_profile = {
                "summary": (company.profile or {}).get("summary", "")[:240],
                "products": (company.profile or {}).get("products", [])[:4],
                "segments": (company.profile or {}).get("segments", [])[:4],
            }
            raw = ask_json(
                f"""You are drafting the executive Monday Morning Brief for "{company.name}".
Company profile: {compact_profile}

Scored intelligence records (sorted by score):
{payload}

Write sections 1 through 9 below.
Rules:
1. Cite evidence ONLY using exact IDs from the records list, formatted like [R12]. Every claim bullet MUST include at least one [R#] citation.
2. Cap each section at max 5 concise bullets and include a short "So what:" takeaway.
3. Use the word "confirmed" ONLY for records whose verification is "verified".
4. If a section has no supporting records (especially "Internal Feedback & Risks" when no Internal records exist), set its value strictly to "No meaningful development this week."
5. Format every section value as plain markdown text or strings (never raw JSON/dict objects).

Required JSON keys:
- sections: object with keys:
  "Executive Summary", "Top Signals", "Customer Voice", "Competitor Moves", "Market & Macro",
  "Internal Feedback & Risks", "Opportunities", "Threats", "Action Items & Owners"
- actions: list of {{"action": "...", "owner": "...", "area": "...", "citation": "[R...]"}}""",
                required_keys=["sections"],
            )

            has_internal = any(
                r.is_internal or (isinstance(r.analysis, dict) and r.analysis.get("area") == "Internal")
                for r in records
            )
            raw_sections = raw.get("sections") or {}
            sections_text = {}
            rejected_ids = []
            failing_sections = []

            for sec in LLM_SECTIONS:
                if sec == "Internal Feedback & Risks" and not has_internal:
                    sections_text[sec] = "No meaningful development this week."
                    continue
                content = _format_section_value(raw_sections.get(sec))
                if not content:
                    sections_text[sec] = "No meaningful development this week."
                    continue
                cleaned, bad = _sanitize_citations(content, valid_ids, sample_ids=sample_ids)
                rejected_ids.extend(bad)
                cleaned = _enforce_confirmed_rule(cleaned, verified_ids)
                cleaned = _cap_section_bullets(cleaned)
                sections_text[sec] = cleaned or "No meaningful development this week."
                if _section_needs_citation_fix(sec, sections_text[sec]):
                    failing_sections.append(sec)

            # Regenerate ONLY sections missing citations on claims
            if failing_sections:
                try:
                    regen = ask_json(
                        f"""Regenerate ONLY these sections so EVERY bullet/sentence has an exact [R#] citation from {sorted(valid_ids)}:
Sections to fix: {failing_sections}
Records: {payload[:12]}
Return JSON with key 'sections' containing those keys.""",
                        required_keys=["sections"],
                    )
                    fixed_map = regen.get("sections") or {}
                    for sec in failing_sections:
                        txt = _format_section_value(fixed_map.get(sec))
                        cleaned, bad = _sanitize_citations(txt, valid_ids, sample_ids=sample_ids)
                        rejected_ids.extend(bad)
                        cleaned = _enforce_confirmed_rule(_cap_section_bullets(cleaned), verified_ids)
                        if cleaned and not _section_needs_citation_fix(sec, cleaned):
                            sections_text[sec] = cleaned
                except Exception:
                    pass

            rec_score_map = {r.id: float(r.score or 0.0) for r in records}
            validated_actions = []
            for act in raw.get("actions") or []:
                if not isinstance(act, dict):
                    continue
                act_text = (act.get("action") or "").strip()
                if not act_text:
                    continue
                cit, bad = _sanitize_citations(str(act.get("citation") or ""), valid_ids, sample_ids=sample_ids)
                rejected_ids.extend(bad)
                cited_ids = [int(m) for m in CITATION_RE.findall(cit)]
                if not cited_ids:
                    continue
                if max(rec_score_map.get(cid, 0.0) for cid in cited_ids) < MIN_ACTION_SCORE:
                    continue
                validated_actions.append(
                    {
                        "action": act_text,
                        "owner": (act.get("owner") or "Leadership").strip(),
                        "area": (act.get("area") or "Strategy").strip(),
                        "citation": cit,
                        "status": "open",
                    }
                )

            if validated_actions and sections_text.get("Action Items & Owners") in ("", "No meaningful development this week."):
                sections_text["Action Items & Owners"] = "\n".join(
                    f"- [{a['owner']}] {a['action']} ({a['area']}) {a['citation']}"
                    for a in validated_actions[:MAX_SECTION_BULLETS]
                )

        carry_note = " (Carried over from earlier weeks)" if carried_over else ""
        header = (
            f"# Monday Morning Brief — {company.name}\n\n"
            f"*Generated: {now().strftime('%Y-%m-%d %H:%M UTC')} | Signals reviewed: {len(records)}{carry_note}*\n"
        )
        parts = [header]
        if carried_over and records:
            parts.append("> **Carried over from earlier weeks:** Fewer than 5 fresh unused signals were available this week; top relevant signals were carried over.")
        for idx, sec in enumerate(LLM_SECTIONS, start=1):
            parts.append(f"## {idx}. {sec}\n\n{sections_text.get(sec, 'No meaningful development this week.')}")
        parts.append(f"## 10. Source Appendix\n\n{_build_source_appendix(records)}")
        markdown_body = "\n\n".join(parts) + "\n"

        brief = Brief(
            company_id=company_id,
            body=markdown_body,
            actions=validated_actions,
            record_ids=[rec.id for rec in records],
        )
        s.add(brief)
        s.flush()

        note = f"Generated brief #{brief.id} from {len(records)} records (carried_over={carried_over})."
        if rejected_ids:
            note += f" Rejected invalid citation IDs: {sorted(set(rejected_ids))}."
        s.add(Run(company_id=company_id, job="brief", status="success", log=note))
        s.commit()
        return brief


def update_action_status(brief_id: int, action_index: int, new_status: str) -> Brief:
    if new_status not in ("open", "in_progress", "done"):
        raise ValueError(f"Invalid action status: {new_status}")
    with Session() as s:
        brief = s.get(Brief, brief_id)
        if not brief:
            raise ValueError(f"Brief {brief_id} not found")
        actions = list(brief.actions or [])
        if action_index < 0 or action_index >= len(actions):
            raise IndexError("Action index out of range")
        item = dict(actions[action_index])
        item["status"] = new_status
        actions[action_index] = item
        brief.actions = actions
        s.commit()
        return brief


def brief_to_html(markdown_body: str, title: str = "Monday Morning Brief") -> str:
    """Convert Markdown brief into sanitized standalone HTML (no raw HTML pass-through)."""
    lines = (markdown_body or "").splitlines()
    html_parts: list[str] = []
    in_list = False
    in_table = False

    def _inline(text: str) -> str:
        escaped = html_lib.escape(text, quote=True)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\s\)]+)\)",
            r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>',
            escaped,
        )
        escaped = re.sub(r"\*\*([^\*]+)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"\*([^\*]+)\*", r"<em>\1</em>", escaped)
        return escaped

    def _close_blocks():
        nonlocal in_list, in_table
        if in_list:
            html_parts.append("</ul>")
            in_list = False
        if in_table:
            html_parts.append("</tbody></table>")
            in_table = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            _close_blocks()
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= {"-", ":"} and c for c in cells):
                continue
            if not in_table:
                _close_blocks()
                in_table = True
                headers = "".join(f"<th>{_inline(c)}</th>" for c in cells)
                html_parts.append(f"<table><thead><tr>{headers}</tr></thead><tbody>")
            else:
                row = "".join(f"<td>{_inline(c)}</td>" for c in cells)
                html_parts.append(f"<tr>{row}</tr>")
            continue

        _close_blocks() if in_table else None
        if stripped.startswith("# "):
            _close_blocks()
            html_parts.append(f"<h1>{_inline(stripped[2:])}</h1>")
        elif stripped.startswith("## "):
            _close_blocks()
            html_parts.append(f"<h2>{_inline(stripped[3:])}</h2>")
        elif stripped.startswith("### "):
            _close_blocks()
            html_parts.append(f"<h3>{_inline(stripped[4:])}</h3>")
        elif stripped.startswith("> "):
            _close_blocks()
            html_parts.append(f"<blockquote>{_inline(stripped[2:])}</blockquote>")
        elif stripped.startswith(("- ", "* ")):
            if not in_list:
                html_parts.append("<ul>")
                in_list = True
            html_parts.append(f"<li>{_inline(stripped[2:])}</li>")
        else:
            _close_blocks()
            html_parts.append(f"<p>{_inline(stripped)}</p>")

    _close_blocks()
    body_html = "\n".join(html_parts)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html_lib.escape(title, quote=True)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1.5rem; color: #0f172a; line-height: 1.6; }}
    h1 {{ font-size: 1.85rem; border-bottom: 2px solid #e2e8f0; padding-bottom: 0.5rem; }}
    h2 {{ font-size: 1.25rem; margin-top: 1.8rem; color: #1d4ed8; }}
    blockquote {{ border-left: 3px solid #cbd5e1; margin: 0.75rem 0; padding: 0.25rem 0.75rem; color: #475569; background: #f8fafc; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 0.75rem; font-size: 0.88rem; }}
    th, td {{ border: 1px solid #cbd5e1; padding: 0.5rem; text-align: left; vertical-align: top; }}
    th {{ background: #f8fafc; font-weight: 600; }}
    a {{ color: #1d4ed8; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    ul {{ padding-left: 1.4rem; }}
    li {{ margin-bottom: 0.35rem; }}
  </style>
</head>
<body>
{body_html}
</body>
</html>"""
