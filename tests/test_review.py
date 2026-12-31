"""Regression tests for faults found in review."""

import os
import socket
import threading
import time
import unicodedata

import anyio
import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from rewind.app import create_app
from rewind.auth import hash_password
from rewind.indexer import Indexer
from rewind.store import SnapshotGone, Store
from rewind.transfers import unique
from rewind.web import ClosingStream
from tests.conftest import TestRepo
from tests.test_indexer import build, changes, settings  # noqa: F401  (fixture)

PASSWORD = "correct horse battery"


def make_app(settings):  # noqa: F811
    settings.secrets_dir.mkdir(parents=True, exist_ok=True)
    settings.password_hash_file.write_text(hash_password(PASSWORD))
    return create_app(settings, background=False)


def test_an_abandoned_download_frees_restic_at_once(repo, settings):  # noqa: F811
    big = repo.source / "big.bin"
    big.write_bytes(os.urandom(40 * 1024 * 1024))
    snapshot = repo.backup()
    app = make_app(settings)
    app.state.indexer.sync_all()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.05)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
            csrf = client.post("/api/login", json={"password": PASSWORD}).json()["csrf"]
            client.headers["X-CSRF-Token"] = csrf
            url = f"/api/repos/laptop/snapshots/{snapshot}/downloads"
            for _ in range(3):  # more than there are slots
                ticket = client.post(url, json={"paths": [repo.inside("big.bin")]}).json()["ticket"]
                with client.stream("GET", f"/api/downloads/{ticket}") as response:
                    next(response.iter_raw(1024))
        slots = app.state.transfers.slots
        deadline = time.time() + 15
        while slots._value < 2 and time.time() < deadline:
            time.sleep(0.1)
        assert slots._value == 2
    finally:
        server.should_exit = True
        thread.join(10)


def test_a_client_that_stops_reading_is_cut_off():
    closed = []

    def chunks():
        try:
            while True:
                yield b"x"
        finally:
            closed.append(True)

    async def scenario():
        async def receive():
            await anyio.sleep(60)

        async def send(message):
            if message["type"] == "http.response.body":
                await anyio.sleep(60)

        response = ClosingStream(chunks(), send_timeout=0.2)
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        with anyio.fail_after(10):
            await response(scope, receive, send)

    with pytest.raises(BaseException) as raised:
        anyio.run(scenario)
    assert "TimeoutError" in repr(raised.value)
    assert closed == [True]


@pytest.mark.parametrize(
    "url, size", [("/api/login", 10_000), ("/api/repos/x/snapshots/y/restore", 3_000_000)]
)
def test_oversized_bodies_are_refused_before_sign_in(settings, url, size):  # noqa: F811
    client = TestClient(make_app(settings))
    assert client.post(url, content=b"x" * size).status_code == 413
    chunked = client.post(url, content=iter([b"x" * size]))  # no Content-Length
    assert chunked.status_code == 413
    assert chunked.headers["x-content-type-options"] == "nosniff"


def test_an_unexpected_error_in_one_repository_does_not_stop_the_scan(tmp_path, settings):  # noqa: F811
    for name in ("aaa", "zzz"):
        repo = TestRepo(tmp_path, name)
        repo.write("file.txt", name)
        repo.backup()
    store = Store(settings.data_dir)
    real = store.write_index

    def broken(repo, snapshot_id, nodes):
        if repo == "aaa":
            raise RuntimeError("disk is full")
        return real(repo, snapshot_id, nodes)

    store.write_index = broken
    Indexer(settings, store).sync_all()
    assert store.snapshots("zzz")[0]["state"] == "ready"
    [snapshot] = store.snapshots("aaa")
    assert (snapshot["state"], snapshot["error"]) == ("error", "disk is full")


