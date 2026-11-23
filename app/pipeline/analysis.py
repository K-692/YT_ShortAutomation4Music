"""Local media analysis that produces *evidence* for the model's clip decision.

Nothing here chooses the clip. It measures loudness (RMS), onset activity,
beats/tempo, spectral brightness, structural transitions and repetition
(chorus-likeness), parses real captions, and extracts representative frames.
"""
from __future__ import annotations

import html
import logging
import re
import subprocess
from pathlib import Path

import numpy as np

log = logging.getLogger("analysis")
SR = 22050
HOP = 512


def run_ffmpeg(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.strip()[-1500:]}")
    return proc


def ffprobe(path: Path) -> dict:
    import json
    proc = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()[-500:]}")
    return json.loads(proc.stdout)


def extract_audio(video: Path, out_wav: Path) -> Path:
    run_ffmpeg(["-i", str(video), "-vn", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(out_wav)])
    return out_wav


def _norm(x: np.ndarray) -> np.ndarray:
    lo, hi = float(np.min(x)), float(np.max(x))
    return np.zeros_like(x) if hi - lo < 1e-9 else (x - lo) / (hi - lo)


def analyze_audio(wav: Path, bin_seconds: float = 5.0) -> dict:
    import librosa

    y, sr = librosa.load(str(wav), sr=SR, mono=True)
    duration = len(y) / sr
    if duration < 5:
        raise RuntimeError("Audio too short for analysis")

    rms = librosa.feature.rms(y=y, hop_length=HOP)[0]
    rms_db = librosa.amplitude_to_db(rms, ref=np.max(rms) if np.max(rms) > 0 else 1.0)
    onset_env = librosa.onset.onset_strength(y=y, sr=sr, hop_length=HOP)
    onsets = librosa.onset.onset_detect(onset_envelope=onset_env, sr=sr, hop_length=HOP, units="time")
    tempo, beats = librosa.beat.beat_track(onset_envelope=onset_env, sr=sr, hop_length=HOP, units="time")
    tempo = float(np.atleast_1d(tempo)[0])
    centroid = librosa.feature.spectral_centroid(y=y, sr=sr, hop_length=HOP)[0]
    times = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=HOP)

    # Structure: beat-synchronous chroma + MFCC, novelty curve and repetition.
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=HOP)
    mfcc = librosa.feature.mfcc(y=y, sr=sr, hop_length=HOP, n_mfcc=13)
    feats = np.vstack([librosa.util.normalize(chroma, axis=0), librosa.util.normalize(mfcc, axis=1)])
    n_bins = max(2, int(np.ceil(duration / bin_seconds)))
    frames_per_bin = max(1, int(round(bin_seconds * sr / HOP)))

    bin_feats = []
    bins = []
    for b in range(n_bins):
        s, e = b * frames_per_bin, min(len(rms), (b + 1) * frames_per_bin)
        if s >= e:
            break
        t0, t1 = b * bin_seconds, min(duration, (b + 1) * bin_seconds)
        bin_onsets = int(np.sum((onsets >= t0) & (onsets < t1)))
        bin_beats = int(np.sum((beats >= t0) & (beats < t1)))
        bins.append({
            "start": round(t0, 2), "end": round(t1, 2),
            "rms_db_mean": round(float(np.mean(rms_db[s:e])), 2),
            "rms_db_peak": round(float(np.max(rms_db[s:e])), 2),
            "onset_strength_mean": round(float(np.mean(onset_env[s:e])), 3),
            "onsets_per_sec": round(bin_onsets / max(t1 - t0, 1e-6), 2),
            "beats": bin_beats,
            "spectral_centroid_hz": int(np.mean(centroid[s:e])),
        })
        bin_feats.append(np.mean(feats[:, s:e], axis=1))

    F = np.array(bin_feats)
    Fn = F / (np.linalg.norm(F, axis=1, keepdims=True) + 1e-9)
    sim = Fn @ Fn.T
    novelty = np.zeros(len(bins))
    for i in range(1, len(bins)):
        novelty[i] = 1 - float(sim[i, i - 1])
    novelty = _norm(novelty)
    energy = _norm(np.array([b["rms_db_mean"] for b in bins]))
    onset_n = _norm(np.array([b["onset_strength_mean"] for b in bins]))
    for i, b in enumerate(bins):
        others = [sim[i, j] for j in range(len(bins)) if abs(i - j) > 2]
        b["repetition_score"] = round(float(np.mean(sorted(others)[-2:])) if others else 0.0, 3)
        b["transition_novelty"] = round(float(novelty[i]), 3)
        b["relative_energy"] = round(float(energy[i]), 3)
        b["relative_onset_activity"] = round(float(onset_n[i]), 3)

    transitions = [{"time": bins[i]["start"], "novelty": bins[i]["transition_novelty"]}
                   for i in range(1, len(bins)) if novelty[i] >= 0.55]

    # Heuristic windows are *hints only*; the model makes the decision.
    hints = []
    for length in (20, 30, 40):
        nb = max(1, int(length / bin_seconds))
        best = None
        for i in range(0, len(bins) - nb + 1):
            seg = slice(i, i + nb)
            score = 0.5 * float(np.mean(energy[seg])) + 0.3 * float(np.mean(onset_n[seg])) + \
                0.2 * float(np.mean([bins[k]["repetition_score"] for k in range(i, i + nb)]))
            if best is None or score > best[0]:
                best = (score, bins[i]["start"], bins[i + nb - 1]["end"])
        if best:
            hints.append({"length": length, "start": best[1], "end": best[2], "heuristic_score": round(best[0], 3)})

    return {
        "duration": round(duration, 2),
        "tempo_bpm": round(tempo, 1),
        "beat_count": int(len(beats)),
        "beat_times_sample": [round(float(t), 2) for t in beats[:400]],
        "onset_count": int(len(onsets)),
        "bin_seconds": bin_seconds,
        "bins": bins,
        "transitions": transitions,
        "heuristic_window_hints": hints,
        "loudest_bin": max(bins, key=lambda b: b["rms_db_mean"])["start"],
        "method": "librosa RMS, onset strength, beat_track, spectral centroid, chroma/MFCC self-similarity",
        "_series": {"times": times, "rms": rms},
    }


