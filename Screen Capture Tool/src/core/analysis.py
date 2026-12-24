"""Analysis engine — multi-image explain + .docx export.

Shared brain used by hotkey_capture.py. Sends all images in ONE API call so
Claude analyses them as a single continuous document, returning a JSON object
with an "explanation" (overview) and "extracted_text" (structure-preserving
Markdown). build_docx() turns the extracted text into a Word document.

Public API:
  load_env()                  -> load ANTHROPIC_API_KEY from .env
  analyse_images(client, ps)  -> {"explanation": str, "extracted_text": str}
  build_docx(result)          -> python-docx Document
"""

import base64
import hashlib
import itertools
import json
import sys
import collections
import re as _re
import threading
import os as _os
import time
from pathlib import Path

from core import robust as _robust
from core.langpacks.formats import PROMPT_CLAUSE as _LEGACY_FORMAT_CLAUSE

MODEL = _os.environ.get("CODESNAP_MODEL", "claude-sonnet-5")   # no step defaults to Opus; set CODESNAP_MODEL to change
TEXT_MODEL = _os.environ.get("CODESNAP_TEXT_MODEL", "claude-sonnet-5-6")
# Per-image extraction is an OCR-like task — use a cheaper/faster model to cut cost.
# Reasoning steps (classify, fix) keep MODEL. Change if this model isn't available.
# Models that READ screenshots (the fallback reader, the line re-reads, the column and indentation reviews). Opus 5.5 is
# not used here: in the 10/07 bake-off it was less accurate than Haiku 5.5 and Sonnet 5 (98.9% against 99.6% and 99.2%
# of lines, 0.75 against 0.23 extra lines per frame) at 3 to 60 times the cost, and it was 95% of the reading spend on
# 10-08-test. The first read is PLAIN_MODEL (Haiku 5.5); this is the second opinion, so it is a different model.
READ_MODEL = _os.environ.get("CODESNAP_READ_MODEL", "claude-sonnet-5")
EXTRACT_MODEL = READ_MODEL

# Strict JSON response keeps explanation and extracted text cleanly separated.
SYSTEM_PROMPT = (
    "You are a screen-reading assistant that analyses a sequence of screenshots as one continuous piece of content.\n"
    "The images are ordered and together represent a single document, page, or screen flow.\n"
    "Return a JSON object with exactly two keys:\n"
    "\n"
    '  "explanation": A detailed plain-English overview of what is shown across all the images combined. '
    "Lead with the content type (e.g. 'Spreadsheet:', 'Document:', 'Code editor:'), then describe "
    "the full picture — layout, key elements, how the images relate to each other.\n"
    "\n"
    '  "extracted_text": All visible text from all images stitched together in order as one '
    "continuous document, preserving the original structure throughout. Use Markdown:\n"
    "    - Headings → # / ## / ### etc.\n"
    "    - Bullet lists → -\n"
    "    - Numbered lists → 1. 2. 3.\n"
    "    - Plain paragraphs → plain paragraphs separated by blank lines\n"
    "    Continue structure naturally across images — do not restart or add separators.\n"
    '    If there is no meaningful text, use an empty string "".\n'
    "\n"
    "Return ONLY the raw JSON object. No code fences, no extra keys, no commentary."
)

USER_PROMPT = "Analyse all these screenshots as one continuous document and return the JSON as instructed."


def load_env() -> None:
    """Load ANTHROPIC_API_KEY. Searches, in order: the existing environment, the
    working directory's .env (dev), a .env next to the executable/bundle, and
    ~/.codesnap/.env (installed .app; ~/.code_capture/.env still read for older installs). First hit wins."""
    import os
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    import sys
    from pathlib import Path
    load_dotenv()  # 1) cwd / project .env (development)
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    for cand in (Path(sys.executable).resolve().parent / ".env",   # 2) next to the app binary
                 Path.home() / ".codesnap" / ".env",               # 3) installed-app config
                 Path.home() / ".code_capture" / ".env"):          # legacy (pre-rename installs)
        try:
            if cand.exists():
                load_dotenv(cand)
                if os.environ.get("ANTHROPIC_API_KEY"):
                    return
        except Exception:  # noqa: BLE001
            pass


# ── Spinner ────────────────────────────────────────────────────────────────────

PROCESSING_MESSAGES = [
    "Reading pixel data across all images...",
    "Identifying content types and layout structures...",
    "Cross-referencing text regions between images...",
    "Analysing visual hierarchy and document flow...",
    "Stitching content together into a single document...",
    "Extracting and preserving text formatting...",
    "Resolving structure across image boundaries...",
    "Almost there — finalising the analysis...",
]


def _spinner(stop_event: threading.Event) -> None:
    spinner = itertools.cycle(["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"])
    messages = itertools.cycle(PROCESSING_MESSAGES)
    current_msg = next(messages)
    msg_timer = time.time()

    while not stop_event.is_set():
        print(f"\r  {next(spinner)}  {current_msg}   ", end="", flush=True)
        time.sleep(0.1)
        if time.time() - msg_timer > 3:
            current_msg = next(messages)
            msg_timer = time.time()

    print("\r" + " " * 70 + "\r", end="", flush=True)


# ── API call ───────────────────────────────────────────────────────────────────

# All images go in one API call so Claude has full cross-image context.
# Streaming is hidden — the spinner keeps the user informed instead.
def analyse_images(client, image_paths: list) -> dict:
    content = []
    for path in image_paths:
        b64 = base64.standard_b64encode(_robust.read_bytes(path)).decode()
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": _media_type(path), "data": b64},
        })
    content.append({"type": "text", "text": USER_PROMPT})

    stop_event = threading.Event()
    spinner_thread = threading.Thread(target=_spinner, args=(stop_event,), daemon=True)
    spinner_thread.start()

    raw = ""
    try:
        with client.messages.stream(
            model=MODEL,
            max_tokens=4096,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": content}],
        ) as stream:
            for text in stream.text_stream:
                raw += text
    finally:
        stop_event.set()
        spinner_thread.join()

    raw = raw.strip()

    # Attempt 1: parse directly.
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Attempt 2: find the outermost { } block in case Claude added preamble text.
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            pass

    print("\n[Warning] Could not parse structured response — showing raw output.", file=sys.stderr)
    return {"explanation": raw, "extracted_text": ""}


def _media_type(path: Path) -> str:
    return {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
    }.get(path.suffix.lower(), "image/png")



# ── Incremental (per-image) pipeline ─────────────────────────────────────────────
#
# For long sessions, sending every image in one call is slow, costly, and can
# overflow the response (truncated JSON). Instead we read ONE image at a time,
# cache each result by content hash (so identical frames are never re-read),
# stitch the per-image text together locally, then make a single cheap text-only
# call for the overview. This is the Milestone 5 path used by the hotkey tool.

_NO_INVENTION_CLAUSE = (
    "REPORT ONLY WHAT YOU SEE. Every line you output must be visible in THIS image. Never add, complete, continue or "
    "recall lines from memory, even when you recognise the program, a copybook, a standard template or boilerplate; if the "
    "picture ends in the middle of a statement, stop there. Never fill in a line that is hidden, scrolled out or cut off, "
    "and never add a blank line, comment, END statement or closing bracket that is not on screen. "
)

EXTRACT_SYSTEM_PROMPT = (
    "You are a LITERAL OCR engine, not a programmer. Your ONLY job is to copy the exact "
    "characters visible on screen into text — like a photocopier. You do NOT understand or "
    "improve code; you transcribe it verbatim, mistakes included.\n"
    "CRITICAL — reproduce errors EXACTLY as shown, never fix them:\n"
    "  - If a line is missing a colon (e.g. `def add(a, b)` with no `:`), copy it WITHOUT the "
    "colon. Do NOT add one.\n"
    "  - If indentation is wrong or inconsistent, copy the exact wrong indentation "
    "space-for-space. Do NOT re-align it.\n"
    "  - If a bracket, quote, keyword, or name is misspelled or missing, copy it as-is.\n"
    "  - It is CORRECT and REQUIRED to output invalid, non-runnable code if that is what is "
    "on screen. Producing clean code from broken input is a FAILURE.\n"
    "Output PLAIN TEXT only — no Markdown: no # headings, no ``` code fences, no - bullets. "
    "FIXED-COLUMN SOURCE (COBOL, copybooks, JCL, BMS/assembler): every column is significant. Keep each line's characters in their exact columns, including sequence numbers in columns 1-6 and the indicator character in column 7 (* / - D) — these are part of the source, NOT an editor gutter. Never shift, re-align or trim leading spaces on these lines. Count spaces exactly, both leading spaces and runs of spaces inside a line (aligned PIC/VALUE clauses must land in the same column as on screen); in assembler/BMS keep continuation characters in the columns actually shown, even when nonstandard. Preserve observed Unicode characters and quotes. "
    + _LEGACY_FORMAT_CLAUSE +
    "Do NOT include the editor's line-number gutter, fold arrows, breakpoint dots, minimaps, "
    "scrollbars, tab bars, or status bars — only the content itself, keeping its own indentation. "
    "If several windows are visible, transcribe ONLY the primary code/document (the focused "
    "editor pane); ignore other windows, the dock, and menu bars. "
    "If a line is cut off at the screen edge or truly unreadable, transcribe what is visible and "
    "append the marker [CUT OFF] — never guess the hidden part. "
    + _NO_INVENTION_CLAUSE +
    "If there is no meaningful text, output nothing."
)

FINALIZE_SYSTEM_PROMPT = (
    "You are given the full text extracted from a sequence of screenshots that "
    "together form one document. Classify it and summarise it.\n"
    "Return ONLY a JSON object with exactly these keys:\n"
    '  "overview": a concise plain-English overview, leading with the content type. Describe only what the text contains; do not add what a program of this kind usually does.\n'
    '  "is_code": true if the content is primarily source code, otherwise false.\n'
    '  "language": if code, the programming language name (e.g. "Python", "C++", '
    '"C#", "JavaScript"); otherwise "".\n'
    '  "extension": if code, the conventional source-file extension WITHOUT a dot '
    '(e.g. "py", "cpp", "cs", "js"); otherwise "".\n'
    "Return only the raw JSON object — no code fences, no commentary."
)


_FIXED_COLUMN_CLAUSE = (
    "FIXED-COLUMN SOURCE (COBOL, copybooks, JCL, BMS/assembler): every column is significant. Keep each line's characters in their exact columns, including sequence numbers in columns 1-6 and the indicator character in column 7 (* / - D) — these are part of the source, NOT an editor gutter. Never shift, re-align or trim leading spaces on these lines. Count spaces exactly, both leading spaces and runs of spaces inside a line (aligned PIC/VALUE clauses must land in the same column as on screen); in assembler/BMS keep continuation characters in the columns actually shown, even when nonstandard. Preserve observed Unicode characters and quotes. "
)



_PANE_CLAUSE = (
    "Do NOT include the editor's line-number gutter, fold arrows, breakpoint dots, minimaps, "
    "scrollbars, tab bars, or status bars \u2014 only the content itself. The editor's own text is never source: "
    "skip the status bar under the code (for example 'Ln 150, Col 12', 'Spaces: 4', 'UTF-8', 'LF'), file tab "
    "titles and breadcrumbs, even when they sit directly under the last line of code. If several windows are "
    "visible, transcribe ONLY the primary focused editor pane; ignore other windows, the dock, and "
    "menu bars. If a line is cut off at the screen edge or truly unreadable, transcribe what is "
    "visible and end that line's string with the marker [CUT OFF] \u2014 never guess the hidden part. "
    + _NO_INVENTION_CLAUSE
)

EXTRACT_JSON_SYSTEM_PROMPT = (
    "You are a LITERAL OCR engine, not a programmer. Copy the exact characters visible on "
    "screen \u2014 like a photocopier. You do NOT understand or improve code; you transcribe it "
    "verbatim, mistakes included.\n"
    "Return ONLY a JSON object with these two keys:\n"
    '  "raw_transcription": an array of strings, ONE per visible line, each copied EXACTLY as '
    "shown \u2014 preserve wrong indentation space-for-space, keep missing colons/brackets/quotes, "
    "keep misspellings. Never add, remove, or re-align anything. Producing clean, runnable code "
    "from broken input is a FAILURE.\n"
    '  "corrections_applied": an array noting anything that looked WRONG or suspicious \u2014 one '
    'object per item: {"line": <1-based index into raw_transcription>, "saw": <the exact text as '
    'written>, "suggested": <what you think it should be>}. This is where your instinct to fix '
    "things goes: note it HERE, but do NOT change raw_transcription. Empty array if nothing looked "
    "off.\n"
    + _FIXED_COLUMN_CLAUSE
    + _LEGACY_FORMAT_CLAUSE +
    _PANE_CLAUSE +
    'If there is no meaningful text, return {"raw_transcription": [], "corrections_applied": []}.\n'
    'Also return a third key "line_numbers": when the editor shows a line-number gutter, an array with the gutter '
    "number of each entry of raw_transcription (same length and order; null for a row with no number, such as the "
    "continuation of a word-wrapped line). Use [] when no line numbers are visible. These numbers go ONLY in "
    "line_numbers, never in raw_transcription. COBOL/RPG sequence numbers typed in the source are text, not line numbers."
)


EXTRACT_PLAIN_SYSTEM_PROMPT = (
    "You are a LITERAL OCR engine, not a programmer. Copy the exact characters visible on screen, like a "
    "photocopier. You do NOT understand or improve code; you transcribe it verbatim, mistakes included.\n"
    "Output ONLY the transcription as plain text: one output line per visible line, each copied EXACTLY as shown. "
    "Preserve wrong indentation space-for-space, keep missing colons/brackets/quotes and misspellings. Never add, "
    "remove, or re-align anything. No JSON, no code fences, no commentary, no corrections.\n"
    + _FIXED_COLUMN_CLAUSE
    + _LEGACY_FORMAT_CLAUSE
    + _PANE_CLAUSE
    + "If there is no meaningful text, output nothing."
)

READER = _os.environ.get("CODESNAP_READER", "plain").lower()
FALLBACK_MAX_TOKENS = int(_os.environ.get("CODESNAP_FALLBACK_MAX_TOKENS", "16384"))   # the Sonnet re-read of a long frame
PLAIN_MODEL = _os.environ.get("CODESNAP_PLAIN_MODEL", "claude-haiku-5-5")  # bake-off 10/07: 99.5% content, 0.19 extra lines/frame on 144 frames; Opus re-reads flagged lines
PLAIN_MAX_BAD = float(_os.environ.get("CODESNAP_PLAIN_MAX_BAD", "0.10"))
PLAIN_REQUIRE_CALIBRATION = _os.environ.get("CODESNAP_PLAIN_REQUIRE_CALIBRATION", "1") != "0"




def _recover_transcription_array(text: str):
    """Recover only fully decoded source strings from an interrupted JSON reply."""
    match = _re.search(r'"raw_transcription"\s*:\s*\[', text)
    if not match:
        return None
    decoder, lines, offset = json.JSONDecoder(), [], match.end()
    while offset < len(text):
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset >= len(text) or text[offset] == ']':
            break
        try:
            value, end = decoder.raw_decode(text, offset)
        except json.JSONDecodeError:
            break
        if not isinstance(value, str):
            break
        lines.append(value)
        offset = end
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset >= len(text) or text[offset] != ',':
            break
        offset += 1
    return lines


def _normalize_extract(text: str) -> dict:
    """Turn the model's reply into {'raw': <verbatim text>, 'corrections': [ ... ]}.

    Accepts the structured JSON (raw_transcription line-array + corrections_applied[]).
    Falls back to treating the whole reply as raw text so extraction never hard-fails.
    """
    data = _parse_json(text)
    if not isinstance(data, dict) or "raw_transcription" not in data:
        recovered = _recover_transcription_array(text)
        if recovered is not None:
            if not recovered:
                raise ValueError("The structured screenshot response was incomplete and contained no complete source lines.")
            return {"raw": "\n".join(recovered).strip("\n"), "corrections": [], "recovered": True}
        return {"raw": text.strip("\r\n"), "corrections": []}
    rt = data.get("raw_transcription", "")
    raw = "\n".join(str(x) for x in rt) if isinstance(rt, list) else str(rt)
    corr = data.get("corrections_applied", [])
    corr = [c for c in corr if isinstance(c, dict)] if isinstance(corr, list) else []
    nums = data.get("line_numbers") or []
    rejected = 0
    if isinstance(rt, list) and isinstance(nums, list) and len(nums) == len(rt):
        # keep the numbers aligned with raw after the blank lines at either end are trimmed
        lines = [str(x) for x in rt]
        while lines and not lines[0].strip():
            lines.pop(0)
            nums = nums[1:]
        while lines and not lines[-1].strip():
            lines.pop()
            nums = nums[:-1]
        from core.verify import valid_numbers
        raw_n = len([n for n in nums if n is not None])
        nums = valid_numbers(nums, lines)
        if raw_n and not nums:
            rejected = raw_n
    else:
        nums = []
    out = {"raw": raw.strip("\n"), "corrections": corr, "numbers": nums,
           "numbers_seen": "line_numbers" in data, "numbers_rejected": rejected}
    return out


EXTRACT_INDENT_SYSTEM_PROMPT = (
    "You are a LITERAL OCR engine, not a programmer. Copy the exact characters visible on "
    "screen \u2014 like a photocopier. You do NOT understand or improve code.\n"
    "Return ONLY a JSON object with these two keys:\n"
    '  "raw_transcription": an array with ONE object per visible line: '
    '{"indent": <the EXACT number of leading space characters on that line, COUNTED off the '
    'screen \u2014 not what you think it should be>, "text": <the rest of the line after the '
    "leading spaces, copied verbatim, mistakes included>}. Count indentation like counting dots; "
    "do NOT round it to a 'correct' value. If a line is blank, use indent 0 and text \"\".\n"
    '  "corrections_applied": an array of {"line": <1-based index>, "saw": <exact text>, '
    '"suggested": <what you think it should be>} for anything that looked wrong \u2014 your outlet; '
    "do NOT change raw_transcription. Empty array if nothing looked off.\n"
    "FIXED-COLUMN SOURCE (COBOL, copybooks, JCL, BMS/assembler): every column is significant. Keep each line's characters in their exact columns, including sequence numbers in columns 1-6 and the indicator character in column 7 (* / - D) — these are part of the source, NOT an editor gutter. Never shift, re-align or trim leading spaces on these lines. Count spaces exactly, both leading spaces and runs of spaces inside a line (aligned PIC/VALUE clauses must land in the same column as on screen); in assembler/BMS keep continuation characters in the columns actually shown, even when nonstandard. Preserve observed Unicode characters and quotes. "
    + _LEGACY_FORMAT_CLAUSE +
    "Ignore the editor's line-number gutter, fold arrows, minimaps, scrollbars, tabs, and status "
    "bars. Transcribe ONLY the primary focused editor pane. For a line cut off at the edge, end its "
    "text with [CUT OFF]. If there is no meaningful text, return "
    '{"raw_transcription": [], "corrections_applied": []}.'
)


def _normalize_extract_indent(text: str) -> dict:
    """Reconstruct raw from the indent-aware shape [{indent:int, text:str}, ...].

    Rebuilds each line as (indent spaces) + text. Falls back to the plain
    line-array normaliser, then to raw text, so it never hard-fails.
    """
    data = _parse_json(text)
    if not isinstance(data, dict) or "raw_transcription" not in data:
        return {"raw": text.strip("\r\n"), "corrections": []}
    rt = data.get("raw_transcription", [])
    lines = []
    for item in rt if isinstance(rt, list) else [rt]:
        if isinstance(item, dict):
            try:
                n = max(0, int(item.get("indent", 0) or 0))
            except (TypeError, ValueError):
                n = 0
            lines.append(" " * n + str(item.get("text", "")))
        else:
            lines.append(str(item))
    corr = data.get("corrections_applied", [])
    corr = [c for c in corr if isinstance(c, dict)] if isinstance(corr, list) else []
    return {"raw": "\n".join(lines).strip("\n"), "corrections": corr}


