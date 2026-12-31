"""Getting data out: browser downloads and restores into the restore folder."""

import logging
import os
import shutil
import stat
import tempfile
import threading
import uuid
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rewind.config import Settings
from rewind.indexer import Indexer
from rewind.store import Store

log = logging.getLogger("rewind")
CHUNK = 64 * 1024
MAX_SELECTION = 1000
SPARE_BYTES = 1024**3


class TransferError(Exception):
    pass


@dataclass
class Download:
    name: str
    chunks: Callable[[], Iterator[bytes]]


def unique(folder: Path, name: str) -> Path:
    """A path in folder that is not taken, numbering repeats and keeping within 255 bytes."""
    stem, suffix = os.path.splitext(name)
    if len(suffix.encode()) > 32:
        stem, suffix = name, ""
    candidate, number = folder / name, 2
    while candidate.exists() or candidate.is_symlink():
        tail = f" ({number}){suffix}"
        short = stem.encode()[: 255 - len(tail.encode())].decode(errors="ignore")
        candidate = folder / f"{short}{tail}"
        number += 1
    return candidate


def open_up(root: Path, uid: int | None = None, gid: int | None = None) -> None:
    """Make restored data usable from the share. Links are never followed."""
    for folder, folders, files in os.walk(root):
        for name in [".", *folders, *files]:
            path = os.path.normpath(os.path.join(folder, name))
            info = os.lstat(path)
            if uid is not None:
                try:
                    os.lchown(path, uid, gid)
                except PermissionError:
                    pass  # not running as root
            if stat.S_ISDIR(info.st_mode):
                os.chmod(path, 0o775)
            elif stat.S_ISREG(info.st_mode):
                os.chmod(path, 0o664 | (info.st_mode & 0o111))


class ZipStream:
    """Collects what ZipFile writes so it can be sent on as it is produced."""

    def __init__(self):
        self.parts: list[bytes] = []

    def write(self, data) -> int:
        self.parts.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        data, self.parts = b"".join(self.parts), []
        return data


def zip_folder(root: Path) -> Iterator[bytes]:
    out = ZipStream()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as archive:
        for folder, folders, files in os.walk(root):
            folders.sort()
            for name in sorted(files):
                path = Path(folder) / name
                if path.is_symlink() or not path.is_file():
                    continue
                entry = zipfile.ZipInfo.from_file(path, path.relative_to(root), strict_timestamps=False)
                entry.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as source, archive.open(entry, "w", force_zip64=True) as target:
                    while block := source.read(CHUNK):
                        target.write(block)
                        if data := out.take():
                            yield data
            for name in folders:
                path = Path(folder) / name
                if not path.is_symlink() and not any(path.iterdir()):
                    archive.writestr(f"{path.relative_to(root)}/", b"")
    yield out.take()


