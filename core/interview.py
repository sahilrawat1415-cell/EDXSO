from core.db import Answer, Company, Session
from core.llm import ask_json
from core.research import rebuild_profile

TOTAL_QUESTIONS = 10
INTERVIEW_TOPICS = [
    "revenue model and pricing",
    "target customer segments",
    "core customer pain points",
    "differentiation and moat",
    "key competitors",
    "recent market changes",
    "strategic and operational risks",
    "6-12 month priorities",
    "internal data and customer feedback sources",
    "upcoming key decisions",
]


def _is_vague(answer_text: str) -> bool:
    words = (answer_text or "").strip().split()
    return len(words) < 10


def next_question(profile: dict, history: list[dict]) -> dict:
    """Generate the next adaptive interview question (up to 10)."""
    last_non_skipped = next(
        (h for h in reversed(history) if not h.get("skipped") and (h.get("answer") or "").strip()),
        None,
    )
    vague_note = ""
    if last_non_skipped and _is_vague(last_non_skipped.get("answer", "")):
        vague_note = (
            f"Note: The founder's previous answer ('{last_non_skipped['answer']}') was brief/vague. "
            "Ask a sharper follow-up or clarify specifics without repeating the exact wording."
        )

    compact_profile = {
        "summary": (profile or {}).get("summary", ""),
        "products": (profile or {}).get("products", [])[:6],
        "segments": (profile or {}).get("segments", [])[:6],
        "positioning": (profile or {}).get("positioning", ""),
        "assumptions": (profile or {}).get("assumptions", [])[:5],
    }
    compact_history = [
        {"q": h.get("question", ""), "a": (h.get("answer") or "")[:180], "skipped": bool(h.get("skipped"))}
        for h in history
    ]

    prompt = f"""You are interviewing the founder of a company to sharpen strategic intelligence monitoring.

Company profile:
{compact_profile}

Previous questions and answers:
{compact_history}

{vague_note}

This is question {len(history) + 1} of {TOTAL_QUESTIONS}.
Ask ONE specific, high-signal question tailored to this business. Never repeat a question or already-covered topic.
Across the 10-question interview, cover: {', '.join(INTERVIEW_TOPICS)}.

Return a JSON object with keys:
- question: the single interview question to ask
- why: 1 concise sentence explaining why this answer improves signal monitoring
- topic: short topic slug from the list above"""

    res = ask_json(prompt)
    return {
        "question": (res.get("question") or "").strip(),
        "why": (res.get("why") or "").strip(),
        "topic": (res.get("topic") or "").strip(),
    }


def get_history(company_id: int) -> list[dict]:
    with Session() as s:
        rows = (
            s.query(Answer)
            .filter_by(company_id=company_id)
            .order_by(Answer.id)
            .all()
        )
        return [
            {
                "id": r.id,
                "question": r.question,
                "why": r.why or "",
                "answer": r.answer or "",
                "skipped": bool(r.skipped),
            }
            for r in rows
        ]


def save_answer(company_id: int, question: str, why: str, answer: str, skipped: bool = False) -> int:
    with Session() as s:
        row = Answer(
            company_id=company_id,
            question=question,
            why=why,
            answer="" if skipped else answer.strip(),
            skipped=skipped,
        )
        s.add(row)
        s.commit()
        return row.id


def update_answer(answer_id: int, new_answer: str, skipped: bool = False, rebuild: bool = True) -> dict | None:
    """Edit an existing interview answer and optionally rebuild the company profile."""
    with Session() as s:
        row = s.get(Answer, answer_id)
        if not row:
            raise ValueError(f"Answer {answer_id} not found")
        row.answer = "" if skipped else new_answer.strip()
        row.skipped = skipped
        company_id = row.company_id
        s.commit()

    if rebuild:
        return rebuild_profile(company_id)
    return None
