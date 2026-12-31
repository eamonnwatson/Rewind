import os
import time

import pytest

from rewind.config import Settings
from rewind.indexer import Indexer
from rewind.store import Store
from tests.conftest import RESTIC


@pytest.fixture
def settings(tmp_path):
    return Settings(
        repos_dir=tmp_path / "repos", secrets_dir=tmp_path / "secrets", data_dir=tmp_path / "data",
        restores_dir=tmp_path / "restores", restic=RESTIC,
    )


def build(settings):
    store = Store(settings.data_dir)
    indexer = Indexer(settings, store)
    indexer.sync_all()
    return store, indexer


def changes(store, snapshot_id, repo="laptop"):
    return {row["path"]: row["kind"] for row in store.changes(repo, snapshot_id)["rows"]}


def test_indexes_each_snapshot_newest_first(two_backups, settings):
    repo, first, second = two_backups
    store, _ = build(settings)
    listed = store.snapshots("laptop")
    assert [s["id"] for s in listed] == [second, first]
    assert {s["state"] for s in listed} == {"ready"}
    assert listed[0]["total_files"] == 3


def test_lists_a_folder_with_folder_sizes(two_backups, settings):
    repo, _, second = two_backups
    store, _ = build(settings)
    rows = store.list_folder("laptop", second, repo.inside())["rows"]
    assert [(r["name"], r["type"]) for r in rows] == [("docs", "dir"), ("we[ird]: *dir", "dir")]
    assert rows[0]["size"] == len("two, and longer") + len("new")


def test_older_snapshots_stay_browsable(two_backups, settings):
    repo, first, _ = two_backups
    store, _ = build(settings)
    names = [r["name"] for r in store.list_folder("laptop", first, repo.inside("docs"))["rows"]]
    assert names == ["budget.txt", "old notes.txt"]


def test_records_what_each_backup_changed(two_backups, settings):
    repo, first, second = two_backups
    store, _ = build(settings)
    assert changes(store, second) == {
        repo.inside("docs/budget.txt"): "modified",
        repo.inside("docs/old notes.txt"): "removed",
        repo.inside("docs/plan.txt"): "added",
    }
    latest = store.snapshot("laptop", second)
    assert (latest["added"], latest["modified"], latest["removed"]) == (1, 1, 1)
    assert latest["compared_to"] == first
    assert changes(store, first)[repo.inside("docs/budget.txt")] == "added"


def test_a_folder_replacing_a_file_lists_its_new_contents(repo, settings):
    repo.write("thing", "a file")
    repo.backup()
    (repo.source / "thing").unlink()
    repo.write("thing/inside.txt", "now a folder")
    second = repo.backup()
    store, _ = build(settings)
    assert changes(store, second)[repo.inside("thing/inside.txt")] == "added"


def test_pruned_snapshots_are_dropped_and_comparisons_redone(two_backups, settings):
    repo, first, second = two_backups
    store, indexer = build(settings)
    repo.run("forget", first)
    indexer.sync_all()
    assert [s["id"] for s in store.snapshots("laptop")] == [second]
    assert store.snapshot("laptop", second)["compared_to"] == ""
    assert changes(store, second)[repo.inside("docs/budget.txt")] == "added"
    assert not (settings.data_dir / "index" / "laptop" / f"{first}.db").exists()


def test_searches_names_and_treats_wildcards_literally(two_backups, settings):
    _, _, second = two_backups
    store, _ = build(settings)
    assert [r["name"] for r in store.search("laptop", second, "BUDGET")["rows"]] == ["budget.txt"]
    assert store.search("laptop", second, "%")["rows"] == []


def test_lists_every_version_of_a_file(two_backups, settings):
    repo, first, second = two_backups
    store, _ = build(settings)
    versions = store.versions("laptop", repo.inside("docs/budget.txt"))
    assert [(v["snapshot"], v["size"]) for v in versions] == [(second, 15), (first, 3)]


def test_a_bad_password_is_reported_on_the_repository(two_backups, settings):
    repo, _, _ = two_backups
    repo.password_file.write_text("wrong")
    store, _ = build(settings)
    assert store.repo_error("laptop") == "wrong password"


def test_reports_only_stale_locks(repo, settings):
    _, indexer = build(settings)
    lock = repo.path / "locks" / ("a" * 64)
    lock.write_text("x")
    assert indexer.stale_locks("laptop") == []
    old = time.time() - 3600
    os.utime(lock, (old, old))
    assert len(indexer.stale_locks("laptop")) == 1
