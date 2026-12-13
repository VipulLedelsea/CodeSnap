from pathlib import Path

from core.model import folder_import as fi


def _tree(root: Path):
    (root / "src").mkdir()
    (root / "src" / "a.cs").write_text("class A {}")
    (root / "src" / "logo.png").write_bytes(b"\x89PNG\0\0")
    (root / "src" / "e.cs").write_text("")
    (root / "i18n").mkdir()
    for n in ("en", "fr", "de"):
        (root / "i18n" / f"{n}.js").write_text("var x=1;")
    (root / "lib.dll").write_bytes(b"MZ\0\0")
    (root / ".gitignore").write_text("bin")


def test_every_file_is_accounted_for(tmp_path):
    _tree(tmp_path)
    inv = fi.build_inventory(tmp_path, {"src/a.cs"}, set())
    assert inv["total"] == 8 and inv["analysed"] == 1 and inv["not_analysed"] == 7
    assert sum(g["files"] for g in inv["groups"]) == 7
    kinds = {g["kind"] for g in inv["groups"]}
    assert {"image", "translation resources", "empty file", "compiled library or program", "hidden file"} <= kinds
    translations = [g for g in inv["groups"] if g["kind"] == "translation resources"]
    assert len(translations) == 1 and translations[0]["files"] == 3   # one row for the folder, not one per language
    assert all(g["reason"] for g in inv["groups"])


def test_git_internals_not_counted(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    (tmp_path / "a.cs").write_text("class A {}")
    inv = fi.build_inventory(tmp_path, {"a.cs"}, set())
    assert inv["total"] == 1 and inv["not_analysed"] == 0


def test_report_lists_every_group_not_analysed(tmp_path):
    import io

    import pytest
    docx = pytest.importorskip("docx")
    from core import report as rep
    from core.model import ProgramStore
    src = tmp_path / "proj"
    src.mkdir()
    _tree(src)
    store = ProgramStore.create("inv-report", root=tmp_path / "home")
    fi.add_folder_files(store, src)
    document = docx.Document(io.BytesIO(rep.docx_bytes(store)))
    heads = [p.text for p in document.paragraphs if p.text.startswith("Appendix") and "Files in the supplied folder" in p.text]
    assert heads, "the files appendix is missing from the report"
    table = document.tables[-1]
    assert [c.text for c in table.rows[0].cells][0] == "Folder"
    kinds = {row.cells[1].text for row in table.rows[1:]}
    assert {"image", "translation resources", "empty file"} <= kinds
