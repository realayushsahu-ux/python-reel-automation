"""Branded edit for licensed library Reels, all local and free.

What gets added to every clip:
  * 1080x1920 at 30 fps (upscaled or downscaled, padded if not 9:16)
  * a hook in a box for the first 2-3 seconds, spoken by the channel voice, with
    the clip's own sound turned down under it
  * the channel's own music track mixed in (rotated, never the same twice in a row)
  * an @handle watermark after the hook
  * an end card: channel name, tagline, "Follow @handle"
  * loudness set to Instagram's recommended level (-14 LUFS)
"""

from __future__ import annotations

import json
import random
import tempfile
import wave

import numpy as np
from pathlib import Path

import reelmaker as rm

ROOT = Path(__file__).resolve().parent
MUSIC_DIR = ROOT / "media" / "music"
MUSIC_HISTORY = ROOT / "media" / "music-history.json"
MUSIC_TYPES = {".mp3", ".m4a", ".wav", ".aac", ".ogg"}
END_CARD_SECONDS = 2.2
YELLOW = (255, 204, 0, 255)


def _bold_font(size: int):
    from PIL import ImageFont

    for candidate in (rm.setting("BRAND_FONT"), "C:/Windows/Fonts/seguibl.ttf", "C:/Windows/Fonts/ariblk.ttf",
                      "C:/Windows/Fonts/impact.ttf", "C:/Windows/Fonts/arialbd.ttf"):
        if candidate and Path(candidate).is_file():
            return ImageFont.truetype(candidate, size)
    return rm._font(size)


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    lines, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if not current or draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    return lines + ([current] if current else [])


def hook_card(path: Path, hook: str) -> Path:
    """Big white uppercase hook in a dark box with a yellow bar on top."""
    from PIL import Image, ImageDraw

    text = rm.clean_text(hook).upper()
    size = 74 if len(text) <= 28 else 64 if len(text) <= 48 else 56
    font = _bold_font(size)
    measure = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    lines = _wrap(measure, text, font, 880)
    line_height = int(size * 1.18)
    width, pad = 1000, 34
    height = line_height * len(lines) + 2 * pad + 14
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle([0, 0, width - 1, height - 1], radius=26, fill=(8, 8, 8, 230))
    draw.rectangle([60, 0, width - 60, 9], fill=YELLOW)
    y = pad + 14
    for line in lines:
        w = draw.textlength(line, font=font)
        draw.text(((width - w) / 2, y), line, font=font, fill=(255, 255, 255, 255))
        y += line_height
    image.save(path)
    return path


