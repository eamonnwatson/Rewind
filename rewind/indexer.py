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
    """Runs one restic command at a time, so downloads and restores never wait for a scan."""

    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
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

    def _failed(self, what: str, error: Exception) -> str:
        """One bad repository or snapshot must never stop the rest of the scan."""
        expected = isinstance(error, (ResticError, OSError))
        log.warning("%s: %s", what, error, exc_info=not expected)
        return str(error) or type(error).__name__

    def _record(self, what: str, record, *args, **values) -> None:
        try:
            record(*args, **values)
        except Exception:  # the database itself may be the problem
            log.exception("%s: could not record the result", what)

    def sync_all(self) -> None:
        """Index every repository's newest backup first, then work backwards."""
        with self._sync:
            errors: dict[str, str] = {}
            queues = {}
            for repo in self.repos():
                try:
                    self._refresh_catalog(repo)
                    queues[repo] = [s["id"] for s in self.store.snapshots(repo)]
                except Exception as error:
                    self._record(repo, self.store.set_repo_error, repo, self._failed(repo, error))
            for depth in range(max(map(len, queues.values()), default=0)):
                for repo, queue in queues.items():
                    if depth >= len(queue):
                        continue
                    try:
                        self._index(repo, queue[depth])
                        self._compare(repo)
                    except Exception as error:
                        errors[repo] = self._failed(repo, error)
            for repo in queues:
                try:
                    self._compare(repo)
                except Exception as error:
                    errors[repo] = self._failed(repo, error)
                self._record(repo, self.store.set_repo_error, repo, errors.get(repo, ""))
            self.busy = ""

    def _refresh_catalog(self, repo: str) -> None:
        if not (self.settings.secrets_dir / repo).is_file():
            raise ResticError("no password file for this repository")
        on_disk = {
            f.name for f in (self.settings.repos_dir / repo / "snapshots").iterdir()
            if SNAPSHOT_FILE.fullmatch(f.name)
        }
        known = {s["id"] for s in self.store.snapshots(repo)}
        for gone in known - on_disk:
            self.store.remove_snapshot(repo, gone)
        if on_disk - known or not known:
            for meta in self.restic(repo).snapshots():
                self.store.add_snapshot(repo, meta)

    def _index(self, repo: str, snapshot_id: str) -> None:
        snapshot = self.store.snapshot(repo, snapshot_id)
        if not snapshot:
            return
        if snapshot["state"] == "ready" and self.store.index_file(repo, snapshot_id).exists():
            return
        what = f"{repo} {snapshot_id[:8]}"
        self.busy = f"Indexing {what}"
        try:
            files, size = self.store.write_index(repo, snapshot_id, self.restic(repo).ls(snapshot_id))
        except Exception as error:
            self._record(
                what, self.store.update_snapshot, repo, snapshot_id,
                state="error", error=self._failed(what, error),
            )
            return
        self.store.update_snapshot(
            repo, snapshot_id, state="ready", error="", compared_to=None,
            total_files=files, total_bytes=size,
        )

    def _compare(self, repo: str) -> None:
        """Compare each snapshot with the one before it from the same machine and folders."""
        previous: dict[tuple, dict] = {}
        for snapshot in reversed(self.store.snapshots(repo)):
            series = (snapshot["hostname"], tuple(snapshot["paths"]))
            before = previous.get(series)
            if snapshot["state"] != "error":  # compare across a snapshot that cannot be read
                previous[series] = snapshot
            if snapshot["state"] != "ready":
                continue
            if before and before["state"] != "ready":
                continue  # wait until the earlier one has been indexed
            before_id = before["id"] if before else ""
            if snapshot["compared_to"] == before_id:
                continue
            what = f"{repo} {snapshot['id'][:8]}"
            self.busy = f"Comparing {what}"
            try:
                diff = self.restic(repo).diff(before_id, snapshot["id"]) if before_id else ()
                counts = self.store.write_changes(repo, snapshot["id"], before_id, diff)
            except Exception as error:
                self._record(
                    what, self.store.update_snapshot, repo, snapshot["id"],
                    error=self._failed(what, error),
                )
                continue
            self.store.update_snapshot(repo, snapshot["id"], compared_to=before_id, error="", **counts)

    def run_forever(self) -> None:
        while True:
            self.wake.clear()
            try:
                self.sync_all()
            except Exception:  # the scanner must outlive any failure
                log.exception("scan failed")
            self.wake.wait(self.settings.scan_seconds)