def parse_vtt(path: Path) -> list[dict]:
    """Parse WebVTT, collapsing YouTube's rolling auto-caption duplicates."""
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    cues = []
    ts = re.compile(r"(\d+:)?(\d{2}):(\d{2})\.(\d{3})\s+-->\s+(\d+:)?(\d{2}):(\d{2})\.(\d{3})")

    def secs(h, m, s, ms):
        return (int(h[:-1]) if h else 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

    for block in re.split(r"\n\s*\n", text):
        lines = [l for l in block.strip().splitlines() if l.strip()]
        for i, line in enumerate(lines):
            m = ts.search(line)
            if m:
                g = m.groups()
                start, end = secs(*g[0:4]), secs(*g[4:8])
                body = " ".join(lines[i + 1:])
                body = re.sub(r"<[^>]+>", "", body)
                body = html.unescape(body).replace("​", "").strip()
                if body:
                    cues.append({"start": round(start, 2), "end": round(end, 2), "text": body})
                break
    # Deduplicate rolling captions: drop cues whose text repeats the previous one.
    out: list[dict] = []
    for c in cues:
        if out and (c["text"] == out[-1]["text"] or out[-1]["text"].endswith(c["text"])):
            out[-1]["end"] = max(out[-1]["end"], c["end"])
            continue
        if out and c["text"].startswith(out[-1]["text"]):
            c = {**c, "text": c["text"][len(out[-1]["text"]):].strip() or c["text"]}
        if c["end"] - c["start"] < 0.05:
            continue
        out.append(c)
    for i in range(len(out) - 1):  # prevent overlapping display
        if out[i]["end"] > out[i + 1]["start"]:
            out[i]["end"] = out[i + 1]["start"]
    return [c for c in out if c["end"] > c["start"]]


def pick_captions(captions: list[dict]) -> tuple[list[dict], dict | None]:
    """Prefer uploaded captions over auto-generated; English first."""
    if not captions:
        return [], None
    ranked = sorted(captions, key=lambda c: (c["kind"] != "uploaded", not c["lang"].startswith("en")))
    for c in ranked:
        try:
            cues = parse_vtt(Path(c["path"]))
        except Exception as e:
            log.warning("Caption parse failed for %s: %s", c["path"], e)
            continue
        if cues:
            return cues, c
    return [], None


def extract_frames(video: Path, times: list[float], out_dir: Path, width: int = 512) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for t in times:
        p = out_dir / f"frame_{int(t * 1000):08d}.jpg"
        try:
            run_ffmpeg(["-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", "-vf", f"scale={width}:-2",
                        "-q:v", "4", str(p)], timeout=60)
            if p.exists():
                frames.append({"time": round(t, 2), "path": str(p)})
        except Exception as e:
            log.warning("Frame extraction failed at %.1fs: %s", t, e)
    return frames


def frame_times(duration: float, n: int, transitions: list[dict]) -> list[float]:
    base = list(np.linspace(duration * 0.05, duration * 0.95, max(2, n - min(3, len(transitions)))))
    extra = [t["time"] + 1.0 for t in sorted(transitions, key=lambda t: -t["novelty"])[:3]]
    times = sorted({round(float(t), 1) for t in base + extra if 0 < t < duration})
    return times[:n]