def watermark(path: Path, handle: str, brand: str = "") -> Path:
    """Small two-line channel mark: name on top, @handle below."""
    from PIL import Image, ImageDraw

    name_font, handle_font = _bold_font(30), _bold_font(24)
    name, tag = (brand or handle).upper(), f"@{handle}"
    measure = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    w = int(max(measure.textlength(name, font=name_font), measure.textlength(tag, font=handle_font))) + 16
    image = Image.new("RGBA", (w, 80), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    for text, font, y, alpha in ((name, name_font, 4, 215), (tag, handle_font, 44, 175)):
        x = w - 8 - draw.textlength(text, font=font)  # right-aligned
        draw.text((x, y), text, font=font, fill=(255, 255, 255, alpha), stroke_width=2, stroke_fill=(0, 0, 0, 120))
    image.save(path)
    return path


def end_card(path: Path, brand: str, tagline: str, handle: str, background: Path | None = None) -> Path:
    """Closing card: the Reel's own last frame, blurred and darkened, behind the
    channel name, tagline and a follow line."""
    from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

    width, height = rm.WIDTH, rm.HEIGHT
    if background and background.is_file():
        image = Image.open(background).convert("RGB").resize((width, height))
        image = ImageEnhance.Brightness(image.filter(ImageFilter.GaussianBlur(28))).enhance(0.35)
    else:
        image = Image.new("RGB", (width, height), (14, 14, 14))
    draw = ImageDraw.Draw(image, "RGBA")
    draw.rounded_rectangle([90, 600, width - 90, 1240], radius=40, fill=(0, 0, 0, 120))
    brand_font = _bold_font(96 if len(brand) <= 14 else 76)
    lines = _wrap(draw, brand.upper(), brand_font, 860)
    y = 760 - (len(lines) - 1) * 55
    draw.rectangle([width / 2 - 90, y - 70, width / 2 + 90, y - 58], fill=YELLOW)
    for line in lines:
        w = draw.textlength(line, font=brand_font)
        draw.text(((width - w) / 2, y), line, font=brand_font, fill=(255, 255, 255))
        y += int(brand_font.size * 1.15)
    if tagline:
        tag_font = _bold_font(46)
        w = draw.textlength(tagline, font=tag_font)
        draw.text(((width - w) / 2, y + 20), tagline, font=tag_font, fill=(225, 225, 225))
        y += 95
    follow_font = _bold_font(60)
    follow = f"Follow @{handle}"
    if draw.textlength(follow, font=follow_font) > 860:
        follow_font = _bold_font(48)
    w = draw.textlength(follow, font=follow_font)
    draw.text(((width - w) / 2, y + 60), follow, font=follow_font, fill=YELLOW)
    image.save(path)
    return path


def pick_music() -> Path | None:
    """A track from media/music, never the one used last time. None when the folder is empty."""
    tracks = sorted(p for p in MUSIC_DIR.glob("*") if p.suffix.lower() in MUSIC_TYPES)
    if not tracks:
        return None
    try:
        last = json.loads(MUSIC_HISTORY.read_text(encoding="utf-8")).get("last", "")
    except (OSError, ValueError):
        last = ""
    choices = [t for t in tracks if t.name != last] or tracks
    track = random.choice(choices)
    MUSIC_HISTORY.parent.mkdir(parents=True, exist_ok=True)
    MUSIC_HISTORY.write_text(json.dumps({"last": track.name}), encoding="utf-8")
    return track


def render_branded(source: Path, hook: str, out_path: Path, *, handle: str, brand: str,
                   tagline: str = "", outro: str = "Follow for more daily hacks!",
                   audio: Path | None = None, hook_say: str = "", speak_hook: bool = True,
                   speak_outro: bool = True) -> Path:
    """Turn a licensed library clip into the channel's branded Reel.

    The clip keeps its own voice and background music (it already has a music bed);
    an extra track from media/music is mixed in only when MUSIC_BED=on.
    audio: a replacement soundtrack (the Hindi dub) used instead of the clip's own sound.
    hook_say: what the voice says over the hook when it differs from the hook text."""
    handle = handle.lstrip("@").strip()
    if not handle:
        raise RuntimeError("Set the channel handle (BRAND_HANDLE) before rendering")
    duration, has_audio = rm.probe(source)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="brand-") as temp:
        work = Path(temp)
        hook_wav, outro_wav = work / "hook.wav", work / "outro.wav"

        def make_voice():
            if speak_hook:
                rm.write_wav(rm.speak(rm.clean_text(hook_say) or rm.clean_text(hook).capitalize()), hook_wav)
            else:  # hook shown as text only; the clip plays at full sound from the start
                rm.write_wav(np.zeros(2400, dtype=np.float32), hook_wav)
            if speak_outro:
                rm.write_wav(rm.speak(rm.clean_text(outro)), outro_wav)
            else:  # end card shown without a voice
                rm.write_wav(np.zeros(2400, dtype=np.float32), outro_wav)

        rm.with_voice_fallback(make_voice)
        hook_voice = _wav_seconds(hook_wav)
        outro_voice = _wav_seconds(outro_wav)
        hook_seconds = max(2.4, hook_voice + 0.5) if speak_hook else 2.8
        card_seconds = max(END_CARD_SECONDS, outro_voice + 0.9) if speak_outro else END_CARD_SECONDS
        last_frame = work / "last.png"
        rm.run_ffmpeg(["-sseof", "-0.3", "-i", str(source), "-frames:v", "1", "-update", "1", str(last_frame)])
        hook_png = hook_card(work / "hook.png", hook)
        mark_png = watermark(work / "mark.png", handle, brand)
        card_png = end_card(work / "card.png", brand or handle, tagline, handle, last_frame)
        music = pick_music() if rm.setting("MUSIC_BED", "off").lower() in {"on", "yes", "true"} else None
        total = duration + card_seconds
        duck_until = hook_seconds if speak_hook else 0.0

        inputs = ["-i", str(source), "-i", str(hook_wav), "-i", str(hook_png), "-i", str(mark_png),
                  "-loop", "1", "-t", f"{card_seconds:.2f}", "-i", str(card_png), "-i", str(outro_wav)]
        sound = "0:a"
        if audio:
            inputs += ["-i", str(audio)]
            sound, has_audio = "6:a", True
        music_index = 7 if audio else 6
        if music:
            inputs += ["-stream_loop", "-1", "-i", str(music)]
        outro_ms = int((duration + 0.35) * 1000)
        graph = [
            f"[0:v]scale={rm.WIDTH}:{rm.HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={rm.WIDTH}:{rm.HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={rm.FPS},format=yuv420p[base]",
            f"[base][2:v]overlay=(W-w)/2:150:enable='lt(t,{hook_seconds:.2f})'[h]",
            f"[h][3:v]overlay=W-w-36:60:enable='gte(t,{hook_seconds:.2f})'[main]",
            f"[4:v]scale={rm.WIDTH}:{rm.HEIGHT},setsar=1,fps={rm.FPS},format=yuv420p,fade=in:st=0:d=0.4[card]",
            "[main][card]concat=n=2:v=1:a=0[vout]",
            "[1:a]aresample=48000,aformat=channel_layouts=stereo,volume=1.6,adelay=150|150,apad[voice]",
            f"[5:a]aresample=48000,aformat=channel_layouts=stereo,volume=1.6,adelay={outro_ms}|{outro_ms},apad[outro]",
        ]
        if has_audio:
            # Clip sound dips under the hook voice, then fades out into the end card.
            graph.append(f"[{sound}]aresample=48000,aformat=channel_layouts=stereo,"
                         f"volume='if(lt(t,{duck_until:.2f}),0.22,1)':eval=frame,"
                         f"afade=out:st={max(0.0, duration - 0.6):.2f}:d=0.6,"
                         f"apad=whole_dur={total:.2f}[src]")
        else:
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{total:.2f}[src]")
        mixes = ["[src]", "[voice]", "[outro]"]
        if music:
            graph.append(f"[{music_index}:a]aresample=48000,aformat=channel_layouts=stereo,volume=0.10,"
                         f"atrim=0:{total:.2f},afade=out:st={total - 1.2:.2f}:d=1.2[music]")
            mixes.append("[music]")
        graph.append(f"{''.join(mixes)}amix=inputs={len(mixes)}:duration=first:normalize=0,"
                     f"atrim=0:{total:.2f},loudnorm=I=-14:TP=-2:LRA=11,aresample=48000,alimiter=limit=0.75:level=false[aout]")

        partial = out_path.with_name(out_path.stem + ".rendering.mp4")
        try:
            rm.run_ffmpeg([
                *inputs, "-filter_complex", ";".join(graph), "-map", "[vout]", "-map", "[aout]",
                "-t", f"{total:.3f}", "-r", str(rm.FPS), "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                "-movflags", "+faststart", str(partial),
            ])
        except Exception:
            partial.unlink(missing_ok=True)
            raise
        partial.replace(out_path)
    return out_path


def _wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / handle.getframerate()
