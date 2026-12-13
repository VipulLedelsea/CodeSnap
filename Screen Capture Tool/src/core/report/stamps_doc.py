"""The TOGAF document as its own Word document, and as a one-row CSV for the register's Applications tab.

Built from the saved profile (core.stamps_profile) and only while it still matches the findings and inputs it was written
from. Finding tags become file and line references, the report's wording cleanup and the client redaction rules are applied,
and the document says when the review behind it is a draft. Fields the register owner fills (record status, wave, portfolio
quadrant and the like) are left out.
"""
import csv
import io
import re
from datetime import datetime

from .summary_doc import DRAFT_NOTE

REVIEWER_NOTE = ("Fields the register owner sets are not included. Scores are proposed, not agreed: the project has not defined scores 2 to 4. "
                 "Read the Confidence column first. Confirmed rests on code or an interview, As understood on a document or the inventory, "
                 "and Unknown means the input did not support the field.")


def _keep_ranges(value):
    """The report's style rules without the dash change: a statute range or a date range is copied exactly as the source gives it."""
    from core import exec_summary as ES
    parts = re.split(r"(?<=\d)([\u2013\u2014])(?=\d)", value or "")
    return "".join(p if i % 2 else ES.clean_style(p) for i, p in enumerate(parts))


def _cell(value):
    """A CSV cell that a spreadsheet will read as text, never as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def content(store):
    """The profile as plain, finished text ready to lay out, or None when there is no current profile."""
    from core import deepdive
    from core import exec_summary as ES
    from core import stamps_profile as SP
    profile = SP.current(store)
    if not profile:
        return None
    from . import _redactor
    from .wording import clean
    index = ES.finding_index(store)
    verbatim = [a["name"] for a in store.artifacts()]
    redact = _redactor(store)

    def text(value):
        value = ES.plain_refs(value or "", index, limit=3)
        value = re.sub(r"\blines (\d+)-\1\b", r"line \1", value)
        return redact(clean(_keep_ranges(value), verbatim=verbatim)).strip()

    ran = profile.get("ran_at") or ""
    try:
        date = datetime.strptime(ran[:10], "%Y-%m-%d").strftime("%d %B %Y").lstrip("0")
    except ValueError:
        date = datetime.now().strftime("%d %B %Y").lstrip("0")
    sections = [(code, title, [[f, text(profile["rows"][f]["value"]), text(profile["rows"][f]["evidence"]), profile["rows"][f]["confidence"]]
                               for f in fields]) for code, title, fields in SP.SECTIONS]
    slug = store.info["slug"]
    return {"title": "TOGAF document", "program": redact(store.info.get("name") or slug), "date": date,
            "draft": DRAFT_NOTE if deepdive.report_stage(store) == "draft" else "",
            "coverage": text(profile.get("coverage")), "sections": sections,
            "needs": [(what, fields) for what, fields in SP.empty_needs(profile["rows"])],
            "conflicts": [text(x) for x in profile.get("conflicts") or []], "questions": [text(x) for x in profile.get("questions") or []]}


def csv_bytes(store):
    """One header row of the register's field names and one row of values, ready to paste; None without a current profile."""
    c = content(store)
    if c is None:
        return None
    flat = [(f, v) for _, _, rows in c["sections"] for f, v, _, _ in rows]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f for f, _ in flat])
    w.writerow([_cell(v) for _, v in flat])
    return buf.getvalue().encode("utf-8-sig")


def docx_bytes(store):
    """The Word file, or None when there is no current profile."""
    c = content(store)
    if c is None:
        return None
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    doc = Document()
    from . import settings as _settings
    _s = _settings.get(store)
    cp = doc.core_properties
    cp.author = cp.last_modified_by = _s["prepared_by"]
    cp.title = f"TOGAF document"
    cp.comments = cp.keywords = cp.category = ""
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10)
    for level, size in (("Title", 24), ("Heading 1", 13)):
        style = doc.styles[level]
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor(0x1F, 0x2A, 0x44)
    doc.add_paragraph(c["title"], style="Title")
    sub = doc.add_paragraph(f"{c['program']}  |  {c['date']}")
    sub.runs[0].font.color.rgb = RGBColor(0x59, 0x59, 0x59)
    if c["draft"]:
        run = doc.add_paragraph().add_run(c["draft"])
        run.bold = True
        run.font.color.rgb = RGBColor(0xB0, 0x3A, 0x2E)
    doc.add_paragraph().add_run(REVIEWER_NOTE).italic = True
    if c["coverage"]:
        p = doc.add_paragraph()
        p.add_run("Coverage: ").bold = True
        p.add_run(c["coverage"])

    def shade(cell, fill):
        pr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), fill)
        pr.append(shd)

    widths = [Inches(1.5), Inches(2.4), Inches(1.9), Inches(0.9)]
    for code, title, rows in c["sections"]:
        doc.add_paragraph(f"{code}. {title}", style="Heading 1")
        t = doc.add_table(rows=1, cols=4)
        t.style = "Table Grid"
        for i, label in enumerate(["Field", "Value", "Evidence", "Confidence"]):
            cell = t.rows[0].cells[i]
            cell.text = ""
            cell.paragraphs[0].add_run(label).bold = True
            shade(cell, "E7EBF3")
        for row in rows:
            cells = t.add_row().cells
            for i, value in enumerate(row):
                cells[i].text = str(value)
        t.autofit = False
        for i, w in enumerate(widths):
            t.columns[i].width = w
            for cell in t.columns[i].cells:
                cell.width = w
        doc.add_paragraph("")
    if c["needs"]:
        doc.add_paragraph("What would fill the empty fields", style="Heading 1")
        doc.add_paragraph("These fields read Not evidenced or Needs date because the code cannot answer them. The inputs below would.")
        for what, fields in c["needs"]:
            p = doc.add_paragraph(style="List Bullet")
            p.add_run(what[0].upper() + what[1:] + ": ").bold = True
            p.add_run("; ".join(fields))
    doc.add_paragraph("Conflicts and questions", style="Heading 1")
    doc.add_paragraph("Conflicts").runs[0].bold = True
    for x in c["conflicts"] or ["None found in the supplied input."]:
        doc.add_paragraph(x, style="List Bullet")
    doc.add_paragraph("Questions").runs[0].bold = True
    for x in c["questions"] or ["None."]:
        doc.add_paragraph(x, style="List Bullet")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
