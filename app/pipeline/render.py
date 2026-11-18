"""FFmpeg rendering of a 1080x1920 music Short, plus ffprobe validation.

Layout (top → bottom): track title + artist, the source video fitted without
cropping over a blurred fill of itself (no black bars), lyrics/captions,
animated audio visualizer, brand handle and a thin progress bar.
"""
from __future__ import annotations

import logging
import subprocess
import textwrap
from pathlib import Path

from ..config import settings
from .analysis import ffprobe

log = logging.getLogger("render")
W, H, FPS = 1080, 1920, 30


def _ff_color(hex_color: str) -> str:
    return "0x" + hex_color.lstrip("#")[:6].upper()


def _ass_color(hex_color: str, alpha: str = "00") -> str:
    h = hex_color.lstrip("#")[:6]
    return f"&H{alpha}{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def _fq(path: str | Path) -> str:
    """Quote a path for use inside an FFmpeg filtergraph option value."""
    return "'" + str(path).replace("\\", "\\\\").replace("'", r"'\''").replace(":", r"\:") + "'"


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def build_ass(cues: list[dict], clip_start: float, clip_end: float, out: Path) -> int:
    """Write an ASS lyrics file for cues overlapping the clip; returns cue count."""
    primary = _ass_color(settings.brand_primary)
    accent = _ass_color(settings.brand_accent)
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Lyric,{settings.lyrics_font_name},62,{primary},{accent},&H00101010,&H96000000,-1,0,0,0,100,100,0,0,1,4,2,2,80,80,560,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    n = 0
    for c in cues:
        if c["end"] <= clip_start or c["start"] >= clip_end:
            continue
        s, e = max(c["start"], clip_start) - clip_start, min(c["end"], clip_end) - clip_start
        if e - s < 0.2:
            continue
        txt = c["text"].replace("{", "(").replace("}", ")").replace("\n", " ")
        txt = "\\N".join(textwrap.wrap(txt, 28)[:3])
        lines.append(f"Dialogue: 0,{_ass_time(s)},{_ass_time(e)},Lyric,,0,0,0,,{{\\fad(150,150)}}{txt}")
        n += 1
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return n


def strip_unrenderable(text: str) -> str:
    """Remove emoji/pictographs that standard fonts cannot draw in drawtext."""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp > 0xFFFF or 0x2600 <= cp <= 0x27BF or 0xFE00 <= cp <= 0xFE0F or 0x2B00 <= cp <= 0x2BFF or cp == 0x200D:
            continue
        out.append(ch)
    return " ".join("".join(out).split())


def _wrap_title(title: str, width: int = 22, max_lines: int = 2) -> str:
    title = strip_unrenderable(title)
    lines = textwrap.wrap(title, width) or [title]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: width - 1].rstrip() + "…"
    return "\n".join(lines)