def extract_structured_indent(client, path: Path) -> dict:
    """Experimental (#2b): indent-aware extraction \u2014 the model reports leading-space
    COUNTS per line instead of reproducing indentation by feel. A/B this against
    extract_structured() on the fidelity eval before adopting."""
    b64 = base64.standard_b64encode(_robust.read_bytes(path)).decode()
    msg = client.messages.create(
        model=EXTRACT_MODEL,
        max_tokens=4096,
        system=EXTRACT_INDENT_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": _media_type(path), "data": b64}},
            {"type": "text", "text": "Transcribe this screenshot. Return only the JSON object."},
        ]}],
    )
    text = "".join(getattr(b, "text", "") for b in msg.content).strip()
    return _normalize_extract_indent(text)


def _accepts_temperature(model: str) -> bool:
    """Opus 5.5 rejects `temperature` with a 400; everything else keeps the A/B switch."""
    return not str(model or "").startswith("claude-opus-5-5")


def extract_json(client, path: Path, *, calibration=None) -> dict:
    """Send ONE image; return {'raw': verbatim text, 'corrections': [ {line, saw, suggested} ]}.

    Asking for the transcription as a JSON array of line strings nudges the model into
    copy-strings mode (not write-code mode), and the corrections_applied[] list gives its
    urge to 'fix' broken code somewhere to go \u2014 so raw stays faithful. raw is what the
    compiler checks; corrections is an advisory second signal for the report.
    """
    b64 = base64.standard_b64encode(_robust.read_bytes(path)).decode()
    temp = _os.environ.get("CODESNAP_EXTRACT_TEMPERATURE")   # A/B switch for the fidelity evals; unset = API default
    if temp and not _accepts_temperature(EXTRACT_MODEL):
        temp = None   # newer models reject sampling parameters outright
    msg = client.messages.create(
        model=EXTRACT_MODEL,
        max_tokens=8192,
        **({"temperature": float(temp)} if temp else {}),
        system=EXTRACT_JSON_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": _media_type(path), "data": b64}},
            {"type": "text", "text": "Transcribe this screenshot. Return only the JSON object."},
        ]}],
    )
    if getattr(msg, "stop_reason", None) == "max_tokens":
        raise ValueError("Screenshot transcription was truncated; the frame must be read again before accepting the file.")
    text = "".join(getattr(b, "text", "") for b in msg.content).strip("\r\n")
    out = _normalize_extract(text)
    out['observed_raw'] = out['raw']
    out['raw'],out['verify'],out['respaced_lines'] = measured_frame(client,path,out['raw'],calibration=calibration)
    out["verify"]["numbers"] = out.get("numbers") or []
    out["verify"]["numbers_seen"] = out.get("numbers_seen", False)          # did the model return the key at all?
    out["verify"]["numbers_rejected"] = out.get("numbers_rejected", 0)      # numbers returned but not consistent
    return out


def _plain_unverified(out: dict):
    verify = out["verify"]
    rows = [s for s, l in zip(verify.get("status") or [], out["raw"].split("\n")) if l.strip()]
    bad = sum(1 for s in rows if s in ("mismatch", "unchecked"))
    return "unverified" if rows and bad / len(rows) > PLAIN_MAX_BAD else None


def extract_plain(client, path: Path, *, calibration=None, model=None, max_tokens=8192):
    """Plain-lines read (default PLAIN_MODEL), then the same pixel spacing and verification as the JSON path.
    Returns (result, None) or (None, reason) when the frame must go to the next reader."""
    model = model or PLAIN_MODEL
    from core import spacing
    if PLAIN_REQUIRE_CALIBRATION:
        with spacing.frame(path, calibration) as (_, origin, _evidence):
            if origin is None:
                return None, "uncalibrated"
    b64 = base64.standard_b64encode(_robust.read_bytes(path)).decode()
    msg = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=EXTRACT_PLAIN_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": _media_type(path), "data": b64}},
            {"type": "text", "text": "Transcribe this screenshot as plain text."},
        ]}],
    )
    if getattr(msg, "stop_reason", None) == "max_tokens":
        return None, "truncated"
    text = "".join(getattr(b, "text", "") for b in msg.content).strip("\r\n")
    raw = "\n".join(l for l in text.splitlines() if not l.strip().startswith("```")).strip("\n")
    if not raw.strip():
        return None, "empty"
    out = {"raw": raw, "observed_raw": raw, "corrections": []}
    out["raw"], out["verify"], out["respaced_lines"] = measured_frame(client, path, raw, calibration=calibration)
    out["verify"].update(numbers=[], numbers_seen=False, numbers_rejected=0, reader=model)
    reason = _plain_unverified(out)
    return (None, reason) if reason else (out, None)


def extract_structured(client, path: Path, *, calibration=None) -> dict:
    """One screenshot -> {'raw', 'corrections', 'verify', ...}. With CODESNAP_READER=plain (the default) the frame is
    read by PLAIN_MODEL (Haiku) first. If that read errors, is cut off or is not trustworthy, READ_MODEL (Sonnet) reads
    it as plain lines too, with a larger output limit. Only when that also fails does the JSON reader (EXTRACT_MODEL) run."""
    reasons = []
    if READER == "plain":
        for model, limit in ((PLAIN_MODEL, 8192), (READ_MODEL, FALLBACK_MAX_TOKENS)):
            try:
                out, reason = extract_plain(client, path, calibration=calibration, model=model, max_tokens=limit)
            except Exception as exc:
                out, reason = None, "error:" + type(exc).__name__
            if out is not None:
                if reasons:
                    out.setdefault("verify", {})["reader_fallback"] = "; ".join(reasons)
                return out
            reasons.append(f"{model}: {reason}")
            if reason == "uncalibrated":
                break   # the frame's calibration does not depend on the model; the next plain read would stop here too
    result = extract_json(client, path, calibration=calibration)
    if reasons:
        result.setdefault("verify", {})["reader_fallback"] = "; ".join(reasons)
    return result


def _left_edge_cut(raw):
    """A row with nothing visible before the marker, away from the top and bottom of the frame.

    Rows clipped by the top or bottom of the screenshot also read as a bare marker, but they say nothing
    about the left edge, so they must not discard the measured margin for the whole frame."""
    rows = raw.splitlines()
    first = next((i for i, r in enumerate(rows) if r.strip()), 0)
    last = max((i for i, r in enumerate(rows) if r.strip()), default=0)
    return any(r.lstrip().startswith('[CUT OFF]') and first + 3 <= i <= last - 3 for i, r in enumerate(rows))


def measured_frame(client,path,raw,*,calibration=None):
    """One spacing path for fresh OCR, cached frames and saved rebuilding."""
    from core import spacing, colfix
    from core.text import literal_continuations
    with spacing.frame(path,calibration) as (image,origin,evidence):
        if _left_edge_cut(raw):
            origin=None
            evidence.update(calibrated=False,reason='The left edge is cut off; source column one is not visible.')
        if not _left_edge_cut(raw):
            auto=spacing.anchored_origin(image,raw)
            if auto is not None and origin is not None:
                pitch=(evidence.get('calibration') or {}).get('pitch') or 9
                if abs(auto-origin)<0.5*pitch:
                    auto=None
                else:
                    origin=None
            if auto is not None:
                origin=auto
                evidence.update(calibrated=True,reason='',auto=True,calibration={'source_x':auto,'box':[0,0]+list(__import__('PIL.Image',fromlist=['Image']).open(image).size)})
        try:
            raw=colfix.restore_blank_lines(image,raw)
        except Exception:  # noqa: BLE001 - measuring is an extra; the reading stands
            pass
        fixed,changed=(colfix.respace(image,raw,source_x=origin) if origin is not None else colfix.respace(image,raw)) if _os.environ.get('CODESNAP_COLUMN_FIX','1')!='0' else (raw,0)
        verified=verify_screenshot(client,image,fixed,source_x=origin)
        result=verified.pop('text')
        try:
            for i in colfix.cut_rows(image,result):
                verified['status'][i]='cut'     # a fuller view of the same line in another screenshot outranks this
        except Exception:  # noqa: BLE001
            pass
        protected=literal_continuations(result)
        shifted=set(verified.pop('relative_only',[]))
        evidence['line_status']=[('literal' if i in protected or '\t' in line else
            'measured' if evidence['calibrated'] and i not in shifted and verified['status'][i] in ('verified','reread') else
            'relative' if verified['status'][i] in ('verified','reread') else 'unmeasured')
            if line.strip() else '' for i,line in enumerate(result.split('\n'))]
        if evidence.get('calibrated') and origin is not None:
            evidence['lead_px']=colfix.leads(image,result,source_x=origin)
        verified['spacing']=evidence
        verified['image']=str(path)
        return result,verified,changed


REREAD_SYSTEM_PROMPT = (
    "You are a LITERAL OCR engine. Each image is ONE line of source code cut from an editor screenshot and zoomed in. "
    "Copy every visible character of that line exactly, mistakes included; count repeated characters (------, ======, "
    "spaces) exactly. Return ONLY a JSON object: {\"lines\": [{\"text\": <the line>, \"overlay\": <true if a mouse "
    "pointer, text cursor or selection box covers part of the text, else false>}, ...]}, one entry per image, in order."
)
REREAD_MAX = 24


KIND_PROMPT = (
    "Look at this screenshot and answer with one word.\n"
    "code: it shows source code, SQL, a config or data file, a log, or other text as it appears in an editor, IDE, "
    "terminal session or file viewer.\n"
    "screen: it shows a running application's user interface: a web page, a desktop or mobile form, a dialog, or a "
    "mainframe/green-screen terminal form with fields and labels.\n"
    "Answer code or screen.")


def is_fatal_api_error(exc) -> bool:
    """True for errors a retry cannot fix (bad key, bad request, no permission) so callers surface them."""
    try:
        import anthropic
        return isinstance(exc, (anthropic.AuthenticationError, anthropic.BadRequestError, anthropic.PermissionDeniedError))
    except Exception:  # noqa: BLE001
        return False


def detect_kind(client, path: Path) -> str:
    """Whether a capture shows code or an application screen, from its first frame ("code" when unsure)."""
    try:
        b64 = base64.standard_b64encode(_robust.read_bytes(path)).decode()
        msg = client.messages.create(model=TEXT_MODEL, max_tokens=5, messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": _media_type(path), "data": b64}},
            {"type": "text", "text": KIND_PROMPT}]}])
        word = "".join(getattr(b, "text", "") for b in msg.content).strip().lower()
        return "screen" if word.startswith("screen") else "code"
    except Exception as exc:  # noqa: BLE001 - a failed guess falls back to reading it as code
        if is_fatal_api_error(exc):
            print(f"(auto-detect failed, reading as code: {type(exc).__name__}: {exc})", file=sys.stderr)
        return "code"


def _shifted_origin_rows(path, raw, chk, source_x, min_gain=5) -> set:
    """Rows to count as verified when the calibrated column one does not fit this screenshot. The editor can shift sideways between
    screenshots (a gutter that grows a digit, a horizontal scroll); every row then sits a column from where the calibration puts
    it, and each correct line reads as a character mismatch (and would be sent for a paid re-read). When the rows' own geometry
    explains far more lines than the calibration does, the lines that only the geometry verifies are returned. They are verified
    against the screenshot but not against column one: the caller must not call their spacing measured."""
    from core import colfix
    if source_x is None or not chk.get("grid") or _os.environ.get("CODESNAP_ORIGIN_CHECK", "1") == "0":
        return set()
    try:
        relative = colfix.check(path, raw)
    except Exception:  # noqa: BLE001 - an extra check; the calibrated verdict stands
        return set()
    if not relative.get("grid"):
        return set()
    good = lambda r: sum(1 for st in r["status"] if st == "verified")
    if good(relative) - good(chk) < min_gain or good(chk) > 0.5 * good(relative):
        return set()
    # a line that runs to the right edge of the picture may be clipped there and read as far as it goes; only the calibrated check
    # (which saw its length disagree with the rows) can be trusted about it
    lines = raw.split("\n")
    try:
        from PIL import Image
        edge = Image.open(path).size[0] - 3 * float(relative.get("pitch") or 10.0) - float(relative.get("x0") or 0)
    except Exception:  # noqa: BLE001
        edge = None
    pitch = float(relative.get("pitch") or 10.0)
    reaches = lambda i: edge is not None and len(lines[i].rstrip()) * pitch >= edge
    return {i for i, (a, b) in enumerate(zip(chk["status"], relative["status"]))
            if a == "mismatch" and b == "verified" and not reaches(i)}


def verify_screenshot(client, path: Path, raw: str, *, source_x=None) -> dict:
    """Check every transcribed line against the pixels (core.colfix.check). Lines whose pixels show a different
    character count are fixed for free when only the spacing was wrong; otherwise only those lines are cropped, zoomed
    and read again, and a re-read is kept only if it now matches the pixels. Returns
    {"text", "grid", "status": [per line], "reread": n}. Never raises: a failed check leaves the lines "unchecked"."""
    from core import capture_gate, colfix
    capture_gate.wait()
    lines = raw.split("\n")
    try:
        chk = colfix.check(path, raw, source_x=source_x) if source_x is not None else colfix.check(path, raw)
    except Exception:  # noqa: BLE001
        return {"text": raw, "grid": False, "status": ["" if not l.strip() else "unchecked" for l in lines],
                "reread": 0, "absolute_columns": False}
    status, rows = chk["status"], chk["rows"]
    relative_only = _shifted_origin_rows(path, raw, chk, source_x)
    for i in relative_only:
        status[i] = "verified"
        rows.pop(i, None)
    from core.text import literal_continuations
    protected = literal_continuations(raw)
    todo = {}
    for i, row in rows.items():
        if i in protected or '\t' in lines[i]:
            continue  # A pixel spacing repair cannot rewrite a literal body or guess tab stops.
        fixed = colfix.accept_reread(lines[i], row)
        if fixed is not None and max(abs(a - b) for a, b in zip(colfix._starts(fixed), colfix._starts(lines[i]))) <= colfix.MAX_SHIFT:
            lines[i], status[i] = fixed, "verified"
        else:
            todo[i] = row
    n_re = 0
    if todo and client is not None and _os.environ.get("CODESNAP_REREAD", "1") != "0":
        items = list(todo.items())[:REREAD_MAX]
        for k in range(0, len(items), 12):
            batch = dict(items[k:k + 12])
            try:
                crops = colfix.crop_rows(path, batch, x0=chk.get("x0", 0), pitch=chk.get("pitch", 10.0))
                content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                        "data": base64.standard_b64encode(c).decode()}} for c in crops]
                content.append({"type": "text", "text": f"{len(crops)} images. Return only the JSON object."})
                msg = client.messages.create(model=EXTRACT_MODEL, max_tokens=2048, system=REREAD_SYSTEM_PROMPT,
                                             messages=[{"role": "user", "content": content}])
                data = _parse_json("".join(getattr(b, "text", "") for b in msg.content).strip()) or {}
                got = data.get("lines") if isinstance(data, dict) else None
            except Exception:  # noqa: BLE001 - the re-read is an extra; the first read stands
                got = None
            if not isinstance(got, list):
                continue
            for (i, row), g in zip(batch.items(), got):
                text = str(g.get("text", "")) if isinstance(g, dict) else str(g)
                fixed = colfix.accept_reread(text, row)
                if fixed is not None:
                    status[i] = "reread"
                    lines[i] = fixed
                    n_re += 1
                elif isinstance(g, dict) and g.get("overlay") and text.split() == lines[i].split():
                    status[i] = "confirmed"      # a pointer over the text explains the pixels; both reads agree
    return {"text": "\n".join(lines), "grid": chk["grid"], "status": status, "reread": n_re,
            "absolute_columns": chk.get("absolute_columns", False), "relative_only": sorted(relative_only)}


def extract_legacy(client, path: Path) -> str:
    """Pre-#2 extraction: the old text-only prompt (no JSON, no corrections outlet).
    Kept ONLY so the fidelity eval can measure a true before/after against #2."""
    b64 = base64.standard_b64encode(_robust.read_bytes(path)).decode()
    msg = client.messages.create(
        model=EXTRACT_MODEL,
        max_tokens=4096,
        system=EXTRACT_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": _media_type(path), "data": b64}},
            {"type": "text", "text": "Extract the text from this screenshot as Markdown."},
        ]}],
    )
    return "".join(getattr(b, "text", "") for b in msg.content).strip()


def extract_one(client, path: Path) -> str:
    """Return just the verbatim text of ONE image (thin wrapper over extract_structured).

    For callers that only need the text (single-agent path, background cache). The
    structured prompt still improves fidelity here even though corrections are dropped.
    """
    return extract_structured(client, path)["raw"]


