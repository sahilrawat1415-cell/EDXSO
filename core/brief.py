import datetime as dt
import html as html_lib
import re

from core.db import Brief, Company, Record, Run, Session, now
from core.llm import ask_json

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


def _sanitize_citations(text: str, valid_ids: set[int]) -> tuple[str, list[int]]:
    """Strip any [R<id>] citations not present in valid_ids and return cleaned text + invalid IDs."""
    invalid: list[int] = []

    def _repl(match: re.Match) -> str:
        rid = int(match.group(1))
        if rid in valid_ids:
            return match.group(0)
        invalid.append(rid)
        return ""

    cleaned = CITATION_RE.sub(_repl, text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([.,;:])", r"\1", cleaned)
    return cleaned.strip(), invalid


def _build_source_appendix(records: list[Record]) -> str:
    """Build Section 10 Source Appendix directly from database records."""
    if not records:
        return "No meaningful development this week."

    lines = [
        "| ID | Title | Source / Link | Published | Discovered | Verification | Score | Snippet |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for rec in records:
        rid = f"[R{rec.id}]"
        title = (rec.title or "Untitled").replace("|", "/").replace("\n", " ").strip()[:80]
        url = (rec.url or "").strip()
        if url.startswith("http"):
            link_md = f"[{url[:45]}...]({url})" if len(url) > 48 else f"[{url}]({url})"
        else:
            link_md = (rec.source_label or url or "Internal upload").replace("|", "/")
        published = (rec.published or "unknown").replace("|", "/")[:20]
        discovered = rec.discovered.strftime("%Y-%m-%d") if rec.discovered else "unknown"
        verification = (
            rec.analysis.get("verification", "unverified")
            if isinstance(rec.analysis, dict)
            else "unverified"
        )
        score = f"{rec.score:.3f}" if rec.score is not None else "n/a"
        snippet = " ".join((rec.text or "").split())[:130].replace("|", "/")
        if len(rec.text or "") > 130:
            snippet += "..."
        lines.append(
            f"| {rid} | {title} | {link_md} | {published} | {discovered} | {verification} | {score} | {snippet} |"
        )
    return "\n".join(lines)


def _select_weekly_records(s, company_id: int, limit: int = 30) -> list[Record]:
    cutoff = now() - dt.timedelta(days=7)
    weekly = (
        s.query(Record)
        .filter(
            Record.company_id == company_id,
            Record.score.is_not(None),
            Record.discovered >= cutoff,
        )
        .order_by(Record.score.desc())
        .limit(limit)
        .all()
    )
    if weekly:
        return weekly
    return (
        s.query(Record)
        .filter(Record.company_id == company_id, Record.score.is_not(None))
        .order_by(Record.score.desc())
        .limit(limit)
        .all()
    )


def generate_brief(company_id: int, limit: int = 30) -> Brief:
    """Generate and persist a 10-section Monday Morning Brief with strict citation validation."""
    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")

        records = _select_weekly_records(s, company_id, limit=limit)
        valid_ids = {rec.id for rec in records}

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
                "summary": (company.profile or {}).get("summary", "")[:250],
                "products": (company.profile or {}).get("products", [])[:4],
                "segments": (company.profile or {}).get("segments", [])[:4],
            }
            raw = ask_json(
                f"""You are drafting the executive Monday Morning Brief for "{company.name}".
Company profile: {compact_profile}

Verified/scored intelligence records for this week (sorted by score):
{payload}

Write sections 1 through 9 below.
Rules:
1. Cite evidence ONLY using exact IDs from the records list, formatted like [R12]. Never invent an ID.
2. Never fabricate facts or numbers beyond the records provided.
3. If a section has no supporting records, set its value strictly to "No meaningful development this week."
4. Use concise executive bullets or short paragraphs in Markdown.

Required JSON keys:
- sections: object containing keys:
  "Executive Summary", "Top Signals", "Customer Voice", "Competitor Moves", "Market & Macro",
  "Internal Feedback & Risks", "Opportunities", "Threats", "Action Items & Owners"
- actions: list of objects {{"action": "...", "owner": "...", "area": "...", "citation": "[R...]"}}"""
            )

            raw_sections = raw.get("sections") or {}
            sections_text = {}
            rejected_ids = []
            for sec in LLM_SECTIONS:
                val = raw_sections.get(sec)
                if isinstance(val, list):
                    content = "\n".join(f"- {str(item).strip()}" for item in val if str(item).strip())
                else:
                    content = str(val or "").strip()
                if not content:
                    sections_text[sec] = "No meaningful development this week."
                    continue
                cleaned, bad = _sanitize_citations(content, valid_ids)
                rejected_ids.extend(bad)
                sections_text[sec] = cleaned or "No meaningful development this week."

            validated_actions = []
            for act in raw.get("actions") or []:
                if not isinstance(act, dict):
                    continue
                act_text = (act.get("action") or "").strip()
                if not act_text:
                    continue
                cit, bad = _sanitize_citations(str(act.get("citation") or ""), valid_ids)
                rejected_ids.extend(bad)
                validated_actions.append(
                    {
                        "action": act_text,
                        "owner": (act.get("owner") or "Leadership").strip(),
                        "area": (act.get("area") or "Strategy").strip(),
                        "citation": cit,
                        "status": "open",
                    }
                )

        header = (
            f"# Monday Morning Brief — {company.name}\n\n"
            f"*Generated: {now().strftime('%Y-%m-%d %H:%M UTC')} | Signals reviewed: {len(records)}*\n"
        )
        parts = [header]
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

        note = f"Generated brief #{brief.id} from {len(records)} records."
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
    """Convert a Monday Morning Brief Markdown document into clean standalone HTML."""
    lines = (markdown_body or "").splitlines()
    html_parts: list[str] = []
    in_list = False
    in_table = False

    def _inline(text: str) -> str:
        escaped = html_lib.escape(text)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\)]+)\)",
            r'<a href="\2" target="_blank" rel="noopener">\1</a>',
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
        elif stripped.startswith("- ") or stripped.startswith("* "):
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
  <title>{html_lib.escape(title)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1.5rem; color: #0f172a; line-height: 1.6; }}
    h1 {{ font-size: 1.85rem; border-bottom: 2px solid #e2e8f0; padding-bottom: 0.5rem; }}
    h2 {{ font-size: 1.25rem; margin-top: 1.8rem; color: #1d4ed8; }}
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
