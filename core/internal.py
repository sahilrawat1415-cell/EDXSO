import io
import os
from pathlib import Path

import pandas as pd
from pypdf import PdfReader

from core.analysis import analyse
from core.crawler import compute_hash
from core.db import Company, Record, Run, Session, Source, now
from core.llm import ask_json


def _chunk_dataframe(df: pd.DataFrame, filename: str, sheet: str = "") -> list[dict]:
    chunks = []
    prefix = f"{filename} [{sheet}]" if sheet else filename
    for idx, row in df.iterrows():
        parts = [f"{col}: {val}" for col, val in row.items() if pd.notna(val) and str(val).strip()]
        if not parts:
            continue
        row_num = int(idx) + 1 if isinstance(idx, (int, float)) else idx
        chunks.append(
            {
                "label": f"{prefix} (row {row_num})",
                "text": " | ".join(parts),
            }
        )
    return chunks


def extract_chunks(filename: str, raw_bytes: bytes) -> list[dict]:
    """Parse CSV, Excel, PDF, or text files into provenance-labeled chunks."""
    ext = Path(filename).suffix.lower()
    chunks: list[dict] = []

    if ext == ".csv":
        df = pd.read_csv(io.BytesIO(raw_bytes))
        chunks = _chunk_dataframe(df, filename)
    elif ext in (".xlsx", ".xls"):
        sheets = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=None)
        for sheet, df in sheets.items():
            chunks.extend(_chunk_dataframe(df, filename, sheet=str(sheet)))
    elif ext == ".pdf":
        reader = PdfReader(io.BytesIO(raw_bytes))
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                chunks.append({"label": f"{filename} (page {idx})", "text": text})
    else:
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        if not paragraphs and text:
            paragraphs = [text]
        buf = ""
        part_idx = 1
        for p in paragraphs:
            if len(buf) + len(p) + 2 > 1400 and buf:
                chunks.append({"label": f"{filename} (section {part_idx})", "text": buf})
                part_idx += 1
                buf = p
            else:
                buf = f"{buf}\n\n{p}".strip() if buf else p
        if buf:
            chunks.append({"label": f"{filename} (section {part_idx})", "text": buf})

    return chunks


def _ensure_upload_source(s, company_id: int, filename: str, is_sample: bool) -> Source:
    url = f"internal://{filename}"
    src = s.query(Source).filter_by(company_id=company_id, url=url).first()
    if src:
        return src
    reason = "Internal uploaded company document"
    if is_sample:
        reason = "[SAMPLE DATA] Demo internal upload for testing"
    src = Source(
        company_id=company_id,
        category="Internal",
        url=url,
        kind="upload",
        reason=reason,
        reliability=0.85 if not is_sample else 0.7,
        status="approved",
        last_ok=now(),
    )
    s.add(src)
    s.flush()
    return src


def ingest_internal_file(
    company_id: int,
    filename: str,
    raw_bytes: bytes,
    is_sample: bool = False,
    analyze_now: bool = True,
) -> dict:
    """Extract insights from internal data uploads and store provenance-tagged Records."""
    chunks = extract_chunks(filename, raw_bytes)
    if not chunks:
        raise ValueError(f"No readable content found in {filename}")

    with Session() as s:
        company = s.get(Company, company_id)
        if not company:
            raise ValueError(f"Company {company_id} not found")
        profile = company.profile or {}

    # Batch chunks into groups of up to 25 so LLM stays well within prompt budget
    all_insights: list[dict] = []
    summaries: list[str] = []
    for start in range(0, len(chunks), 25):
        batch = chunks[start : start + 25]
        res = ask_json(
            f"""Company profile: {profile}
Internal document "{filename}" chunks (each has a 'label' showing file and row/page/section):
{batch}

Extract concrete internal intelligence items. Every item MUST preserve the exact 'label' from the chunk it came from.
Return a JSON object with keys:
- summary: short synthesis of this batch
- items: list of extracted findings, each:
  {{
    "category": "objection"|"lost_deal"|"feature_request"|"pattern"|"risk",
    "label": "<exact label from chunk>",
    "title": "short 5-10 word title",
    "detail": "concise factual description with exact quote/evidence from chunk"
  }}"""
        )
        if res.get("summary"):
            summaries.append(str(res["summary"]).strip())
        for item in res.get("items") or []:
            if isinstance(item, dict) and item.get("detail"):
                all_insights.append(item)

    label_to_chunk = {c["label"]: c["text"] for c in chunks}
    if not all_insights:
        all_insights = [
            {
                "category": "pattern",
                "label": c["label"],
                "title": f"Internal note — {c['label']}",
                "detail": c["text"][:1000],
            }
            for c in chunks[:10]
        ]

    added = 0
    skipped = 0
    with Session() as s:
        company = s.get(Company, company_id)
        src = _ensure_upload_source(s, company_id, filename, is_sample=is_sample)

        for item in all_insights:
            label = (item.get("label") or chunks[0]["label"]).strip()
            display_label = f"[SAMPLE DATA] {label}" if is_sample else label
            cat = (item.get("category") or "pattern").strip()
            title = (item.get("title") or f"{cat}: {display_label}").strip()
            if is_sample and not title.startswith("[SAMPLE DATA]"):
                title = f"[SAMPLE DATA] {title}"
            chunk_text = label_to_chunk.get(label, "")
            full_text = f"[{cat}] {item.get('detail', '').strip()}"
            if chunk_text and chunk_text not in full_text:
                full_text = f"{full_text}\nSource excerpt ({display_label}): {chunk_text[:1500]}"

            h = compute_hash(title, full_text)
            if s.query(Record).filter_by(company_id=company_id, hash=h).first():
                skipped += 1
                continue

            rec = Record(
                company_id=company_id,
                source_id=src.id,
                url=f"internal://{filename}#{label.replace(' ', '_')}",
                title=title,
                text=full_text[:5000],
                hash=h,
                published=None,
                published_date=None,
                is_internal=True,
                source_label=display_label,
                analysis={"sample_data": True} if is_sample else None,
            )
            if analyze_now:
                try:
                    analysis, score = analyse(
                        profile=company.profile or {},
                        rec=rec,
                        reliability=src.reliability,
                        independent_source_count=1,
                        company_name=company.name,
                        company_url=company.url,
                    )
                    analysis["area"] = "Internal"
                    analysis["internal_category"] = cat
                    if is_sample:
                        analysis["sample_data"] = True
                    rec.analysis = analysis
                    rec.score = score
                except Exception as exc:
                    rec.analysis_error = str(exc)[:400]

            s.add(rec)
            s.flush()
            added += 1

        s.add(
            Run(
                company_id=company_id,
                job="upload",
                status="success",
                log=f"Ingested {filename} ({len(chunks)} chunks): added={added}, skipped={skipped}, sample={is_sample}",
            )
        )
        s.commit()

    return {
        "filename": filename,
        "chunks": len(chunks),
        "added": added,
        "skipped": skipped,
        "summary": " ".join(summaries),
        "insights": all_insights,
    }


def ingest_internal_path(company_id: int, file_path: str, is_sample: bool = False, analyze_now: bool = True) -> dict:
    with open(file_path, "rb") as f:
        raw = f.read()
    return ingest_internal_file(
        company_id=company_id,
        filename=os.path.basename(file_path),
        raw_bytes=raw,
        is_sample=is_sample,
        analyze_now=analyze_now,
    )
