"""Keep every Reel under the length Instagram currently accepts from this account.

On 2026-11-24 uploads longer than about 50 seconds started failing with Meta's
"ProcessingFailedError" (shorter ones upload fine), so each edited Reel is fitted:
  * up to MAX_SECONDS: unchanged
  * up to 10% longer: sped up slightly (pitch kept, the Hindi voices still sound natural)
  * longer: split into Part 1 and Part 2 at a spoken-line boundary, posted back to back
    (Part 1 ends with "PART 2 PROFILE PAR DEKHO", Part 2 opens with a "PART 2" card)
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import brandmaker as bm
import reelmaker as rm

MAX_SECONDS = float(rm.setting("MAX_REEL_SECONDS", "49.5") or 49.5)
MAX_SPEEDUP = 1.10


def _encode(args: list[str], out: Path) -> Path:
    partial = out.with_name(out.stem + ".fitting.mp4")
    rm.run_ffmpeg([*args, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                   "-r", str(rm.FPS), "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                   "-movflags", "+faststart", str(partial)])
    partial.replace(out)
    return out


def speed_up(video: Path, factor: float, out: Path) -> Path:
    return _encode(["-i", str(video), "-filter_complex",
                    f"[0:v]setpts=PTS/{factor:.4f}[v];[0:a]atempo={factor:.4f}[a]",
                    "-map", "[v]", "-map", "[a]"], out)


def _cut(video: Path, start: float, end: float, out: Path, label: Path, label_from: float, label_to: float,
         fade_in: bool, fade_out: bool) -> Path:
    length = end - start
    audio = []
    if fade_in:
        audio.append("afade=in:st=0:d=0.25")
    if fade_out:
        audio.append(f"afade=out:st={max(0.0, length - 0.35):.2f}:d=0.35")
    audio_chain = ",".join(audio) or "anull"
    return _encode(["-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(video), "-i", str(label),
                    "-filter_complex",
                    f"[0:v][1:v]overlay=(W-w)/2:150:enable='between(t,{label_from:.2f},{label_to:.2f})'[v];"
                    f"[0:a]{audio_chain}[a]", "-map", "[v]", "-map", "[a]"], out)


def best_cut(duration: float, line_starts: list[float]) -> float:
    """A spoken-line start that leaves both parts short enough, as close to the middle as possible."""
    fits = [s for s in line_starts if 8 < s <= MAX_SECONDS and duration - s <= MAX_SECONDS]
    if fits:
        return min(fits, key=lambda s: abs(s - duration / 2))
    return duration / 2


def fit(video: Path, line_starts: list[float]) -> list[Path]:
    """Return the file(s) to post, each no longer than MAX_SECONDS. The input file is
    replaced (speed-up) or removed (split)."""
    duration, _audio = rm.probe(video)
    if duration <= MAX_SECONDS:
        return [video]
    factor = duration / MAX_SECONDS
    if factor <= MAX_SPEEDUP:
        speed_up(video, factor + 0.005, video)
        return [video]
    cut = best_cut(duration, sorted(float(s) for s in line_starts))
    with tempfile.TemporaryDirectory(prefix="fit-") as temp:
        work = Path(temp)
        next_card = bm.hook_card(work / "next.png", "PART 2 PROFILE PAR DEKHO")
        part_card = bm.hook_card(work / "part2.png", "PART 2")
        first = _cut(video, 0.0, cut, video.with_name(video.stem + "-P1.mp4"), next_card,
                     max(0.0, cut - 2.6), cut, fade_in=False, fade_out=True)
        second = _cut(video, cut, duration, video.with_name(video.stem + "-P2.mp4"), part_card,
                      0.0, 2.4, fade_in=True, fade_out=False)
    parts = []
    for part in (first, second):
        length = rm.probe(part)[0]
        if length > MAX_SECONDS:  # no good line boundary: speed the long half up a little
            speed_up(part, length / MAX_SECONDS + 0.005, part)
        parts.append(part)
    video.unlink(missing_ok=True)
    return parts
