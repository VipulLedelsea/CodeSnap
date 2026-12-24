"""Bundled third-party libraries are recognised, kept and listed, but not sent to the model."""
from core import deepdive as DD
from core.model import ProgramStore
from core.model import folder_import as fi
from core.model.libraries import identify


def _lib(version="1.3.0", n=4000):
    return f"/** @license AngularJS v{version}\n * (c) 2010-2014 Google, Inc. MIT */\n" + "x\n" * n


def test_known_libraries_are_recognised_with_name_and_version():
    r = identify("Scripts/angular.js", _lib())
    assert r["name"] == "AngularJS" and r["version"] == "1.3.0"
    assert identify("Scripts/jquery-2.1.4.js", "/*! jQuery v2.1.4 */\n" + "a\n" * 900)["version"] == "2.1.4"
    assert identify("admin/editors/tinymce/plugins/lists/plugin.min.js", "a" * 3000)["name"] == "lists plugin"


def test_the_clients_own_scripts_are_not_mistaken_for_libraries():
    assert identify("Scripts/blog.js", "function a(){}\n" * 200) is None
    assert identify("Scripts/app.js", "// (c) 2020 Acme Ltd\nvar x = 1;\n" * 50) is None
    assert identify("Custom/Widgets/Foo/widget.js", "var a = 1;\n" * 40) is None
    assert identify("src/Program.cs", "class P {}") is None            # only scripts and styles


def test_a_plugin_keeps_its_own_name_and_version():
    r = identify("Scripts/jquery.validate-vsdoc.js", "/*! jQuery Validation Plugin - v1.14.0 */\n" + "x\n" * 600)
    assert r["name"] != "jQuery" and r["version"] == "1.14.0"


def _tree(root):
    (root / "app").mkdir()
    (root / "app" / "Home.cs").write_text("class Home {}")
    (root / "app" / "site.js").write_text("function a(){}\n" * 30)
    (root / "app" / "Scripts").mkdir()
    (root / "app" / "Scripts" / "angular.js").write_text(_lib())
    (root / "app" / "Scripts" / "jquery-2.1.4.min.js").write_text("/*! jQuery v2.1.4 */" + "a" * 3000)


def test_import_keeps_libraries_but_does_not_queue_them_for_the_model(tmp_path, monkeypatch):
    monkeypatch.delenv("CODESNAP_SKIP_LIBRARIES", raising=False)
    src = tmp_path / "p"
    src.mkdir()
    _tree(src)
    store = ProgramStore.create("libs", root=tmp_path / "home")
    res = fi.add_folder_files(store, src)
    assert res["libraries"] == 2 and sorted(res["names"]) == ["Home.cs", "site.js"]
    types = {a["name"]: a["artifact_type"] for a in store.artifacts()}
    assert types["angular.js"] == "library" and types["jquery-2.1.4.min.js"] == "library" and types["site.js"] != "library"
    assert not any(a["artifact_type"] == "library" for a in DD.pending(store))
    inv = store.get_meta("folder_inventory")[0]
    libs = [g for g in inv["groups"] if g["kind"] == "third-party library"]
    assert libs and libs[0]["files"] == 2 and "AngularJS 1.3.0" in libs[0]["reason"] and "not reviewed line by line" in libs[0]["reason"]
    assert inv["total"] == inv["analysed"] + sum(g["files"] for g in inv["groups"])


def test_the_switch_turns_the_skipping_off(tmp_path, monkeypatch):
    monkeypatch.setenv("CODESNAP_SKIP_LIBRARIES", "0")
    src = tmp_path / "p"
    src.mkdir()
    _tree(src)
    store = ProgramStore.create("libs-off", root=tmp_path / "home")
    res = fi.add_folder_files(store, src)
    assert res["libraries"] == 0 and len(res["names"]) == 4
    assert not any(a["artifact_type"] == "library" for a in store.artifacts())


def test_the_togaf_coverage_sentence_does_not_claim_the_libraries_were_read(tmp_path, monkeypatch):
    from core import stamps_profile
    monkeypatch.delenv("CODESNAP_SKIP_LIBRARIES", raising=False)
    src = tmp_path / "p"
    src.mkdir()
    _tree(src)
    store = ProgramStore.create("libs-cov", root=tmp_path / "home")
    fi.add_folder_files(store, src)
    text = stamps_profile._coverage(store)
    assert "AngularJS" not in text.split("were identified")[0]            # not counted among the files read
    assert "2 bundled third-party library files were identified by name and version and not reviewed line by line" in text


def test_a_skipped_library_still_reaches_the_lifecycle_check(tmp_path, monkeypatch):
    from core.security.scan import technologies
    monkeypatch.delenv("CODESNAP_SKIP_LIBRARIES", raising=False)
    src = tmp_path / "p"
    src.mkdir()
    (src / "Scripts").mkdir()
    (src / "Scripts" / "jquery-1.9.1.js").write_text("/*! jQuery v1.9.1 | (c) 2005, 2012 jQuery Foundation */\n" + "a\n" * 900)
    (src / "Scripts" / "angular.js").write_text(_lib("1.3.0"))
    store = ProgramStore.create("libs-eol", root=tmp_path / "home")
    fi.add_folder_files(store, src)
    rows = technologies(store)
    by = {(r["name"], r.get("version") or r.get("cycle")): r for r in rows}
    assert any("jquery" in str(k[0]).lower() and "1.9" in str(k[1]) for k in by), rows
    assert any("angular" in str(k[0]).lower() for k in by), rows


def test_a_captured_library_is_listed_and_not_sent_to_the_model(tmp_path, monkeypatch):
    from core.model import complete_capture, ingest_capture
    monkeypatch.delenv("CODESNAP_SKIP_LIBRARIES", raising=False)

    class NoModel:
        def __getattr__(self, name):
            raise AssertionError("a bundled library was sent to the model")

    store = ProgramStore.create("libs-capture", root=tmp_path / "home")
    saved = ingest_capture(store, NoModel(), [], {"code": _lib(), "extension": "js", "code_name": "angular"})
    later = store.add_pending_capture([])
    filled = complete_capture(store, NoModel(), later, {"code": _lib("1.14.0"), "extension": "js", "code_name": "jquery"})
    for art_id in (saved, filled):
        assert store.artifact(art_id)["artifact_type"] == "library"
    assert not DD.pending(store)


def test_a_captured_file_with_only_a_library_like_name_is_still_reviewed(tmp_path, monkeypatch):
    from core.model import ingest_capture
    monkeypatch.delenv("CODESNAP_SKIP_LIBRARIES", raising=False)
    store = ProgramStore.create("libs-own", root=tmp_path / "home")
    art_id = ingest_capture(store, None, [], {"code": "function a(){}\n" * 20, "extension": "js", "code_name": "react"})
    assert store.artifact(art_id)["artifact_type"] != "library"
