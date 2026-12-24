"""A file captured into a program is treated like one read from a folder; only how the text arrives differs."""
import pytest

import team
from core.model import ProgramStore
from webapp import server


def test_a_captured_program_file_is_not_auto_fixed(monkeypatch):
    monkeypatch.setattr(team.analysis, "fix_source", lambda *a, **k: (_ for _ in ()).throw(AssertionError("repaired")))
    broken = "def f(:\n    pass\n"
    out = team.agent_decoder(None, broken, "py", "Python", repair=False)
    assert out["code"] == broken and out["errors"] != "None"


def test_a_finished_capture_starts_the_review_once(tmp_path, monkeypatch):
    monkeypatch.setenv("CODESNAP_PROGRAMS", str(tmp_path))
    store = ProgramStore.create("parity")
    store.set_meta("review_requested", True)
    started = []
    monkeypatch.setattr(server, "_deep_when_ready", lambda slug, artifact_id=None: started.append(slug))
    server._take_review_request("parity")
    server._take_review_request("parity")
    assert started == ["parity"]


def test_a_request_made_while_a_review_runs_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("CODESNAP_PROGRAMS", str(tmp_path))
    store = ProgramStore.create("parity")
    store.set_meta("review_requested", True)
    monkeypatch.setitem(server._DEEP, "parity", {"running": True})
    server._take_review_request("parity")
    assert store.get_meta("review_requested")


def test_a_capture_with_the_same_screenshot_twice_is_saved(tmp_path, monkeypatch):
    from PIL import Image
    from core import spacing
    monkeypatch.setenv("CODESNAP_PROGRAMS", str(tmp_path / "programs"))
    shots = [tmp_path / "001.png", tmp_path / "002.png"]
    for shot in shots:
        Image.new("RGB", (8, 8)).save(shot)
    monkeypatch.setattr(spacing, "calibration_for", lambda p: {"image_sha256": spacing.image_hash(p)})
    store = ProgramStore.create("twice")
    art_id = store.add_pending_capture(shots)
    assert len(store.artifact_evidence(art_id)) == 1


_CODE = """GRACE_DAYS = 7
DAILY_FEE = 2.5


def late_fee(days_overdue):
    if days_overdue <= GRACE_DAYS:
        return 0
    return (days_overdue - GRACE_DAYS) * DAILY_FEE


def notice(name, days_overdue):
    fee = late_fee(days_overdue)
    return f"{name}: you owe ${fee:.2f}\""""


def test_blank_lines_the_reading_dropped_are_put_back_from_the_screenshot(tmp_path):
    from render import render_code
    from core import colfix
    shot = render_code(_CODE, tmp_path / "shot.png", font_size=16)
    collapsed = _CODE.replace("\n\n\n", "\n\n")
    assert colfix.restore_blank_lines(shot, collapsed) == _CODE
    assert colfix.restore_blank_lines(shot, _CODE) == _CODE


def test_a_line_running_off_the_screenshot_is_reported(tmp_path):
    from PIL import Image
    from render import render_code
    from core import colfix
    code = _CODE.replace("def notice(name, days_overdue):", "def notice(name, days_overdue, and_a_long_further_argument=None):")
    shot = render_code(code, tmp_path / "shot.png", font_size=16)
    assert colfix.cut_rows(shot, code) == []
    with Image.open(shot) as image:
        image.crop((0, 0, int(image.width * 0.85), image.height)).save(tmp_path / "narrow.png")
    seen = code.replace("argument=None):", "arg")
    assert [seen.split("\n")[i].startswith("def notice") for i in colfix.cut_rows(tmp_path / "narrow.png", seen)] == [True]


def test_a_dash_in_code_is_not_a_question_but_one_in_text_still_is():
    from core.verify import plain_code_dash
    assert plain_code_dash("        return total - total * 0.15")
    assert plain_code_dash('    log("total") - 1')
    for line in ('    name = "a - b"', "x = 1  # 2000-2099", "a \u2013 b", "# ------", "-- note - here"):
        assert not plain_code_dash(line)


