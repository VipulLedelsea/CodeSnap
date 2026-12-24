"""The Batch / Instant choice on the folder page, and Instant mode running as wide as Batch mode used to need."""
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "webapp" / "static"


def test_the_folder_page_has_a_batch_and_instant_choice():
    html = (STATIC / "index.html").read_text()
    folder = html[html.index('id="folderCard"'):html.index('id="progBody"')]
    assert 'id="modeSeg"' in folder and 'data-batch="1"' in folder and 'data-batch="0"' in folder
    assert 'id="modeNote"' in folder


def test_the_capture_card_has_the_same_choice():
    html = (STATIC / "index.html").read_text()
    card = html[html.index('id="captureBlock"'):html.index('id="regionModal"')]
    assert 'id="captureModeSeg"' in card and 'data-batch="1"' in card and 'data-batch="0"' in card
    assert "#captureModeSeg .seg-opt" in (STATIC / "app.js").read_text()


def test_the_choice_and_the_settings_switch_use_one_saved_setting():
    js = (STATIC / "app.js").read_text()
    assert js.count('"/api/settings", { method: "POST"') >= 2
    assert "function showBatchMode" in js and "#modeSeg .seg-opt, #captureModeSeg .seg-opt" in js
    assert "saveBatchMode(box.checked)" in js and 'saveBatchMode(b.dataset.batch === "1")' in js


def test_the_choice_is_saved_and_read_back(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from webapp import server
    monkeypatch.setenv("CODESNAP_HOME", str(tmp_path))
    monkeypatch.setenv("CODESNAP_BATCH", "1")
    client = TestClient(server.app)
    assert client.post("/api/settings", json={"batch": False}).json()["batch"] is False
    assert client.get("/api/settings").json()["batch"] is False
    assert client.post("/api/settings", json={"batch": True}).json()["batch"] is True


def test_instant_mode_reads_with_many_workers_not_one_at_a_time(monkeypatch):
    from core import deepdive
    from core.model import folder_import
    for name in ("CODESNAP_STRUCTURE_WORKERS", "CODESNAP_WINDOW_WORKERS", "CODESNAP_DEEP_WORKERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODESNAP_BATCH", "0")
    assert folder_import.structure_workers() >= 12
    assert deepdive.window_workers() >= 12
    monkeypatch.setenv("CODESNAP_BATCH", "1")
    assert deepdive.window_workers() == 40


def test_a_worker_count_set_by_hand_still_wins(monkeypatch):
    from core import deepdive
    from core.model import folder_import
    monkeypatch.setenv("CODESNAP_STRUCTURE_WORKERS", "3")
    monkeypatch.setenv("CODESNAP_WINDOW_WORKERS", "2")
    assert folder_import.structure_workers() == 3
    assert deepdive.window_workers() == 2


def test_instant_defaults_use_the_room_the_rate_limits_allow(monkeypatch):
    from core import deepdive
    from core.model import folder_import
    for name in ("CODESNAP_STRUCTURE_WORKERS", "CODESNAP_WINDOW_WORKERS", "CODESNAP_DEEP_WORKERS", "CODESNAP_BATCH"):
        monkeypatch.delenv(name, raising=False)
    assert folder_import.structure_workers() == 64 and deepdive.window_workers() == 16
