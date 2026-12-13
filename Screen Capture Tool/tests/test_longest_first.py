import threading

from core import deepdive as DD


def test_deep_dive_starts_the_longest_files_first(tmp_path, monkeypatch):
    from core.model import ProgramStore
    store = ProgramStore.create("order", root=tmp_path)
    for name, n in (("short.cs", 3), ("long.cs", 300), ("mid.cs", 30)):
        store.add_artifact(name, "code", "csharp", "\n".join(f"line {i}" for i in range(n)))
    started, lock = [], threading.Lock()

    def fake(store_, client, art, **kw):
        with lock:
            started.append(art["name"])
        raise RuntimeError("stop")
    monkeypatch.setattr(DD, "analyse_file", fake)
    monkeypatch.setenv("CODESNAP_DEEP_WORKERS", "1")
    DD.run(store, object(), program=False)
    assert started == ["long.cs", "mid.cs", "short.cs"]
