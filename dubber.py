"""Hindi dub for library Reels, all local and free except the Edge voices (free, online).

1. separate  Demucs splits the clip into the characters' voices and the background
             (music + sound effects); only the background is kept
2. lines     every spoken line with its start/end time (faster-whisper)
3. voices    each line's original pitch decides a male (Madhur) or female (Swara)
             Hindi voice, so every character keeps a matching voice
4. fit       each Hindi line is spoken, then sped up or slowed slightly so it starts
             when the character starts talking and is finished before the next line
5. mix       Hindi lines + original background = the Reel's new soundtrack

The Hindi text for each line is written once and stored in the Library tab
(column hindi_script, JSON list of {"start", "end", "en", "hi"}).
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np

import reelmaker as rm

ROOT = Path(__file__).resolve().parent
RATE = 48000
MALE_VOICE = "hi-IN-MadhurNeural"
FEMALE_VOICE = "hi-IN-SwaraNeural"
FEMALE_PITCH_HZ = 170  # median voice pitch above this sounds female/child-like
_WHISPER = None


def stems_dir(fingerprint: str) -> Path:
    base = Path(rm.setting("STEMS_DIR") or "D:/reel-automation/stems")
    return base / fingerprint


def _decode(path: Path, rate: int = RATE, channels: int = 1) -> np.ndarray:
    raw = subprocess.run([rm.ffmpeg_exe(), "-v", "error", "-i", str(path), "-vn", "-ac", str(channels),
                          "-ar", str(rate), "-f", "s16le", "-"], capture_output=True, timeout=300).stdout
    audio = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
    return audio.reshape(-1, channels) if channels > 1 else audio


# --------------------------------------------------------------------------- 1. separate

def separate(source: Path, fingerprint: str) -> Path:
    """Folder with vocals.wav and background.wav (cached, so a re-edit is instant)."""
    out = stems_dir(fingerprint)
    if (out / "background.wav").is_file() and (out / "vocals.wav").is_file():
        return out
    python = rm.setting("SEPARATOR_PYTHON") or "D:/reel-automation/sep-venv/Scripts/python.exe"
    with tempfile.TemporaryDirectory(prefix="sep-", dir=str(out.parent) if out.parent.exists() else None) as temp:
        wav = Path(temp) / "in.wav"
        rm.run_ffmpeg(["-i", str(source), "-vn", "-ac", "2", "-ar", "44100", str(wav)])
        import os

        # The Demucs model (~80 MB) is cached next to the stems on D:, not on the full C: drive.
        env = {**os.environ, "TORCH_HOME": str(out.parent.parent / "torch-cache")}
        result = subprocess.run([python, str(ROOT / "separate_audio.py"), str(wav), str(out)],
                                capture_output=True, text=True, errors="replace", timeout=1800, env=env)
        if result.returncode != 0:
            raise RuntimeError(f"Voice/music separation failed: {result.stderr.strip()[-300:]}")
    return out


# --------------------------------------------------------------------------- 2. lines

def lines(source: Path) -> list[dict]:
    """Spoken lines with timings, from the clip's English voice."""
    global _WHISPER
    from faster_whisper import WhisperModel

    if _WHISPER is None:
        _WHISPER = WhisperModel(rm.setting("DUB_WHISPER_MODEL", "small"), device="cpu", compute_type="int8",
                                download_root=str(rm.MODELS / "whisper"))
    audio = _decode(source, 16000)
    segments, _info = _WHISPER.transcribe(audio, language="en", beam_size=5, vad_filter=False,
                                          condition_on_previous_text=False)
    return [{"start": round(s.start, 2), "end": round(s.end, 2), "en": s.text.strip(), "hi": ""}
            for s in segments if s.text.strip() and s.no_speech_prob < 0.8]


# --------------------------------------------------------------------------- 3. voices