def _parse_json(raw: str) -> dict:
    """Best-effort JSON parse: direct, then the outermost { } block."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            pass
    return None


from core.limits import fit_text


def synthesize_final(client, full_text: str) -> dict:
    """One cheap text-only call: classify the document AND summarise it.

    Returns {"overview", "is_code", "language", "extension"}.
    """
    fallback = {"overview": "", "is_code": False, "language": "", "extension": ""}
    if not full_text.strip():
        return fallback
    msg = client.messages.create(
        model=TEXT_MODEL,
        max_tokens=1024,
        system=FINALIZE_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": fit_text(full_text)}],
    )
    raw = "".join(getattr(b, "text", "") for b in msg.content).strip()
    data = _parse_json(raw)
    if not isinstance(data, dict):
        # Couldn't parse (or not an object) — keep the raw text as the overview, treat as non-code.
        return {**fallback, "overview": raw}
    return {
        "overview": str(data.get("overview", "")).strip(),
        "is_code": bool(data.get("is_code", False)),
        "language": str(data.get("language", "")).strip(),
        "extension": str(data.get("extension", "")).strip().lstrip(".").lower(),
    }


import difflib as _difflib


_SEQNO = _re.compile(r"^\s*(\d{6})")
_SOURCE_LABEL = _re.compile(r"(?:\d{2,}-[\w-]+\.|[A-Za-z_][\w]*:)")


_DASH_RUN_ANY = _re.compile(r"[-\u2013\u2014\u2500-\u257f=]+")
_DASH_RUN = _re.compile(r"[-\u2013\u2014\u2500]{3,}")


def _sim(x: str, y: str) -> float:
    # two COBOL lines with different sequence numbers are different lines, however alike the code
    mx, my = _SEQNO.match(x), _SEQNO.match(y)
    if mx and my and mx.group(1) != my.group(1):
        return 0.0
    x, y = x.replace("[CUT OFF]", "").strip(), y.replace("[CUT OFF]", "").strip()
    if x == y:
        return 1.0
    # Repeated legacy blocks often differ only in a receipt code, amount or
    # paragraph number. Similar typography is not proof that they are one line.
    if _re.findall(r"\d+", x) != _re.findall(r"\d+", y):
        return 0.0
    if _re.fullmatch(r"[\w-]+\.", x) and _re.fullmatch(r"[\w-]+\.", y):
        return 0.0
    sql_object = r'(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|(?:UNIQUE\s+)?INDEX)|INSERT\s+INTO)\s+([\w."\[\]]+)'
    sx, sy = _re.match(sql_object, x, _re.I), _re.match(sql_object, y, _re.I)
    if sx and sy and sx.group(1).upper() != sy.group(1).upper():
        return 0.0
    sx, sy = _re.search(r'\bFROM\s+([\w."\[\]]+)', x, _re.I), _re.search(r'\bFROM\s+([\w."\[\]]+)', y, _re.I)
    if sx and sy and sx.group(1).upper() != sy.group(1).upper():
        return 0.0
    # a divider or banner is read with a different number or kind of dashes on each screenshot ('# -- Core ----' for
    # '# ── Core ──────'): the run of dashes is one mark, not as many characters as it is long
    if _DASH_RUN.search(x) or _DASH_RUN.search(y):
        x, y = _DASH_RUN_ANY.sub("-", x), _DASH_RUN_ANY.sub("-", y)
    return _difflib.SequenceMatcher(None, x, y).ratio()


def _mostly_contained(b: list, merged: list) -> bool:
    """True if every non-blank line of b already appears exactly in merged —
    i.e. b is a re-capture of content we already have, so it adds nothing."""
    # OCR may add whitespace immediately after a legacy comment indicator.
    norm = lambda line: _re.sub(r'^\*\s+', '* ', line.replace('[CUT OFF]', '').strip())
    bl = [norm(l) for l in b if l.strip()]
    if not bl:
        return True
    ms = [norm(l) for l in merged if l.strip()]
    if not ms or len(bl) > len(ms):
        return False
    # b must reappear as a contiguous run, not just as lines scattered through merged —
    # otherwise a short last frame ("    }" / "end-proc;") is thrown away as "already seen"
    sticky = _re.compile(r"(?:[\w-]+:\s*(?:PROC|PROCEDURE)\b.*|DCL\s+1\s+\w+[,;]?|SELECT\s*\(.*)", _re.I)
    runs = [bl]
    # editors with sticky scroll pin the enclosing header on top of the screen, away from the lines that follow it
    if len(bl) > 4 and sticky.fullmatch(bl[0]) and bl[0] in ms:
        runs.append(bl[1:])
    for run in runs:
        for o in range(len(ms) - len(run) + 1):
            # A frame cannot be discarded when even one of its source lines is new.
            if all(x == y for x, y in zip(run, ms[o:o + len(run)])):
                return True
    return False


_FENCE_RE = _re.compile(r"```[^\n`]*\n(.*?)```", _re.S)
# leading line-number gutter: digits, an optional gutter glyph (Eclipse fold marker,
# middot, colon), then whitespace — e.g. "12  ", "5⊖ ", "3: "
_GUTTER_RE = _re.compile(r"^[ \t]*\d{1,4}(?!\d)[ \t\u00b7:.\u2296\u2299\u25cb\u2d54]?[ \t]+")


# capturing form: leading ws (group1) + line number (group2) + optional gutter glyph (group3)
_GUTTER_CAP = _re.compile(r"^([ \t]*)(\d{1,4})(?!\d)([ \t\u00b7:.\u2296\u2299\u25cb\u2d54]?)")


def _strip_gutter(text: str) -> str:
    """Remove an editor's line-number gutter WITHOUT destroying the code's own
    indentation. The old approach greedily ate the number and every space after
    it, which flattened nesting (turning '5    def' into 'def') and left bare
    numbers on blank lines. Instead we blank the gutter field in place (preserving
    column positions) and then dedent, so the gutter width falls away uniformly
    while each line's real indentation survives. Only fires when most non-blank
    lines look gutter-numbered, so ordinary code is untouched."""
    import textwrap
    from core.text import literal_continuations
    if literal_continuations(text):
        return text  # Numeric literal/data rows cannot establish an editor gutter.
    lines = text.split("\n")
    matches = [_GUTTER_CAP.match(l) for l in lines]
    nonempty = [l for l in lines if l.strip()]
    hits = sum(1 for l, m in zip(lines, matches) if l.strip() and m)
    if not nonempty or hits < 0.6 * len(nonempty):
        return text
    out = []
    for l, m in zip(lines, matches):
        if m:
            end = m.end()                      # blank leading ws + number + glyph, keep width
            out.append(" " * end + l[end:])
        else:
            out.append(l)
    return textwrap.dedent("\n".join(out))


def _indent_score(t: str) -> int:
    return sum(len(l) - len(l.lstrip()) for l in t.splitlines())


def _dedup_best(items: list) -> list:
    """Collapse content duplicates, retaining the first observed spacing.

    More indentation is not stronger evidence; calibrated reconciliation and
    spacing-conflict reporting happen after positional frame alignment.
    """
    from core.text import normalized_line, literal_continuations
    groups, order = {}, []
    for c in items:
        protected = literal_continuations(c)
        key = tuple(line if i in protected else normalized_line(line) for i, line in enumerate(c.splitlines()))
        if not any(key):
            continue
        if key not in groups:
            groups[key] = c
            order.append(key)
    return [groups[k] for k in order]


_CODE_KW = _re.compile(
    r"^(public|private|protected|class|interface|abstract|import|package|def|function|"
    r"const|let|var|int|float|double|char|bool|void|static|final|return|new|struct|enum|"
    r"namespace|using|include|from|export|func|fn|type)\b")


def _strip_md_headers(text: str) -> str:
    """Drop Markdown ATX header lines a screen-reader adds over code — only when they're
    clearly code artifacts: a bare filename, a line starting with a code keyword, or text
    that appears in a real code line. Preserves ordinary comments and prose headers, and
    C preprocessor directives (which have no space after '#')."""
    lines = text.split("\n")
    from core.text import literal_continuations
    protected = literal_continuations(text)
    codeset = [l.strip() for l in lines if l.strip() and not l.lstrip().startswith("#")]
    out = []
    for index, l in enumerate(lines):
        if index in protected:
            out.append(l)
            continue
        m = _re.match(r"^\s*#{1,6}\s+(.+?)\s*$", l)
        if m:
            h = m.group(1).strip()
            is_file = bool(_re.match(r"^[\w./-]+\.[A-Za-z0-9]{1,5}$", h))
            is_kw = bool(_CODE_KW.match(h))
            # a header that repeats a real code line; a short code line (")", "else:") sitting inside an ordinary comment is not it
            in_code = len(h) > 4 and any(h in c or (len(c) > 4 and len(c) >= 0.6 * len(h) and c in h) for c in codeset)
            if is_file or is_kw or in_code:
                continue
        out.append(l)
    return "\n".join(out)



# Editors draw faint vertical indent-guide lines in the indentation; OCR reads them as
# pipes/box-drawing bars (e.g. "    |   return x;"). Strip them from the LEADING region
# only, so real code (bitwise |, F#/OCaml leading "|") is untouched.
_GUIDE_BOX = "\u2502\u2503\u2506\u2507\u250a\u250b\u254e\u254f\u00a6\u2551"


def _strip_indent_guides(text: str) -> str:
    """Blank indent-guide bars in the LEADING region. Box-drawing bars are always
    guides. An ASCII '|' is a guide only when it pads toward the next indent stop —
    i.e. it is followed by 2+ whitespace chars ("|   return"). A real leading '|'
    (F#/OCaml match arm) is "| Some": one space then code, so it is left intact."""
    out = []
    from core.text import literal_continuations
    protected = literal_continuations(text)
    for index, line in enumerate(text.split("\n")):
        if index in protected:
            out.append(line)
            continue
        j, n, buf, changed = 0, len(line), [], False
        while j < n:
            c = line[j]
            if c in " \t":
                buf.append(c); j += 1
            elif c in _GUIDE_BOX:
                buf.append(" "); j += 1; changed = True
            elif c == "|" and j + 2 < n and line[j + 1] in " \t" and line[j + 2] in " \t":
                buf.append(" "); j += 1; changed = True
            else:
                break
        out.append(("".join(buf) + line[j:]) if changed else line)
    return "\n".join(out)


# An editor's status bar read as the last line of a screenshot: "Ln 150, Col 12", "Spaces: 4", "UTF-8  LF". Source code
# does not contain these, so such a line at the edge of a frame is the editor, not the file.
_STATUS_BAR = _re.compile(r"\b(?:Ln|Line)\s+\d+\s*,\s*(?:Col|Column)\s+\d+|\b(?:Spaces|Tab Size):\s*\d+\b|"
                          r"\bUTF-?8\b.*\b(?:LF|CRLF)\b", _re.I)


def drop_status_bar(text: str) -> str:
    lines = text.split("\n")
    for _ in range(3):
        if lines and not lines[-1].strip():
            lines.pop()
        elif lines and _STATUS_BAR.search(lines[-1]):
            lines.pop()
        else:
            break
    while lines and _STATUS_BAR.search(lines[0]):
        lines.pop(0)
    return "\n".join(lines)


def clean_source(text: str, mode: str | None = None) -> str:
    return drop_status_bar(_clean_source(text, mode))


def source_mode(raw_parts: list) -> str | None:
    """Decide once, from all frames together, whether the source is fixed-column
    ("columns") or another column-sensitive format ("format"). A single mid-file frame
    of COBOL has no DIVISION headers, so judging frames one by one mis-cleaned them."""
    from core.cobol import is_column_sensitive
    from core.langpacks.formats import detect_format, looks_dedented_asm
    joined = "\n".join(_FENCE_RE.sub(lambda m: m.group(1), p or "") for p in raw_parts)
    if not joined.strip():
        return None
    if is_column_sensitive(joined):
        return "columns"
    # Markup and template bodies may contain real bars or apparent headings.
    # Preserve these rather than treating their text as editor decoration.
    if _re.search(r"^\s*(?:<\?xml\b|<!DOCTYPE\b|<[A-Za-z][\w:.-]*(?:\s[^>]*|/?)>|<%@|@page\b)", joined, _re.M | _re.I):
        return "format"
    if _re.search(r"^\s*\|\s+.+?->", joined, _re.M) and _re.search(r"\bmatch\b.+\bwith\b", joined):
        return "format"
    if detect_format(joined) or looks_dedented_asm(joined):
        return "format"
    return None


def _clean_source(text: str, mode: str | None = None) -> str:
    """Turn a raw OCR'd code extraction into compiler-ready source: unwrap markdown
    code fences (dropping ```lang, ``` and any # headers/prose outside them), remove
    an editor line-number gutter, and drop identical duplicate blocks. Faithful — it
    only strips transcription/formatting noise, never changes the code itself."""
    if not text or not text.strip():
        return text or ""
    # An explicit generic-language wrapper distinguishes numbered editor output
    # from BASIC's otherwise indistinguishable numbered assignment statements.
    if mode != 'columns' and _re.search(r'^\s*```(?:py|python|java|js|javascript|c|cpp|csharp|cs)\s*$', text, _re.M | _re.I):
        mode = 'plain'
    from core.cobol import is_column_sensitive
    if mode == "columns" or (mode is None and is_column_sensitive(_FENCE_RE.sub(lambda m: m.group(1), text))):
        blocks = _FENCE_RE.findall(text)
        text = "\n\n".join(blocks) if blocks else _re.sub(r"^[ \t]*```.*$", "", text, flags=_re.M)
        # Capture records observed source, including possibly invalid columns.
        # Compiler-format adapters must not silently rewrite that evidence.
        return text.strip("\n")
    from core.langpacks.formats import detect_format, looks_dedented_asm
    unfenced = _FENCE_RE.sub(lambda m: m.group(1), text)
    if mode == "format" or (mode is None and (detect_format(unfenced) or looks_dedented_asm(unfenced))):
        blocks = _FENCE_RE.findall(text)
        text = "\n\n".join(blocks) if blocks else _re.sub(r"^[ \t]*```.*$", "", text, flags=_re.M)
        return text.strip("\n")
    blocks = _FENCE_RE.findall(text)
    if blocks:
        cleaned = [_strip_gutter(b).strip("\n") for b in blocks]
        text = "\n\n".join(_dedup_best(cleaned) or cleaned)
    else:
        text = _re.sub(r"^[ \t]*```.*$", "", text, flags=_re.M)  # stray fence lines
        text = _strip_gutter(text)
    text = _strip_md_headers(text)
    text = _strip_indent_guides(text)
    return text.strip("\n")


def _duplicate_header_names(text: str) -> list:
    """The class or top-level function names that appear more than once (what _has_dup_headers reacts to)."""
    seen, dup = set(), []
    for l in text.splitlines():
        m = (_re.match(r"^\s*(?:public\s+|static\s+|final\s+|abstract\s+)*class\s+(\w+)", l)
             or _re.match(r"^(?:def|function|func|fn)\s+(\w+)", l))
        if m:
            if m.group(1) in seen and m.group(1) not in dup:
                dup.append(m.group(1))
            seen.add(m.group(1))
    return dup


def _has_dup_headers(text: str) -> bool:
    """True if the text repeats a class name or a top-level function name — a strong
    signal that frame-stitching mis-merged and duplicated a block."""
    classes, funcs = [], []
    for l in text.splitlines():
        mc = _re.match(r"^\s*(?:public\s+|static\s+|final\s+|abstract\s+)*class\s+(\w+)", l)
        if mc:
            classes.append(mc.group(1))
        mf = _re.match(r"^(?:def|function|func|fn)\s+(\w+)", l)  # module-level only (no indent)
        if mf:
            funcs.append(mf.group(1))
    return len(classes) != len(set(classes)) or len(funcs) != len(set(funcs))


def _fix_leading_indent(code: str) -> str:
    """A source file's first logical line can never be indented (Python raises
    'unexpected indent' at line 1). OCR sometimes adds a spurious leading indent
    to the top line \u2014 e.g. a module docstring picking up the editor's left
    margin. Strip it. Safe: no valid file starts indented, so this only removes a
    transcription artifact, never real structure."""
    lines = code.split("\n")
    for i, ln in enumerate(lines):
        if ln.strip() == "":
            continue
        rest = [l for l in lines[i + 1:] if l.strip()]
        # only a lone indented first line is an artifact; if the whole file is indented
        # (e.g. IBM i CL, labels in column 2) the indent is real source
        if ln[:1] in (" ", "\t") and (not rest or any(l[:1] not in (" ", "\t") for l in rest)):
            lines[i] = ln.lstrip()
        break
    return "\n".join(lines)


def merge_frames(raw_parts: list, metas: list | None = None):
    """Clean each frame (fences/gutters/dup blocks), collapse frames that are the
    same code (keeping the best-indented copy), stitch overlapping ones. Returns
    (merged_code, clean_parts). Safety net: if stitching duplicated a class/function
    (a mis-merge on messy OCR), fall back to the longest single frame with no such
    duplication — one clean copy beats tripled garbage."""
    code, parts, _, _ = merge_verified(raw_parts, metas)
    return code, parts


def _trim_unverified_edges(parts, metas, max_rows=3, min_verified=0.8):
    """Drop the rows at the top or bottom edge of a screenshot that the pixel check could not match, when the neighbouring
    screenshot shows the same place again. A row cut by the edge of the screen is read half-seen, sometimes as two rows, and
    such a row is in the text twice or wrong. The check only applies to a screenshot whose other rows were matched (so the check
    works on it), and only when the lines next to the dropped rows are also on the neighbouring screenshot (so the rows are not
    the only place the lines are shown)."""
    out = [p.split("\n") for p in parts]
    dropped = []
    key = lambda l: _re.sub(r"\s+", " ", l).strip()
    for k, lines in enumerate(out):
        status = (metas[k] or {}).get("status") if k < len(metas) else None
        if not isinstance(status, list) or len(status) != len(lines) or len(lines) < 12:
            continue
        verified = sum(1 for x in status if x in ("verified", "reread")) / len(lines)
        if verified < min_verified:
            continue
        for edge in ("tail", "head"):
            neighbour = k + 1 if edge == "tail" else k - 1
            if not 0 <= neighbour < len(out):
                continue
            n = 0
            seq = range(len(lines) - 1, -1, -1) if edge == "tail" else range(len(lines))
            for i in seq:
                if status[i] in ("unchecked", "cut") and lines[i].strip() and n < max_rows:
                    n += 1
                else:
                    break
            if not n:
                continue
            kept = lines[:len(lines) - n] if edge == "tail" else lines[n:]
            near = [key(l) for l in (kept[-3:] if edge == "tail" else kept[:3]) if len(_re.sub(r"\W", "", l)) >= 6]
            seen = {key(l) for l in out[neighbour]}
            if len(near) >= 2 and sum(1 for l in near if l in seen) >= 2:
                dropped.append((k, edge, n))
                total = len(lines)
                lines[:] = kept
                status[:] = status[:len(status) - n] if edge == "tail" else status[n:]
                # the per-line spacing evidence of this screenshot loses the same rows, or it no longer lines up with the text
                evidence = (metas[k] or {}).get("spacing") or {}
                for name in ("lead_px", "line_status"):
                    if isinstance(evidence.get(name), list) and len(evidence[name]) == total:
                        evidence[name] = evidence[name][:total - n] if edge == "tail" else evidence[name][n:]
    return ["\n".join(lines) for lines in out], dropped


def _vote_lines(final, parts, metas, min_ratio=0.85):
    """Settle each stitched line by what the screenshots that show it read. Every line of a file is on two to nine screenshots,
    and a misread (a comma read as a period, a zero for the letter O) is usually on one of them. A line is replaced only when
    the other readings of it outweigh the current one at least two to one, at least two screenshots agree on the replacement,
    and the replacement is nearly the same text (so a different line that was matched by position cannot win). Pixel-verified
    readings count double. Returns (final text, [(line number, old text, new text)])."""
    import collections
    from core import verify
    lines = final.split("\n")
    votes = [collections.Counter() for _ in lines]
    frames = [collections.defaultdict(set) for _ in lines]
    interior = [collections.Counter() for _ in lines]      # readings taken from a row that is not at a screenshot's edge
    for k, (part, meta) in enumerate(zip(parts, metas)):
        rows = part.split("\n")
        status = (meta or {}).get("status")
        status = status if isinstance(status, list) and len(status) == len(rows) else None
        filled = [n for n, r in enumerate(rows) if r.strip()]
        edge_rows = {filled[0], filled[-1]} if filled else set()
        for j, i in enumerate(verify._line_map(part, final, carry_replacements=True)):
            if i is None or not rows[i].strip() or "[CUT OFF]" in rows[i]:
                continue
            votes[j][rows[i].rstrip()] += 2.0 if status and status[i] in ("verified", "reread") else 1.0
            frames[j][rows[i].rstrip()].add(k)
            if i not in edge_rows:
                interior[j][rows[i].rstrip()] += 1
    changed = []
    for j, line in enumerate(lines):
        tally = votes[j]
        if len(tally) < 2 or not line.strip() or "[CUT OFF]" in line:
            continue
        mine = tally.get(line.rstrip(), 0.0)
        # The top and bottom row of a screenshot can be clipped by the edge (a Q loses its tail and reads as O, a hyphen is lost),
        # and the pixel check cannot tell: the clipped glyph is as wide as the whole one. When every reading of this line that
        # was kept came from an edge row, and the same line read from a row that is not at an edge is nearly the same text,
        # the whole reading wins even with one screenshot behind it.
        if mine and not interior[j].get(line.rstrip()):
            # Only a difference in the text counts: edge clipping loses part of a glyph, not the row's indentation, and an
            # indentation disagreement is settled by the pixel check and the usual vote.
            whole = [(interior[j][t], tally[t], t) for t in interior[j] if interior[j][t] and t.strip() != line.strip()
                     and _difflib.SequenceMatcher(None, line.strip(), t.strip(), autojunk=False).ratio() >= 0.75]
            if whole:
                _, _, best = max(whole)
                changed.append((j + 1, line, best))
                lines[j] = best
                continue
        # Two identical long lines in a row are rarely real source: a screenshot read a line twice and skipped its neighbour.
        # The repeated text then has no claim over a different reading of the same place, even a single one that ties it.
        twin = len(line.strip()) >= 25 and ((j + 1 < len(lines) and lines[j] == lines[j + 1]) or (j and lines[j] == lines[j - 1]))
        alternatives = [(w, t) for t, w in tally.items() if t != line.rstrip()
                        and _difflib.SequenceMatcher(None, line.strip(), t.strip(), autojunk=False).ratio() >= (0.7 if twin else min_ratio)]
        if not alternatives:
            continue
        weight, best = max(alternatives)
        enough = (weight >= mine and len(frames[j][best]) >= 1) if twin else (weight >= 2 * max(mine, 1.0) and len(frames[j][best]) >= 2)
        if enough:
            changed.append((j + 1, line, best))
            lines[j] = best
    return "\n".join(lines), changed


def _statement_rows(lines):
    """[(line index, indent mod 4)] for each COBOL statement line (area B, not a comment): statements sit at steps of four."""
    out = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if len(line) < 8 or not stripped or line[6:7] == "*" or stripped.startswith("*"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent >= 11:
            out.append((i, indent % 4))
    return out


def _align_frame_columns(parts, min_run=8, min_file=60):
    """Move left by one column the stretches of a screenshot that were read one column to the right of the file's own pattern.
    The editor can shift sideways by a column between screenshots (a small horizontal scroll), and the pixel check then agrees
    with the read, because the text really sits there on that screen. COBOL statements sit at steps of four from the margin, so
    when the file as a whole shares one indent remainder and eight or more statements in a row on a screen have the next one,
    that stretch is off by one column and the file is not. The stretch is taken back over the lines just above its first
    statement (a paragraph name or division line), and forward to the end of the screen when no normal statement follows.
    Returns (parts, [(screen index, first line, last line)])."""
    import collections
    split = [p.split("\n") for p in parts]
    rows = [_statement_rows(lines) for lines in split]
    pooled = collections.Counter(r for one in rows for _, r in one)
    total = sum(pooled.values())
    if total < min_file:
        return parts, []
    major, count = pooled.most_common(1)[0]
    if count / total < 0.85:
        return parts, []
    bad = (major + 1) % 4
    out, moved = [], []
    for k, (lines, one) in enumerate(zip(split, rows)):
        regions, i = [], 0
        while i < len(one):
            if one[i][1] != bad:
                i += 1
                continue
            j = i
            while j + 1 < len(one) and one[j + 1][1] == bad:
                j += 1
            if j - i + 1 >= min_run:
                start = one[i - 1][0] + 1 if i else 0
                end = len(lines) - 1 if j == len(one) - 1 else one[j][0]
                regions.append((start, end))
            i = j + 1
        for start, end in regions:
            for n in range(start, end + 1):
                if lines[n].startswith(" "):
                    lines[n] = lines[n][1:]
            moved.append((k, start + 1, end + 1))
        out.append("\n".join(lines))
    return out, moved


def _align_indent_grid(parts, min_run=8, min_lines=60, min_share=0.95):
    """The same repair for source with an ordinary indentation step (two or four spaces): a stretch of a screenshot read one
    column to the left or right of the file's own grid. The file must be almost entirely on a grid of 2 or 4 (95% of its
    indented lines), and the stretch must be eight or more consecutive indented lines that are ALL one column off it, so a
    single hand-aligned continuation line is never touched. Lines with tabs and lines at column one are left alone.
    Returns (parts, [(screen index, first line, last line)])."""
    import collections
    split = [p.split("\n") for p in parts]
    rows = []
    for lines in split:
        one = []
        for i, line in enumerate(lines):
            indent = len(line) - len(line.lstrip(" "))
            if line.strip() and "\t" not in line and indent > 0 and not line.lstrip().startswith(("*", "[CUT OFF]")):
                one.append((i, indent))
        rows.append(one)
    flat = [ind for one in rows for _, ind in one]
    if len(flat) < min_lines:
        return parts, []
    unit = next((u for u in (4, 2) if sum(1 for x in flat if x % u == 0) / len(flat) >= min_share), None)
    if unit is None:
        return parts, []
    moved, out = [], []
    for k, (lines, one) in enumerate(zip(split, rows)):
        i = 0
        while i < len(one):
            rem = one[i][1] % unit
            if rem not in (1, unit - 1):
                i += 1
                continue
            j = i
            while j + 1 < len(one) and one[j + 1][1] % unit == rem:
                j += 1
            if j - i + 1 >= min_run:
                # Which way? The one that puts the shallowest line of the stretch on the grid, at one step or deeper. With
                # a two-space grid an odd indent is off either way; if both ways fit, nothing is changed.
                shallow = min(ind for _, ind in one[i:j + 1])
                ways = [d for d in (-1, 1) if (shallow + d) % unit == 0 and shallow + d >= unit]
                if len(ways) == 1:
                    for n, _ in one[i:j + 1]:
                        lines[n] = lines[n][1:] if ways[0] < 0 else " " + lines[n]
                    moved.append((k, one[i][0] + 1, one[j][0] + 1))
            i = j + 1
        out.append("\n".join(lines))
    return out, moved


def _observed_cobol_columns(parts):
    """Use an observed valid copy of a misaligned paragraph/comment, never invent padding."""
    from collections import Counter
    labels = _re.compile(r"\d{2,}-[\w-]+\.")
    choices = {}
    for part in parts:
        for line in part.splitlines():
            text = line.strip()
            if labels.fullmatch(text) or text.startswith("*"):
                if len(line) > 6 and (line[6] == "*" if text.startswith("*") else
                                      line[6] == " " and 7 <= len(line) - len(line.lstrip()) <= 10):
                    choices.setdefault(text, Counter())[line] += 1
    output = []
    for part in parts:
        lines = []
        for line in part.split("\n"):
            matches = choices.get(line.strip())
            if matches and len(line) > 6 and (line[6] != "*" if line.strip().startswith("*") else
                                             not (line[6] == " " and 7 <= len(line) - len(line.lstrip()) <= 10)):
                line = matches.most_common(1)[0][0]
            lines.append(line)
        output.append("\n".join(lines))
    return output


def _fix_macro_continuations(final):
    """A CICS map set (and assembler macro source) continues a statement on the next line by ending the first line with
    a comma and a continuation mark (X); the continuation always starts in column 16. Screenshots read that indent a column or two off in
    either direction, so the line is placed back on column 16. Applies only to map-set text. Returns (text, [line numbers])."""
    if not _re.search(r"\bDFHM(?:SD|DI|DF)\b", final):
        return final, []
    lines = final.split("\n")
    fixed = []
    for i in range(1, len(lines)):
        prev = lines[i - 1].rstrip()
        row = lines[i]
        if _re.search(r",\s+X$", prev) and row.strip() and "[CUT OFF]" not in row:
            indent = len(row) - len(row.lstrip(" "))
            if indent != 15 and 8 <= indent <= 22 and not row.lstrip().startswith("*"):
                lines[i] = " " * 15 + row.lstrip(" ")
                fixed.append(i + 1)
    return "\n".join(lines), fixed


def _collapse_doubled_lines(final, parts, min_len=12, metas=None):
    """Drop a line (or a pair of lines) that appears twice in a row in the stitched text when the screenshots that show that place
    disagree about it: one read it twice and the others show it once. A source file can really repeat a line, so it is only
    collapsed when more screenshots show it once than twice. Screenshots whose rows the pixel check verified count double (a copy
    it could not match is the likelier artefact). A short line or a pair (closing brackets and tags) needs a clear majority:
    at least two more than twice the count of the doubled form. Returns (text, [line numbers dropped])."""
    lines = final.split("\n")
    keys = [l.strip() for l in lines]
    rows = [[l.strip() for l in p.split("\n")] for p in parts]
    good = []
    for r, meta in zip(rows, metas or [None] * len(rows)):
        status = (meta or {}).get("status")
        good.append([s in ("verified", "reread") for s in status] if isinstance(status, list) and len(status) == len(r)
                    else [False] * len(r))

    def count(seq, body, copies):
        n = len(seq)
        total = 0
        for r, g in zip(rows, good):
            for i in range(len(r) - n + 1):
                if r[i:i + n] == seq:
                    mid = g[i + 1:i + 1 + body * copies]
                    total += 2 if mid and all(mid) else 1
        return total
    drop = set()
    j = 1
    while j < len(lines) - 1:                 # a run of the same line (two or more): one copy too many?
        key = keys[j]
        k = 1
        while j + k < len(lines) and keys[j + k] == key:
            k += 1
        if k >= 2 and key and "[CUT OFF]" not in key and j + k < len(lines):
            before, after = keys[j - 1], keys[j + k]
            if before and before != key:
                twice = count([before, *([key] * k), after], 1, k)
                once = count([before, *([key] * (k - 1)), after], 1, k - 1)
                solid = once >= 2 * twice + 2
                if once > twice and (len(key) >= min_len or twice == 0 or solid):
                    drop.add(j + k - 1)
        j += k
    for j in range(1, len(lines) - 4):         # a pair of lines stitched in twice
        blk = keys[j:j + 2]
        if blk != keys[j + 2:j + 4] or not all(blk) or blk[0] == blk[1] or any("[CUT OFF]" in k for k in blk):
            continue
        before, after = keys[j - 1], keys[j + 4]
        if not before or before == blk[-1] or after == blk[0]:
            continue
        twice = count([before, *blk, *blk, after], 2, 2)
        once = count([before, *blk, after], 2, 1)
        if once >= 2 * twice + 2:
            drop.update((j + 2, j + 3))
    if not drop:
        return final, []
    return "\n".join(l for i, l in enumerate(lines) if i not in drop), sorted(d + 1 for d in drop)


def _repair_doubled_lines(final, parts, min_len=5, min_votes=2):
    """A screenshot sometimes reads one row as a copy of the row beside it, so the stitched text holds a line twice in a row
    where the file has two different lines. When at least `min_votes` screenshots show the same single different line in the
    place of one of the copies, and more of them than show the pair, that copy is replaced by the line they show. The line keeps
    the column it has relative to the line it sits beside. Returns (text, [1-based line numbers replaced])."""
    from collections import Counter
    lines = final.split("\n")
    keys = [l.strip() for l in lines]
    rows = [p.split("\n") for p in parts]
    keyed = [[l.strip() for l in r] for r in rows]
    indent = lambda l: len(l) - len(l.lstrip(" "))
    fixed = []
    for j in range(1, len(lines) - 2):
        x = keys[j]
        if x != keys[j + 1] or len(x) < min_len or "[CUT OFF]" in x:
            continue
        if len(_re.sub(r"[\s)}\]>/;,<]", "", x)) < 4:     # a closing tag or bracket repeats for real (nested </div></div>)
            continue
        before, after = keys[j - 1], keys[j + 2]
        if not before or not after or before == x or after == x:
            continue
        twice = sum(1 for r in keyed for i in range(len(r) - 3) if r[i:i + 4] == [before, x, x, after])
        # (slot, votes): the copy at j + 1 in place of a line between x and after, or the copy at j in place of one before x
        votes = {1: Counter(), 0: Counter()}
        for r, kr in zip(rows, keyed):
            for i in range(len(kr) - 3):
                if kr[i] == before and kr[i + 1] == x and kr[i + 3] == after and kr[i + 2] not in ("", x):
                    votes[1][(kr[i + 2], indent(r[i + 2]) - indent(r[i + 1]))] += 1
                if kr[i] == before and kr[i + 2] == x and kr[i + 3] == after and kr[i + 1] not in ("", x):
                    votes[0][(kr[i + 1], indent(r[i + 1]) - indent(r[i + 2]))] += 1
        # the same row read with slightly different clipping at the line's end is one reading, not two; the column it sits at
        # is the one most readings gave (the pixel spacing pass places it afterwards)
        merged_votes = {}
        for slot, c in votes.items():
            texts = {}
            for (text, delta), n in c.items():
                key = next((t for t in texts if _difflib.SequenceMatcher(None, t, text, autojunk=False).ratio() >= 0.9), text)
                texts.setdefault(key, Counter())[delta] += n
            merged_votes[slot] = Counter({(t, d.most_common(1)[0][0]): sum(d.values()) for t, d in texts.items()})
        votes = merged_votes
        best = max(((c.most_common(1)[0][1], slot, c.most_common(1)[0][0]) for slot, c in votes.items() if c), default=None)
        # the same assignment twice in a row (an enum member, a field, a keyword argument) is almost never real, so one
        # screenshot's different line there settles a tie with the screenshot that read the copy
        assignment = bool(_re.match(r"^[A-Za-z_][\w.]*\s*[:=]\s*\S", x))
        if best is None or best[0] < (1 if assignment else min_votes) or best[0] < twice + (0 if assignment else 1):
            continue
        _, slot, (text, delta) = best
        at, beside = (j + 1, j) if slot == 1 else (j, j + 1)
        lines[at] = " " * max(0, indent(lines[beside]) + delta) + text
        keys[at] = text
        fixed.append(at + 1)
    return "\n".join(lines), fixed


def _restore_skipped_lines(final, parts, min_votes=2):
    """A screenshot sometimes skips a row, and when that screenshot's copy of the place is the one the stitch kept, the line is
    gone from the text. Where at least `min_votes` screenshots show the same one line between the same two lines above and the
    same two lines below as the text has there, and more of them show it than show those lines closed up, the line is put back.
    Two lines of context on each side keep a repeated structure (closing tags, brackets) from matching the wrong place. The line
    takes the column it has relative to the line above it. Returns (text, [1-based line numbers inserted])."""
    from collections import Counter
    lines = final.split("\n")
    keys = [l.strip() for l in lines]
    rows = [p.split("\n") for p in parts]
    keyed = [[l.strip() for l in r] for r in rows]
    indent = lambda l: len(l) - len(l.lstrip(" "))
    out, added = [], []
    for j, line in enumerate(lines):
        out.append(line)
        if j < 1 or j + 2 >= len(lines):
            continue
        ctx = keys[j - 1:j + 3]
        if not all(c and len(c) >= 3 and "[CUT OFF]" not in c for c in ctx[1:3]) or not ctx[0] or not ctx[3]:
            continue
        a0, a, b, b1 = ctx
        between, together = Counter(), 0
        for r, kr in zip(rows, keyed):
            for i in range(len(kr) - 4):
                if kr[i] == a0 and kr[i + 1] == a and kr[i + 3] == b and kr[i + 4] == b1:
                    y = kr[i + 2]
                    if y and y not in (a, b) and "[CUT OFF]" not in y:
                        between[(y, indent(r[i + 2]) - indent(r[i + 1]))] += 1
            together += sum(1 for i in range(len(kr) - 3) if kr[i:i + 4] == [a0, a, b, b1])
        texts = {}
        for (text, delta), n in between.items():
            key = next((t for t in texts if _difflib.SequenceMatcher(None, t, text, autojunk=False).ratio() >= 0.9), text)
            texts.setdefault(key, Counter())[delta] += n
        if not texts:
            continue
        text, deltas = max(texts.items(), key=lambda kv: sum(kv[1].values()))
        votes = sum(deltas.values())
        # a lone closing bracket repeats too easily to be put back on two readings, and a reading that holds the next line whole
        # is that line and its neighbours joined into one row, not a line of its own
        if len(_re.sub(r"[\s)}\]>/;,]", "", text)) < 2 or b.replace(" ", "") in text.replace(" ", ""):
            continue
        if votes >= min_votes and votes > together:
            out.append(" " * max(0, indent(line) + deltas.most_common(1)[0][0]) + text)
            added.append(len(out))
    return "\n".join(out), added


_DASH_CHARS = "-\u2013\u2014\u2500"


def _dash_signature(line):
    """The dash characters a divider or banner line uses, or None when the line has no run of dashes."""
    if not _DASH_RUN.search(line):
        return None
    return "".join(sorted({c for c in line if c in _DASH_CHARS}))


def _glyph_conflicts(final, parts):
    """Lines of dividers and banners (`# ── Title ────`) that the screenshots read with different dash characters. A hyphen, an
    en or em dash and the box-drawing dash look alike in an editor, so which one the source uses cannot be settled from the
    pixels; where the readings differ the line is the reviewer's to confirm. Returns the 1-based line numbers."""
    from core import verify
    lines = final.split("\n")
    want = {i: _dash_signature(l) for i, l in enumerate(lines)}
    want = {i: sig for i, sig in want.items() if sig is not None}
    seen = {i: {sig} for i, sig in want.items()}
    for part in parts:
        rows = part.split("\n")
        for i, j in enumerate(verify._line_map(part, final, carry_replacements=True)):
            if i in want and j is not None and rows[j].strip():
                sig = _dash_signature(rows[j])
                if sig is not None and _sim(lines[i], rows[j]) >= 0.5:
                    seen[i].add(sig)
    return [i + 1 for i, sigs in seen.items() if len(sigs) > 1]


def _align_block_comment_stars(final, majority=0.6):
    """Lines of a /* ... */ comment that begin with '*' sit one column right of the opening '/*' (the JSDoc and Javadoc
    convention). Where most of the star lines of one comment already do, a star line a screenshot read at another column is
    put back, so a single misread continuation line does not stand out of its own comment."""
    lines = final.split("\n")
    changed, i = 0, 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not (stripped.startswith("/*") and "*/" not in stripped):
            i += 1
            continue
        want = len(lines[i]) - len(lines[i].lstrip(" ")) + 1
        end = next((k for k in range(i + 1, min(len(lines), i + 400)) if "*/" in lines[k]), None)
        if end is None:
            break
        stars = [k for k in range(i + 1, end + 1) if lines[k].strip().startswith("*")]
        right = sum(1 for k in stars if len(lines[k]) - len(lines[k].lstrip(" ")) == want)
        if len(stars) >= 4 and right >= majority * len(stars):
            for k in stars:
                have = len(lines[k]) - len(lines[k].lstrip(" "))
                if have != want and "\t" not in lines[k]:
                    # the text after the star stays where it was drawn: the star moves, the gap behind it takes up the difference
                    rest = lines[k].lstrip(" ")[1:]
                    gap = len(rest) - len(rest.lstrip(" "))
                    lines[k] = " " * want + "*" + " " * max(1 if rest.strip() else 0, gap - (want - have)) + rest.lstrip(" ")
                    changed += 1
        i = end + 1
    return "\n".join(lines), changed


def _drop_garbled_twins(final, statuses, min_alnum=12):
    """A row clipped by the edge of a screenshot is sometimes read with its punctuation lost (`self decision` for
    `self.decision`) and then sits right beside the whole line from the next screenshot. Two neighbouring lines that differ
    only in punctuation and spacing are one line read twice; the copy the pixels did not verify goes, but only when the other
    copy was verified, so two real lines that differ in punctuation are never merged on a guess.
    Returns (text, [line numbers dropped])."""
    lines = final.split("\n")
    key = lambda l: _re.sub(r"[^A-Za-z0-9]", "", l)
    good = lambda l: statuses.get(l.rstrip()) in ("verified", "reread")
    drop = set()
    for i in range(len(lines) - 1):
        a, b = lines[i], lines[i + 1]
        if i in drop or not a.strip() or not b.strip() or a.strip() == b.strip() or "[CUT OFF]" in a + b:
            continue
        ka = key(a)
        if len(ka) < min_alnum or ka != key(b) or good(a) == good(b):
            continue
        drop.add(i + 1 if good(a) else i)
    if not drop:
        return final, []
    return "\n".join(l for i, l in enumerate(lines) if i not in drop), sorted(d + 1 for d in drop)


def _align_origins(parts, metas, min_anchored=3, tol=0.25):
    """Give every screenshot of one capture the same column one. The crop and the scroll do not change within a capture, so the
    screenshots that found column one from the picture itself (a COBOL comment's '*' sits in column 7) must agree with each
    other, and a screenshot calibrated from a person's click that sits whole characters away from them is the one that is off.
    It shows every line that many columns too far right or left, so the lines are moved back. Returns the parts, changed."""
    import collections
    evidence = [((m or {}).get("spacing") or {}) for m in metas]
    anchored = [(e["calibration"]["source_x"], e["calibration"].get("pitch")) for e in evidence
                if e.get("calibrated") is True and e.get("auto") and (e.get("calibration") or {}).get("source_x") is not None]
    if len(anchored) < min_anchored:
        return parts
    pitches = [(e.get("calibration") or {}).get("pitch") for e in evidence if (e.get("calibration") or {}).get("pitch")]
    pitch = sorted(pitches)[len(pitches) // 2] if pitches else None
    if not pitch:
        return parts
    xs = sorted(x for x, _ in anchored)
    consensus = xs[len(xs) // 2]
    if sum(abs(x - consensus) <= tol * pitch for x in xs) < 0.8 * len(xs):
        return parts                                       # the anchored screenshots do not agree: nothing to align to
    out = list(parts)
    # the picture-found column one is only a reference in fixed-format source (the '*' of a COBOL comment sits in column 7);
    # in free-form code it is a guess, and the pixel columns of each screenshot keep their own origin
    spec_lines = sum(1 for p in parts for l in p.split("\n") if _re.match(r"^ {5,6}[A-Z] ", l))
    fixed_format = source_mode(parts) == "columns" or spec_lines >= 0.2 * max(1, sum(p.count("\n") + 1 for p in parts))
    for i, e in enumerate(evidence):
        cal = e.get("calibration") or {}
        if e.get("calibrated") is not True or e.get("auto") or cal.get("source_x") is None or i >= len(parts):
            continue
        d = (cal["source_x"] - consensus) / (cal.get("pitch") or pitch)
        whole = round(d)
        if whole == 0 or abs(d - whole) > tol or abs(whole) > 3:
            continue
        lines = []
        for line in parts[i].split("\n"):
            lead = len(line) - len(line.lstrip(" "))
            if not line.strip() or "[CUT OFF]" in line or "\t" in line or lead + whole < 0:
                lines.append(line)
            else:
                lines.append(" " * (lead + whole) + line.lstrip(" "))
        out[i] = "\n".join(lines)
        placed = e.get("lead_px")
        if isinstance(placed, list) and fixed_format:      # the columns the pixels gave move with the text
            e["lead_px"] = [None if x is None else max(0, x + whole) for x in placed]
    return out


def _align_clicked_origins(parts, metas, tol=0.25, max_whole=3):
    """Screenshots calibrated from the person's one click disagree about column one by whole characters when the click sits near the
    middle of a character cell: each screenshot rounds it to a cell by its own grid, and some round the other way, so every line of
    them reads that many columns too far right (or left). Lines the odd screenshot shares with the majority settle it: when they sit one
    column too far right (or left) by the same whole number the calibrations differ by, the odd ones are moved onto the majority."""
    evidence = [((m or {}).get("spacing") or {}) for m in metas]
    clicked = [(i, e["calibration"]["source_x"], (e["calibration"].get("pitch") or 0)) for i, e in enumerate(evidence)
               if e.get("calibrated") is True and not e.get("auto") and (e.get("calibration") or {}).get("source_x") is not None
               and i < len(parts)]
    if len(clicked) < 4:
        return parts
    pitch = sorted(c[2] for c in clicked if c[2])[len([c for c in clicked if c[2]]) // 2] if any(c[2] for c in clicked) else None
    if not pitch:
        return parts
    # the largest group of screenshots that agree on column one
    groups = []
    for i, x, _ in clicked:
        for g in groups:
            if abs(g["x"] - x) <= tol * pitch:
                g["members"].append((i, x)); break
        else:
            groups.append({"x": x, "members": [(i, x)]})
    main = max(groups, key=lambda g: len(g["members"]))
    if len(main["members"]) < 0.4 * len(clicked) or len(groups) < 2:
        return parts
    consensus = sorted(x for _, x in main["members"])[len(main["members"]) // 2]
    # what the screenshots agree on, line by line: a line shown by the agreeing majority and by an odd screenshot must sit in the
    # same column in both when the editor did not move
    reference = {}
    for i, _ in main["members"]:
        for line in parts[i].split("\n"):
            key = line.strip()
            if len(key) >= 8 and "[CUT OFF]" not in line:
                reference.setdefault(key, set()).add(len(line) - len(line.lstrip(" ")))
    out = list(parts)
    for g in groups:
        if g is main:
            continue
        for i, x in g["members"]:
            d = (x - consensus) / pitch
            whole = round(d)
            if whole == 0 or abs(d - whole) > tol or abs(whole) > max_whole:
                continue
            shared = [(len(l) - len(l.lstrip(" "))) - next(iter(reference[l.strip()])) for l in parts[i].split("\n")
                      if "[CUT OFF]" not in l and len(l.strip()) >= 8 and len(reference.get(l.strip(), ())) == 1]
            if len(shared) < 6 or sum(1 for v in shared if v == -whole) < 0.8 * len(shared):
                continue          # no clear agreement with the majority's own lines: leave this screenshot as it was read
            lines = []
            for line in parts[i].split("\n"):
                lead = len(line) - len(line.lstrip(" "))
                lines.append(line if not line.strip() or "[CUT OFF]" in line or "\t" in line or lead + whole < 0
                             else " " * (lead + whole) + line.lstrip(" "))
            out[i] = "\n".join(lines)
            placed = evidence[i].get("lead_px")
            if isinstance(placed, list):
                evidence[i]["lead_px"] = [None if v is None else max(0, v + whole) for v in placed]
    return out


def _align_auto_frames(parts, metas, tol=0.25, max_whole=12):
    """In free-form code a screenshot whose column one was found from the picture (a line beginning with '*', which only means
    column 7 in fixed-format source: Python's star-unpacking, a JSDoc continuation) sits at the wrong origin, and every line of
    it reads a whole number of columns too few or too many. The screenshots calibrated from the person's click agree with each
    other, so the picture-found ones are moved onto them: text and pixel columns by the same whole number of columns."""
    evidence = [((m or {}).get("spacing") or {}) for m in metas]
    clicked = sorted(e["calibration"]["source_x"] for e in evidence
                     if e.get("calibrated") is True and not e.get("auto") and (e.get("calibration") or {}).get("source_x") is not None)
    pitches = sorted((e.get("calibration") or {}).get("pitch") for e in evidence if (e.get("calibration") or {}).get("pitch"))
    if len(clicked) < 3 or not pitches:
        return parts
    pitch, consensus = pitches[len(pitches) // 2], clicked[len(clicked) // 2]
    if sum(abs(x - consensus) <= tol * pitch for x in clicked) < 0.8 * len(clicked):
        return parts
    out = list(parts)
    for i, e in enumerate(evidence):
        cal = e.get("calibration") or {}
        if e.get("calibrated") is not True or not e.get("auto") or cal.get("source_x") is None or i >= len(parts):
            continue
        d = (cal["source_x"] - consensus) / (cal.get("pitch") or pitch)
        whole = round(d)
        if whole == 0 or abs(d - whole) > tol or abs(whole) > max_whole:
            continue
        rows = []
        for line in parts[i].split("\n"):
            width = len(line) - len(line.lstrip(" "))
            rows.append(line if not line.strip() or "[CUT OFF]" in line or "\t" in line or width + whole < 0
                        else " " * (width + whole) + line.lstrip(" "))
        out[i] = "\n".join(rows)
        if isinstance(e.get("lead_px"), list):
            e["lead_px"] = [None if x is None else max(0, x + whole) for x in e["lead_px"]]
        cal["source_x"] = consensus
        e["auto"] = False
    return out


def _align_pixel_frames(parts, metas, min_shared=5, agree=0.7, max_shift=12):
    """Bring screenshots whose pixel columns sit at another origin back to the one the rest agree on. A capture can be scrolled a
    few columns sideways, or have its column one found at another place, for a few screenshots: every line of such a screenshot
    then reads the same number of columns off from the same line on the others. The lines they share give that amount (the
    median over the lines, taken only when most agree), and the screenshot's pixel columns and its text move by it. Returns
    the parts, changed; the pixel columns in the metas are corrected in place."""
    import collections
    placed = []
    for k, meta in enumerate(metas):
        lead = (((meta or {}).get("spacing") or {}).get("lead_px")) or []
        rows = parts[k].split("\n") if k < len(parts) else []
        placed.append({" ".join(r.split()): x for r, x in zip(rows, lead) if x is not None and len(r.strip()) >= 6}
                      if len(lead) == len(rows) else {})
    count = collections.Counter(key for d in placed for key in d)
    out = list(parts)
    shifts = {}
    for k, d in enumerate(placed):
        deltas = []
        for key, x in d.items():
            if count[key] < 2:
                continue
            others = sorted(o[key] for j, o in enumerate(placed) if j != k and key in o)
            deltas.append(x - others[len(others) // 2])
        if len(deltas) < min_shared:
            continue
        common = max(set(deltas), key=deltas.count)
        near = sum(1 for g in deltas if abs(g - common) <= 1)
        if common and abs(common) <= max_shift and near >= agree * len(deltas):
            shifts[k] = sorted(g for g in deltas if abs(g - common) <= 1)[near // 2]
    for k, shift in shifts.items():
        evidence = (metas[k] or {}).get("spacing") or {}
        lead = evidence.get("lead_px")
        if isinstance(lead, list):
            evidence["lead_px"] = [None if x is None else max(0, x - shift) for x in lead]
        rows = []
        for line in parts[k].split("\n"):
            width = len(line) - len(line.lstrip(" "))
            rows.append(line if not line.strip() or "[CUT OFF]" in line or "\t" in line or width - shift < 0
                        else " " * (width - shift) + line.lstrip(" "))
        out[k] = "\n".join(rows)
    return out


def _pixel_margin(metas):
    """The click that set column one is a person's click, so every screenshot of a capture shares its error. The leading
    columns the pixels gave (spacing.lead_px) must reach zero somewhere in a file; when the smallest of them over the whole
    capture is a few columns and enough lines sit there, that is the click's error, and it is taken off every one of them."""
    pool = [x for m in metas if m for x in (((m.get("spacing") or {}).get("lead_px")) or []) if x is not None]
    if len(pool) < 20:
        return 0
    # the first column that holds a real share of the lines; a few stray rows at the margin (a breadcrumb, a clipped row)
    # are not column one
    need = max(3, 0.015 * len(pool))
    counts = {}
    for x in pool:
        counts[x] = counts.get(x, 0) + 1
    low = min(x for x, n in counts.items() if n >= need)
    if low < 1:
        return 0
    # no line of the file begins left of its first real column (a stub of an indent guide, a mark at the margin): a pixel column
    # below it is not a reading of that line. Free-form code also loses the click's error; fixed-format source (COBOL starts at
    # column 7) keeps its columns as they are.
    take = low if low <= 3 else 0
    for m in metas:
        lead = ((m or {}).get("spacing") or {}).get("lead_px")
        if lead:
            m["spacing"]["lead_px"] = [None if x is None or x < low else x - take for x in lead]
    return take


def _equalize_frame_offsets(parts, min_block=5, min_pairs=8, support=0.8, max_shift=12, pinned=()):
    """Bring screenshots that sit some columns left or right of their neighbours to one common offset. The editor can
    scroll sideways by a column between screenshots, so a whole screen is then read that many columns away from the rest.
    Two neighbouring screens show some lines in common; when nearly all of those lines differ by the same one or two columns,
    that screen is shifted as a whole (up to a dozen columns: a larger move is a real scroll to other text). The common offset keeps the file's leftmost indent where it was, so a margin offset
    that affects the whole capture is left for _drop_margin_offset. Returns the parts unchanged when nothing consistent is found.
    `pinned` are the screenshots whose columns the pixel check placed on the screen's own grid: they are never moved, and
    the chain of offsets restarts from zero at each of them, so noisy indentation reads on lines the pixels could not
    measure cannot pile up into a shift of the whole opening of a file."""
    import collections
    if len(parts) < 3:
        return parts
    split = [p.split("\n") for p in parts]
    indent = lambda l: len(l) - len(l.lstrip(" "))
    key = lambda lines: [l.strip() for l in lines]
    rel = [0] * len(parts)
    for i in range(1, len(parts)):
        a, b = split[i - 1], split[i]
        matcher = _difflib.SequenceMatcher(None, key(a), key(b), autojunk=False)
        deltas = []
        for block in matcher.get_matching_blocks():
            if block.size < min_block:
                continue
            for t in range(block.size):
                la, lb = a[block.a + t], b[block.b + t]
                if la.strip() and lb.strip() and "[CUT OFF]" not in la + lb and "\t" not in la + lb:
                    deltas.append(indent(lb) - indent(la))
        if i not in pinned and len(deltas) >= min_pairs:
            delta, count = collections.Counter(deltas).most_common(1)[0]
            if delta and abs(delta) <= max_shift and count / len(deltas) >= support:
                rel[i] = delta
    offsets, run = [], 0
    for i, r in enumerate(rel):
        run = 0 if i in pinned else run + r
        offsets.append(run)
    if not any(offsets):
        return parts
    floor = [min((indent(l) for l in lines if l.strip() and "[CUT OFF]" not in l), default=None) for lines in split]
    seen = [(f, o) for f, o in zip(floor, offsets) if f is not None]
    target = min(f for f, _ in seen) - min(f - o for f, o in seen)
    out = []
    for lines, offset in zip(split, offsets):
        shift = target - offset
        if shift:
            lines = [(" " * shift + l if shift > 0 else l[min(-shift, indent(l)):]) if l.strip() else l for l in lines]
        out.append("\n".join(lines))
    return out


def merge_verified(raw_parts: list, metas: list | None = None):
    """merge_frames plus verification: returns (code, clean_parts, notes, statuses). `metas` are the per-screenshot
    checks (verify_for); when every screenshot has editor line numbers the lines are placed by number, otherwise by
    overlap. statuses maps each line's text to the best check any screenshot gave it (core.verify)."""
    from core import verify
    metas = list(metas or [])
    metas += [{}] * (len(raw_parts) - len(metas))
    raw_parts = _align_origins(raw_parts, metas)
    raw_parts = _align_clicked_origins(raw_parts, metas)
    if source_mode(raw_parts) != "columns":
        raw_parts = _align_auto_frames(raw_parts, metas)
    raw_parts = _align_pixel_frames(raw_parts, metas)
    _pixel_margin(metas)
    pinned = {k for k, m in enumerate(metas) if ((m or {}).get("spacing") or {}).get("calibrated")}
    raw_parts = _equalize_frame_offsets(raw_parts, pinned=pinned)
    raw_parts = _drop_margin_offset(raw_parts, metas)
    mode = source_mode(raw_parts)
    statuses = verify.lookup(raw_parts, metas)
    from core.cobol import is_column_sensitive
    from core.langpacks.formats import detect_format
    byn = verify.merge_by_numbers(raw_parts, metas)
    if byn is not None:
        text, notes, st = byn
        for k, v in st.items():
            statuses[k] = verify.best(statuses.get(k, ""), v) if v != "joined" else "joined"
        best = clean_source(text, mode)
        parts = [c for c in (clean_source(r, mode) for r in raw_parts) if c.strip()]
        keep = mode or is_column_sensitive(best) or detect_format(best)
        final = best
        from core.spacing import reconcile
        final,spacing_notes=reconcile(final,raw_parts,metas)
        notes.update(spacing_notes)
        verify.remap_line_evidence(text, final, notes)
        verify.spacing_agreement(final, raw_parts, metas, notes)
        return final, parts, notes, statuses
    notes = {"numbers": False, "gaps": [], "sideways": 0, "wrapped": 0}
    cleaned = [clean_source(r, mode) for r in raw_parts]
    from core.cobol.detect import detect_kind as source_kind
    if (mode == "columns" and not any((m or {}).get('spacing', {}).get('calibrated') for m in metas)
            and source_kind('\n'.join(raw_parts)) in ('cobol', 'copybook')):
        cleaned = _observed_cobol_columns(cleaned)
    cleaned, trimmed = _trim_unverified_edges(cleaned, metas)
    if trimmed:
        notes["edge_rows_dropped"] = trimmed
    pixel_rows = _frame_rows(cleaned, metas, trimmed)
    if mode == "columns" and source_kind('\n'.join(raw_parts)) in ('cobol', 'copybook'):
        cleaned, moved = _align_frame_columns(cleaned)
        if moved:
            notes["column_shifted_frames"] = moved
    elif mode is None:
        cleaned, moved = _align_indent_grid(cleaned)
        if moved:
            notes["column_shifted_frames"] = moved
    parts = _dedup_best(cleaned) or [c for c in cleaned if c.strip()]
    prefer = {k for k, v in statuses.items() if v in ("verified", "reread")}
    rows_of = {}
    for text, info in zip(cleaned, pixel_rows):
        if info and text not in rows_of:
            rows_of[text] = info
    placed = [rows_of.get(p) for p in parts]
    left_text = {}
    for text, meta in zip(cleaned, metas):
        spacing_ = (meta or {}).get("spacing") or {}
        if spacing_.get("calibrated") is True and text not in left_text:
            left_text[text] = True
    from_left = [left_text.get(p, False) for p in parts]
    if any(placed) or any(from_left):
        stitched = _stitch(parts, prefer, notes, placed, from_left)
    else:
        stitched = _stitch(parts, prefer, notes)
    candidates = [stitched] + parts
    clean = [c for c in candidates if c.strip() and not _has_dup_headers(c)]
    best = max(clean or candidates, key=lambda c: len(c.splitlines())) if candidates else stitched
    if (best is not stitched and stitched.strip() and _has_dup_headers(stitched)
            and len(stitched.splitlines()) > 2 * len(best.splitlines())):
        # A repeated class or function name is a hint, not proof: files repeat inner classes (Config, Meta), and a block
        # copied by the stitcher is a few lines. Replacing a long stitch with one screen silently drops most of the file,
        # so keep the stitch and report the repeated names for review instead.
        best = stitched
        notes["duplicate_headers"] = _duplicate_header_names(stitched)
    if best is not stitched:
        notes["sideways"] = 0
    for j in notes.pop("joined", []):
        k = j.rstrip()
        if "[CUT OFF]" not in k and statuses.get(k) not in ("verified", "reread"):
            statuses[k] = "joined"
    keep = mode or is_column_sensitive(best) or detect_format(best)
    final = best
    if best is stitched and len(cleaned) > 1:
        final, voted = _vote_lines(final, cleaned, metas)
        if voted:
            notes["voted_lines"] = voted
        final, doubled = _collapse_doubled_lines(final, cleaned, metas=metas)
        if doubled:
            notes["doubled_lines_dropped"] = doubled
        final, repaired = _repair_doubled_lines(final, cleaned)
        if repaired:
            notes["doubled_lines_repaired"] = repaired
            final, doubled_again = _collapse_doubled_lines(final, cleaned, metas=metas)
            doubled = list(doubled or []) + doubled_again
        final, restored = _restore_skipped_lines(final, cleaned)
        if restored:
            notes["skipped_lines_restored"] = restored
        final, twins = _drop_garbled_twins(final, statuses)
        if twins:
            notes["garbled_twins_dropped"] = twins
    from core.spacing import reconcile
    final,spacing_notes=reconcile(final,cleaned,metas)
    notes.update(spacing_notes)
    final, starred = _align_block_comment_stars(final)
    if starred:
        notes["comment_stars_aligned"] = starred
    final, continued = _fix_macro_continuations(final)
    if continued:
        notes["continuation_columns_set"] = continued
    if mode != "columns":
        # Each screenshot's indentation is only relative to its own text until the pixel check has placed it, so a stretch that
        # is one column off its file's grid shows up here, on the finished text, not on the individual screens.
        aligned, moved = _align_indent_grid([final])
        if moved:
            # a line whose column the pixels gave is never moved to make the text fit a grid
            was, now, placed = final.split("\n"), aligned[0].split("\n"), notes.get("spacing_statuses") or []
            if len(was) == len(now):
                now = [was[i] if i < len(placed) and placed[i] == "measured" else l for i, l in enumerate(now)]
            final = "\n".join(now)
            notes["indent_runs_moved"] = [(a, b) for _, a, b in moved]
    verify.align_line_evidence(final, raw_parts, cleaned, metas, notes)
    verify.spacing_agreement(final, cleaned, metas, notes)
    glyphs = _glyph_conflicts(final, cleaned)
    if glyphs:
        notes["glyph_conflicts"] = glyphs
    # Conflicting reads are evidence of uncertainty even if either isolated row
    # happened to match a pixel grid. Preserve the selected text and flag its join.
    final_lines = final.splitlines()
    disagreed = set()
    if notes.get("overlap_conflicts"):
        flat = lambda text: " ".join(text.split())
        for part in cleaned:
            rows = part.split("\n")
            mapping = verify._line_map(part, final, carry_replacements=True)
            for i, j in enumerate(mapping):
                if j is None and i and mapping[i - 1] is not None:
                    j = mapping[i - 1] + 1
                    after = mapping[i + 1] if i + 1 < len(mapping) else None
                    if j >= len(rows) or (j + 1 < len(rows) and after != j + 1) or (j + 1 >= len(rows) and after is not None):
                        j = None
                    elif j is not None and flat(final_lines[i]).startswith(flat(rows[j])):
                        j = None
                if (j is not None and final_lines[i].strip() and rows[j].strip() and "[CUT OFF]" not in final_lines[i] + rows[j]
                        and flat(final_lines[i]) != flat(rows[j])):
                    disagreed.add(i)
    for context in notes.get("overlap_conflicts", []):
        hits = [i for i in range(len(context) - 1, len(final_lines))
                if [l.strip() for l in final_lines[i - len(context) + 1:i + 1]] == list(context)]
        ordinal = getattr(context, "ordinal", 0)
        for i in (hits[ordinal:ordinal + 1] or hits[:1]):
            if i in disagreed:
                notes["line_statuses"][i] = "mismatch"
    return final, parts, notes, statuses


def _drop_measured_margin(raw_parts, metas):
    """The same one-column click offset, judged on the lines the pixels placed. A capture also holds lines the pixel check
    could not measure (guides, squiggles, short or bracket-only rows), and those keep the model's own column, so they put
    stray lines at column zero and defeat the whole-capture test above. The click is one position for the whole capture, so
    it is judged over every calibrated screenshot together: a screenshot of a class body never shows a column-zero line, but
    the capture as a whole does or does not. When no measured line anywhere reaches column zero and enough sit at column one,
    every calibrated screenshot is one column right and its indented lines move left by one. When the capture as a whole is
    not decisive, a screenshot whose own measured lines show it is judged alone and only its measured lines move."""
    def parsed(part, meta):
        spacing = (meta or {}).get('spacing') or {}
        lines, status = part.split('\n'), spacing.get('line_status') or []
        if spacing.get('calibrated') is not True or len(status) != len(lines):
            return lines, None
        return lines, status

    def measured_indents(lines, status):
        return [len(l) - len(l.lstrip(' ')) for l, s in zip(lines, status)
                if s == 'measured' and l.strip() and '[CUT OFF]' not in l and '\t' not in l]

    views = [parsed(p, m) for p, m in zip(raw_parts, metas)]
    pooled = [i for lines, status in views if status for i in measured_indents(lines, status)]
    whole = len(pooled) >= 20 and min(pooled) == 1 and sum(i == 1 for i in pooled) >= max(3, 0.03 * len(pooled))
    unit = 0
    if whole:
        # lines the model read keep its column, which is right for some and one column right for others. The measured lines
        # set the file's indent unit; an unmeasured line sitting exactly one column past that grid is the offset, any other
        # unmeasured line is left as read
        moved = [i - 1 for i in pooled if i > 0]
        unit = next((u for u in (4, 2, 3, 8) if sum(i % u == 0 for i in moved) >= 0.8 * len(moved)), 0)
    out = []
    for part, (lines, status) in zip(raw_parts, views):
        if status is None:
            out.append(part)
            continue
        own = measured_indents(lines, status)
        if whole:
            def lower(l, s):
                lead = len(l) - len(l.lstrip(' '))
                if not lead or not l.strip() or '[CUT OFF]' in l:
                    return l
                if s == 'measured' or (unit and lead % unit == 1):
                    return l[1:]
                return l
            out.append('\n'.join(lower(l, s) for l, s in zip(lines, status)))
        elif len(own) >= 5 and min(own) == 1 and sum(i == 1 for i in own) >= max(2, 0.03 * len(own)):
            out.append('\n'.join(l[1:] if s == 'measured' and l.startswith(' ') else l for l, s in zip(lines, status)))
        else:
            out.append(part)
    return out


def _drop_margin_offset(raw_parts, metas):
    """A click placed one column left of the text leaves every line one space too far right. Source files have
    something at column one (a label, a comment, a declaration), so a whole capture whose leftmost line sits at
    exactly column two is that click offset. Fixed-format sources start at column 6 or later and are untouched."""
    shown = [m for m in metas if m]
    clicked = [m for m in shown if (m.get('spacing') or {}).get('calibrated') is True and not (m.get('spacing') or {}).get('auto')]
    if not clicked or len(clicked) < 0.8 * len(shown):
        return _drop_measured_margin(raw_parts, metas)
    body = [l for r in raw_parts for l in r.split('\n') if l.strip() and '[CUT OFF]' not in l and '\t' not in l]
    indents = [len(l) - len(l.lstrip(' ')) for l in body]
    if len(body) < 20 or sum(i == 0 for i in indents) > 0.02 * len(indents):
        return _drop_measured_margin(raw_parts, metas)
    # A real click offset moves every line, so the rows that belong at column one (labels, top-level statements) all show at
    # indent one: 9% to 56% of the lines on real captures. A handful of stray rows (a copybook had 16 of 2,153) is not an
    # offset, and shifting the whole capture would undo the columns the pixel measurement just set.
    if sum(i == 1 for i in indents) < max(3, 0.03 * len(indents)):
        return _drop_measured_margin(raw_parts, metas)
    return ['\n'.join(l[1:] if l.startswith(' ') and l.strip() and '[CUT OFF]' not in l else l for l in r.split('\n'))
            for r in raw_parts]


class _Context(list):
    ordinal = 0


_OWNER = _re.compile(r"(?:\d{2,}-[\w-]+\.|[\w$#@.-]+:\s*(?:PROC\b.*)?|[\w-]+\s+BEGSR)", _re.I)


def _conflict_context(lines, at):
    """Keep the owning paragraph in a warning so repeated statements don't inherit it."""
    start = max(0, at - 5)
    for index in range(at, max(-1, at - 60), -1):
        if _OWNER.fullmatch(lines[index].strip()):
            start = index
            break
    context = _Context(line.strip() for line in lines[start:at + 1])
    size = len(context)
    context.ordinal = sum(1 for i in range(size - 1, at)
                          if [l.strip() for l in lines[i - size + 1:i + 1]] == list(context))
    return context


def _pinned_rows(merged, at, b, o, most=8):
    """How many rows at the top of screen b are headers the editor keeps pinned there (sticky scroll): <html>, <body>, the
    enclosing function. Each is a row read earlier in the file, in file order, and not the row that sits at that distance
    above the overlap. They are part of the screen, not of the text just above the overlap, so they say nothing about
    whether the overlap is in the right place."""
    pos, count = -1, 0
    for k, row in enumerate(b[:min(o, most)]):
        key = row.strip()
        found = next((i for i in range(pos + 1, at) if merged[i].strip() == key), None) if key else None
        if found is None or found == at - (o - k):
            break
        pos, count = found, count + 1
    return count


def _agrees_above(merged, at, b, o, rows=40, need=0.88):
    """Do the rows above b[o] look like the rows above merged[at]? When the tail really sits at b[o], everything above it in
    this screen is what was already read just before the tail, so the two agree row for row (OCR noise aside). Template
    routines repeat the same last lines, so a match can sit inside the wrong routine; the routine header and the lines
    with other numbers above it then disagree. True when there are too few rows to compare."""
    n = min(o - _pinned_rows(merged, at, b, o), at, rows)
    pairs = [(merged[at - j], b[o - j]) for j in range(1, n + 1)
             if merged[at - j].strip() and b[o - j].strip() and "[CUT OFF]" not in merged[at - j] + b[o - j]]
    if len(pairs) < 3:
        return True
    if sum(_sim(x, y) >= 0.7 for x, y in pairs) >= need * len(pairs):
        return True
    # A reader sometimes adds or drops a single blank row, which shifts every row above it by one. Compared without the blank
    # rows the two sides must then agree on the rows nearest the overlap and on nearly all of them, and the blank rows may
    # differ by one at most: a longer difference is a different routine, not a misread blank.
    window_old, window_new = merged[max(0, at - n):at], b[max(0, o - n):o]
    if abs(sum(1 for r in window_old if not r.strip()) - sum(1 for r in window_new if not r.strip())) != 1:
        return False
    above_old = [r for r in window_old if r.strip()][::-1]
    above_new = [r for r in window_new if r.strip()][::-1]
    aligned = [(x, y) for x, y in zip(above_old, above_new) if "[CUT OFF]" not in x + y]
    return (len(aligned) >= 5 and all(_sim(x, y) >= 0.7 for x, y in aligned[:3])
            and sum(_sim(x, y) >= 0.7 for x, y in aligned) >= need * len(aligned))


def _stitch_two(merged: list, b: list, min_overlap: int = 2, thresh: float = 0.8, prefer=frozenset(), notes=None) -> "list | None":
    """Merge frame b onto merged. Finds where the TAIL of merged reappears *inside* b
    (frames often re-show earlier lines), then appends only what follows. Returns the
    merged list, or None if no overlap is found."""
    max_k = min(len(merged), 60)
    old_labels = {row.strip() for row in merged}
    old_collapsed = {" ".join(row.split()) for row in merged}
    sql_identity = _re.compile(r'^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW|(?:UNIQUE\s+)?INDEX)\s+([\w."\[\]]+)', _re.I)
    old_objects = {m.group(0).strip().upper() for row in merged if (m := sql_identity.match(row))}
    for k in range(max_k, min_overlap - 1, -1):
        # The last row of the screen before can be a row clipped by the screen edge that the reader guessed at. When a long,
        # distinctive overlap holds except for that one or two unverified last rows, those rows are the doubtful part, not the
        # overlap. Without this a repeated template (many paragraphs that differ only by a number) matches a short tail
        # inside the wrong paragraph and the whole stretch is appended a second time.
        for trim in (0, 1, 2):
            end = len(merged) - trim
            if end - k < 0:
                continue
            if trim and (k < 6 or any(not row.strip() or "[CUT OFF]" in row or _SOURCE_LABEL.fullmatch(row.strip())
                                      for row in merged[end:])):
                continue   # a paragraph label is never the doubtful row
            tail = merged[end - k:end]
            # a 2-3 line overlap made only of punctuation ("}", "{", "END-IF.") is not evidence
            if k < 4 and sum(len(_re.sub(r"\W", "", x)) for x in tail) < 12:
                continue
            if trim and sum(len(_re.sub(r"\W", "", x)) for x in tail) < 40:
                continue
            for o in range(0, len(b) - k + 1):
                window = b[o:o + k]
                sims = []
                for x, y in zip(tail, window):
                    score = _sim(x, y)
                    if score < 0.7:
                        break
                    sims.append(score)
                # every line must match (OCR noise allowed), not just the average
                if len(sims) == k and sum(sims) / len(sims) >= thresh:
                    # A later repeated END-IF window cannot discard a new paragraph
                    # visible before it in this frame.
                    new_prefix = b[:o]
                    if any(_SOURCE_LABEL.fullmatch(line.strip()) and
                           line.strip() not in old_labels for line in new_prefix):
                        continue
                    if any(m.group(0).strip().upper() not in old_objects for row in new_prefix
                           if (m := sql_identity.match(row))):
                        continue
                    # Whatever this screen shows above the overlap was already on an earlier screen, so it is skipped as a repeat.
                    # Several lines never seen before mean the "overlap" is a different copy of a repeated template (two
                    # procedures that end alike), and skipping them would drop real lines.
                    # (A row is "seen" when an earlier row is nearly the same text: a separator comment read with a different
                    # number of dashes is the same line, a procedure header with a different number is not.)
                    # (a row that differs only in a number is a different row: page X03 is not page X00, however alike the text)
                    unseen = [row for row in new_prefix
                              if len(_re.sub(r"\W", "", row)) >= 6 and " ".join(row.split()) not in old_collapsed
                              and not any(_re.findall(r"\d+", row) == _re.findall(r"\d+", m) and
                                          _difflib.SequenceMatcher(None, _re.sub(r"[\W_]", "", row), _re.sub(r"[\W_]", "", m),
                                                                   autojunk=False).ratio() >= 0.93 for m in merged[-200:])]
                    if len(unseen) > max(1, len(new_prefix) // 8):
                        continue
                    if trim and any(_sim(x, y) >= 0.7 for x, y in zip(merged[end:], b[o + k:o + k + trim])):
                        continue   # the rows after the overlap agree: they are not in doubt, a longer match would have found it
                    # The rows just above the window in this screen must also be the rows just above the tail already read.
                    # Template routines repeat the same last lines, so a long match can sit inside the wrong routine; the
                    # rows above it then belong to a different routine and give it away.
                    if not _agrees_above(merged, end - k, b, o):
                        continue
                    # a line cut off at the bottom of one screen is usually whole on the next — keep the whole copy
                    tail = [w if "[CUT OFF]" in t and "[CUT OFF]" not in w else t for t, w in zip(tail, window)]
                    # two screenshots read a line differently: keep the copy the pixel check verified
                    tail = [w if w != t and w.rstrip() in prefer and t.rstrip() not in prefer else t
                            for t, w in zip(tail, window)]
                    result = merged[:end - k] + tail + b[o + k:]
                    if notes is not None:
                        for i, (x, y) in enumerate(zip(merged[end - k:end], window)):
                            if (x.strip() != y.strip() and len(x.strip()) >= 6 and len(y.strip()) >= 6 and
                                    "[CUT OFF]" not in x + y and
                                    (x.rstrip() in prefer) == (y.rstrip() in prefer)):
                                at = end - k + i
                                notes.setdefault("overlap_conflicts", []).append(
                                    _conflict_context(result, at))
                        if trim and end < len(result):
                            # the rows dropped from the screen before are in doubt: flag what replaced them for review
                            notes.setdefault("overlap_conflicts", []).append(_conflict_context(result, end))
                    return result
    # A unique paragraph label or numbered maintenance comment establishes
    # position independently of repeated logic. Retain rows a later read skipped.
    marker = _re.compile(r"\d{2,}-[\w-]+\.|[A-Za-z_][\w]*:|\*.*\d.*")
    old_keys, new_keys = [l.strip() for l in merged], [l.strip() for l in b]
    for pos in range(max(0, len(merged) - 60), len(merged)):
        anchor = old_keys[pos]
        if not marker.fullmatch(anchor) or old_keys.count(anchor) != 1 or new_keys.count(anchor) != 1:
            continue
        offset = new_keys.index(anchor)
        left, right = merged[pos:], b[offset:]
        equal = sum(block.size for block in _difflib.SequenceMatcher(
            None, old_keys[pos:], new_keys[offset:], autojunk=False).get_matching_blocks())
        if equal < max(2, 0.6 * min(len(left), len(right))):
            continue
        # Align each paragraph separately; repeated END-IF and MOVE rows must not
        # carry a match across distinct paragraph identities.
        labels = _SOURCE_LABEL
        def sections(lines):
            blocks, key = {"anchor": []}, "anchor"
            for line in lines:
                if labels.fullmatch(line.strip()) and blocks[key]:
                    key = line.strip()
                    if key in blocks:
                        return None
                    blocks[key] = []
                blocks[key].append(line)
            return blocks
        old_blocks, new_blocks = sections(left), sections(right)
        if old_blocks is None or new_blocks is None:
            continue
        order = list(old_blocks)
        for i, key in enumerate(new_blocks):
            if key not in order:
                previous = list(new_blocks)[i - 1]
                order.insert(order.index(previous) + 1, key)
        joined, disputed = [], []
        for key in order:
            if key not in old_blocks:
                joined.extend(new_blocks[key])
                continue
            if key not in new_blocks:
                joined.extend(old_blocks[key])
                continue
            old_rows, new_rows = old_blocks[key], new_blocks[key]
            opcodes = _difflib.SequenceMatcher(None, [l.strip() for l in old_rows],
                                               [l.strip() for l in new_rows], autojunk=False).get_opcodes()
            for tag, a0, a1, b0, b1 in opcodes:
                xs, ys = old_rows[a0:a1], new_rows[b0:b1]
                if tag == "equal":
                    joined.extend(y if y.rstrip() in prefer and x.rstrip() not in prefer else x
                                  for x, y in zip(xs, ys))
                elif tag == "delete":
                    joined.extend(xs)
                elif tag == "insert":
                    joined.extend(ys)
                elif len(xs) == len(ys):
                    for x, y in zip(xs, ys):
                        chosen = x if x.rstrip() in prefer and y.rstrip() not in prefer else y
                        if (x.rstrip() in prefer) == (y.rstrip() in prefer):
                            disputed.append(len(joined))
                        joined.append(chosen)
                elif len(xs) == 1 and a1 == len(old_rows) and xs[0].strip().split()[:1] == ys[0].strip().split()[:1]:
                    disputed.append(len(joined))
                    joined.extend(ys)  # a conflicting last screen row plus the newly exposed continuation
                else:
                    disputed.append(len(joined))
                    joined.extend(xs + ys)
        result = merged[:pos] + joined
        if notes is not None:
            for i in disputed:
                at = pos + i
                notes.setdefault("overlap_conflicts", []).append(
                    _conflict_context(result, at))
        return result
    return None


def _anchored_frame(merged, incoming, prefer, notes):
    """Reconcile an overlap using unique source rows, including sticky editor headers."""
    norm = lambda line: line.replace('[CUT OFF]', '').strip()
    old, new = [norm(line) for line in merged], [norm(line) for line in incoming]
    sticky = _re.compile(r"(?:[\w-]+:\s*(?:PROC|PROCEDURE)\b.*|DCL\s+1\s+\w+[,;]?|SELECT\s*\(.*)", _re.I)
    candidates = []
    for offset, anchor in enumerate(new):
        if ((len(anchor) < 12 and not sticky.fullmatch(anchor)) or sum(c.isalnum() for c in anchor) < 6
                or old.count(anchor) != 1 or new.count(anchor) != 1):
            continue
        pos = old.index(anchor)
        if pos < max(0, len(old)-100):
            continue
        prefix = new[:offset]
        revisited = False
        if prefix:
            pinned = sticky.fullmatch(prefix[0]) and all(not row or
                (sticky.fullmatch(row) and row in old[:pos]) for row in prefix)
            known = all(not row or old[:pos].count(row) == 1 for row in prefix)
            positions = [old[:pos].index(row) for row in prefix if row and row in old[:pos]]
            revisited = known and len(positions) >= 2 and positions == sorted(positions)
            if not pinned and not revisited:
                continue
        matcher = _difflib.SequenceMatcher(None, old[pos:], new[offset:], autojunk=False)
        blocks = matcher.get_matching_blocks()
        equal = sum(block.size for block in blocks)
        if equal < max(1 if revisited else 3, 0.65*min(len(old)-pos, len(new)-offset)):
            continue
        candidates.append((equal, -offset, pos, offset, matcher))
    if not candidates:
        return None
    _, _, pos, offset, matcher = max(candidates, key=lambda c:c[:2])
    left, right = merged[pos:], incoming[offset:]
    joined, disputed = [], []
    for tag, a0, a1, b0, b1 in matcher.get_opcodes():
        xs, ys = left[a0:a1], right[b0:b1]
        if tag == 'equal':
            joined.extend(y if ('[CUT OFF]' in x and '[CUT OFF]' not in y) or
                          (y.rstrip() in prefer and x.rstrip() not in prefer and '[CUT OFF]' not in y)
                          else x for x,y in zip(xs,ys))
        elif tag == 'delete':
            joined.extend(xs)
        elif tag == 'insert':
            joined.extend(ys)
        elif len(xs)==1 and '[CUT OFF]' in xs[0] and ys and ys[0].strip().startswith(xs[0].replace('[CUT OFF]','').strip()):
            joined.extend(ys)
        elif len(xs)==len(ys):
            for x,y in zip(xs,ys):
                chosen = x if x.rstrip() in prefer and y.rstrip() not in prefer else y
                if x.strip()!=y.strip() and (x.rstrip() in prefer)==(y.rstrip() in prefer):
                    disputed.append(len(joined))
                joined.append(chosen)
        else:
            disputed.append(len(joined))
            joined.extend(xs+ys)
    result = merged[:pos]+joined
    for index in disputed:
        notes.setdefault('overlap_conflicts',[]).append(_conflict_context(result,pos+index))
    return result


def _rpg_section_frame(merged, incoming):
    """Place a revisited RPG routine by its unique change comment, preserving its tail."""
    marker = _re.compile(r'\*\s+(?:CHG|ENH)-[\w-]+:.*')
    norm = lambda row: row.replace('[CUT OFF]', '').strip().rstrip('.')
    for offset, row in enumerate(incoming):
        key = norm(row)
        if not marker.fullmatch(key):
            continue
        positions = [i for i, old in enumerate(merged) if norm(old) == key]
        if len(positions) != 1:
            continue
        start = positions[0]
        prefix = [norm(line) for line in incoming[:offset] if line.strip()]
        preceding = [norm(line) for line in merged[:start] if line.strip()]
        if prefix and (len(prefix) < 2 or prefix[-2:] != preceding[-2:]):
            continue
        end = next((i for i in range(start+1, len(merged))
                    if marker.fullmatch(norm(merged[i]))), len(merged))
        fresh = incoming[offset:]
        if not any(_re.fullmatch(r'C\s+\w+\s+BEGSR', norm(line), _re.I) for line in fresh):
            continue
        # This frame must revisit one routine, rather than span another routine.
        if any(marker.fullmatch(norm(line)) for line in fresh[1:]):
            continue
        old = [line for line in merged[start:end] if line.strip()]
        new = [line for line in fresh if line.strip()]
        matcher = _difflib.SequenceMatcher(None, list(map(norm, old)), list(map(norm, new)), autojunk=False)
        if sum(block.size for block in matcher.get_matching_blocks()) < 3:
            continue
        joined = []
        for tag, a0, a1, b0, b1 in matcher.get_opcodes():
            if tag == 'equal':
                joined.extend(y if '[CUT OFF]' in x and '[CUT OFF]' not in y else x
                              for x, y in zip(old[a0:a1], new[b0:b1]))
            elif tag == 'delete':
                joined.extend(old[a0:a1])
            elif tag == 'insert' or not any(line.strip() for line in old[a0:a1]):
                joined.extend(new[b0:b1])
            else:
                # Differing meaningful source is ambiguous; retain the review warning.
                break
        else:
            return merged[:start] + joined + merged[end:]
    return None


def _prepend(merged: list, b: list, min_overlap: int = 2) -> "list | None":
    """b is an earlier part of the file when its last lines are where merged begins. Editors with sticky scroll pin the
    enclosing lines (<html>, a class or function header) at the top of every screen, so the match may start a few rows
    into merged; those pinned rows are dropped."""
    for skip in range(0, 7):
        head_all = merged[skip:]
        for k in range(min(len(b), len(head_all), 60), max(min_overlap, 3 if skip else min_overlap) - 1, -1):
            head, tail = head_all[:k], b[-k:]
            if k < 4 and sum(len(_re.sub(r"\W", "", x)) for x in head) < 12:
                continue
            sims = [_sim(x, y) for x, y in zip(tail, head)]
            # every line must match (a long overlap may hold one line read a little differently by the two screenshots)
            if min(sims) >= 0.85 or (k >= 12 and min(sims) >= 0.7 and sum(sims) / k >= 0.95):
                return b[:-k] + head_all
    return None


def _upgrade_cut(merged: list, b: list) -> list:
    """Replace a line cut off at a screen edge with the whole copy of it from another screenshot."""
    whole = [l for l in b if l.strip() and "[CUT OFF]" not in l]
    out = []
    for line in merged:
        if "[CUT OFF]" in line:
            stem = line.replace("[CUT OFF]", "").rstrip()
            matches = list(dict.fromkeys(w for w in whole if len(w.rstrip()) >= len(stem) and w.rstrip().startswith(stem)))
            full = matches[0] if len(matches) == 1 else None
            line = full if full is not None else line
        out.append(line)
    return out


def _fuzzy_overlap(merged: list, lines: list, notes=None):
    """Join a screen onto the text so far when their shared rows read differently (a separator comment drawn with other
    dashes, a spacing change, an extra blank row), which the strict matcher in _stitch_two refuses. Rows are compared by their
    letters and digits only. It needs a long run of distinctive agreeing rows, dense, at the end of the text so far and the
    start of the new screen, so a repeated template routine cannot pull the screen onto the wrong place. Returns the joined
    rows or None."""
    key = lambda row: _re.sub(r"[\W_]+", "", row.replace("[CUT OFF]", "").lower())
    tail = [i for i in range(max(0, len(merged) - 80), len(merged)) if key(merged[i])]
    head = [j for j in range(min(len(lines), 80)) if key(lines[j])]
    if len(tail) < 8 or len(head) < 8:
        return None
    blocks = _difflib.SequenceMatcher(None, [key(merged[i]) for i in tail], [key(lines[j]) for j in head],
                                      autojunk=False).get_matching_blocks()
    pairs = [(tail[a + n], head[b + n]) for a, b, size in blocks for n in range(size)]
    if sum(1 for i, _ in pairs if len(key(merged[i])) >= 4) < 8:
        return None
    (first_i, first_j), (last_i, last_j) = pairs[0], pairs[-1]
    if sum(1 for j in head if j < first_j) > 3:
        return None   # the screen shows rows above the overlap that the text so far lacks: not a plain scroll
    if sum(1 for i in tail if i > last_i) > 8:
        return None   # the overlap must end near the end of the text so far
    span_j = sum(1 for j in head if first_j <= j <= last_j)
    span_i = sum(1 for i in tail if first_i <= i <= last_i)
    if len(pairs) < 0.7 * span_j or span_i > 1.3 * span_j + 4:
        return None
    if notes is not None:
        notes.setdefault("fuzzy_overlaps", []).append(len(pairs))
    return merged + lines[last_j + 1:]


def _bridge(merged: list, incoming: list):
    """A screenshot added later can fill the gap where two screens never overlapped: it holds the line that starts the
    far side of the gap, and ends on the line that follows it. Returns (merged, resolved_break) or None."""
    norm = lambda line: line.replace('[CUT OFF]', '').strip()
    inc = [norm(l) for l in incoming]
    for b in range(1, len(merged) - 2):
        if merged[b].strip() or not merged[b-1].strip() or not merged[b+1].strip():
            continue
        head, after = norm(merged[b+1]), norm(merged[b+2])
        if len(head) < 4 or len(after) < 4 or inc.count(head) != 1:
            continue
        h = inc.index(head)
        if h < 1:
            continue
        # A screenshot bridges a gap only if it shows BOTH sides of it: the line before the gap as well as the line after. One that
        # holds only the far side may be showing another copy of a repeated block (paragraph 5200 for paragraph 5160), and would be
        # put in the gap in place of the lines that were never seen.
        near = norm(merged[b-1])
        starts = [i for i in range(h) if len(near) >= 6 and inc[i] and (inc[i] == near or (
            '[CUT OFF]' in merged[b-1] and inc[i].startswith(near[:max(6, len(near) - 4)])))]
        if len(starts) != 1:
            continue
        ends = [j for j in range(h+1, len(inc)) if inc[j] and after.startswith(inc[j]) and (inc[j] == after or '[CUT OFF]' in incoming[j])]
        if not ends:
            continue
        j = ends[-1]
        return merged[:b] + incoming[starts[0] + 1:j] + merged[b+2:], (merged[b-1].rstrip(), merged[b+1].rstrip())
    return None


def stitch_parts(parts: list) -> str:
    """Join per-image text, merging the overlap between consecutive chunks so
    scroll captures don't repeat their shared lines."""
    return _stitch(parts, frozenset(), {})


def _drop_cut_duplicates(lines: list) -> list:
    """A row cut by the screen edge is read as part of a line, with the [CUT OFF] marker; when the whole line follows or
    precedes it in the stitched text, the partial row is a repeat of that line (and a misread of its start does not stop it being
    one: the two rows are nearly the same text). It is dropped. A cut row with no whole line beside it is kept."""
    out = []
    for i, line in enumerate(lines):
        if "[CUT OFF]" in line and line.strip():
            base = line.replace("[CUT OFF]", "").strip()
            near = [lines[j] for j in (i - 1, i + 1) if 0 <= j < len(lines) and lines[j].strip() and "[CUT OFF]" not in lines[j]]
            if len(base) >= 8 and any(_difflib.SequenceMatcher(None, base, n.strip(), autojunk=False).ratio() >= 0.75
                                      and len(n.strip()) >= 0.8 * len(base) for n in near):
                continue
        out.append(line)
    return out


def _frame_rows(parts, metas, trimmed):
    """Per screenshot: its image, height and the pixel bands of its text rows, so the scroll between two screenshots can say
    which lines are repeats. `bands` pairs each non-blank text line with its band when the counts agree (rows the pipeline
    dropped from the edges are accounted for); otherwise only the list of bands is kept and the text decides the exact line.
    None when the image is missing or unreadable."""
    from core import colfix
    dropped = {}
    for k, edge, n in trimmed or []:
        dropped.setdefault(k, {})[edge] = n
    out = []
    for k, part in enumerate(parts):
        path = (metas[k] or {}).get("image") if k < len(metas) else None
        info = None
        if path:
            try:
                ink, bands = colfix._ink(path), []
                colfix._rows(ink, bands_out=bands)
                cut = dropped.get(k, {})
                bands = bands[cut.get("head", 0):len(bands) - cut.get("tail", 0)]
                filled = [i for i, l in enumerate(part.split("\n")) if l.strip()]
                info = {"image": path, "height": int(ink.shape[0]), "all": bands, "filled": filled,
                        "bands": dict(zip(filled, bands)) if len(filled) == len(bands) else None}
            except Exception:  # noqa: BLE001 - the pixel evidence is an extra
                info = None
        out.append(info)
    return out


def _seam(merged, head, m=4, slack=3, clipped=3):
    """Where `head` (the lines a screenshot shares with the previous one) ends inside the text read so far: the index in
    `merged` of the last of its final `m` non-blank lines, found among the last few lines of the text. The lines must agree in
    order, numbers and names included, with at most one line in `m` read differently, so a look-alike block (paragraphs that
    differ in a number) is never taken for the seam. The last rows of `head` may be rows the previous screenshot showed clipped
    at its bottom edge, which the text does not hold yet: up to `clipped` of them are set aside and count as new.
    Returns (index in merged, number of trailing rows of head set aside), or None."""
    key = lambda l: " ".join(l.replace("[CUT OFF]", "").split())
    filled = [i for i, l in enumerate(merged) if l.strip()]
    heads = [l for l in head if l.strip()]
    for skip in range(clipped + 1):
        wanted = heads[:len(heads) - skip][-m:]
        if len(wanted) < 3:
            return None
        for end in range(len(filled) - 1, max(len(filled) - 1 - slack, len(wanted) - 2), -1):
            window = [merged[i] for i in filled[end - len(wanted) + 1:end + 1]]
            if len(window) < len(wanted):
                continue
            same = sum(1 for x, y in zip(window, wanted) if key(x) == key(y) or _sim(x, y) >= 0.9)
            if same >= len(wanted) - (1 if len(wanted) >= 4 else 0):
                return filled[end], skip
    return None


def _guided_agrees(lines, guided, min_rows=6, thresh=0.8, share=0.8):
    """Does the screen the pixels call 'already seen' really repeat the text above it? The pixel scroll estimate says how many of a
    screenshot's rows are new; the rest must be rows the text already holds, matching row for row. On repetitive content (tables of
    near-identical INSERT lines) a wrong alignment can pass a check of the seam alone, and everything the estimate calls a repeat is
    then thrown away. If most of the claimed repeats do not read like the end of the text they would sit on, the estimate is wrong."""
    text, new = guided[0], guided[1]
    repeated = len(lines) - new
    if repeated < min_rows:
        return True
    head = [l for l in lines[:repeated] if l.strip()]
    base = [l for l in text[:len(text) - new] if l.strip()]
    if len(head) < min_rows or len(base) < len(head):
        return True
    tail = base[-len(head):]
    if sum(1 for a, b in zip(tail, head) if _sim(a, b) >= thresh) < share * len(head):
        return False
    # Rows the screenshot calls repeats are the same rows read twice, so they read the same. Blocks that repeat with only a number or a
    # name changed (R01/R02, a limit of 18750 against 19500) pass a similarity test one block out, and the estimate then lands on the
    # wrong copy and drops the lines between.
    def same(a, b):
        a, b = " ".join(a.replace("[CUT OFF]", "").split()), " ".join(b.replace("[CUT OFF]", "").split())
        return a == b or a.startswith(b) or b.startswith(a)
    return sum(1 for a, b in zip(tail, head) if not same(a, b)) <= max(1, len(head) // 25)


def _pixel_guided_checked(merged, lines, *args, **kwargs):
    """_pixel_guided, but None (the pixels cannot say) when its claimed repeats do not match the text they would repeat."""
    guided = _pixel_guided(merged, lines, *args, **kwargs)
    if guided is None:
        return None
    # a new screenshot adds lines after what is already read; it never takes earlier lines away. In repeated blocks a scroll estimate
    # can be one block out and the screenshot then lands on the wrong copy, silently dropping the lines between.
    keep = max(0, len(merged) - 4)
    if [x.rstrip() for x in guided[0][:keep]] != [x.rstrip() for x in merged[:keep]]:
        return None
    return guided if _guided_agrees(lines, guided) else None


def _pixel_guided(merged, lines, info, at, prev_image, clipped=0):
    """Append `lines` (a screenshot) to `merged` using the scroll the pixels measured between it and the screenshot before it,
    instead of guessing the overlap from text. Rows with any part on the previous screen are repeats, the rest are new, so
    everything after the repeats is appended and nothing else. When the screenshot's rows pair one-to-one with its lines the
    pixels set the boundary; otherwise they give it to within a few lines and the boundary is the one whose last repeated
    lines match the end of `merged`. Returns (text, number of new lines, whether the shift is firmly established) or None when
    the pixels cannot say (no unique shift, scrolled backwards or past the previous screen, or repeats that do not read like
    the end of `merged`)."""
    from core import scrollshift
    try:
        est = scrollshift.estimate(prev_image, info["image"], min_share=0.5)
    except Exception:  # noqa: BLE001
        return None
    if not est.get("ok") or est["shift"] <= 0 or not info["all"]:
        return None
    if est.get("overlap_lines", 0) > len(info["all"]) + 2:
        return None                     # more overlapping rows than the screenshot has: a look-alike alignment, not a scroll
    heights = sorted(b - t for t, b in info["all"])
    visible = est["height"] - est["shift"]
    over = sum(1 for t, _ in info["all"] if t < visible - 0.1 * heights[len(heights) // 2])
    if not over:
        return None
    filled = [i for i, l in enumerate(lines) if l.strip()]
    if info["bands"] is not None:
        seen = [j for j, i in enumerate(at) if info["bands"].get(i) and info["bands"][i][0] < visible - 0.1 * heights[len(heights) // 2]]
        if not seen:
            return None
        guesses = [seen[-1] + 1]
    else:
        estimate = over - sum(1 for i in info["filled"] if i < at[0])
        if estimate < 3 or estimate > len(filled):
            return None
        guesses = [filled[n - 1] + 1 for n in range(max(3, estimate - 3), min(len(filled), estimate + 3) + 1)]
        guesses.sort(key=lambda c: abs(sum(1 for i in filled if i < c) - estimate))
    for cut in guesses:
        found = _seam(merged, lines[:cut], clipped=clipped)
        if found is not None:
            end, skip = found
            cut -= _trailing_span(lines[:cut], skip)
            return merged[:end + 1] + lines[cut:], len(lines) - cut, est["share"] >= 0.8
    return None


def _trailing_span(head, skip):
    """How many lines at the end of `head` hold its last `skip` non-blank lines (blank lines between them included)."""
    span, seen = 0, 0
    for line in reversed(head):
        span += 1
        seen += bool(line.strip())
        if seen == skip:
            return span
    return span if skip else 0


def _appended_repeats(merged, stitched, appended, run=10):
    """Does what a stitch appended repeat, line for line, a run of what was already read? Real code repeats short patterns, but
    a run of ten or more identical lines (numbers and names included) that the text already holds is a screenshot that was
    appended twice: the signature of an overlap the text could not find."""
    if appended < run or stitched is None:
        return False
    key = lambda l: " ".join(l.replace("[CUT OFF]", "").split())
    new = [key(l) for l in stitched[len(stitched) - appended:] if l.strip()]
    old = [key(l) for l in merged if l.strip()]
    if len(new) < run:
        return False
    match = _difflib.SequenceMatcher(None, old, new, autojunk=False).find_longest_match(0, len(old), 0, len(new))
    return match.size >= max(run, 0.5 * len(new))


def _appended_duplicates(merged, stitched, appended, need=8, share=0.6):
    """Is most of what a stitch appended made of distinctive lines the text already holds exactly once? Two functions with the
    same body make the stitcher look for its overlap in the wrong one, and the screen it appends then repeats lines that were
    unique before. Lines that recur all over a file (the same column in every table, a closing bracket) do not count, which
    keeps a run of new but look-alike lines from being mistaken for a copy."""
    if appended < 12 or stitched is None:
        return False
    key = lambda l: " ".join(l.replace("[CUT OFF]", "").split())
    once = collections.Counter(key(l) for l in merged if l.strip())
    new = [key(l) for l in stitched[len(stitched) - appended:] if len(key(l)) >= 12]
    held = sum(1 for k in new if once.get(k) == 1)
    return held >= need and held >= share * len(new)


def _stitch(parts: list, prefer, notes: dict, rows=None, from_left=None) -> str:
    from core.verify import sideways_merge_ex, sideways_views
    frames, pixel, whole = [], {}, set()
    # fixed-format source (COBOL, RPG, JCL) is full of identical template lines, so a repeat there proves nothing
    fixed_format = source_mode(parts) == "columns"
    for k, part in enumerate(parts):
        lines = part.split("\n")
        at = list(range(len(lines)))        # each kept line's index in the screenshot's own text, for its pixel row
        while lines and not lines[0].strip():
            lines.pop(0)
            at.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
            at.pop()
        # a row clipped by the top or bottom of a screenshot is only a marker; the neighbouring screenshot shows it
        # whole, so it is dropped unless it is the very start or end of the capture
        if len(parts) > 1:
            while len(lines) > 1 and k < len(parts) - 1 and lines[-1].strip() == "[CUT OFF]":
                lines.pop()
                at.pop()
            while len(lines) > 1 and k > 0 and lines[0].strip() == "[CUT OFF]":
                lines.pop(0)
                at.pop(0)
        if lines:
            frames.append(lines)
            if from_left and k < len(from_left) and from_left[k]:
                whole.add(id(lines))
            info = rows[k] if rows and k < len(rows) else None
            if info:
                pixel[id(lines)] = (info, at)
    # screens taken after scrolling right show pieces of lines: stitch the whole-line screens first, then join the
    # pieces onto them, so a capture that starts (or wanders) sideways never becomes the base of the file
    # a screenshot whose column one the pixels placed shows every line from its start, so it cannot be a sideways piece
    sidx = {i for i in sideways_views(frames) if id(frames[i]) not in whole}
    if len(sidx) == len(frames):
        sidx = set()
    order = [f for i, f in enumerate(frames) if i not in sidx] + [f for i, f in enumerate(frames) if i in sidx]
    side_ids = {id(frames[i]) for i in sidx}
    merged: list = []
    for fi, lines in enumerate(order):
        if not merged:
            merged = lines
            continue
        if id(lines) in side_ids:
            got = sideways_merge_ex(merged, lines, force=True)
            if got is not None:
                merged = got[0]
                notes["sideways"] = notes.get("sideways", 0) + got[1]
                notes.setdefault("joined", []).extend(got[2])
            else:
                notes["sideways_unmatched"] = notes.get("sideways_unmatched", 0) + 1
            continue
        if _mostly_contained(lines, merged):
            merged = _upgrade_cut(merged, lines)  # a re-capture adds nothing new, but may show cut lines whole
            continue
        side = sideways_merge_ex(merged, lines)      # scrolled right: the rest of long lines, not new lines
        if side is not None:
            merged = side[0]
            notes["sideways"] = notes.get("sideways", 0) + side[1]
            notes.setdefault("joined", []).extend(side[2])
            continue
        stitched = _rpg_section_frame(merged, lines)
        if stitched is None:
            stitched = _stitch_two(merged, lines, prefer=prefer, notes=notes)
        if stitched is None:
            stitched = _anchored_frame(merged, lines, prefer, notes)
        if stitched is None:
            stitched = _prepend(merged, lines)   # a screenshot added later can show an earlier part of the file
        if stitched is None:
            stitched = _fuzzy_overlap(merged, lines, notes)
        before = order[fi - 1] if fi else None
        if id(lines) in pixel and before is not None and id(before) in pixel and id(before) not in side_ids:
            guided = _pixel_guided_checked(merged, lines, pixel[id(lines)][0], pixel[id(lines)][1],
                                   pixel[id(before)][0]["image"])
            text_new = None if stitched is None else len(stitched) - len(merged)
            # The text found almost no overlap (a short look-alike tail inside the wrong block) while the pixels show a firm
            # scroll of many lines and the repeated lines agree with the end of the text: the screen would be appended twice,
            # so the pixels win. Where the text found a real overlap the text stands: repeated blocks can fool a scroll
            # estimate by one block, and disagreements there are only recorded.
            if guided is not None and text_new is not None and abs(text_new - guided[1]) > 2:
                notes.setdefault("pixel_disagreements", []).append((fi, text_new, guided[1]))
            tiny = text_new is not None and len(lines) - text_new <= 4 and guided is not None and guided[1] < len(lines) - 8
            # the text appended more than twice what the pixels say is new, and the pixels' seam is verified: two functions with
            # the same body make the text look for its overlap in the wrong one, and the whole screen goes in a second time
            heavy = None
            if not fixed_format and not tiny and text_new is not None and text_new >= 20:
                heavy = guided or _pixel_guided_checked(merged, lines, pixel[id(lines)][0], pixel[id(lines)][1],
                                                pixel[id(before)][0]["image"], clipped=3)
                if heavy is not None and (text_new < 2 * heavy[1] + 4 or not _appended_duplicates(merged, stitched, text_new)):
                    heavy = None
            if heavy:
                notes.setdefault("pixel_stitched", []).append((fi, text_new, heavy[1]))
                stitched = heavy[0]
            elif (not fixed_format and not tiny and text_new is not None and text_new >= 10
                    and _appended_repeats(merged, stitched, text_new)):
                # the text appended a run it already holds; the screenshot's own rows may include ones the previous screen showed
                # clipped, so the seam may be looser here than where the text found nothing at all
                again = _pixel_guided_checked(merged, lines, pixel[id(lines)][0], pixel[id(lines)][1],
                                      pixel[id(before)][0]["image"], clipped=3)
                if again is not None and text_new > again[1] + 2:
                    guided, tiny = again, True
            if guided is not None and (text_new is None or tiny):
                notes.setdefault("pixel_stitched", []).append((fi, text_new, guided[1]))
                stitched = guided[0]
        if stitched is None:
            bridged = _bridge(merged, lines)
            if bridged is not None:
                stitched = bridged[0]
                notes["breaks"] = [x for x in notes.get("breaks", []) if tuple(x) != bridged[1]]
        if stitched is None:
            # no overlap with anything read so far: lines between these two screens may never have been on screen
            prev = next((l for l in reversed(merged) if l.strip()), "")
            nxt = next((l for l in lines if l.strip()), "")
            notes.setdefault("breaks", []).append((prev.rstrip(), nxt.rstrip()))
        merged = _upgrade_cut(stitched if stitched is not None else merged + [""] + lines, lines)
    merged = _drop_cut_duplicates(merged)
    from core.cobol.detect import detect_kind
    if detect_kind("\n".join(merged)) == "cobol":
        from core.dedupe import drop_repeated_paragraphs
        merged, repeated = drop_repeated_paragraphs(merged)
        if repeated:
            notes["repeated_paragraphs"] = repeated
    return "\n".join(merged)


def analyse_incremental(client, image_paths: list, cache_dir: Path = None) -> dict:
    """Per-image extraction (+ content-hash cache) -> stitched text -> overview.

    Returns the same {"explanation", "extracted_text"} shape as analyse_images,
    so build_docx() and the callers work unchanged.
    """
    parts, metas = [], []
    if cache_dir is not None:
        prefetch_frames(client, [(p, cache_dir) for p in image_paths])
    for path in image_paths:
        if cache_dir is not None:
            extract_to_cache(client, path, cache_dir)
            text = cache_path_for(path, cache_dir).read_text()
            meta = verify_for(path, cache_dir)
        else:
            extracted = extract_structured(client, path)
            text, meta = extracted["raw"], extracted.get("verify") or {}
        if not text.strip():
            raise ValueError(f"No readable text in screenshot {path.name}; incomplete captures cannot be finalized.")
        parts.append(text.strip("\r\n"))
        metas.append(meta)
    full_text, _, notes, statuses = merge_verified(parts, metas)
    if not full_text.strip():
        return {"explanation": "", "extracted_text": "",
                "is_code": False, "language": "", "extension": ""}

    print("  classifying + writing overview...")
    meta = synthesize_final(client, full_text)
    return {
        "explanation": meta["overview"],
        "extracted_text": full_text,
        "is_code": meta["is_code"],
        "language": meta["language"],
        "extension": meta["extension"],
    }




def cache_path_for(path: Path, cache_dir: Path) -> Path:
    """Content-addressed cache location for an image's extracted text."""
    return cache_dir / f"{_content_digest(path)}.md"


_digest_memo: dict = {}
_digest_lock = threading.Lock()


def _content_digest(path: Path) -> str:
    """sha256 of the file, memoized by (path, mtime, size) so unchanged PNGs are hashed once."""
    try:
        st = Path(path).stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return hashlib.sha256(_robust.read_bytes(path)).hexdigest()
    with _digest_lock:
        hit = _digest_memo.get(key)
    if hit:
        return hit
    digest = hashlib.sha256(_robust.read_bytes(path)).hexdigest()
    with _digest_lock:
        if len(_digest_memo) > 4096:
            _digest_memo.clear()
        _digest_memo[key] = digest
    return digest


import threading as _cache_threading
_cache_locks_guard = _cache_threading.Lock()
import weakref as _cache_weakref
_cache_locks = _cache_weakref.WeakValueDictionary()


def _publish_cache(path, text):
    import tempfile
    import os
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(text)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def extract_to_cache(client, path: Path, cache_dir: Path) -> None:
    """Share one in-flight extraction per cache entry and publish complete text atomically."""
    from core import capture_gate
    capture_gate.wait()
    cf = cache_path_for(path, cache_dir)
    key = str(cf.resolve())
    with _cache_locks_guard:
        lock = _cache_locks.setdefault(key, _cache_threading.Lock())
    with lock:
        if cf.exists():
            from core import spacing
            calibration=spacing.calibration_for(path)
            old=verify_for(path,cache_dir)
            if (old.get('spacing') or {}).get('revision')!=spacing.REVISION or old.get('spacing_signature')!=spacing.signature(calibration):
                original=cf.read_text()
                if not cf.with_suffix('.ocr.md').exists():
                    _publish_cache(cf.with_suffix('.ocr.md'),original)
                legacy = _normalize_extract(original) if original.lstrip().startswith('{') and '"raw_transcription"' in original else None
                fixed,checked,_=measured_frame(None,path,legacy['raw'] if legacy else original,calibration=calibration)
                if legacy:
                    checked.update({k:legacy[k] for k in ('numbers','numbers_seen','numbers_rejected') if k in legacy})
                checked.update({k:old[k] for k in ('numbers','numbers_seen','numbers_rejected') if k in old})
                checked['spacing_signature']=spacing.signature(calibration)
                checked['source_sha256']=hashlib.sha256(fixed.encode()).hexdigest()
                _publish_cache(cf.with_suffix('.verify.json'),json.dumps(checked))
                _publish_cache(cf,fixed)
            return
        res = extract_structured(client, path)
        cache_dir.mkdir(parents=True, exist_ok=True)
        from core import spacing
        res.setdefault('verify',{})['spacing_signature']=spacing.signature(spacing.calibration_for(path))
        res['verify']['source_sha256']=hashlib.sha256(res['raw'].encode()).hexdigest()
        _publish_cache(cf.with_suffix('.ocr.md'),res.get('observed_raw',res['raw']))
        try:
            _publish_cache(cf.with_suffix(".corr.json"), json.dumps(res["corrections"]))
        except Exception:  # noqa: BLE001 - corrections are advisory; never fail the cache write
            pass
        try:
            if res.get("verify"):
                _publish_cache(cf.with_suffix(".verify.json"), json.dumps(res["verify"]))
        except Exception:  # noqa: BLE001
            pass
        _publish_cache(cf, res["raw"])


def frame_workers() -> int:
    """How many screenshots are read at once. In batch mode each read waits minutes for its batch, so they all go together."""
    batch = _os.environ.get("CODESNAP_BATCH", "0").lower() in ("1", "true", "on", "yes")
    return max(1, int(_os.environ.get("CODESNAP_FRAME_WORKERS", "40" if batch else "4")))


def prefetch_frames(client, jobs) -> None:
    """Read many screenshots at the same time. `jobs` is a list of (image path, cache dir[, usage bucket]). A frame that fails is skipped
    here and simply read again, with its error raised, when the caller reads it in order."""
    jobs = list(jobs)
    if len(jobs) < 2:
        return
    from core.usage import BucketPool

    def one(job):
        if len(job) > 2 and job[2]:
            from core.usage import _THREAD
            _THREAD.inherited = job[2]   # charged to the file the frame belongs to
        try:
            extract_to_cache(client, job[0], job[1])
        except Exception:  # noqa: BLE001
            pass
    with BucketPool(max_workers=min(len(jobs), frame_workers())) as pool:
        list(pool.map(one, jobs))


def verify_for(path: Path, cache_dir: Path) -> dict:
    """The pixel check and line numbers cached next to an image's text ({} for older captures)."""
    cf = cache_path_for(path, cache_dir).with_suffix(".verify.json")
    try:
        data = json.loads(cf.read_text()) if cf.exists() else {}
        if isinstance(data,dict) and data.get('source_sha256') and data['source_sha256']!=hashlib.sha256(cache_path_for(path,cache_dir).read_text().encode()).hexdigest():
            return {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ── Code fix loop (Milestone 7, Layer C) ─────────────────────────────────────────

def corrections_for(path: Path, cache_dir: Path) -> list:
    """Read the corrections_applied[] cached next to an image's raw text (or [])."""
    cf = cache_path_for(path, cache_dir).with_suffix(".corr.json")
    if cf.exists():
        try:
            data = json.loads(cf.read_text())
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []
    return []


FIX_SYSTEM_PROMPT = (
    "You are correcting a source file that was transcribed from screenshots and "
    "failed to compile. You are given the language, the compiler/parser errors, "
    "and the current code. The errors are TRANSCRIPTION mistakes (a mis-read "
    "character, a missing bracket/colon/semicolon, a wrong quote, a broken indent).\n"
    "Fix ONLY what the errors point to, with the MINIMAL change needed. Do NOT add, "
    "remove, rename, or invent functionality, imports, comments, or logic that is "
    "not clearly required to resolve the specific reported error. Preserve the "
    "original code exactly everywhere else. If a fix is genuinely ambiguous, leave "
    "that line unchanged rather than guessing.\n"
    "Never add a line that was not in the code you were given, and never delete one.\n"
    "Return ONLY the corrected, complete source file — no commentary, no markdown."
)


MAX_FIX_CHARS = 120000   # a whole file goes in and comes back, so a very long one is left as captured
FIX_MAX_TOKENS = 64000   # a whole source file comes back, so the output must not be capped at a few thousand tokens


class FixRejected(ValueError):
    """The model's fix cannot be trusted (truncated, refused, or drastically shorter than the original)."""


def fix_source(client, code: str, language: str, errors: str) -> str:
    """One API call: return a corrected version of the code given compiler errors.

    Streams (large output). Raises FixRejected when the reply was cut off or refused, so a
    truncated file is never mistaken for a fix.
    """
    if len(code) > MAX_FIX_CHARS:
        raise FixRejected("the file is too long to correct in one call; the original was kept")
    kwargs = dict(
        model=READ_MODEL,
        max_tokens=FIX_MAX_TOKENS,
        system=FIX_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": (
            f"Language: {language or 'unknown'}\n\n"
            f"Compiler/parser errors:\n{errors}\n\n"
            f"Current code:\n{code}"
        )}],
    )
    stream = getattr(getattr(client, "messages", None), "stream", None)
    if callable(stream):
        with stream(**kwargs) as s:
            msg = s.get_final_message()
    else:
        msg = client.messages.create(**kwargs)
    reason = getattr(msg, "stop_reason", None)
    if reason == "max_tokens":
        raise FixRejected("the fix was cut off at the output limit; the original was kept")
    if reason == "refusal":
        raise FixRejected("the model declined to produce a fix; the original was kept")
    return "".join(getattr(b, "text", "") for b in msg.content).strip()


def fix_looks_complete(original: str, fixed: str, min_ratio: float = 0.7):
    """None when `fixed` is plausibly a whole corrected file, else the reason it must not replace the original."""
    if not fixed.strip():
        return "the fix was empty"
    before = len([l for l in original.splitlines() if l.strip()])
    after = len([l for l in fixed.splitlines() if l.strip()])
    if before and after < before * min_ratio:
        return f"the fix has {after} lines against {before} in the original (looks truncated)"
    if after > before:
        return f"the fix added {after - before} line(s) that were not in the captured text; a fix may only correct what was captured"
    return None


# ── Document builder ───────────────────────────────────────────────────────────

# Converts Markdown returned by Claude into native Word paragraph styles.
def markdown_to_docx(doc, md_text: str) -> None:
    if not md_text.strip():
        doc.add_paragraph("(No text content detected.)")
        return

    for line in md_text.splitlines():
        if line.startswith("### "):
            doc.add_heading(line[4:].strip(), level=3)
        elif line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:].strip(), level=1)
        elif line.startswith("- ") or line.startswith("* "):
            doc.add_paragraph(line[2:].strip(), style="List Bullet")
        elif len(line) > 2 and line[0].isdigit() and line[1:3] in (". ", ") "):
            doc.add_paragraph(line[3:].strip(), style="List Number")
        elif line.strip() == "":
            doc.add_paragraph("")
        else:
            doc.add_paragraph(line.strip())


# Writes only the extracted text to a Word doc — no headers or labels.
def build_docx(result: dict) -> "Document":
    from docx import Document

    doc = Document()
    extracted = result.get("extracted_text", "").strip("\r\n")
    if extracted.strip():
        for line in extracted.splitlines():
            doc.add_paragraph(line)
    else:
        doc.add_paragraph("(No text content was extracted from the images.)")
    return doc


EXPLAIN_SYSTEM_PROMPT = (
    "You are given a compiler/parser error from source code that was transcribed from a "
    "screenshot. In 1-2 short, plain-English sentences, explain what the error means and which "
    "LINE it is on. If it looks like a transcription/scan artifact \u2014 an extra or missing "
    "brace, bracket, parenthesis, quote, semicolon, or colon rather than a real logic bug \u2014 "
    "say it is likely a scan artifact and exactly what to add or remove to fix it. Always name the "
    "line number. Be concise and friendly; do NOT output code or restate the raw error verbatim."
)


def explain_error(client, language: str, errors: str, code: str = "") -> str:
    """One cheap call: a plain-English, line-referenced explanation of a compiler error."""
    if not errors or errors.strip().lower() == "none":
        return ""
    try:
        msg = client.messages.create(
            model=TEXT_MODEL, max_tokens=1024, system=EXPLAIN_SYSTEM_PROMPT,
            messages=[{"role": "user", "content":
                       f"Language: {language or 'unknown'}\n\nCompiler error:\n{errors}\n\nCode:\n{code[:4000]}"}],
        )
        return "".join(getattr(b, "text", "") for b in msg.content).strip()
    except Exception:  # noqa: BLE001
        return ""


INDENT_REVIEW_SYSTEM = (
    "You are inspecting a screenshot of source code for INDENTATION mistakes ONLY. Judge by the "
    "visible horizontal alignment of each line \u2014 NOT by what the code 'should' look like. Flag a "
    "line only when its indentation is visibly inconsistent with the block it belongs to: e.g. a "
    "line indented MORE or LESS than its siblings, a body not indented under its header, or a "
    "sudden unexplained jump in indentation. Do NOT normalise in your head \u2014 if a line sticks out, "
    "report it exactly as it appears.\n"
    "Return ONLY a JSON object: {\"issues\": [{\"line_text\": <the code on the mis-aligned line, "
    "trimmed of leading spaces>, \"problem\": <\"over-indented\"|\"under-indented\"|\"inconsistent\">, "
    "\"note\": <short reason, e.g. 'one level deeper than the lines around it'>}]}. Return an EMPTY "
    "issues array if the indentation looks consistent. Be CONSERVATIVE: only flag a line you are "
    "confident is visibly misaligned; when in doubt, do not flag it."
)


def review_indentation(client, image_paths, language: str = "") -> list:
    """Image-level indentation check: look at the screenshot(s) and report lines whose
    indentation is visibly inconsistent with their block. Catches indent errors the
    faithful transcription may have silently auto-corrected. Returns a list of
    {line_text, problem, note}. Conservative; [] on any failure."""
    imgs = sorted(image_paths or [])[:8]
    content = []
    for p in imgs:
        try:
            p = Path(p)
            b64 = base64.standard_b64encode(_robust.read_bytes(p)).decode()
            content.append({"type": "image", "source": {"type": "base64",
                            "media_type": _media_type(p), "data": b64}})
        except Exception:  # noqa: BLE001
            pass
    if not content:
        return []
    content.append({"type": "text", "text":
                    f"Language: {language or 'unknown'}. Inspect the code for indentation mistakes. "
                    "Return only the JSON object."})
    try:
        msg = client.messages.create(model=READ_MODEL, max_tokens=4096, system=INDENT_REVIEW_SYSTEM,
                                     messages=[{"role": "user", "content": content}])
        raw = "".join(getattr(b, "text", "") for b in msg.content).strip()
        data = _parse_json(raw) or {}
        issues = data.get("issues", []) if isinstance(data, dict) else []
        if not issues and getattr(msg, "stop_reason", None) == "max_tokens":
            from core.cobol.columns import _complete_issues
            issues = _complete_issues(raw)       # a reply cut off mid-list still has its whole issues
        return [i for i in issues if isinstance(i, dict) and str(i.get("line_text", "")).strip()]
    except Exception:  # noqa: BLE001
        return []
