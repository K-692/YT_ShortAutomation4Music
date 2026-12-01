"""The model decision prompts + business-rule validation.

The model makes the decisions; Python only supplies evidence and enforces hard
constraints (IDs must exist, timestamps 15–40 s inside the track, etc.).
"""
from __future__ import annotations

import json
from typing import Any

from ..config import settings
from ..segments import overlaps_used
from .llm_client import LLMClient, image_block
from .schemas import ClipSelection, MetadataResult, NextCandidate, SourceSelection

NO_FABRICATION = (
    "Use ONLY the evidence provided. Never invent analytics, trends, lyrics, view counts or performance predictions. "
    "If evidence is missing (for example analytics unavailable), say so explicitly in your reasoning/caveats instead of guessing."
)


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


# --------------------------------------------------------------------- source
def SOURCE_SYSTEM() -> str:
    return f"""You are the music programming director for the YouTube channel {settings.channel_url} (artist: {settings.effective_artist}).
Your job: choose which ONE of the channel's own long-form music videos should be cut into the next YouTube Short.
Consider: historical performance on this channel (analytics), audience engagement, how well the track suits a
15–40 second vertical music clip, recency/variety, and any genuine overlap with current music trends provided.
Candidates are listed newest first. Recent long videos (is_recent=true) take priority: only choose an older video when
no recent one is a good fit or none is offered. Each candidate shows how many Shorts were already made from it
(shorts_made) and how many seconds are still unused (free_seconds); prefer videos with fewer Shorts so the
catalogue is used evenly.
Rank every candidate you were given (rank 1 = best). Scores are 0–100. Your selected_video_id must be rank 1.
{NO_FABRICATION}"""


def select_source(llm: LLMClient, evidence: dict) -> tuple[SourceSelection, dict, dict]:
    ids = {c["video_id"] for c in evidence["candidates"]}

    def validate(r: SourceSelection) -> None:
        if r.selected_video_id not in ids:
            raise ValueError(f"selected_video_id {r.selected_video_id!r} is not one of the candidate IDs")
        unknown = [x.video_id for x in r.ranking if x.video_id not in ids]
        if unknown:
            raise ValueError(f"ranking contains unknown video IDs: {unknown}")
        ranked_ids = [x.video_id for x in r.ranking]
        if len(set(ranked_ids)) != len(ranked_ids):
            raise ValueError("ranking contains duplicate video IDs")
        if len(ranked_ids) < min(len(ids), 3):
            raise ValueError("rank at least the top 3 candidates (or all if fewer)")
        top = min(r.ranking, key=lambda x: x.rank)
        if top.video_id != r.selected_video_id:
            raise ValueError("selected_video_id must be the rank-1 candidate")
        if any(not 0 <= x.score <= 100 for x in r.ranking):
            raise ValueError("scores must be within 0-100")

    content = [{"type": "text", "text": "Evidence (JSON):\n" + _j(evidence) +
                "\n\nRank the candidates and select the best source video for today's Short."}]
    return llm.ask_json(system=SOURCE_SYSTEM(), content=content, model_cls=SourceSelection, validate=validate)


def select_next_source(llm: LLMClient, evidence: dict, previous: dict, failures: list[dict]) -> tuple[NextCandidate, dict, dict]:
    failed = {f["video_id"] for f in failures}
    remaining = [c for c in evidence["candidates"] if c["video_id"] not in failed]
    ids = {c["video_id"] for c in remaining}

    def validate(r: NextCandidate) -> None:
        if r.selected_video_id in failed:
            raise ValueError("that candidate already failed to download; choose another")
        if r.selected_video_id not in ids:
            raise ValueError("selected_video_id must be one of the remaining candidates")

    content = [{"type": "text", "text":
                "Your earlier ranking (JSON):\n" + _j(previous.get("ranking")) +
                "\n\nThese selections could not be downloaded:\n" + _j(failures) +
                "\n\nRemaining eligible candidate IDs: " + _j(sorted(ids)) +
                "\n\nSelect the next-best remaining candidate and explain briefly."}]
    return llm.ask_json(system=SOURCE_SYSTEM(), content=content, model_cls=NextCandidate, validate=validate)


# ----------------------------------------------------------------------- clip
def CLIP_SYSTEM() -> str:
    return f"""You are an expert music editor choosing the single best section of a song for a YouTube Short.
IMPORTANT LIMITATION: you cannot hear the audio or watch the full video. You are given timestamped numeric
audio-analysis results (loudness, onset activity, beats, structural transitions, repetition/chorus-likeness),
captions/lyrics only if they genuinely exist, the video description, chapters, and a few still frames with their
timestamps. Reason from this evidence and state the limitations honestly.
Choose start_seconds and end_seconds so the clip is between {settings.clip_min_seconds} and {settings.clip_max_seconds}
seconds long, lies inside the track, ideally starts on a transition or phrase boundary near a beat and captures the
hook/chorus/drop: pick the single most specific, most striking moment, not a generic stretch. The evidence lists
already_used_segments (parts of this video that already became Shorts) and free_ranges (the only parts still
available). The clip MUST lie entirely inside one free range and MUST NOT overlap any used segment. Explain why this section beats the alternatives you considered (list 2–4 alternatives).
Python's heuristic window hints are NOT decisions — you may ignore them. {NO_FABRICATION}"""


_BIN_FIELDS = ("start", "rms_db_mean", "onset_strength_mean", "onsets_per_sec", "beats", "spectral_centroid_hz")


