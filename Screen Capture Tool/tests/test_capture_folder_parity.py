"""A file captured into a program is treated like one read from a folder; only how the text arrives differs."""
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