class Transfers:
    def __init__(self, settings: Settings, store: Store, indexer: Indexer):
        self.settings = settings
        self.store = store
        self.indexer = indexer
        self.jobs: dict[str, dict] = {}
        self.slots = threading.BoundedSemaphore(2)  # restic processes for downloads and restores
        self._one_restore = threading.Lock()
        self.tmp = settings.data_dir / "tmp"
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp.mkdir(parents=True, exist_ok=True)

    def select(self, repo: str, snapshot_id: str, paths: list[str]) -> list[dict]:
        """Look up the chosen paths, dropping anything already inside a chosen folder."""
        if not paths or len(paths) > MAX_SELECTION:
            raise TransferError(f"choose between 1 and {MAX_SELECTION} items")
        snapshot = self.store.snapshot(repo, snapshot_id)
        if not snapshot or snapshot["state"] != "ready":
            raise TransferError("that snapshot is not available")
        entries, folders = [], []
        for path in sorted(set(paths)):
            if any(path.startswith(folder + "/") for folder in folders):
                continue
            entry = self.store.entry(repo, snapshot_id, path)
            if not entry:
                raise TransferError(f"not in this snapshot: {path}")
            if entry["type"] == "dir":
                folders.append(path)
            elif entry["type"] != "file" and len(paths) == 1:
                raise TransferError("links and special files can only be restored with their folder")
            entries.append(entry)
        return [e for e in entries if e["type"] in ("dir", "file")]

    # Fetching from restic ------------------------------------------------------

    def _dump(self, repo: str, snapshot_id: str, path: str, archive: str | None = None) -> Iterator[bytes]:
        if not self.slots.acquire(timeout=60):
            raise TransferError("Rewind is busy, try again in a minute")
        try:
            process = self.indexer.restic(repo).dump(snapshot_id, path, archive)
            try:
                while block := process.stdout.read(CHUNK):
                    yield block
                if process.wait():
                    raise TransferError("restic could not read this from the repository")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
        finally:
            self.slots.release()

    def _place(
        self, repo: str, snapshot_id: str, entries: list[dict], folder: Path,
        on_item: Callable[[float], None] = lambda done: None,
    ) -> None:
        restic = self.indexer.restic(repo)
        for number, entry in enumerate(entries):
            name = entry["name"] or "snapshot"
            target = unique(folder, name)
            if entry["type"] == "dir":
                target.mkdir()
                with self.slots:
                    restic.restore_folder(
                        snapshot_id, entry["path"], target,
                        lambda done, number=number: on_item((number + done) / len(entries)),
                    )
            else:
                with target.open("xb") as out:
                    for block in self._dump(repo, snapshot_id, entry["path"]):
                        out.write(block)
                try:
                    changed = datetime.fromisoformat(entry["mtime"]).timestamp()
                    os.utime(target, (changed, changed))
                except (ValueError, OverflowError, OSError):
                    pass  # an unusable timestamp is not worth failing the restore
            on_item((number + 1) / len(entries))

    def _check_space(self, folder: Path, entries: list[dict]) -> None:
        needed = sum(e["size"] for e in entries)
        free = shutil.disk_usage(folder).free
        if needed + SPARE_BYTES > free:
            raise TransferError(f"not enough space: {needed} bytes needed, {free} free")

    # Downloads -----------------------------------------------------------------

    def download(self, repo: str, snapshot_id: str, paths: list[str]) -> Download:
        entries = self.select(repo, snapshot_id, paths)
        if not entries:
            raise TransferError("nothing downloadable was selected")
        if len(entries) == 1:
            entry = entries[0]
            if entry["type"] == "file":
                return Download(entry["name"], lambda: self._dump(repo, snapshot_id, entry["path"]))
            return Download(
                f"{entry['name']}.zip", lambda: self._dump(repo, snapshot_id, entry["path"], "zip")
            )
        self._check_space(self.tmp, entries)

        def chunks() -> Iterator[bytes]:
            with tempfile.TemporaryDirectory(dir=self.tmp) as staging:
                try:
                    self._place(repo, snapshot_id, entries, Path(staging))
                    open_up(Path(staging))
                    yield from zip_folder(Path(staging))
                finally:
                    open_up(Path(staging))  # read-only folders would block the cleanup

        return Download(f"{repo}-{snapshot_id[:8]}.zip", chunks)

    # Restores ------------------------------------------------------------------

    def job(self, job_id: str) -> dict:
        return dict(self.jobs[job_id])

    def list_jobs(self) -> list[dict]:
        return [dict(job) for job in reversed(list(self.jobs.values()))]

    def restore(self, repo: str, snapshot_id: str, paths: list[str]) -> dict:
        entries = self.select(repo, snapshot_id, paths)
        if not entries:
            raise TransferError("nothing restorable was selected")
        self.settings.restores_dir.mkdir(parents=True, exist_ok=True)
        self._check_space(self.settings.restores_dir, entries)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = unique(self.settings.restores_dir, f"{repo}-{snapshot_id[:8]}-{stamp}")
        folder.mkdir()
        job = {
            "id": uuid.uuid4().hex, "repo": repo, "snapshot": snapshot_id, "folder": folder.name,
            "items": len(entries), "state": "queued", "progress": 0.0, "error": "",
        }
        self.jobs[job["id"]] = job
        threading.Thread(target=self._run_restore, args=(job, entries, folder), daemon=True).start()
        return dict(job)

    def _run_restore(self, job: dict, entries: list[dict], folder: Path) -> None:
        with self._one_restore:
            job["state"] = "running"
            owner = (self.settings.restore_uid, self.settings.restore_gid)
            try:
                self._place(
                    job["repo"], job["snapshot"], entries, folder,
                    lambda done: job.update(progress=done),
                )
                open_up(folder, *owner)
                job.update(state="done", progress=1.0)
            except Exception as error:  # a job must never be left looking like it is running
                log.warning("restore into %s failed: %s", folder.name, error, exc_info=True)
                job.update(state="failed", error=str(error))
                open_up(folder, *owner)
