"""Licensed Reel library: folder -> Library tab -> caption match -> branded edit -> Ready to Post.

Phases (each Reel moves through them one by one; the Library tab shows where it is):
  1. SCAN     every video in LIBRARY_FOLDER gets an ID (R001...), duration, size and a
              fingerprint, so the same file is never added twice          -> NEW
  2. MATCH    free local speech-to-text (faster-whisper) reads what the Reel says and
              the best unused hook + caption from the Caption Bank is picked -> MATCHED
              (edit the hook/caption in the sheet any time before it is rendered)
  3. RENDER   brandmaker adds the hook, voice, music, watermark and end card
  4. QUEUE    the Reel goes to Ready to Post on the next free slot with the
              fixed hashtags                                              -> QUEUED
  5. PUBLISH  the normal publisher posts it on time; Posted / Failed tabs follow
No paid API is used anywhere in this flow.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

import pipeline as p

ROOT = Path(__file__).resolve().parent
LIBRARY_TAB = "Library"
BANK_TAB = "Caption Bank"
SETTINGS_TAB = "Settings"
BANK_FILE = ROOT / "data" / "caption_bank.json"
VIDEO_TYPES = {".mp4", ".mov", ".m4v"}
LIBRARY_HEADERS = ["lib_id", "file", "duration", "resolution", "fingerprint", "transcript", "words", "caption_id",
                   "hook", "caption", "status", "job_id", "scheduled_at", "error", "updated_at",
                   "lines_json", "hindi_script", "check"]
BANK_HEADERS = ["caption_id", "topic", "keywords", "hook", "caption", "used_count"]
SETTINGS_HEADERS = ["key", "value", "note"]
DEFAULT_SETTINGS = [
    ("BRAND_NAME", "", "Channel name on the end card"),
    ("BRAND_HANDLE", "", "Instagram username for the watermark and 'Follow @...' (no @)"),
    ("BRAND_TAGLINE", "Small hacks. Big difference.", "Line under the channel name on the end card"),
    ("HASHTAGS", "", "The same 5 hashtags on every Reel, channel hashtag included"),
    ("LIBRARY_BUFFER", "8", "Keep this many library Reels rendered and scheduled ahead"),
    ("SOURCE_CREATOR", "", "Optional: original creator's username to invite as collaborator"),
    ("BRAND_OUTRO", "Follow for a new hack every day!", "Spoken over the end card"),
    ("PAUSED", "no", "yes = stop adding library Reels to the queue"),
]
_WORD = re.compile(r"[a-z']+")


# --------------------------------------------------------------------------- sheet helpers

def library_tabs(book=None) -> dict:
    book = book or p.connect_book()
    tabs = p.ensure_tabs(book)
    for title, headers in ((LIBRARY_TAB, LIBRARY_HEADERS), (BANK_TAB, BANK_HEADERS), (SETTINGS_TAB, SETTINGS_HEADERS)):
        try:
            ws = book.worksheet(title)
        except p.gspread.WorksheetNotFound:
            ws = book.add_worksheet(title=title, rows=1000, cols=len(headers) + 2)
        existing = ws.row_values(1)
        if not existing:
            ws.update(values=[headers], range_name="A1")
            existing = list(headers)
        missing = [h for h in headers if h not in existing]
        if missing and len(existing) + len(missing) > ws.col_count:
            ws.add_cols(len(existing) + len(missing) - ws.col_count)
        for header in missing:
            existing.append(header)
            ws.update_cell(1, len(existing), header)
        p._HEADER_CACHE[ws.id] = existing
        tabs[title] = ws
    return tabs


def settings(tabs) -> dict[str, str]:
    """Settings tab values; missing keys are added with their defaults."""
    ws = tabs[SETTINGS_TAB]
    values = {r.get("key", "").strip(): r.get("value", "").strip() for _n, r in p.records(ws)}
    for key, default, note in DEFAULT_SETTINGS:
        if key not in values:
            env_value = p.setting(key, default)
            p.append_record(ws, {"key": key, "value": env_value, "note": note})
            values[key] = env_value
    return values


def seed_caption_bank(tabs, *, replace: bool = False) -> int:
    """Copy the researched captions into the Caption Bank tab once (sheet edits win afterwards).
    replace=True rewrites the whole tab from data/caption_bank.json (used counts reset)."""
    ws = tabs[BANK_TAB]
    if replace:
        ws.batch_clear(["A2:Z1000"])
    have = set() if replace else {r.get("caption_id") for _n, r in p.records(ws)}
    bank = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    rows = [[c["id"], c["topic"], ", ".join(c["keywords"]), c["hook"], c["caption"], "0"]
            for c in bank["captions"] if c["id"] not in have]
    if rows:
        ws.append_rows(rows, value_input_option="RAW")
    return len(rows)


def default_hashtags(brand_handle: str, brand_name: str) -> str:
    bank = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    tag = re.sub(r"[^a-z0-9]", "", (brand_name or brand_handle).lower())
    return " ".join([*bank["hashtags"][:4], f"#{tag}"] if tag else bank["hashtags"][:5])


# --------------------------------------------------------------------------- phase 1: scan

def fingerprint(path: Path) -> str:
    """Hash of size + first/last MB: fast, and the same file is recognised again."""
    digest = hashlib.sha1(str(path.stat().st_size).encode())
    with path.open("rb") as handle:
        digest.update(handle.read(1 << 20))
        handle.seek(max(0, path.stat().st_size - (1 << 20)))
        digest.update(handle.read(1 << 20))
    return digest.hexdigest()[:16]


def scan(tabs, folder: Path) -> int:
    ws = tabs[LIBRARY_TAB]
    rows = p.records(ws)
    known = {r.get("fingerprint") for _n, r in rows}
    next_id = 1 + max([int(r["lib_id"][1:]) for _n, r in rows if re.fullmatch(r"R\d+", r.get("lib_id", ""))] or [0])
    added = []
    for path in sorted(folder.rglob("*")):
        if path.suffix.lower() not in VIDEO_TYPES or ".rendering" in path.name:
            continue
        fp = fingerprint(path)
        if fp in known:
            continue
        try:
            duration, _audio = p.reelmaker.probe(path)
            info = p.reelmaker.subprocess.run([p.reelmaker.ffmpeg_exe(), "-hide_banner", "-i", str(path)],
                                              capture_output=True, text=True, errors="replace").stderr
            size = re.search(r"Video:.*?(\d{3,5})x(\d{3,5})", info)
            resolution = f"{size.group(1)}x{size.group(2)}" if size else ""
            status, error = "NEW", ""
            if duration > 89:
                status, error = "SKIPPED", "Longer than 90 s"
        except Exception as exc:
            duration, resolution, status, error = 0, "", "ERROR", f"Unreadable video ({exc})"[:300]
        added.append([f"R{next_id:03d}", str(path), f"{duration:.1f}", resolution, fp, "", "", "", "",
                      status, "", "", error, p.now_iso()])
        known.add(fp)
        next_id += 1
    if added:
        ws.append_rows(added, value_input_option="RAW")
    return len(added)


# --------------------------------------------------------------------------- phase 2: transcript

_MODEL = None


def transcribe_full(path: Path) -> str:
    """Everything the Reel says, in English. Unlike the commentary transcriber this keeps
    lines spoken over background music (no voice-activity filter), so captions can be
    written from the whole clip."""
    global _MODEL
    import numpy as np
    from faster_whisper import WhisperModel

    rm = p.reelmaker
    decoded = rm.subprocess.run([rm.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", str(path),
                                 "-map", "0:a:0?", "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                                capture_output=True, timeout=180)
    samples = np.frombuffer(decoded.stdout, dtype="<i2").astype(np.float32) / 32768.0
    if samples.size < 16000:
        return ""
    if _MODEL is None:
        _MODEL = WhisperModel(p.setting("WHISPER_MODEL", "base"), device="cpu", compute_type="int8",
                              download_root=str(rm.MODELS / "whisper"))
    segments, _info = _MODEL.transcribe(samples, language="en", beam_size=1, vad_filter=False,
                                        condition_on_previous_text=False)
    return " ".join(seg.text.strip() for seg in segments if seg.no_speech_prob < 0.8).strip()


def transcribe_rows(tabs, limit: int) -> int:
    ws = tabs[LIBRARY_TAB]
    done = 0
    for number, row in p.records(ws):
        if row.get("words") or row.get("status") not in {"NEW", "MATCHED"} or done >= limit:
            continue
        try:
            text = transcribe_full(Path(row["file"]))
            p.update_record(ws, number, transcript=text[:1800], words=str(len(text.split())))
        except Exception as exc:
            p.update_record(ws, number, error=f"Transcript failed: {exc}"[:300])
        done += 1
    return done


# --------------------------------------------------------------------------- phase 3: match

def pick_caption(transcript: str, bank: list[dict], recent: list[str]) -> dict:
    """Caption whose keywords the Reel says most often; ties go to the less used one.
    A Reel that matches nothing gets a general (multi-hack) caption."""
    from collections import Counter

    said = Counter(_WORD.findall(transcript.lower()))
    best, best_score, best_hits = None, -1e9, 0
    for entry in bank:
        keywords = {k.strip().lower() for k in entry.get("keywords", "").split(",") if k.strip()}
        hits = sum(said[k] for k in keywords)
        score = hits * 10 - int(entry.get("used_count") or 0) * 2
        if entry.get("caption_id") in recent:
            score -= 15
        if entry.get("topic") == "general":
            score -= 1  # a specific topic wins a tie
        if score > best_score:
            best, best_score, best_hits = entry, score, hits
    if best_hits == 0:
        general = [e for e in bank if e.get("topic") == "general" and e.get("caption_id") not in recent] or bank
        best = min(general, key=lambda e: int(e.get("used_count") or 0))
    return best


def match(tabs, limit: int = 3) -> int:
    ws, bank_ws = tabs[LIBRARY_TAB], tabs[BANK_TAB]
    bank_rows = p.records(bank_ws)
    bank = [r for _n, r in bank_rows if r.get("hook") and r.get("caption")]
    if not bank:
        return 0
    rows = p.records(ws)
    recent = [r.get("caption_id") for _n, r in rows if r.get("caption_id")][-12:]
    done = 0
    for number, row in rows:
        if row.get("status") != "NEW" or done >= limit:
            continue
        try:
            transcript = row.get("transcript") or p.reelmaker.transcribe_local(Path(row["file"]))
            entry = pick_caption(transcript, bank, recent)
            p.update_record(ws, number, transcript=transcript[:400], caption_id=entry["caption_id"],
                            hook=entry["hook"], caption=entry["caption"], status="MATCHED", error="",
                            updated_at=p.now_iso())
            entry["used_count"] = str(int(entry.get("used_count") or 0) + 1)
            bank_number = next(n for n, r in bank_rows if r.get("caption_id") == entry["caption_id"])
            p.update_record(bank_ws, bank_number, used_count=entry["used_count"])
            recent.append(entry["caption_id"])
            print(f"Library {row['lib_id']}: matched caption {entry['caption_id']} ({entry['hook']})")
        except Exception as exc:
            p.update_record(ws, number, status="ERROR", error=f"Match failed: {exc}"[:300], updated_at=p.now_iso())
        done += 1
    return done


# --------------------------------------------------------------------------- phases 3-5: Hindi dub flow
#
# NEW --lines--> LINES --Hindi script written--> SCRIPTED --edit + check--> QUEUED
# A Reel is only edited once its Hindi script exists (written once by hand and stored
# in hindi_script), so nothing half-finished is ever posted.


def extract_lines(tabs, limit: int = 3) -> int:
    """Spoken lines with timings for Reels that do not have them yet."""
    import dubber

    ws = tabs[LIBRARY_TAB]
    done = 0
    for number, row in p.records(ws):
        if row.get("status") != "NEW" or done >= limit:
            continue
        try:
            found = dubber.lines(Path(row["file"]))
            p.update_record(ws, number, lines_json=json.dumps(found, ensure_ascii=False)[:45000],
                            transcript=" ".join(l["en"] for l in found)[:1800],
                            status="LINES" if found else "SKIPPED",
                            error="" if found else "No speech found", updated_at=p.now_iso())
        except Exception as exc:
            p.update_record(ws, number, status="ERROR", error=f"Line timing failed: {exc}"[:300],
                            updated_at=p.now_iso())
        done += 1
    return done


def import_scripts(tabs, path: Path) -> int:
    """Store hand-written Hindi scripts.

    JSON: {lib_id: {"hook": ..., "caption": ..., "hi": [one Hindi line per English line]}}
    or {lib_id: {"skip": reason}} for a Reel that does not fit the channel."""
    data = json.loads(path.read_text(encoding="utf-8"))
    ws = tabs[LIBRARY_TAB]
    stored = 0
    for number, row in p.records(ws):
        entry = data.get(row.get("lib_id"))
        if not entry or row.get("status") == "QUEUED":
            continue
        if entry.get("skip"):
            p.update_record(ws, number, status="SKIPPED", error=entry["skip"][:200], updated_at=p.now_iso())
            stored += 1
            continue
        lines = json.loads(row.get("lines_json") or "[]")
        hindi = entry["hi"]
        if len(hindi) != len(lines):
            p.update_record(ws, number, error=f"Script has {len(hindi)} lines, the Reel has {len(lines)}")
            print(f"{row['lib_id']}: line count mismatch ({len(hindi)} vs {len(lines)})")
            continue
        for line, text in zip(lines, hindi):
            line["hi"] = text
        p.update_record(ws, number, hindi_script=json.dumps(lines, ensure_ascii=False)[:45000],
                        hook=entry["hook"], caption=entry["caption"], caption_id="HANDWRITTEN",
                        status="SCRIPTED", error="", updated_at=p.now_iso())
        stored += 1
    return stored


def quality_check(video: Path, source_seconds: float) -> str:
    """Empty string when the edit is fine, otherwise why it must not be posted."""
    rm = p.reelmaker
    duration, has_audio = rm.probe(video)
    if not has_audio:
        return "no sound"
    if not source_seconds + 1.0 < duration < source_seconds + 4.5:
        return f"length {duration:.1f}s does not match the clip ({source_seconds:.1f}s + end card)"
    report = rm.subprocess.run([rm.ffmpeg_exe(), "-hide_banner", "-i", str(video), "-af", "ebur128=peak=true",
                                "-f", "null", "-"], capture_output=True, text=True, errors="replace").stderr
    loud = re.findall(r"I:\s+(-?[\d.]+) LUFS", report)
    peak = re.findall(r"Peak:\s+(-?[\d.]+|-inf) dBFS", report)
    if not loud or not -17.5 < float(loud[-1]) < -11.5:
        return f"loudness {loud[-1] if loud else '?'} LUFS is off"
    if peak and peak[-1] != "-inf" and float(peak[-1]) >= 0.0:
        return f"sound clips (peak {peak[-1]} dBFS)"
    return ""


def queue_ahead(tabs) -> int:
    count = 0
    for _n, r in p.records(tabs[p.READY_TAB]):
        if r.get("content_type", "").upper() == "BRANDED" and r.get("status", "").upper() == "SCHEDULED":
            count += 1
    return count


def render_and_queue(tabs, cfg: dict[str, str], limit: int = 2) -> int:
    """Edit SCRIPTED Reels one by one (Hindi dub + branding), check each, then schedule it."""
    import brandmaker
    import dubber
    import publisher

    if cfg.get("PAUSED", "no").lower() in {"yes", "true", "1"}:
        return 0
    room = int(cfg.get("LIBRARY_BUFFER") or 8) - queue_ahead(tabs)
    if room <= 0:
        return 0
    handle = cfg.get("BRAND_HANDLE", "").lstrip("@")
    brand = cfg.get("BRAND_NAME") or handle
    hashtags = cfg.get("HASHTAGS") or default_hashtags(handle, brand)
    ws, ready = tabs[LIBRARY_TAB], tabs[p.READY_TAB]
    occupied = {publisher.read_schedule(r.get("scheduled_at")) for _n, r in p.records(ready)
                if r.get("status", "").upper() in {"SCHEDULED", "PUBLISHING"} and r.get("scheduled_at")}
    rows = [(n, r) for n, r in p.records(ws) if r.get("status") == "SCRIPTED"]
    rows.sort(key=lambda item: (item[1].get("scheduled_at") or "9999", item[1]["lib_id"]))
    done, replan = 0, False
    for number, row in rows[: min(limit, room)]:
        job_id = f"LB-{row['lib_id']}-{row['fingerprint'][:6].upper()}"
        folder = Path(p.setting("READY_DIR") or ROOT / "media" / "ready_to_post")
        out, dub_wav = folder / f"{job_id}.mp4", folder / f"{job_id}.dub.wav"
        source = Path(row["file"])
        try:
            folder.mkdir(parents=True, exist_ok=True)
            script = json.loads(row["hindi_script"])
            dubber.dub(source, row["fingerprint"], script, dub_wav)
            brandmaker.render_branded(source, row["hook"], out, handle=handle, brand=brand,
                                      tagline=cfg.get("BRAND_TAGLINE", ""), audio=dub_wav,
                                      speak_hook=False, speak_outro=False)
            problem = quality_check(out, p.reelmaker.probe(source)[0])
            if problem:
                raise RuntimeError(f"quality check failed: {problem}")
            # Instagram currently refuses this account's uploads over ~50 s: speed up a
            # little or split into Part 1 / Part 2 (posted back to back).
            import lengthfit

            parts = lengthfit.fit(out, [l["start"] for l in script])
            when = ""
            for index, part in enumerate(parts, start=1):
                # Next free posting time, so no slot is ever left empty; the Library's planned
                # times for the Reels still to come are recalculated afterwards.
                slot = publisher.next_slot(datetime.now(publisher.INDIA), occupied)
                occupied.add(slot)
                when = when or slot.isoformat(timespec="minutes")
                label = f"Part {index}/{len(parts)} · " if len(parts) > 1 else ""
                p.append_record(ready, {
                    "job_id": job_id + (f"-P{index}" if len(parts) > 1 else ""), "video_file": str(part),
                    "caption": label + row["caption"],
                    "hashtags": hashtags, "scheduled_at": slot.isoformat(timespec="minutes"),
                    "status": "SCHEDULED", "stage": "READY",
                    "attempts": "0", "created_at": p.now_iso(), "updated_at": p.now_iso(),
                    "content_description": row.get("transcript", "")[:200], "content_type": "BRANDED",
                    "creator": cfg.get("SOURCE_CREATOR", ""), "topic": "hindi-dub",
                })
            p.update_record(ws, number, status="QUEUED", job_id=job_id, scheduled_at=when, error="",
                            check="passed", hindi_script=dubber.script_json(script)[:45000], updated_at=p.now_iso())
            print(f"Library {row['lib_id']}: Hindi edit checked and scheduled for {when}")
            free_space(source, row["fingerprint"])
            replan = True
        except Exception as exc:
            out.unlink(missing_ok=True)
            p.update_record(ws, number, status="ERROR", error=f"Edit failed: {exc}"[:300], check="failed",
                            updated_at=p.now_iso())
            print(f"Library {row['lib_id']}: edit failed ({str(exc)[:120]})")
        finally:
            dub_wav.unlink(missing_ok=True)
        done += 1
    if replan:
        plan_schedule(tabs)
    return done


def plan_schedule(tabs) -> int:
    """Write the planned posting time of every Reel still to come into the Library tab,
    in order, after everything already queued. Editing then keeps to this plan."""
    import publisher

    ws, ready = tabs[LIBRARY_TAB], tabs[p.READY_TAB]
    occupied = {publisher.read_schedule(r.get("scheduled_at")) for _n, r in p.records(ready)
                if r.get("status", "").upper() in {"SCHEDULED", "PUBLISHING"} and r.get("scheduled_at")}
    after = max([s for s in occupied if s] or [datetime.now(publisher.INDIA)])
    headers = p.headers_for(ws)
    column = headers.index("scheduled_at") + 1
    updates = []
    for number, row in p.records(ws):
        if row.get("status") in {"NEW", "LINES", "SCRIPTED"}:
            after = publisher.next_slot(after, occupied)
            occupied.add(after)
            updates.append({"range": p.gspread.utils.rowcol_to_a1(number, column),
                            "values": [[after.isoformat(timespec="minutes")]]})
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    return len(updates)


def free_space(source: Path, fingerprint: str) -> None:
    """Once a Reel's edit has passed its check (or the Reel is rejected), its original in
    LIBRARY_FOLDER and its voice/music split files are no longer needed: delete them for
    good (the user chose permanent deletion to keep the disk free). Only files inside
    LIBRARY_FOLDER are ever removed."""
    import shutil

    folder = Path(p.setting("LIBRARY_FOLDER") or "").resolve()
    try:
        if folder.is_dir() and source.resolve().is_relative_to(folder):
            source.unlink(missing_ok=True)
    except OSError as exc:
        print(f"Library: could not delete {source.name} ({type(exc).__name__})")
    import dubber

    stems = dubber.stems_dir(fingerprint)
    if fingerprint and stems.is_dir():
        shutil.rmtree(stems, ignore_errors=True)


def library_pass(tabs=None) -> None:
    """One automatic pass, called from the main worker loop."""
    folder = p.setting("LIBRARY_FOLDER")
    if not folder:
        return
    tabs = library_tabs() if tabs is None or LIBRARY_TAB not in tabs else tabs
    cfg = settings(tabs)
    if cfg.get("PAUSED", "no").lower() in {"yes", "true", "1"}:
        return  # nothing new is scanned, timed or edited while paused
    added = scan(tabs, Path(folder))
    if added:
        print(f"Library: found {added} new video(s)")
        plan_schedule(tabs)
    extract_lines(tabs, int(cfg.get("LINES_PER_PASS") or 3))
    render_and_queue(tabs, cfg)


def dump_lines(tabs, count: int, out: Path) -> int:
    """Write the next Reels that need a Hindi script (their English lines) to a text file."""
    rows = [r for _n, r in p.records(tabs[LIBRARY_TAB]) if r.get("status") == "LINES"][:count]
    chunks = []
    for r in rows:
        lines = json.loads(r.get("lines_json") or "[]")
        body = "\n".join(f"  {i}. [{l['end'] - l['start']:.1f}s] {l['en']}" for i, l in enumerate(lines))
        chunks.append(f"{r['lib_id']} ({len(lines)} lines)\n{body}")
    out.write_text("\n\n".join(chunks), encoding="utf-8")
    return len(rows)


def main() -> None:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Licensed Reel library automation")
    parser.add_argument("command", choices=["setup", "scan", "lines", "dump", "import", "plan", "render", "pass"])
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--file", help="dump: output text file; import: scripts JSON")
    args = parser.parse_args()
    tabs = library_tabs()
    cfg = settings(tabs)
    if args.command in {"setup", "scan"}:
        print(f"Library: found {scan(tabs, Path(p.setting('LIBRARY_FOLDER')))} video(s)")
    elif args.command == "lines":
        print(f"Timed lines for {extract_lines(tabs, args.limit)} Reel(s)")
    elif args.command == "dump":
        print(f"Wrote {dump_lines(tabs, args.limit, Path(args.file))} Reel(s) to {args.file}")
    elif args.command == "import":
        print(f"Stored {import_scripts(tabs, Path(args.file))} script(s)")
    elif args.command == "plan":
        print(f"Planned {plan_schedule(tabs)} posting time(s)")
    elif args.command == "render":
        print(f"Edited {render_and_queue(tabs, cfg, args.limit)} Reel(s)")
    else:
        library_pass(tabs)


if __name__ == "__main__":
    main()