def _compact_for_prompt(evidence: dict) -> dict:
    """Shrink the clip evidence sent to the model (free-tier token limits).

    Bins become rows with a legend, the raw beat list and per-sample series are dropped,
    and long text is cut. The stored decision record keeps the full evidence.
    """
    audio = dict(evidence["audio"])
    bins = audio.pop("bins", [])
    audio.pop("beat_times_sample", None)
    audio.pop("_series", None)
    audio["bin_legend"] = list(_BIN_FIELDS) + ["transition_novelty", "repetition_score"]
    audio["bin_rows"] = [[b.get(k) for k in _BIN_FIELDS] + [b.get("transition_novelty"), b.get("repetition_score")]
                         for b in bins]
    cues = evidence["captions"]["cues"][:60]
    track = dict(evidence["track"])
    track["description"] = (track.get("description") or "")[:500]
    return {**evidence, "track": track, "audio": audio, "captions": {**evidence["captions"], "cues": cues}}


def select_clip(llm: LLMClient, evidence: dict, frames: list[dict]) -> tuple[ClipSelection, dict, dict]:
    duration = float(evidence["audio"]["duration"])
    evidence = _compact_for_prompt(evidence)
    lo, hi = settings.clip_min_seconds, settings.clip_max_seconds
    used = [(s["start"], s["end"]) for s in evidence.get("already_used_segments", [])]

    def validate(r: ClipSelection) -> None:
        length = r.end_seconds - r.start_seconds
        if overlaps_used(r.start_seconds, r.end_seconds, used):
            raise ValueError("the clip overlaps a segment that was already used for a Short; choose a part of the "
                             f"video inside free_ranges: {evidence.get('free_ranges')}")
        if r.start_seconds < 0:
            raise ValueError("start_seconds must be >= 0")
        if r.end_seconds > duration + 0.01:
            raise ValueError(f"end_seconds {r.end_seconds} exceeds track duration {duration}")
        if not lo <= length <= hi:
            raise ValueError(f"clip length {length:.2f}s must be between {lo} and {hi} seconds")
        if not 0 <= r.confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")

    content: list[dict] = [{"type": "text", "text": "Evidence (JSON):\n" + _j(evidence)}]
    for f in frames:
        content.append({"type": "text", "text": f"Still frame at {f['time']:.1f}s:"})
        content.append(image_block(f["path"]))
    content.append({"type": "text", "text": f"Choose the best {lo}–{hi} second section. Track duration: {duration:.2f}s."})
    return llm.ask_json(system=CLIP_SYSTEM(), content=content, model_cls=ClipSelection, validate=validate)


# ------------------------------------------------------------------- metadata
def META_SYSTEM() -> str:
    return f"""You are a YouTube Shorts copywriter for the music channel {settings.channel_url} (artist: {settings.effective_artist}).
Write polished, professional metadata for one Short cut from a full track.

TITLES — give 3 to 5 distinct options and set recommended_title to exactly one of them.
- 40–70 characters, never more than 70. Lead with the strongest hook, then the track name and artist.
- Natural sentence case or Title Case. Never ALL CAPS, no clickbait, no "#Shorts" in the title, at most one emoji.
- Describe what the viewer gets (a drop, a hook, a mood) without promising views or fame.

DESCRIPTION — plain text, 3 short blocks separated by blank lines, 250–600 characters in total:
1. One engaging hook sentence about the moment in the clip.
2. Credit line: "Track: <track name> | Artist: <artist>" plus one sentence on the style or mood.
3. A short call to action (listen to the full track, subscribe).
Do NOT include URLs or hashtags in the description; the app adds the full-track link and hashtags itself.

HASHTAGS — 5 to 8 total, each '#' followed by plain words only (letters, no numbers, IDs or codes), no spaces, no duplicates. #Shorts first, then the artist, the track,
and 3–5 accurate genre or mood tags drawn from the supplied evidence. No spammy tags (#viral, #fyp, #trending).

Also give a short strategy_explanation. Only reference trends that appear in the supplied evidence.
Do not promise or predict performance. Do not invent lyrics; only quote caption text that is supplied.
{NO_FABRICATION}"""


def generate_metadata(llm: LLMClient, evidence: dict) -> tuple[MetadataResult, dict, dict]:
    def validate(r: MetadataResult) -> None:
        if not 3 <= len(r.title_options) <= 5:
            raise ValueError("provide 3 to 5 title_options")
        if any(len(t) > 70 or not t.strip() for t in r.title_options):
            raise ValueError("every title must be 1-70 characters")
        if len(r.recommended_title) > 5 and r.recommended_title.isupper():
            raise ValueError("do not write the title in ALL CAPS")
        if r.recommended_title not in r.title_options:
            raise ValueError("recommended_title must exactly match one of title_options")
        if not r.description.strip() or len(r.description) > 5000:
            raise ValueError("description must be 1-5000 characters")
        if "<" in r.recommended_title or ">" in r.recommended_title:
            raise ValueError("titles may not contain < or > characters (YouTube rejects them)")
        if not 3 <= len(r.hashtags) <= 9:
            raise ValueError("provide 5 to 8 hashtags (#Shorts is added automatically if missing)")
        if "http" in r.description or "#" in r.description:
            raise ValueError("the description must not contain URLs or hashtags")

    content = [{"type": "text", "text": "Evidence (JSON):\n" + _j(evidence) + "\n\nGenerate the Short's metadata."}]
    return llm.ask_json(system=META_SYSTEM(), content=content, model_cls=MetadataResult, validate=validate)
