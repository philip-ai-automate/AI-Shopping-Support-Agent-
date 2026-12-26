"""ai_models.py — which OpenAI model does each AI job (11 Dec 2026, two-model setup).

Plan approved 11 Dec: a stronger model for judgement and for writing to
customers, a light one for simple jobs. Model names live in the settings
(.env), never here:
  AI_MODEL_STRONG   e.g. gpt-6.1-terra   (judgement + writing to customers)
  AI_MODEL_LIGHT    e.g. gpt-6-luna      (translation, summaries, simple checks)
  AI_MODEL_<JOB>    pins one job, e.g. AI_MODEL_REPLY=gpt-6.2-sol
Neither set (live today): every job keeps the model it used before.
The same file is in ai-backend and api-key-manager.
"""
import os

STRONG = {
    # ai-backend
    "reply", "relevance", "guard_understand", "guard_check", "guard_gap_reply", "about_learn",
    "rfq_price_read",   # RFQ Agent Part 2: reads the details for the price rules (a wrong detail = a wrong price)
    "rfq_handoff_check",  # RFQ Agent: is a hand-over on an RFQ reply real, or only "the team checks the quotation"
    # api-key-manager
    "lead_qualify", "quote_draft", "followup", "photo_read",
}
LIGHT = {
    # ai-backend
    "campaign_reply", "welcome_translate", "handoff_translate", "memory_summary", "answer_sources",
    "guard_hold_text", "about_draft",
    # api-key-manager
    "same_customer", "ask_phixtra", "chat_translate", "fit_read", "photo_answer", "photo_decide", "photo_match_check", "photo_fit",
    "product_questions",   # the choices a product's own description leaves open
}


def tier(job: str) -> str:
    return "strong" if job in STRONG else "light"


def model(job: str, before: str) -> str:
    """The model for one AI job. before = the model the job used until now."""
    pinned = (os.getenv("AI_MODEL_" + job.upper()) or "").strip()
    if pinned:
        return pinned
    t = (os.getenv("AI_MODEL_STRONG" if tier(job) == "strong" else "AI_MODEL_LIGHT") or "").strip()
    return t or before


def in_use() -> dict:
    """For logs: the two models now set ('' = each job's old model)."""
    return {"strong": (os.getenv("AI_MODEL_STRONG") or "").strip(), "light": (os.getenv("AI_MODEL_LIGHT") or "").strip()}


# ── Prompt cache key + per-call usage log (12 Dec 2026, dev) ────────────────
# OpenAI reuses (and bills cheaper) the start of a prompt it saw recently.
# A cache key sends calls with the same start to the same place, so they hit
# the cache more often. AI Agent replies and checks get a key per business
# (their instructions are the business's own); portal jobs share one key per
# job (their instructions are the same for every business).
# Settings (.env), both off when not set (live today: nothing changes):
#   AI_PROMPT_CACHE_KEY=on   send the cache key
#   AI_USAGE_LOG=on          save every AI call's tokens in ai_call_usage
import contextvars
import threading

_TENANT = contextvars.ContextVar("phx_ai_tenant", default=None)
_TABLE_READY = False


def _on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "on", "true", "yes")


def set_tenant(tenant_id) -> None:
    """The business this request works for (set once the API key is checked)."""
    try:
        _TENANT.set(int(tenant_id) if tenant_id else None)
    except Exception:
        _TENANT.set(None)


def cache_args(job: str) -> dict:
    """Extra arguments for chat.completions.create: the prompt cache key."""
    if not _on("AI_PROMPT_CACHE_KEY"):
        return {}
    t = _TENANT.get()
    return {"prompt_cache_key": f"phx-{t}-{job}" if t else f"phx-{job}"}


def _usage_numbers(response) -> dict:
    u = getattr(response, "usage", None)
    if not u:
        return {}
    d = getattr(u, "prompt_tokens_details", None)
    c = getattr(u, "completion_tokens_details", None)
    return {
        "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
        "cached_tokens": int(getattr(d, "cached_tokens", 0) or 0) if d else 0,
        "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
        "reasoning_tokens": int(getattr(c, "reasoning_tokens", 0) or 0) if c else 0,
    }


def _write(row: dict) -> None:
    global _TABLE_READY
    try:
        from db import get_db_connection
        conn = get_db_connection()
        if not conn:
            return
        try:
            cur = conn.cursor()
            if not _TABLE_READY:
                cur.execute("""CREATE TABLE IF NOT EXISTS ai_call_usage (
                                   id BIGSERIAL PRIMARY KEY,
                                   created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                                   tenant_id INTEGER, job TEXT NOT NULL, model TEXT,
                                   prompt_tokens INTEGER NOT NULL DEFAULT 0,
                                   cached_tokens INTEGER NOT NULL DEFAULT 0,
                                   completion_tokens INTEGER NOT NULL DEFAULT 0,
                                   reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                                   cache_key BOOLEAN NOT NULL DEFAULT FALSE)""")
                cur.execute("CREATE INDEX IF NOT EXISTS ai_call_usage_created ON ai_call_usage (created_at)")
                conn.commit()
                _TABLE_READY = True
            cur.execute("""INSERT INTO ai_call_usage (tenant_id, job, model, prompt_tokens, cached_tokens,
                               completion_tokens, reasoning_tokens, cache_key)
                           VALUES (%(tenant_id)s, %(job)s, %(model)s, %(prompt_tokens)s, %(cached_tokens)s,
                               %(completion_tokens)s, %(reasoning_tokens)s, %(cache_key)s)""", row)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print("⚠️ ai_call_usage write failed:", e)


def log_call(job: str, response) -> None:
    """Save one AI call's tokens (in the background, never slows or breaks a reply)."""
    if not _on("AI_USAGE_LOG") or response is None:
        return
    try:
        n = _usage_numbers(response)
        if not n:
            return
        row = dict(n, tenant_id=_TENANT.get(), job=job, model=getattr(response, "model", None),
                   cache_key=_on("AI_PROMPT_CACHE_KEY"))
        threading.Thread(target=_write, args=(row,), daemon=True).start()
    except Exception as e:
        print("⚠️ ai_call_usage:", e)