def _pitch(chunk: np.ndarray, rate: int) -> float:
    """Median fundamental frequency of the voiced frames (simple autocorrelation)."""
    frame, hop = int(0.04 * rate), int(0.02 * rate)
    lo, hi = int(rate / 400), int(rate / 70)
    found = []
    for start in range(0, len(chunk) - frame, hop):
        x = chunk[start:start + frame]
        if np.sqrt((x ** 2).mean()) < 0.02:
            continue
        x = x - x.mean()
        corr = np.correlate(x, x, "full")[frame - 1:]
        if corr[0] <= 0:
            continue
        lag = lo + int(np.argmax(corr[lo:hi]))
        if corr[lag] / corr[0] > 0.45:
            found.append(rate / lag)
    return float(np.median(found)) if found else 0.0


_INTRO = re.compile(r"^\W*(i'm|i am|we're|we are|this is|meet)\b", re.I)


def assign_voices(script: list[dict], vocals_wav: Path) -> None:
    """Group lines into characters and give each character one base Hindi voice.

    A new character starts when a line introduces itself ("I'm salt...") or the
    speaking pitch jumps by more than a quarter. The base voice (male/female) is only
    the starting point: convert_voices() then gives every line the original
    character's own voice."""
    rate = 16000
    vocals = _decode(vocals_wav, rate)
    character, last_pitch = -1, 0.0
    for line in script:
        part = vocals[int(line["start"] * rate):int(line["end"] * rate)]
        pitch = _pitch(part, rate)
        line["pitch"] = round(pitch)
        jumped = last_pitch and pitch and abs(pitch - last_pitch) / last_pitch > 0.25
        if character < 0 or _INTRO.match(line.get("en", "")) or jumped:
            character += 1
        line.setdefault("character", character)
        last_pitch = pitch or last_pitch
    for character in {l["character"] for l in script}:
        lines_of = [l for l in script if l["character"] == character]
        pitches = [l["pitch"] for l in lines_of if l["pitch"]]
        median = float(np.median(pitches)) if pitches else 0.0
        voice = FEMALE_VOICE if median >= FEMALE_PITCH_HZ else MALE_VOICE
        for line in lines_of:
            line.setdefault("voice", voice)


def convert_voices(script: list[dict], base: dict[int, np.ndarray], vocals_wav: Path) -> dict[int, np.ndarray]:
    """OpenVoice: reshape each Hindi line into its character's original voice.
    Falls back to the plain Hindi voice if the converter is not installed or fails."""
    python = rm.setting("SEPARATOR_PYTHON") or "D:/reel-automation/sep-venv/Scripts/python.exe"
    if rm.setting("VOICE_MATCH", "on").lower() in {"off", "no", "false"} or not Path(python).is_file():
        return base
    vocals = _decode(vocals_wav, RATE)
    with tempfile.TemporaryDirectory(prefix="vc-") as temp:
        work, jobs = Path(temp), []
        refs: dict[int, list[str]] = {}
        for index, line in enumerate(script):
            clip = vocals[int(line["start"] * RATE):int(line["end"] * RATE)]
            if len(clip) > RATE // 2:
                path = work / f"ref{index:03d}.wav"
                _write(path, clip)
                refs.setdefault(line["character"], []).append(str(path))
        for index, audio in base.items():
            character_refs = refs.get(script[index]["character"])
            if not character_refs:
                continue
            src, out = work / f"src{index:03d}.wav", work / f"out{index:03d}.wav"
            _write(src, audio)
            jobs.append({"src": str(src), "refs": character_refs[:6], "out": str(out)})
        if not jobs:
            return base
        (work / "jobs.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        result = subprocess.run([python, str(ROOT / "voice_convert.py"), str(work / "jobs.json")],
                                capture_output=True, text=True, errors="replace", timeout=1800)
        if result.returncode != 0:
            print(f"Voice match skipped: {result.stderr.strip()[-200:]}")
            return base
        converted = dict(base)
        for job in jobs:
            index = int(Path(job["out"]).stem[3:])
            if Path(job["out"]).is_file():
                audio = _decode(Path(job["out"]), RATE)
                peak = float(np.abs(audio).max() or 1)
                converted[index] = audio * min(1.0, 0.9 / peak)
        return converted


