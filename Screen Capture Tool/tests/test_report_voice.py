"""The reports read as written by an architect: no field names as identifiers, no library names in the file properties,
no space eaten in front of .NET, and no tool or AI vocabulary."""
import io
import re

from core import exec_summary as ES
from core.report.wording import clean


def test_dot_net_keeps_its_space():
    for text in ("the underlying .NET platform", "skills for .NET/AngularJS", "and .NET Framework 4.5, jQuery"):
        assert ES.clean_style(text) == text
        assert ES.check_citations(text, {}, []) == text


def test_punctuation_after_a_citation_still_closes_up():
    assert ES.check_citations("Passwords are stored in clear text [X.cs:F9] .", {}, []) == "Passwords are stored in clear text."
    assert ES.check_citations("one , two ; three .", {}, []) == "one, two; three."


def test_field_names_are_written_as_words():
    assert ES.clean_style("criticality_tier and confirmed business criticality") == "criticality tier and confirmed business criticality"
    assert ES.clean_style("hosting_cost, users_volumes") == "hosting cost, users volumes"
    assert ES.clean_style("employee_id stays a code identifier") == "employee_id stays a code identifier"


def test_report_wording_hides_how_it_was_made():
    for text in ("screenshots of the app", "transcribed from the screen", "captured files", "scanned the website"):
        out = clean(text)
        assert not re.search(r"screenshot|transcri|captur|scanned", out, re.I), out


def test_summary_and_togaf_files_name_the_firm_not_the_library(tmp_path, monkeypatch):
    import pytest
    docx = pytest.importorskip("docx")
    from core.model import ProgramStore
    from core.report import stamps_doc, summary_doc
    store = ProgramStore.create("voice", root=tmp_path)
    store.set_meta("report_settings", {"prepared_by": "Ledelsea"})
    monkeypatch.setattr(summary_doc, "content", lambda s: {
        "title": "Executive summary", "program": "P", "date": "1 January 2027", "draft": "", "verdict": "Remediate", "provisional": False,
        "needed": [], "what": "A site.", "reasons": ["r"], "risks": [], "lifecycle": (True, "Supported."), "decision": "d", "confidence": ("medium", "Coverage is partial."),
        "evidence": [], "report_file": "r.docx"})
    monkeypatch.setattr(stamps_doc, "content", lambda s: {
        "title": "TOGAF document", "program": "P", "date": "1 January 2027", "draft": "", "coverage": "", "sections": [],
        "needs": [], "conflicts": [], "questions": []})
    for module in (summary_doc, stamps_doc):
        body = module.docx_bytes(store)
        props = docx.Document(io.BytesIO(body)).core_properties
        assert props.author == "Ledelsea" and props.last_modified_by == "Ledelsea" and "python-docx" not in (props.author or "")
