"""Settle a doubtful line by reading it again, enlarged, instead of asking the person.

Only for doubts about what a visible line says (the code stops parsing there, or the row count differs). The strip holding the
line and its neighbours is read by a model that is not shown the earlier reading. If it agrees, the line is confirmed. If not, a
third reading decides: two out of three win, and when all three differ the line is left as first read and marked unsettled.
Nothing here can supply text that no screenshot shows, so cut-off lines and gaps still ask for more screenshots."""
import base64
import io
import re
import sys

from PIL import Image

from core import analysis
from core.model import confirmed
from core.model.line_review import blocking, detail
from core.verify import REASONS

_SETTLES = {REASONS["syntax"], REASONS["rows"], REASONS["mismatch"], REASONS["glyph"]}
_PROMPT = ("Transcribe the text in this strip of a source code screenshot, one output line per visible line. Copy exactly what "
           "is there. Do not correct, complete or add anything, even where the code looks wrong. Return only the text.")


def _strip(store, art, line, near):
    """The enlarged picture of `line` and the lines around it, from the first screenshot that shows them all."""
    wanted = [line, *near]
    bands = {}
    for n in wanted:
        for shot in detail(store, art, n)["screenshots"]:
            if shot["band"]:
                bands.setdefault(shot["id"], {})[n] = shot["band"]
    for evidence, found in bands.items():
        if line not in found:
            continue
        top = min(b[0] for b in found.values())
        bottom = max(b[1] for b in found.values())
        height = found[line][1] - found[line][0]
        with Image.open(store.evidence(evidence)["abs_path"]) as image:
            crop = image.crop((0, max(0, int(top - height / 2)), image.width, min(image.height, int(bottom + height / 2))))
            crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
            data = io.BytesIO()
            crop.convert("RGB").save(data, "PNG")
        return base64.standard_b64encode(data.getvalue()).decode()
    return None


def _runs_off(store, art, line) -> bool:
    """Whether any screenshot shows this line running into the right edge, so its end may never have been on screen. The
    combined file can lose that mark when the screenshots read the line differently, and no second reading can restore it."""
    from core import colfix, spacing
    wanted = (art.get("transcription") or "").splitlines()[line - 1].strip()
    for evidence in store.artifact_evidence(art["id"]):
        cache = store.text_cache_dir / (evidence["sha256"] + ".md")
        if not cache.exists():
            continue
        raw = cache.read_text()
        rows = raw.split("\n")
        with spacing.frame(store.evidence(evidence["id"])["abs_path"]) as (image, _, _):
            for i in colfix.cut_rows(image, raw):
                seen = rows[i].strip()
                if seen and (seen.startswith(wanted) or wanted.startswith(seen)):
                    return True
    return False


def _mark_cut(store, art, line):
    verification = store.verification(art["id"])
    if verification:
        for flag in verification.get("flags") or []:
            if flag.get("line") == line:
                flag["reason"] = REASONS["cut"]
        store.set_verification(art["id"], verification)


def _read(client, picture):
    msg = client.messages.create(model=analysis.READ_MODEL, max_tokens=1024, system=_PROMPT, messages=[{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": picture}},
        {"type": "text", "text": "Transcribe this strip."}]}])
    text = "".join(getattr(b, "text", "") for b in msg.content)
    return [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("```")]


def _between(reading, before, after):
    """What a reading says the line is: the single row between its two neighbours, or None when it cannot be placed."""
    for i, row in enumerate(reading):
        if before is not None and row != before:
            continue
        j = i + 1 if before is not None else i
        if j < len(reading) and (after is None or (j + 1 < len(reading) and reading[j + 1] == after)):
            return reading[j]
    return None


def settle(client, store, art) -> list:
    """Look again at every line of `art` the review is waiting for. Returns one record per line settled."""
    done = []
    for item in blocking(store, art):
        art = store.artifact(art["id"])
        line, lines = item["line"], (art.get("transcription") or "").splitlines()
        if item["gap"] or "[CUT OFF]" in lines[line - 1] or not set(item["reasons"]) <= _SETTLES:
            continue
        if _runs_off(store, art, line):
            _mark_cut(store, art, line)          # part of it is on no screenshot: that needs a wider capture, not a reading
            continue
        previous = next((n for n in range(line - 1, 0, -1) if lines[n - 1].strip()), None)
        following = next((n for n in range(line + 1, len(lines) + 1) if lines[n - 1].strip()), None)
        picture = _strip(store, art, line, [n for n in (previous, following) if n])
        if picture is None:
            continue
        before = lines[previous - 1].strip() if previous else None
        after = lines[following - 1].strip() if following else None
        first = lines[line - 1].strip()
        second = _between(_read(client, picture), before, after)
        if second is None:
            continue                      # the picture does not show it between its neighbours: leave it to the person
        result, text = "agreed", first
        if second != first:
            third = _between(_read(client, picture), before, after)
            if third == second:
                result, text = "corrected", second
            elif third != first:
                result = "unsettled"
        if result == "corrected":
            from core import feedback
            old = lines[line - 1]
            text = old[:len(old) - len(old.lstrip())] + text
            out = feedback.apply(store, [{"op": "artifact.replace_line", "payload": {
                "artifact": art["name"], "line": line, "old_text": old, "new_text": text}}], note="second look: two readings of three")
            if out["warnings"]:
                continue
            art = store.artifact(art["id"])
        confirmed.add(store, art["name"], art.get("transcription"), line)
        verification = store.verification(art["id"])
        if verification:
            store.set_verification(art["id"], verification)          # drops the flags that are now confirmed
        record = {"name": art["name"], "line": line, "result": result, "text": text.strip()}
        allr = store.get_meta("second_look") or {}
        allr.setdefault(art["name"], []).append(record)
        store.set_meta("second_look", allr)
        done.append(record)
    return done


def run(client, store, artifact_id) -> list:
    """`settle` for a freshly captured file; a failure leaves the questions for the person, as before."""
    from core.model.folder_import import is_exact
    try:
        art = store.artifact(artifact_id)
        if client is None or not art or art.get("artifact_type") not in (None, "code") or is_exact(store, art):
            return []
        return settle(client, store, art)
    except Exception as exc:  # noqa: BLE001
        print(f"(second look skipped: {type(exc).__name__}: {exc})", file=sys.stderr)
        return []


def note(store, name, error="") -> str:
    """For the report: the lines of this file that were settled without a person, or that no screenshot shows whole."""
    art = next((a for a in store.artifacts() if a["name"] == name), None)
    cut = [str(f["line"]) for f in ((art and store.verification(art["id"])) or {}).get("flags") or []
           if f.get("reason") == REASONS["cut"]]
    at = re.search(r"\bline (\d+)", error or "")
    if cut and (not at or at.group(1) in cut):          # the error sits on a line that was never seen whole
        where = at.group(1) if at else ", ".join(cut)
        return f" (line {where} ran off the edge of the screenshot, so this may not be a real error.)"
    found = (store.get_meta("second_look") or {}).get(name) or []
    if not found:
        return ""
    where = ", ".join(str(r["line"]) for r in found)
    unsure = " The readings did not agree." if any(r["result"] == "unsettled" for r in found) else ""
    return f" (line {where} read again from the screenshot, not checked by a person.{unsure})"
