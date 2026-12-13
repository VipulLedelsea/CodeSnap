from core.model.folder_import import _read


def test_utf16_script_is_read_as_text(tmp_path):
    f = tmp_path / "Setup.sql"
    f.write_bytes("CREATE TABLE be_Posts (Id int)\r\nGO\r\n".encode("utf-16"))
    assert "be_Posts" in _read(f)


def test_real_binary_is_still_unreadable(tmp_path):
    f = tmp_path / "x.sdf"
    f.write_bytes(b"\xbd\xba\xa4\xdc\x00\x01\x02\x00" * 50)
    assert _read(f) is None


def test_plain_text_unchanged(tmp_path):
    f = tmp_path / "a.cs"
    f.write_text("class A {}", encoding="utf-8")
    assert _read(f) == "class A {}"
