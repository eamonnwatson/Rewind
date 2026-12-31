import pytest
from fastapi.testclient import TestClient

from rewind.app import create_app
from rewind.auth import hash_password
from tests.test_indexer import settings  # noqa: F401  (fixture)

PASSWORD = "correct horse battery"


@pytest.fixture
def site(two_backups, settings):  # noqa: F811
    settings.password_hash_file.write_text(hash_password(PASSWORD))
    app = create_app(settings, background=False)
    app.state.indexer.sync_all()
    return two_backups, TestClient(app)


def login(client):
    response = client.post("/api/login", json={"password": PASSWORD})
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    return client


@pytest.mark.parametrize("url", [
    "/api/repos", "/api/jobs", "/api/repos/laptop/snapshots", "/api/repos/laptop/versions?path=/x",
])
def test_nothing_is_readable_without_logging_in(site, url):
    _, client = site
    assert client.get(url).status_code == 401


def test_wrong_passwords_are_refused_and_then_slowed_down(site):
    _, client = site
    codes = [client.post("/api/login", json={"password": "no"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    assert client.post("/api/login", json={"password": PASSWORD}).status_code == 429


def test_changing_anything_needs_the_csrf_token(site):
    (repo, _, second), client = site
    login(client)
    del client.headers["X-CSRF-Token"]
    body = {"paths": [repo.inside("docs")]}
    assert client.post(f"/api/repos/laptop/snapshots/{second}/restore", json=body).status_code == 403


def test_session_cookie_is_locked_down(site):
    _, client = site
    cookie = client.post("/api/login", json={"password": PASSWORD}).headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


def test_logging_out_ends_the_session(site):
    _, client = site
    login(client)
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/repos").status_code == 401


def test_browsing_starts_at_the_backed_up_folder(site):
    (repo, _, second), client = site
    login(client)
    snapshot = client.get(f"/api/repos/laptop/snapshots/{second}").json()
    assert snapshot["start"] == repo.inside()


def test_overview_and_browsing(site):
    (repo, first, second), client = site
    login(client)
    [summary] = client.get("/api/repos").json()["repos"]
    assert (summary["name"], summary["snapshots"], summary["latest"]["id"]) == ("laptop", 2, second)
    assert summary["stale_locks"] == 0 and summary["error"] == ""
    listed = client.get("/api/repos/laptop/snapshots").json()["snapshots"]
    assert [s["id"] for s in listed] == [second, first]
    base = f"/api/repos/laptop/snapshots/{first}"
    rows = client.get(f"{base}/files", params={"path": repo.inside("docs")}).json()["rows"]
    assert [r["name"] for r in rows] == ["budget.txt", "old notes.txt"]
    changed = client.get(f"/api/repos/laptop/snapshots/{second}/changes?kind=removed").json()["rows"]
    assert [r["path"] for r in changed] == [repo.inside("docs/old notes.txt")]


@pytest.mark.parametrize("url", [
    "/api/repos/nope/snapshots",
    "/api/repos/laptop/snapshots/" + "0" * 64 + "/files",
    "/api/repos/..%2F..%2Fetc/snapshots",
])
def test_unknown_repositories_and_snapshots_are_not_found(site, url):
    _, client = site
    login(client)
    assert client.get(url).status_code == 404


def test_download_is_always_an_attachment(site):
    (repo, first, _), client = site
    login(client)
    body = {"paths": [repo.inside("docs/old notes.txt")]}
    ticket = client.post(f"/api/repos/laptop/snapshots/{first}/downloads", json=body).json()["ticket"]
    response = client.get(f"/api/downloads/{ticket}")
    assert response.content == b"gone soon"
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''old%20notes.txt"
    assert response.headers["content-type"] == "application/octet-stream"
    assert client.get(f"/api/downloads/{ticket}").status_code == 404


def test_security_headers_and_health(site):
    _, client = site
    response = client.get("/")
    assert response.headers["content-security-policy"].startswith("default-src 'self'")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/docs").status_code == 404


def test_refuses_to_start_without_a_password(settings):  # noqa: F811
    with pytest.raises(SystemExit):
        create_app(settings, background=False)
