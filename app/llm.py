"""Optional LLM fallback for messages the rules can't read. Only receives MASKED text; the LLM never
writes replies (templates do), it only classifies. Disabled unless ANTHROPIC_API_KEY is set."""
import json
import logging
import re

import httpx

from .config import settings
from .safety import mask

log = logging.getLogger("app.llm")

SYSTEM = ("You classify one customer message from an Indian delivery chat (English, Hinglish, Hindi or Tamil). "
          "Return ONLY compact JSON: {\"intent\": one of [\"reattempt\",\"address\",\"prepaid\",\"rto\",\"discount_ask\","
          "\"abuse\",\"off_topic\",\"yes\",\"no\",\"unclear\"], \"day_offset\": integer 0-3 or null, "
          "\"slot\": \"morning\"|\"afternoon\"|\"evening\"|null, \"language\": \"en\"|\"hinglish\"|\"hi\"|\"ta\"}. "
          "day_offset 0=today,1=tomorrow,2=day after tomorrow. Placeholders like [PII] or [NUM] are redacted data.")


async def classify(text, reason, asked, known_pii=()):
    """Returns (dict|None, cost_inr)."""
    if not settings.llm_enabled:
        return None, 0.0
    masked = mask(text, known_pii)
    prompt = f"Failure reason: {reason}\nWe last asked: {asked}\nCustomer message: {masked}"
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post("https://api.anthropic.com/v1/messages",
                             headers={"x-api-key": settings.anthropic_key, "anthropic-version": "2023-06-01",
                                      "content-type": "application/json"},
                             json={"model": settings.llm_model, "max_tokens": 120, "system": SYSTEM,
                                   "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        j = r.json()
        out = "".join(b.get("text", "") for b in j.get("content", []))
        u = j.get("usage", {})
        cost = (u.get("input_tokens", 0) * settings.llm_in_usd_per_mtok +
                u.get("output_tokens", 0) * settings.llm_out_usd_per_mtok) / 1e6 * settings.usd_inr
        m = re.search(r"\{.*\}", out, re.S)
        data = json.loads(m.group(0)) if m else None
        if not isinstance(data, dict):
            return None, cost
        if data.get("intent") not in ("reattempt", "address", "prepaid", "rto", "discount_ask", "abuse", "off_topic", "yes", "no", "unclear"):
            return None, cost
        return data, cost
    except Exception as e:  # never break the chat because of the LLM
        log.warning("llm fallback failed: %s", type(e).__name__)
        return None, 0.0
