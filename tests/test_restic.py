import pytest

from rewind.restic import Restic, ResticError
from tests.conftest import RESTIC


def client(repo, tmp_path, password_file=None):
    return Restic(RESTIC, repo.path, password_file or repo.password_file, tmp_path / "cache")


def test_lists_snapshots(two_backups, tmp_path):
    repo, first, second = two_backups
    ids = [s["id"] for s in client(repo, tmp_path).snapshots()]
    assert sorted(ids) == sorted([first, second])


def test_lists_every_entry_in_a_snapshot(two_backups, tmp_path):
    repo, _, second = two_backups
    nodes = {n["path"]: n for n in client(repo, tmp_path).ls(second)}
    assert nodes[repo.inside("docs/plan.txt")]["size"] == 3
    assert nodes[repo.inside("docs")]["type"] == "dir"


def test_reports_changes_between_snapshots(two_backups, tmp_path):
    repo, first, second = two_backups
    changes = {path: modifier for path, modifier, _ in client(repo, tmp_path).diff(first, second)}
    assert changes == {
        repo.inside("docs/budget.txt"): "M",
        repo.inside("docs/old notes.txt"): "-",
        repo.inside("docs/plan.txt"): "+",
    }


def test_never_writes_a_lock_into_the_repository(two_backups, tmp_path):
    repo, _, second = two_backups
    locks = repo.path / "locks"
    locks.chmod(0o500)
    try:
        list(client(repo, tmp_path).ls(second))
    finally:
        locks.chmod(0o700)
    assert list(locks.iterdir()) == []


def test_wrong_password_is_reported(two_backups, tmp_path):
    repo, _, _ = two_backups
    bad = tmp_path / "bad"
    bad.write_text("nope")
    with pytest.raises(ResticError, match="wrong password"):
        client(repo, tmp_path, bad).snapshots()


def test_streaming_commands_report_failure(two_backups, tmp_path):
    repo, _, _ = two_backups
    with pytest.raises(ResticError):
        list(client(repo, tmp_path).ls("0" * 64))
