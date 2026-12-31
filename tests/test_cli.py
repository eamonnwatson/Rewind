from rewind import __main__
from rewind.auth import verify_password


def test_set_password_writes_a_private_hash_file(tmp_path, monkeypatch):
    monkeypatch.setenv("REWIND_SECRETS_DIR", str(tmp_path))
    monkeypatch.setattr("getpass.getpass", lambda *args, **kwargs: "a long enough password")
    monkeypatch.setattr("sys.argv", ["rewind", "set-password"])
    __main__.main()
    stored = tmp_path / "admin.hash"
    assert verify_password("a long enough password", stored.read_text())
    assert stored.stat().st_mode & 0o777 == 0o600
