"""FFmpeg rendering of a 1080x1920 YouTube Short, plus ffprobe validation.

The Short is the original video, centre-cropped to 9:16 and scaled to 1080x1920.
No text, visualizer or overlays are added. Audio gets a short fade in/out so the
cut doesn't click.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from ..config import settings
from .analysis import ffprobe

log = logging.getLogger("render")
W, H, FPS = 1080, 1920, 30


def build_filtergraph(*, duration: float) -> str:
    """Centre-crop to 9:16 (largest window that fits), then scale to 1080x1920."""
    return ";\n".join([
        "[0:v]setpts=PTS-STARTPTS,fps=30,"
        "crop=w='min(iw,ih*9/16)':h='min(ih,iw*16/9)':x='(iw-ow)/2':y='(ih-oh)/2',"
        f"scale={W}:{H}:flags=lanczos,setsar=1,format=yuv420p[vout]",
        "[0:a]asetpts=PTS-STARTPTS,aresample=48000,"
        f"afade=t=in:st=0:d=0.25,afade=t=out:st={max(0.0, duration - 0.6):.3f}:d=0.6[aout]",
    ])


def render_short(*, source: Path, start: float, end: float, out_path: Path, work_dir: Path,
                 cancel_check=None) -> dict:
    duration = round(end - start, 3)
    probe = ffprobe(source)
    vstream = next((s for s in probe["streams"] if s.get("codec_type") == "video"), None)
    astream = next((s for s in probe["streams"] if s.get("codec_type") == "audio"), None)
    if not vstream:
        raise RuntimeError("Source has no video stream")
    if not astream:
        raise RuntimeError("Source has no audio stream; a music Short requires audio")

    work_dir.mkdir(parents=True, exist_ok=True)
    graph = build_filtergraph(duration=duration)
    graph_file = work_dir / "filtergraph.txt"
    graph_file.write_text(graph, encoding="utf-8")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".partial.mp4")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(source),
           "-filter_complex_script", str(graph_file),
           "-map", "[vout]", "-map", "[aout]",
           "-c:v", "libx264", "-preset", settings.render_preset, "-crf", "18", "-profile:v", "high", "-pix_fmt", "yuv420p",
           "-r", str(FPS), "-g", str(FPS * 2),
           "-c:a", "aac", "-b:a", f"{settings.audio_bitrate_kbps}k", "-ar", "48000", "-ac", "2",
           "-t", f"{duration:.3f}", "-movflags", "+faststart", str(tmp_out)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        while True:
            try:
                _, stderr = proc.communicate(timeout=2)
                break
            except subprocess.TimeoutExpired:
                if cancel_check and cancel_check():
                    proc.terminate()
                    proc.wait(10)
                    raise RuntimeError("Rendering cancelled (shutdown)")
    finally:
        if proc.poll() is None:
            proc.kill()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg render failed: {stderr.strip()[-2000:]}")
    tmp_out.replace(out_path)

    poster = out_path.with_suffix(".jpg")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "1.0", "-i", str(out_path),
                    "-frames:v", "1", "-q:v", "3", str(poster)], capture_output=True, timeout=60)
    return {"filtergraph": graph, "source_resolution": f"{vstream['width']}x{vstream['height']}",
            "poster": str(poster) if poster.exists() else None}


def validate_output(path: Path, expected_duration: float) -> dict:
    probe = ffprobe(path)
    v = next((s for s in probe["streams"] if s.get("codec_type") == "video"), {})
    a = next((s for s in probe["streams"] if s.get("codec_type") == "audio"), {})
    dur = float(probe.get("format", {}).get("duration", 0))
    vdur = float(v.get("duration", dur) or dur)
    adur = float(a.get("duration", dur) or dur)
    checks = {
        "resolution_1080x1920": v.get("width") == W and v.get("height") == H,
        "codec_h264": v.get("codec_name") == "h264",
        "codec_aac": a.get("codec_name") == "aac",
        "container_mp4": "mp4" in probe.get("format", {}).get("format_name", ""),
        "duration_15_40s": settings.clip_min_seconds - 0.25 <= dur <= settings.clip_max_seconds + 0.25,
        "duration_matches_decision": abs(dur - expected_duration) <= 0.35,
        "audio_video_in_sync": abs(vdur - adur) <= 0.25,
        "pixel_format_yuv420p": v.get("pix_fmt") == "yuv420p",
    }
    return {
        "valid": all(checks.values()),
        "checks": checks,
        "width": v.get("width"), "height": v.get("height"),
        "duration": round(dur, 3), "video_duration": round(vdur, 3), "audio_duration": round(adur, 3),
        "video_codec": v.get("codec_name"), "audio_codec": a.get("codec_name"),
        "fps": v.get("r_frame_rate"), "size_bytes": int(probe.get("format", {}).get("size", 0)),
        "bit_rate": int(probe.get("format", {}).get("bit_rate", 0) or 0),
    }