def test_every_repository_gets_its_newest_backup_indexed_first(tmp_path, settings):  # noqa: F811
    newest = {}
    for name in ("aaa", "zzz"):
        repo = TestRepo(tmp_path, name)
        repo.write("file.txt", "1")
        repo.backup()
        repo.write("file.txt", "22")
        newest[name] = repo.backup()
    store = Store(settings.data_dir)
    order, real = [], store.write_index

    def recording(repo, snapshot_id, nodes):
        order.append((repo, snapshot_id))
        return real(repo, snapshot_id, nodes)

    store.write_index = recording
    Indexer(settings, store).sync_all()
    assert order[:2] == [("aaa", newest["aaa"]), ("zzz", newest["zzz"])]
    assert all(s["compared_to"] is not None for name in newest for s in store.snapshots(name))


def test_snapshots_are_ordered_by_instant_not_by_text(tmp_path):
    store = Store(tmp_path / "data")
    store.add_snapshot("r", {"id": "tokyo", "time": "2026-03-01T09:00:00.123456789+09:00"})
    store.add_snapshot("r", {"id": "london", "time": "2026-03-01T03:00:00Z"})
    assert [s["id"] for s in store.snapshots("r")] == ["london", "tokyo"]


def test_comparing_never_starts_restic(two_backups, settings, monkeypatch):  # noqa: F811
    # `restic diff` ran out of memory on a real repository.
    repo, _, second = two_backups
    store, indexer = build(settings)
    store.update_snapshot("laptop", second, compared_to=None)

    def refuse(name):
        raise AssertionError("restic was started")

    monkeypatch.setattr(indexer, "restic", refuse)
    indexer._compare("laptop")
    assert changes(store, second)[repo.inside("docs/plan.txt")] == "added"


def test_a_time_written_with_another_offset_is_not_a_change(tmp_path):
    store = Store(tmp_path / "data")

    def entry(name, mtime, size=1):
        return {"path": f"/{name}", "type": "file", "size": size, "mtime": mtime}

    store.write_index("r", "old", [
        entry("same", "2026-03-01T09:00:00+09:00"),
        entry("touched", "2026-03-01T09:00:00Z"),
        entry("grown", "2026-03-01T09:00:00Z"),
    ])
    store.write_index("r", "new", [
        entry("same", "2026-03-01T00:00:00Z"),
        entry("touched", "2026-03-01T09:00:05Z"),
        entry("grown", "2026-03-01T09:00:00Z", size=2),
    ])
    store.add_snapshot("r", {"id": "new", "time": "2026-03-02T00:00:00Z"})
    counts = store.write_changes("r", "new", "old")
    store.update_snapshot("r", "new", compared_to="old")
    assert counts == {"added": 0, "modified": 2, "removed": 0}
    rows = store.changes("r", "new")["rows"]
    assert [(r["path"], r["previous_size"]) for r in rows] == [("/grown", 1), ("/touched", 1)]


def test_reading_a_removed_snapshot_does_not_recreate_its_index(two_backups, settings):  # noqa: F811
    repo, first, _ = two_backups
    store, _ = build(settings)
    file = store.index_file("laptop", first)
    file.unlink()
    with pytest.raises(SnapshotGone):
        store.list_folder("laptop", first, "/")
    assert not file.exists()


def test_search_matches_accents_however_they_are_stored(repo, settings):  # noqa: F811
    decomposed = unicodedata.normalize("NFD", "Résumé.txt")
    repo.write(decomposed, "cv")
    snapshot = repo.backup()
    store, _ = build(settings)
    assert [r["name"] for r in store.search("laptop", snapshot, "résumé")["rows"]] == [decomposed]
    assert len(store.changes("laptop", snapshot, text="RÉSUMÉ")["rows"]) == 1
    assert changes(store, snapshot)[repo.inside(decomposed)] == "added"


def test_numbering_a_very_long_name_stays_within_the_limit(tmp_path):
    name = "é" * 120 + ".txt"
    (tmp_path / name).write_text("x")
    second = unique(tmp_path, name)
    second.write_text("y")
    assert second.name.endswith(" (2).txt")
    assert len(second.name.encode()) <= 255
