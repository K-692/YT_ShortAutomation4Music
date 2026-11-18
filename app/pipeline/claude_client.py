"""Thin wrapper around the Anthropic Messages API for validated JSON decisions."""
from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, TypeVar

import anthropic
from pydantic import BaseModel, ValidationError

from ..config import settings
from .schemas import strict_schema

log = logging.getLogger("claude")
T = TypeVar("T", bound=BaseModel)


class ClaudeError(RuntimeError):
    pass


def image_block(path: Path) -> dict:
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


class ClaudeClient:
    def __init__(self, client: Any | None = None):
        self._client = client
        self._owned = False
        self._key = None
        self._structured_supported = True

    @property
    def client(self):
        if self._client is not None and self._owned and self._key != settings.anthropic_api_key:
            self._client = None  # key changed in Setup
        if self._client is None:
            self._owned, self._key = True, settings.anthropic_api_key
            if not settings.anthropic_api_key:
                raise ClaudeError("ANTHROPIC_API_KEY is not configured in .env")
            self._client = anthropic.Anthropic(api_key=settings.anthropic_api_key, base_url=settings.anthropic_base_url,
                                               max_retries=5, timeout=300)
        return self._client

    def ask_json(self, *, system: str, content: list[dict], model_cls: type[T],
                 validate: Callable[[T], None] | None = None, max_repairs: int = 2) -> tuple[T, dict, dict]:
        """Ask Claude for a JSON object matching `model_cls`.

        Returns (parsed_model, raw_json, usage). Validation errors (schema or
        business rules from `validate`) are fed back to Claude for repair.
        """
        schema = strict_schema(model_cls)
        messages: list[dict] = [{"role": "user", "content": content}]
        usage_total = {"input_tokens": 0, "output_tokens": 0, "calls": 0}
        last_err: Exception | None = None

        for attempt in range(max_repairs + 1):
            output_config: dict = {"effort": settings.claude_effort}
            sys_prompt = system
            if self._structured_supported:
                output_config["format"] = {"type": "json_schema", "schema": schema}
            else:
                sys_prompt = system + "\n\nRespond with ONLY a JSON object matching this JSON schema:\n" + json.dumps(schema)
            try:
                resp = self.client.messages.create(
                    model=settings.claude_model,
                    max_tokens=settings.claude_max_tokens,
                    system=sys_prompt,
                    messages=messages,
                    output_config=output_config,
                )
            except anthropic.BadRequestError as e:
                if self._structured_supported and ("format" in str(e) or "schema" in str(e)):
                    log.warning("Structured output rejected by API (%s); falling back to prompt-enforced JSON", e)
                    self._structured_supported = False
                    continue
                raise ClaudeError(f"Claude request rejected: {e}") from e
            except anthropic.APIError as e:
                raise ClaudeError(f"Claude API error: {e}") from e

            usage_total["calls"] += 1
            if getattr(resp, "usage", None):
                usage_total["input_tokens"] += getattr(resp.usage, "input_tokens", 0) or 0
                usage_total["output_tokens"] += getattr(resp.usage, "output_tokens", 0) or 0
            text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
            if getattr(resp, "stop_reason", None) == "refusal":
                raise ClaudeError("Claude declined to answer this request")
            try:
                raw = _extract_json(text)
                parsed = model_cls.model_validate(raw)
                if validate:
                    validate(parsed)
                return parsed, raw, usage_total
            except (ValueError, ValidationError) as e:
                last_err = e
                log.warning("Claude response failed validation (attempt %d): %s", attempt + 1, str(e)[:500])
                messages = messages + [
                    {"role": "assistant", "content": text or "{}"},
                    {"role": "user", "content": f"Your JSON failed validation: {str(e)[:1500]}\n"
                                                "Return a corrected JSON object that satisfies every rule."},
                ]
        raise ClaudeError(f"Claude response invalid after {max_repairs + 1} attempts: {last_err}")
