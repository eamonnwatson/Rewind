import io
import os
import time
import zipfile

import pytest

from rewind.transfers import TransferError, Transfers
from tests.test_indexer import build, settings  # noqa: F401  (fixture)


@pytest.fixture
def ready(two_backups, settings):  # noqa: F811
    repo, first, second = two_backups
    store, indexer = build(settings)
    return repo, first, second, Transfers(settings, store, indexer)


def read(download):
    return b"".join(download.chunks())


def finished(transfers, job):
    for _ in range(600):
        state = transfers.job(job["id"])
        if state["state"] in ("done", "failed"):
            return state
        time.sleep(0.1)
    raise AssertionError("restore did not finish")


def test_downloads_a_file_as_it_was_in_an_older_backup(ready):
    repo, first, _, transfers = ready
    download = transfers.download("laptop", first, [repo.inside("docs/old notes.txt")])
    assert download.name == "old notes.txt"
    assert read(download) == b"gone soon"


def test_downloads_a_folder_as_zip(ready):
    repo, _, second, transfers = ready
    download = transfers.download("laptop", second, [repo.inside("docs")])
    assert download.name == "docs.zip"
    names = zipfile.ZipFile(io.BytesIO(read(download))).namelist()
    assert sorted(names) == ["docs/budget.txt", "docs/plan.txt"]


def test_downloads_a_top_level_folder(ready):
    repo, _, second, transfers = ready
    top = "/" + repo.inside().split("/")[1]
    names = zipfile.ZipFile(io.BytesIO(read(transfers.download("laptop", second, [top])))).namelist()
    assert any(n.endswith("docs/plan.txt") for n in names)


def test_downloads_a_mixed_selection_as_one_zip(ready, settings):  # noqa: F811
    repo, _, second, transfers = ready
    download = transfers.download(
        "laptop", second, [repo.inside("docs"), repo.inside("we[ird]: *dir/fi le?.txt")]
    )
    archive = zipfile.ZipFile(io.BytesIO(read(download)))
    assert sorted(archive.namelist()) == ["docs/budget.txt", "docs/plan.txt", "fi le?.txt"]
    assert archive.read("fi le?.txt") == b"odd name"
    assert list((settings.data_dir / "tmp").iterdir()) == []


def test_rejects_paths_that_are_not_in_the_snapshot(ready):
    _, _, second, transfers = ready
    with pytest.raises(TransferError):
        transfers.download("laptop", second, ["/etc/passwd"])


def test_restores_into_a_new_folder_and_leaves_earlier_restores_alone(ready, settings):  # noqa: F811
    repo, first, _, transfers = ready
    selection = [repo.inside("docs"), repo.inside("docs/budget.txt"), repo.inside("we[ird]: *dir")]
    one = finished(transfers, transfers.restore("laptop", first, selection))
    two = finished(transfers, transfers.restore("laptop", first, selection))
    assert (one["state"], two["state"]) == ("done", "done")
    assert one["folder"] != two["folder"]
    target = settings.restores_dir / one["folder"]
    assert sorted(p.name for p in target.iterdir()) == ["docs", "we[ird]: *dir"]
    assert (target / "docs/old notes.txt").read_text() == "gone soon"
    assert (target / "we[ird]: *dir/fi le?.txt").read_text() == "odd name"


def test_restored_files_are_readable_by_the_share_group(repo, settings):  # noqa: F811
    file = repo.write("private.txt", "secret")
    file.chmod(0o600)
    os.utime(file, (1_700_000_000, 1_700_000_000))
    snapshot = repo.backup()
    store, indexer = build(settings)
    transfers = Transfers(settings, store, indexer)
    job = finished(transfers, transfers.restore("laptop", snapshot, [repo.inside("private.txt")]))
    restored = settings.restores_dir / job["folder"] / "private.txt"
    assert restored.stat().st_mode & 0o777 == 0o664
    assert int(restored.stat().st_mtime) == 1_700_000_000


def test_extended_attributes_are_not_restored(repo, settings):  # noqa: F811
    # macOS attributes cannot be written on Linux and would make the whole restore fail.
    file = repo.write("folder/tagged.txt", "x")
    os.setxattr(file, "user.rewind", b"1")
    snapshot = repo.backup()
    store, indexer = build(settings)
    transfers = Transfers(settings, store, indexer)
    job = finished(transfers, transfers.restore("laptop", snapshot, [repo.inside("folder")]))
    assert job["state"] == "done"
    assert os.listxattr(settings.restores_dir / job["folder"] / "folder/tagged.txt") == []


def test_two_items_with_the_same_name_are_both_kept(repo, settings):  # noqa: F811
    repo.write("a/notes.txt", "from a")
    repo.write("b/notes.txt", "from b")
    snapshot = repo.backup()
    store, indexer = build(settings)
    transfers = Transfers(settings, store, indexer)
    selection = [repo.inside("a/notes.txt"), repo.inside("b/notes.txt")]
    archive = zipfile.ZipFile(io.BytesIO(read(transfers.download("laptop", snapshot, selection))))
    assert sorted(archive.namelist()) == ["notes (2).txt", "notes.txt"]


def test_links_are_never_followed_out_of_a_restore(repo, settings, tmp_path):  # noqa: F811
    outside = tmp_path / "outside.txt"
    outside.write_text("not part of the backup")
    outside.chmod(0o600)
    repo.write("folder/real.txt", "real")
    (repo.source / "folder/link").symlink_to(outside)
    snapshot = repo.backup()
    store, indexer = build(settings)
    transfers = Transfers(settings, store, indexer)
    job = finished(transfers, transfers.restore("laptop", snapshot, [repo.inside("folder")]))
    assert job["state"] == "done"
    assert outside.stat().st_mode & 0o777 == 0o600
    selection = [repo.inside("folder"), repo.inside("folder/real.txt")]
    mixed = transfers.download("laptop", snapshot, [*selection, repo.inside("folder/real.txt")])
    assert b"not part of the backup" not in read(mixed)
