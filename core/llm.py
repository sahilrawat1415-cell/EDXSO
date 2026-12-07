import json
import os
import re
import time
from dotenv import load_dotenv

load_dotenv()

DEFAULT_GROQ_MODEL = "qwen/qwen3.8-27b"
GROQ_FALLBACK_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
]

LLM_STATS = {
    "calls": 0,
    "groq_success": 0,
    "failures": 0,
    "last_provider": None,
}
_MODEL_COOLDOWNS: dict[str, float] = {}


def _get_env_or_secret(key: str, default: str = "") -> str:
    val = os.getenv(key, "").strip()
    if val:
        return val
    try:
        import streamlit as st

        sval = str(st.secrets.get(key, "")).strip()
        if sval:
            os.environ[key] = sval
            return sval
    except Exception:
        pass
    return default


def _sanitize_error(exc: Exception) -> str:
    return re.sub(r"gsk_[A-Za-z0-9]+", "gsk_***", str(exc))


def _groq(prompt: str, model_override: str | None = None) -> str:
    from groq import Groq

    api_key = _get_env_or_secret("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY not configured")
    model = model_override or _get_env_or_secret("GROQ_MODEL", DEFAULT_GROQ_MODEL)
    client = Groq(api_key=api_key, timeout=30.0, max_retries=0)
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
    }
    if "gpt-oss" in model.lower():
        kwargs["reasoning_effort"] = "low"
    if "qwen" in model.lower():
        kwargs["reasoning_effort"] = "none"
        kwargs["max_tokens"] = 900
    try:
        r = client.chat.completions.create(**kwargs)
    except Exception as exc:
        if "json_validate_failed" in str(exc).lower():
            kwargs.pop("response_format", None)
            r = client.chat.completions.create(**kwargs)
        else:
            raise
    content = r.choices[0].message.content
    if not content:
        raise RuntimeError("Groq returned empty response")
    return content


def _extract_json(raw: str) -> dict:
    """Parse JSON object cleanly, stripping optional markdown fences or surrounding prose."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            raise
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def _provider_chain():
    """Return ordered list of Groq models to try."""
    if not _get_env_or_secret("GROQ_API_KEY"):
        return []
    primary_groq = _get_env_or_secret("GROQ_MODEL", DEFAULT_GROQ_MODEL)
    chain = []
    seen = set()
    for m in [primary_groq, *GROQ_FALLBACK_MODELS]:
        if m and m not in seen:
            seen.add(m)
            chain.append((f"groq:{m}", lambda p, model=m: _groq(p, model_override=model)))
    return chain


def configured_providers() -> dict:
    """Return configuration readiness without revealing any secret keys."""
    primary = _get_env_or_secret("GROQ_MODEL", DEFAULT_GROQ_MODEL)
    return {
        "groq_configured": bool(_get_env_or_secret("GROQ_API_KEY")),
        "groq_model": primary,
        "fallback_models": [m for m in GROQ_FALLBACK_MODELS if m != primary],
    }


def ask_json(prompt: str, retries: int = 4, backoff: float = 3.0) -> dict:
    """Query Groq LLM (with cooldown-aware multi-model fallback) and return a parsed JSON dict."""
    chain = _provider_chain()
    if not chain:
        raise RuntimeError("GROQ_API_KEY is not configured. Set it in .env or environment variables.")

    full_prompt = prompt.rstrip() + "\nReturn only a valid JSON object."
    error = None
    LLM_STATS["calls"] += 1

    for attempt in range(max(1, retries)):
        now_t = time.monotonic()
        active = [(name, fn) for name, fn in chain if _MODEL_COOLDOWNS.get(name, 0.0) <= now_t]
        if not active:
            active = chain

        for name, fn in active:
            try:
                raw = fn(full_prompt)
                parsed = _extract_json(raw)
                LLM_STATS["groq_success"] += 1
                LLM_STATS["last_provider"] = name
                return parsed
            except Exception as exc:
                error = exc
                msg = str(exc).lower()
                if "tokens per day" in msg or "tpd" in msg:
                    _MODEL_COOLDOWNS[name] = time.monotonic() + 3600.0
                elif "429" in msg or "rate_limit" in msg or "tokens per minute" in msg:
                    _MODEL_COOLDOWNS[name] = time.monotonic() + 35.0

        if attempt + 1 < retries:
            all_cooled = all(_MODEL_COOLDOWNS.get(name, 0.0) > time.monotonic() for name, _ in chain)
            wait_s = 16.0 if all_cooled else backoff * (attempt + 1)
            time.sleep(wait_s)

    LLM_STATS["failures"] += 1
    raise RuntimeError(f"LLM failed: {_sanitize_error(error)}")