# --------------------------------------------------------------------------- 4. fit

def _speak(text: str, voice: str, rate_pct: int = 0) -> np.ndarray:
    import edge_tts

    with tempfile.TemporaryDirectory(prefix="dub-") as temp:
        mp3 = Path(temp) / "line.mp3"
        for attempt in range(3):
            try:
                asyncio.run(edge_tts.Communicate(text, voice, rate=f"{rate_pct:+d}%").save(str(mp3)))
                break
            except Exception:
                if attempt == 2:
                    raise
        return _decode(mp3, RATE)


def _trim_silence(audio: np.ndarray) -> np.ndarray:
    loud = np.where(np.abs(audio) > 0.01)[0]
    return audio[max(0, loud[0] - 240):loud[-1] + 480] if loud.size else audio


def _stretch(audio: np.ndarray, factor: float) -> np.ndarray:
    """Speed speech up (factor > 1) or down without changing its pitch."""
    with tempfile.TemporaryDirectory(prefix="fit-") as temp:
        src, dst = Path(temp) / "a.wav", Path(temp) / "b.wav"
        _write(src, audio)
        rm.run_ffmpeg(["-i", str(src), "-af", f"atempo={factor:.4f}", "-ar", str(RATE), str(dst)])
        return _decode(dst, RATE)


def _write(path: Path, audio: np.ndarray, channels: int = 1) -> None:
    import wave

    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(pcm.tobytes())


def fitted_line(text: str, voice: str, room: float) -> np.ndarray:
    """The Hindi line, natural speed if it fits; otherwise spoken faster, then gently
    time-stretched, so it ends inside its slot."""
    audio = _trim_silence(_speak(text, voice))
    seconds = len(audio) / RATE
    if seconds > room:
        rate_pct = min(35, int((seconds / room - 1) * 100) + 4)
        audio = _trim_silence(_speak(text, voice, rate_pct))
        seconds = len(audio) / RATE
    if seconds > room:
        audio = _stretch(audio, min(1.3, seconds / room))
    return audio[: int(room * RATE)]


# --------------------------------------------------------------------------- 5. mix

def dub(source: Path, fingerprint: str, script: list[dict], out_wav: Path) -> Path:
    """Write the Hindi soundtrack (48 kHz stereo) for the whole clip."""
    duration, _audio = rm.probe(source)
    stems = separate(source, fingerprint)
    assign_voices(script, stems / "vocals.wav")
    background = _decode(stems / "background.wav", RATE, 2)
    total = max(len(background), int(duration * RATE))
    voice_track = np.zeros(total, dtype=np.float32)
    ordered = sorted((l for l in script if l.get("hi", "").strip()), key=lambda l: l["start"])
    base: dict[int, np.ndarray] = {}
    for index, line in enumerate(ordered):
        start = float(line["start"])
        next_start = float(ordered[index + 1]["start"]) if index + 1 < len(ordered) else duration
        room = max(0.6, next_start - start - 0.08)
        base[index] = fitted_line(line["hi"].strip(), line["voice"], room)
    spoken = convert_voices(ordered, base, stems / "vocals.wav")
    for index, line in enumerate(ordered):
        audio = spoken[index] * 0.9
        a = int(float(line["start"]) * RATE)
        voice_track[a:a + len(audio)] += audio[: max(0, total - a)]
    mix = np.zeros((total, 2), dtype=np.float32)
    mix[: len(background)] += background[:total] * 1.0
    mix += voice_track[:, None]
    _write(out_wav, mix.reshape(-1), channels=2)
    return out_wav


def script_json(script: list[dict]) -> str:
    keep = [{k: l[k] for k in ("start", "end", "en", "hi", "voice", "character") if l.get(k) not in (None, "")} for l in script]
    return json.dumps(keep, ensure_ascii=False)