def build_filtergraph(*, duration: float, src_w: int, src_h: int, title_file: Path, artist_file: Path,
                      handle_file: Path, ass_file: Path | None, has_audio: bool = True) -> str:
    D = f"{duration:.3f}"
    accent, secondary, primary = _ff_color(settings.brand_accent), _ff_color(settings.brand_secondary), _ff_color(settings.brand_primary)
    bold, regular = _fq(settings.font_bold), _fq(settings.font_regular)
    vertical = src_h > src_w
    fg_box = (W, H) if vertical else (1000, 1000)
    fg_y = "(H-h)/2" if vertical else "(H-h)/2-110"

    parts = [
        "[0:v]setpts=PTS-STARTPTS,fps=30,split=2[vbg][vfg]",
        f"[vbg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},gblur=sigma=38,"
        "eq=brightness=-0.16:saturation=1.15[bg]",
        f"[vfg]scale=w={fg_box[0]}:h={fg_box[1]}:force_original_aspect_ratio=decrease,setsar=1[fg]",
        f"[bg][fg]overlay=x=(W-w)/2:y={fg_y}[base]",
        f"[base]drawbox=x=0:y=0:w={W}:h=430:color=black@0.35:t=fill,"
        f"drawbox=x=0:y=1440:w={W}:h=480:color=black@0.30:t=fill[shade]",
    ]
    if has_audio:
        parts.append("[0:a]asetpts=PTS-STARTPTS,aresample=48000,asplit=2[aviz][aout0]")
        if settings.visualizer_style == "bars":
            viz = (f"[aviz]showfreqs=s=1000x230:mode=bar:ascale=sqrt:fscale=log:win_size=2048:"
                   f"colors={accent}|{secondary},format=yuva420p[viz]")
        else:
            viz = (f"[aviz]showwaves=s=1000x230:mode=cline:rate={FPS}:draw=full:scale=sqrt:"
                   f"colors={accent}|{secondary},format=yuva420p[viz]")
        parts.append(viz)
        parts.append("[shade][viz]overlay=x=(W-w)/2:y=1480:format=auto[withviz]")
        parts.append(f"[aout0]afade=t=in:st=0:d=0.35,afade=t=out:st={max(0.0, duration - 0.8):.3f}:d=0.8[aout]")
        cur = "withviz"
    else:
        cur = "shade"
    text = (
        f"[{cur}]drawtext=fontfile={bold}:textfile={_fq(title_file)}:fontsize=66:fontcolor={primary}:"
        "line_spacing=10:x=(w-text_w)/2:y=150:shadowcolor=black@0.6:shadowx=3:shadowy=3,"
        f"drawtext=fontfile={regular}:textfile={_fq(artist_file)}:fontsize=42:fontcolor={secondary}:"
        "x=(w-text_w)/2:y=330,"
        f"drawtext=fontfile={bold}:textfile={_fq(handle_file)}:fontsize=40:fontcolor={primary}@0.9:"
        "x=(w-text_w)/2:y=1790"
    )
    if ass_file is not None:
        text += f",subtitles=filename={_fq(ass_file)}"
    text += f",fade=t=in:st=0:d=0.35,fade=t=out:st={max(0.0, duration - 0.6):.3f}:d=0.6[txt]"
    parts.append(text)
    parts.append(f"color=c={accent}:s={W}x10:r={FPS}[bar]")
    parts.append(f"[txt][bar]overlay=x='-{W}+{W}*t/{D}':y={H - 10}:shortest=1,format=yuv420p[vout]")
    return ";\n".join(parts)


def render_short(*, source: Path, start: float, end: float, title: str, artist: str, cues: list[dict],
                 out_path: Path, work_dir: Path, cancel_check=None) -> dict:
    duration = round(end - start, 3)
    probe = ffprobe(source)
    vstream = next((s for s in probe["streams"] if s.get("codec_type") == "video"), None)
    astream = next((s for s in probe["streams"] if s.get("codec_type") == "audio"), None)
    if not vstream:
        raise RuntimeError("Source has no video stream")
    if not astream:
        raise RuntimeError("Source has no audio stream; a music Short requires audio")

    work_dir.mkdir(parents=True, exist_ok=True)
    title_file, artist_file, handle_file = work_dir / "title.txt", work_dir / "artist.txt", work_dir / "handle.txt"
    title_file.write_text(_wrap_title(title), encoding="utf-8")
    artist_file.write_text(strip_unrenderable(artist), encoding="utf-8")
    handle_file.write_text(strip_unrenderable(settings.effective_handle), encoding="utf-8")
    ass_file = work_dir / "lyrics.ass"
    lyric_count = build_ass(cues, start, end, ass_file) if cues else 0
    graph = build_filtergraph(duration=duration, src_w=int(vstream["width"]), src_h=int(vstream["height"]),
                              title_file=title_file, artist_file=artist_file, handle_file=handle_file,
                              ass_file=ass_file if lyric_count else None)
    graph_file = work_dir / "filtergraph.txt"
    graph_file.write_text(graph, encoding="utf-8")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".partial.mp4")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(source),
           "-filter_complex_script", str(graph_file),
           "-map", "[vout]", "-map", "[aout]",
           "-c:v", "libx264", "-preset", settings.render_preset, "-crf", "19", "-profile:v", "high", "-pix_fmt", "yuv420p",
           "-r", str(FPS), "-g", str(FPS * 2),
           "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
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
    return {"lyric_cues_rendered": lyric_count, "filtergraph": graph, "source_resolution": f"{vstream['width']}x{vstream['height']}",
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
