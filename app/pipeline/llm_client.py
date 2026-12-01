"""LLM client for validated JSON decisions.

Provider: Groq's OpenAI-compatible Chat Completions API (default model openai/gpt-oss-120b).
The model is text-only, so still frames are not sent; the prompt says so and the model must
list that as an evidence limitation.
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ..config import settings
from .schemas import strict_schema

log = logging.getLogger("llm")
T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    pass


class GroqAPIError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


def image_block(path: Path) -> dict:
    """Image part in the neutral content format; dropped before sending to a text-only model."""
    data = base64.standard_b64encode(Path(path).read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}


def _extract_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    if not m:
        raise ValueError("Response did not contain a JSON object")
    return json.loads(m.group(1))


def _text_only(content: Any) -> str:
    """Flatten message content to text; images cannot be sent to this model."""
    if isinstance(content, str):
        return content
    parts, dropped = [], 0
    for block in content:
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        else:
            dropped += 1
    if dropped:
        parts.append(f"[{dropped} still frame(s) were NOT attached because the model reads text only. "
                     "Decide from the text evidence and list this in evidence_limitations.]")
    return "\n\n".join(parts)


class GroqTransport:
    """Minimal HTTP client for POST {base}/chat/completions with retries on rate limits and 5xx."""
    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(self, api_key: str, base_url: str, timeout: float = 300, max_retries: int = 5):
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout,
                                  headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        self._max_retries = max_retries

    def create(self, body: dict) -> dict:
        for attempt in range(self._max_retries + 1):
            try:
                r = self._http.post("/chat/completions", json=body)
            except httpx.TransportError as e:
                if attempt >= self._max_retries:
                    raise LLMError(f"Network error reaching Groq: {e}") from e
                time.sleep(min(2 ** attempt, 30))
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code in self.RETRY_STATUS and attempt < self._max_retries:
                try:
                    wait = float(r.headers.get("retry-after", "")) 
                except ValueError:
                    wait = 0.0
                time.sleep(min(wait or 2 ** attempt, 60))
                continue
            raise GroqAPIError(r.status_code, _error_text(r))
        raise LLMError("Groq request failed after retries")


def _error_text(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error", {}).get("message") or r.text)[:300]
    except ValueError:
        return r.text[:300]


class LLMClient:
    def __init__(self, client: Any | None = None):
        self._client = client
        self._owned = False
        self._key = None
        self._structured_supported = True

    @property
    def client(self):
        if self._client is not None and self._owned and self._key != settings.groq_api_key:
            self._client = None  # key changed in Setup
        if self._client is None:
            if not settings.groq_api_key:
                raise LLMError("The Groq API key is not set (Setup → AI model)")
            self._owned, self._key = True, settings.groq_api_key
            self._client = GroqTransport(settings.groq_api_key, settings.groq_base_url)
        return self._client

    def ask_json(self, *, system: str, content: list[dict], model_cls: type[T],
                 validate: Callable[[T], None] | None = None, max_repairs: int = 2) -> tuple[T, dict, dict]:
        """Ask the model for a JSON object matching `model_cls`.

        Returns (parsed_model, raw_json, usage). Validation errors (schema or
        business rules from `validate`) are fed back to the model for repair.
        """
        schema = strict_schema(model_cls)
        messages: list[dict] = [{"role": "user", "content": content}]
        usage_total = {"input_tokens": 0, "output_tokens": 0, "calls": 0}
        last_err: Exception | None = None

        structured = self._structured_supported  # may drop to False for this call only
        effort = settings.llm_effort
        max_tokens = settings.llm_max_tokens
        for attempt in range(max_repairs + 2):  # +1 spare for the switch to prompt-enforced JSON
            sys_prompt = system
            body: dict = {
                "model": settings.groq_model,
                "max_completion_tokens": max_tokens,
                "reasoning_effort": effort,
            }
            if structured:
                body["response_format"] = {"type": "json_schema",
                                           "json_schema": {"name": "decision", "schema": schema, "strict": True}}
            else:
                sys_prompt = system + "\n\nRespond with ONLY a JSON object matching this JSON schema:\n" + json.dumps(schema)
            body["messages"] = [{"role": "system", "content": sys_prompt}] + [
                {"role": m["role"], "content": _text_only(m["content"])} for m in messages]
            try:
                resp = self.client.create(body)
            except GroqAPIError as e:
                m = re.search(r"Limit (\d+), Requested (\d+)", e.message)
                if e.status == 413 and m and max_tokens > 1200:
                    # Free-tier tokens-per-minute cap: prompt + answer budget was too big. Shrink the answer budget.
                    over = int(m.group(2)) - int(m.group(1))
                    max_tokens = max(1000, max_tokens - over - 200)
                    effort = "low" if max_tokens < 3000 else effort
                    log.warning("Request %d tokens over the per-minute limit; retrying with a %d-token answer budget",
                                over, max_tokens)
                    continue
                if structured and e.status == 400 and any(
                        k in e.message for k in ("json_schema", "response_format", "schema")):
                    log.warning("Structured output rejected by API (%s); falling back to prompt-enforced JSON", e)
                    self._structured_supported = structured = False
                    continue
                if structured and e.status == 400 and "validate JSON" in e.message:
                    # The model's strict-schema output was malformed or cut off. Retry this call with the
                    # schema in the prompt and our own validation + repair loop instead of failing the run.
                    log.warning("Model returned JSON that failed strict validation; retrying with prompt-enforced JSON")
                    structured = False
                    continue
                raise LLMError(f"Model request rejected: {e}") from e

            usage_total["calls"] += 1
            usage = resp.get("usage") or {}
            usage_total["input_tokens"] += usage.get("prompt_tokens", 0) or 0
            usage_total["output_tokens"] += usage.get("completion_tokens", 0) or 0
            choice = (resp.get("choices") or [{}])[0]
            text = (choice.get("message") or {}).get("content") or ""
            if choice.get("finish_reason") == "content_filter":
                raise LLMError("The model declined to answer this request")
            if choice.get("finish_reason") == "length":
                # Reasoning used up the token budget before the answer: think less on the retry.
                log.warning("Model ran out of tokens before answering (%s output tokens); retrying with low reasoning effort",
                            usage.get("completion_tokens"))
                effort = "low"
            try:
                raw = _extract_json(text)
                parsed = model_cls.model_validate(raw)
                if validate:
                    validate(parsed)
                return parsed, raw, usage_total
            except (ValueError, ValidationError) as e:
                last_err = e
                log.warning("Model response failed validation (attempt %d): %s", attempt + 1, str(e)[:500])
                messages = messages + [
                    {"role": "assistant", "content": text or "{}"},
                    {"role": "user", "content": f"Your JSON failed validation: {str(e)[:1500]}\n"
                                                "Return a corrected JSON object that satisfies every rule."},
                ]
        raise LLMError(f"Model response invalid after {max_repairs + 1} repair attempts: {last_err}")
