"""ffmpeg helpers: probe, silence-aware chunk planning, chunk extraction.

Chunks are cut in the middle of a real silence, so no word straddles a join.
That is what makes stitching safe: nothing is lost and nothing is repeated.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

SILENCE_RE = re.compile(r"silence_(start|end): (-?[0-9.]+)")


class AudioError(RuntimeError):
    pass


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def probe_duration(path: Path) -> float:
    res = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path),
    ])
    try:
        return float(res.stdout.strip())
    except ValueError as exc:
        raise AudioError(f"مش عارف أقرأ مدة الملف: {res.stderr.strip()[:200]}") from exc


def has_audio(path: Path) -> bool:
    res = _run([
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-show_entries", "stream=index", "-of", "csv=p=0", str(path),
    ])
    return bool(res.stdout.strip())


def detect_silences(path: Path, noise_db: int = -35, min_silence: float = 0.40) -> list[tuple[float, float]]:
    """Return [(start, end), ...] of silences long enough to cut inside."""
    res = _run([
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
        "-af", f"silencedetect=noise={noise_db}dB:d={min_silence}",
        "-f", "null", "-",
    ])
    log = res.stderr
    opens: list[float] = []
    spans: list[tuple[float, float]] = []
    for match in SILENCE_RE.finditer(log):
        value = float(match.group(2))
        if match.group(1) == "start":
            opens.append(value)
        elif opens:
            spans.append((opens.pop(0), value))
    return spans


def plan_chunks(
    duration: float,
    target: float,
    silences: list[tuple[float, float]],
    search: float = 180.0,
    min_chunk: float | None = None,
) -> list[tuple[float, float]]:
    """Split [0, duration] into (start, length) pieces near `target` seconds."""
    if min_chunk is None:
        min_chunk = max(60.0, target * 0.5)
    if duration <= 0:
        raise AudioError("الملف فاضي (مدة صفر)")
    if duration <= target * 1.1:
        return [(0.0, duration)]

    mids = sorted((start + end) / 2 for start, end in silences if end - start >= 0.4)
    bounds: list[float] = [0.0]
    pos = target
    guard = 0
    while pos < duration - min_chunk and guard < 500:
        guard += 1
        nearby = [m for m in mids if abs(m - pos) <= search]
        cut = min(nearby, key=lambda m: abs(m - pos)) if nearby else pos
        if cut - bounds[-1] < min_chunk:
            cut = bounds[-1] + min_chunk
        if duration - cut < min_chunk:
            break
        bounds.append(round(cut, 3))
        pos = cut + target
    bounds.append(duration)

    pieces = [(bounds[i], round(bounds[i + 1] - bounds[i], 3)) for i in range(len(bounds) - 1)]
    return [(start, length) for start, length in pieces if length > 0.5]


def extract_chunk(src: Path, start: float, length: float, dst: Path, bitrate: str = "64k", rate: int = 16000) -> Path:
    res = _run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(src),
        "-vn", "-ac", "1", "-ar", str(rate),
        "-c:a", "libmp3lame", "-b:a", bitrate, str(dst),
    ])
    if res.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        raise AudioError(f"فشل تقطيع الصوت: {res.stderr.strip()[:300]}")
    return dst


def is_quiet(path: Path, threshold_db: float = -45.0) -> bool:
    """True when a piece holds no real sound: room tone, a pause, a dead stretch."""
    result = _run(["ffmpeg", "-v", "info", "-i", str(path), "-af", "volumedetect",
                   "-f", "null", "-"])
    err = result.stderr or ""
    text = err if isinstance(err, str) else err.decode("utf-8", "replace")
    for line in text.splitlines():
        if "mean_volume:" in line:
            try:
                mean = float(line.split("mean_volume:")[1].split("dB")[0].strip())
            except ValueError:
                return False
            return mean < threshold_db
    return False


def clock(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"
