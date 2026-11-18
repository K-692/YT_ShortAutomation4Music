"""Structured-output contracts for every Claude decision.

Each Claude call is constrained with a JSON schema (structured outputs) and the
reply is validated again with Pydantic plus business rules before the
pipeline is allowed to act on it.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator


class RankedCandidate(BaseModel):
    video_id: str
    rank: int
    score: float = Field(description="0-100 suitability score")
    reasoning: str


class SourceSelection(BaseModel):
    ranking: list[RankedCandidate]
    selected_video_id: str
    selection_score: float
    explanation: str
    evidence_used: list[str]
    caveats: list[str]

    @field_validator("selection_score")
    @classmethod
    def _score(cls, v: float) -> float:
        if not 0 <= v <= 100:
            raise ValueError("selection_score must be between 0 and 100")
        return v


class NextCandidate(BaseModel):
    selected_video_id: str
    explanation: str


class AlternativeSection(BaseModel):
    start_seconds: float
    end_seconds: float
    why_not_chosen: str


class ClipSelection(BaseModel):
    start_seconds: float
    end_seconds: float
    section_label: str = Field(description="e.g. 'first chorus', 'drop', 'hook'")
    reasoning: str
    why_better_than_alternatives: str
    alternatives_considered: list[AlternativeSection]
    confidence: float
    evidence_limitations: list[str]


class MetadataResult(BaseModel):
    title_options: list[str]
    recommended_title: str
    description: str
    hashtags: list[str]
    instagram_caption: str
    strategy_explanation: str

    @field_validator("hashtags")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        cleaned = []
        for t in v:
            t = t.strip().replace(" ", "")
            if not t:
                continue
            if not t.startswith("#"):
                t = "#" + t
            if t.lower() not in {c.lower() for c in cleaned}:
                cleaned.append(t)
        if not cleaned:
            raise ValueError("at least one hashtag required")
        return cleaned[:15]


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Convert a Pydantic model to a structured-outputs-compatible JSON schema.

    Inlines $defs, requires all properties, forbids extra properties and
    drops keywords the structured-output grammar does not support.
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})
    unsupported = {"title", "default", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                   "minLength", "maxLength", "minItems", "maxItems", "pattern", "format"}

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            out = {k: walk(v) for k, v in node.items() if k not in unsupported}
            if out.get("type") == "object":
                out["additionalProperties"] = False
                out["required"] = list(out.get("properties", {}).keys())
            return out
        if isinstance(node, list):
            return [walk(x) for x in node]
        return node

    return walk(schema)
