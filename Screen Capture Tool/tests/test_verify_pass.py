"""The quick-model check of a draft: a draft that stands is kept as final; a doubtful one goes back for the full read."""
import shutil
from pathlib import Path

import pytest

from conftest import need_fixture

from core import deepdive as DD
from core import pipeline
from core.model import ProgramStore

from test_deepdive import FakeClient, fact

RUN1 = Path(__file__).resolve().parent / "fixtures" / "run1_program"
FACTS = {"purpose": "Inquiry.", "facts": [fact("Receives map AIDMAP1", [18, 18], "RECEIVE MAP('AIDMAP1')", cat="ui"),
                                          fact("Links to AIDAUDIT", [25, 25], "LINK PROGRAM('AIDAUDIT')", cat="interface")]}


@pytest.fixture
def store(tmp_path):
    need_fixture(RUN1)
    shutil.copytree(RUN1, tmp_path / "live-test-09-29")
    st = ProgramStore.open("live-test-09-29", root=tmp_path)
    yield st
    st.close()


def _draft(store, name="AIDINQ.cbl"):
    a = next(x for x in store.artifacts() if x["name"] == name)
    return a, DD.analyse_file(store, FakeClient(FACTS, {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]}),
                              a, model="draft", review=False)


def test_a_draft_that_passes_the_check_is_kept(store):
    a, draft = _draft(store)
    quick = FakeClient({}, {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]})
    res, why = DD.verify_file(store, quick, a, draft, "quick-model")
    assert why is None and len(res["facts"]) == 2 and res["verified_by"] == "quick-model"
    assert [f["fact_id"] for f in res["facts"]] == ["F1", "F2"] and all(f["review"] == "supported" for f in res["facts"])


def test_a_draft_the_check_faults_goes_back_for_the_full_read(store):
    a, draft = _draft(store)
    quick = FakeClient({}, {"verdicts": [{"id": 1, "verdict": "unsupported", "why": "no"}, {"id": 2, "verdict": "supported"}]})
    res, why = DD.verify_file(store, quick, a, draft, "quick-model")
    assert res is None and "faulted" in why


def test_a_stale_or_long_draft_is_never_trusted(store, monkeypatch):
    a, draft = _draft(store)
    quick = FakeClient({}, {"verdicts": []})
    assert DD.verify_file(store, quick, a, {**draft, "hash": "old"}, "m")[1] == "the draft is out of date"
    monkeypatch.setattr(DD, "VERIFY_MAX_LINES", 5)
    assert "long file" in DD.verify_file(store, quick, a, draft, "m")[1]
    assert not quick.calls      # decided without spending a call


def test_run_reads_in_full_only_the_files_that_fail_the_check(store, monkeypatch):
    a, draft = _draft(store)
    full = []
    monkeypatch.setattr(DD, "analyse_file", lambda *x, **k: full.append(x[2]["name"]) or {**draft, "stage": "x"})
    monkeypatch.setenv("CODESNAP_DEEP_WORKERS", "1")
    good = FakeClient({}, {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]})
    res = DD.run(store, good, artifact_ids=[a["id"]], force=True, program=False, stage="final",
                 verify_from={str(a["id"]): draft}, verify_model="quick-model")
    assert res["verified"] == 1 and not full and not res["escalated"]
    bad = FakeClient({}, {"verdicts": [{"id": 1, "verdict": "unsupported"}, {"id": 2, "verdict": "unsupported"}]})
    res = DD.run(store, bad, artifact_ids=[a["id"]], force=True, program=False, stage="final",
                 verify_from={str(a["id"]): draft}, verify_model="quick-model")
    assert res["verified"] == 0 and full == [a["name"]] and res["escalated"][0][0] == a["name"]


def test_the_quick_check_is_the_default_and_sonnet_restores_the_full_read(monkeypatch):
    monkeypatch.delenv("CODESNAP_VERIFY", raising=False)
    assert pipeline.verify_mode()
    monkeypatch.setenv("CODESNAP_VERIFY", "sonnet")
    assert not pipeline.verify_mode()


def test_a_file_read_from_a_folder_has_no_capture_doubts_to_escalate_on(store):
    a, draft = _draft(store)
    draft = {**draft, "capture_concerns": [{"line": 3, "reason": "Invisible BOM at the start of the file"}]}
    quick = FakeClient({}, {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]})
    assert DD.verify_file(store, quick, a, draft, "m")[1] == "the capture has doubtful lines"      # a screenshot file still does
    store.set_meta("exact_sources", {a["name"]: {"path": a["name"], "from_folder": "/x"}})
    res, why = DD.verify_file(store, quick, a, draft, "m")
    assert why is None and res is not None


def test_model_capture_remarks_are_dropped_for_a_folder_file(store):
    a = next(x for x in store.artifacts() if x["name"] == "AIDINQ.cbl")
    store.set_meta("exact_sources", {a["name"]: {"path": a["name"], "from_folder": "/x"}})
    analysis = {**FACTS, "capture_concerns": [{"line": 1, "reason": "looks like a BOM"}]}
    res = DD.analyse_file(store, FakeClient(analysis, {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]}), a)
    assert res["capture_concerns"] == []


def _first_prompt(client):
    return str(client.calls[0]["messages"][0]["content"])


def test_a_folder_file_is_told_its_text_is_exact_in_the_read_and_in_the_review(store):
    a = next(x for x in store.artifacts() if x["name"] == "AIDINQ.cbl")
    ok = {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]}
    plain = FakeClient(FACTS, ok)
    DD.analyse_file(store, plain, a)
    assert all(DD.EXACT_SOURCE_NOTE.strip()[:40] not in str(c["messages"]) for c in plain.calls)      # a screenshot file is not told this
    store.set_meta("exact_sources", {a["name"]: {"path": a["name"], "from_folder": "/x"}})
    exact = FakeClient(FACTS, ok)
    DD.analyse_file(store, exact, a)
    assert len(exact.calls) >= 2
    assert all("read directly from the project's folder" in str(c["messages"]) for c in exact.calls)   # the read and the review both


def test_the_quick_check_carries_the_same_note(store):
    a, draft = _draft(store)
    store.set_meta("exact_sources", {a["name"]: {"path": a["name"], "from_folder": "/x"}})
    quick = FakeClient({}, {"verdicts": [{"id": 1, "verdict": "supported"}, {"id": 2, "verdict": "supported"}]})
    DD.verify_file(store, quick, a, draft, "m")
    assert "read directly from the project's folder" in _first_prompt(quick)