def test_only_serious_doubts_hold_the_review(tmp_path, monkeypatch):
    from core.model import line_review
    from core.verify import REASONS
    store = ProgramStore.create("hold", root=tmp_path / "home")
    art_id = store.add_artifact("a.py", "code", "python", "x = 1\ny = 2\nz = 3")
    monkeypatch.setattr(store, "verification", lambda i: {"flags": [
        {"line": 1, "reason": REASONS["glyph"]}, {"line": 2, "reason": REASONS["cut"]}]})
    monkeypatch.setattr(line_review.edges, "flags", lambda s, a: [])
    art = store.artifact(art_id)
    assert [(i["line"], i["optional"]) for i in line_review.items(store, art)] == [(2, False), (1, True)]
    assert [i["line"] for i in line_review.blocking(store, art)] == [2]


def test_a_lesser_doubt_never_hides_the_line_where_the_code_stops_parsing():
    from core import verify
    code = "x = 1\ndef f(a)\n    return a"
    statuses = {"x = 1": "verified", "def f(a)": "mismatch", "    return a": "verified"}
    out = verify.summarize(code, statuses, name="a.py")
    assert [f["reason"] for f in out["flags"] if f["line"] == 2] == [verify.REASONS["syntax"]]


def test_the_last_line_after_two_blank_lines_is_still_found_on_its_screenshot():
    from core.model.line_review import _locate
    code = "a = 1\nb = 2\n\n\ndef total(x):\n    return sum(x)\n\n\ndef revenue(p):\n    return sum(p)"
    assert _locate(code, code, 10) == 9


@pytest.mark.parametrize("readings, result, text", [
    (["def f(a)"], "agreed", "def f(a)"),
    (["def f(a):", "def f(a):"], "corrected", "def f(a):"),
    (["def f(a):", "def f(a)"], "agreed", "def f(a)"),
    (["def f(a):", "def f(b)"], "unsettled", "def f(a)"),
])
def test_the_second_look_settles_a_line_without_asking(tmp_path, monkeypatch, readings, result, text):
    from types import SimpleNamespace as NS
    from core import second_look, verify
    store = ProgramStore.create("look", root=tmp_path / "home")
    aid = store.add_artifact("a.py", "code", "python", "x = 1\ndef f(a)\n    return a")
    store.set_verification(aid, {"flags": [{"line": 2, "text": "def f(a)", "reason": verify.REASONS["syntax"]}], "flagged": 1,
                                 "lines": 3, "verified": 2, "reread": 0, "confirmed": 0, "joined": 0, "unchecked": 0, "gaps": []})
    monkeypatch.setattr(second_look, "_strip", lambda *a: "picture")
    monkeypatch.setattr(second_look, "_runs_off", lambda *a: False)
    queue = list(readings)

    class Client:
        messages = None

        def create(self, **kw):
            return NS(content=[NS(text="x = 1\n" + queue.pop(0) + "\n    return a")])
    client = Client()
    client.messages = client
    out = second_look.run(client, store, aid)
    assert [r["result"] for r in out] == [result] and not queue
    art = next(a for a in store.artifacts() if a["name"] == "a.py")
    assert art["transcription"].splitlines()[1] == text
    assert not store.verification(art["id"])["flags"]
    assert "not checked by a person" in second_look.note(store, "a.py")


def test_a_line_running_off_the_edge_is_never_settled_by_reading_it_again(tmp_path, monkeypatch):
    from core import second_look, verify
    store = ProgramStore.create("edge", root=tmp_path / "home")
    aid = store.add_artifact("a.py", "code", "python", "x = 1\ndef f(a)\n    return a")
    store.set_verification(aid, {"flags": [{"line": 2, "text": "def f(a)", "reason": verify.REASONS["syntax"]}], "flagged": 1,
                                 "lines": 3, "verified": 2, "reread": 0, "confirmed": 0, "joined": 0, "unchecked": 0, "gaps": []})
    monkeypatch.setattr(second_look, "_runs_off", lambda *a: True)
    assert second_look.run(object(), store, aid) == []          # no model call: a bare object has none to make
    assert [f["reason"] for f in store.verification(aid)["flags"]] == [verify.REASONS["cut"]]
    assert "may not be a real error" in second_look.note(store, "a.py")
