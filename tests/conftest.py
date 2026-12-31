import os
import shutil
import subprocess
from pathlib import Path

import pytest

DOWNLOADED = Path.home() / ".cache/rewind-dev/restic"
RESTIC = os.environ.get("RESTIC_BIN") or shutil.which("restic") or str(DOWNLOADED)
PASSWORD = "test-password"


class TestRepo:
    """A real restic repository under tmp_path/repos/<name>, plus its source tree."""

    __test__ = False  # not a test, despite the name

    def __init__(self, root: Path, name: str = "laptop"):
        self.name = name
        self.path = root / "repos" / name
        self.source = root / "source" / name
        self.secrets = root / "secrets"
        self.source.mkdir(parents=True)
        self.secrets.mkdir(exist_ok=True)
        self.password_file = self.secrets / name
        self.password_file.write_text(PASSWORD)
        self.run("init")

    def run(self, *args: str) -> str:
        command = [RESTIC, "--repo", str(self.path), "--password-file", str(self.password_file), *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout

    def write(self, relative: str, content: str) -> Path:
        file = self.source / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)
        return file

    def backup(self, *args: str) -> str:
        self.run("backup", "--host", "test-host", str(self.source), *args)
        return max((self.path / "snapshots").iterdir(), key=lambda f: f.stat().st_mtime_ns).name

    def inside(self, relative: str = "") -> str:
        """Path of a source file as it appears inside a snapshot."""
        return str(self.source / relative) if relative else str(self.source)


@pytest.fixture
def repo(tmp_path: Path) -> TestRepo:
    return TestRepo(tmp_path)


@pytest.fixture
def two_backups(repo: TestRepo):
    """First backup, then one with an edit, a deletion and an addition."""
    repo.write("docs/budget.txt", "one")
    repo.write("docs/old notes.txt", "gone soon")
    repo.write("we[ird]: *dir/fi le?.txt", "odd name")
    first = repo.backup()
    repo.write("docs/budget.txt", "two, and longer")
    (repo.source / "docs/old notes.txt").unlink()
    repo.write("docs/plan.txt", "new")
    second = repo.backup()
    return repo, first, second
