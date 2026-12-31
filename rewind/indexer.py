"""Keeps the store in step with the snapshots that exist in each repository."""

import logging
import re
import threading
import time
from pathlib import Path

from rewind.config import Settings
from rewind.restic import Restic, ResticError
from rewind.store import Store

log = logging.getLogger("rewind")
SNAPSHOT_FILE = re.compile(r"[0-9a-f]{64}")
STALE_LOCK_SECONDS = 30 * 60  # restic refreshes a live lock every few minutes


class Indexer:
    def __init__(self, settings: Settings, store: Store, slots: threading.Semaphore | None = None):
        self.settings = settings
        self.store = store
        self.slots = slots or threading.BoundedSemaphore(2)
        self.wake = threading.Event()
        self.busy = ""
        self._sync = threading.Lock()

    def repos(self) -> list[str]:
        root = self.settings.repos_dir
        if not root.is_dir():
            return []
        return sorted(
            p.name for p in root.iterdir()
            if (p / "config").is_file() and (p / "snapshots").is_dir() and not p.name.startswith((".", "_"))
        )

    def restic(self, repo: str) -> Restic:
        return Restic(
            self.settings.restic, self.settings.repos_dir / repo,
            self.settings.secrets_dir / repo, self.settings.cache_dir,
        )

    def stale_locks(self, repo: str) -> list[float]:
        """Ages in seconds of locks old enough to be left over from a dead process."""
        ages = []
        for lock in Path(self.settings.repos_dir / repo / "locks").glob("*"):
            try:
                age = time.time() - lock.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > STALE_LOCK_SECONDS:
                ages.append(age)
        return ages

    def sync_all(self) -> None:
        with self._sync:
            for repo in self.repos():
                try:
                    self._sync_repo(repo)
                    self.store.set_repo_error(repo, "")
                except (ResticError, OSError) as error:
                    log.warning("%s: %s", repo, error)
                    self.store.set_repo_error(repo, str(error))
                finally:
                    self.busy = ""

    def _sync_repo(self, repo: str) -> None:
        if not (self.settings.secrets_dir / repo).is_file():
            raise ResticError("no password file for this repository")
        restic = self.restic(repo)
        on_disk = {
            f.name for f in (self.settings.repos_dir / repo / "snapshots").iterdir()
            if SNAPSHOT_FILE.fullmatch(f.name)
        }
        known = {s["id"] for s in self.store.snapshots(repo)}
        for gone in known - on_disk:
            self.store.remove_snapshot(repo, gone)
        if on_disk - known or not known:
            with self.slots:
                for meta in restic.snapshots():
                    self.store.add_snapshot(repo, meta)
        self._index_pending(repo, restic)
        self._compare(repo, restic)

    def _index_pending(self, repo: str, restic: Restic) -> None:
        for snapshot in self.store.snapshots(repo):
            if snapshot["state"] == "ready" and self.store.index_file(repo, snapshot["id"]).exists():
                continue
            self.busy = f"Indexing {repo} {snapshot['id'][:8]}"
            try:
                with self.slots:
                    files, size = self.store.write_index(repo, snapshot["id"], restic.ls(snapshot["id"]))
            except (ResticError, OSError) as error:
                log.warning("%s %s: %s", repo, snapshot["id"][:8], error)
                self.store.update_snapshot(repo, snapshot["id"], state="error", error=str(error))
                continue
            self.store.update_snapshot(
                repo, snapshot["id"], state="ready", error="", compared_to=None,
                total_files=files, total_bytes=size,
            )

    def _compare(self, repo: str, restic: Restic) -> None:
        """Compare each snapshot with the one before it from the same machine and folders."""
        previous: dict[tuple, str] = {}
        for snapshot in reversed(self.store.snapshots(repo)):
            if snapshot["state"] != "ready":
                continue
            series = (snapshot["hostname"], tuple(snapshot["paths"]))
            before = previous.get(series, "")
            previous[series] = snapshot["id"]
            if snapshot["compared_to"] == before:
                continue
            self.busy = f"Comparing {repo} {snapshot['id'][:8]}"
            try:
                with self.slots:
                    diff = restic.diff(before, snapshot["id"]) if before else ()
                    counts = self.store.write_changes(repo, snapshot["id"], before, diff)
            except (ResticError, OSError) as error:
                log.warning("%s %s: %s", repo, snapshot["id"][:8], error)
                self.store.update_snapshot(repo, snapshot["id"], error=str(error))
                continue
            self.store.update_snapshot(repo, snapshot["id"], compared_to=before, error="", **counts)

    def run_forever(self) -> None:
        while True:
            self.wake.clear()
            try:
                self.sync_all()
            except Exception:  # the scanner must outlive any single bad repository
                log.exception("scan failed")
            self.wake.wait(self.settings.scan_seconds)
