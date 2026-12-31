"""SQLite storage: one catalog, plus one immutable file index per snapshot."""

import json
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

PAGE = 500

CATALOG = """
CREATE TABLE IF NOT EXISTS snapshots (
    repo TEXT, id TEXT, time TEXT, hostname TEXT, paths TEXT, tags TEXT, excludes TEXT, summary TEXT,
    state TEXT DEFAULT 'pending', error TEXT DEFAULT '', compared_to TEXT,
    added INTEGER, modified INTEGER, removed INTEGER, total_files INTEGER, total_bytes INTEGER,
    PRIMARY KEY (repo, id));
CREATE TABLE IF NOT EXISTS repo_errors (repo TEXT PRIMARY KEY, error TEXT);
"""

INDEX = """
CREATE TABLE files (path TEXT PRIMARY KEY, parent TEXT, name TEXT, type TEXT, size INTEGER, mtime TEXT);
CREATE INDEX files_parent ON files (parent);
CREATE TABLE changes (path TEXT PRIMARY KEY, kind TEXT, type TEXT, size INTEGER, previous_size INTEGER);
"""


@contextmanager
def connect(file: Path):
    db = sqlite3.connect(file, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def page(db: sqlite3.Connection, query: str, args: tuple, offset: int) -> dict:
    rows = [dict(r) for r in db.execute(f"{query} LIMIT {PAGE + 1} OFFSET ?", (*args, offset))]
    return {"rows": rows[:PAGE], "next": offset + PAGE if len(rows) > PAGE else None}


class Store:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.catalog = self.root / "catalog.db"
        with connect(self.catalog) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(CATALOG)

    def index_file(self, repo: str, snapshot_id: str) -> Path:
        return self.root / "index" / repo / f"{snapshot_id}.db"

    # Catalog -----------------------------------------------------------------

    def add_snapshot(self, repo: str, meta: dict) -> None:
        with connect(self.catalog) as db:
            db.execute(
                "INSERT OR IGNORE INTO snapshots (repo, id, time, hostname, paths, tags, excludes, summary)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (repo, meta["id"], meta["time"], meta.get("hostname", ""),
                 json.dumps(sorted(meta.get("paths") or [])), json.dumps(meta.get("tags") or []),
                 json.dumps(meta.get("excludes") or []), json.dumps(meta.get("summary") or {})),
            )

    def update_snapshot(self, repo: str, snapshot_id: str, **values) -> None:
        columns = ", ".join(f"{name} = ?" for name in values)
        with connect(self.catalog) as db:
            db.execute(
                f"UPDATE snapshots SET {columns} WHERE repo = ? AND id = ?",
                (*values.values(), repo, snapshot_id),
            )

    def remove_snapshot(self, repo: str, snapshot_id: str) -> None:
        with connect(self.catalog) as db:
            db.execute("DELETE FROM snapshots WHERE repo = ? AND id = ?", (repo, snapshot_id))
        self.index_file(repo, snapshot_id).unlink(missing_ok=True)

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> dict:
        snapshot = dict(row)
        for name in ("paths", "tags", "excludes", "summary"):
            snapshot[name] = json.loads(snapshot[name])
        return snapshot

    def snapshots(self, repo: str) -> list[dict]:
        """Newest first."""
        with connect(self.catalog) as db:
            rows = db.execute("SELECT * FROM snapshots WHERE repo = ? ORDER BY time DESC", (repo,))
            return [self._snapshot(r) for r in rows]

    def snapshot(self, repo: str, snapshot_id: str) -> dict | None:
        with connect(self.catalog) as db:
            row = db.execute(
                "SELECT * FROM snapshots WHERE repo = ? AND id = ?", (repo, snapshot_id)
            ).fetchone()
        return self._snapshot(row) if row else None

    def set_repo_error(self, repo: str, error: str) -> None:
        with connect(self.catalog) as db:
            db.execute("INSERT OR REPLACE INTO repo_errors VALUES (?, ?)", (repo, error))

    def repo_error(self, repo: str) -> str:
        with connect(self.catalog) as db:
            row = db.execute("SELECT error FROM repo_errors WHERE repo = ?", (repo,)).fetchone()
        return row["error"] if row else ""

    # Per-snapshot index -------------------------------------------------------

    def write_index(self, repo: str, snapshot_id: str, nodes: Iterable[dict]) -> tuple[int, int]:
        """Build the index beside its final name, so a failed run leaves nothing behind."""
        target = self.index_file(repo, snapshot_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        building = target.with_suffix(".building")
        building.unlink(missing_ok=True)
        folder_sizes: dict[str, int] = {}
        files = total = 0

        def rows():
            nonlocal files, total
            for node in nodes:
                path = PurePosixPath(node["path"])
                size = node.get("size", 0)
                if node["type"] == "file":
                    files += 1
                    total += size
                    for folder in path.parents:
                        folder_sizes[str(folder)] = folder_sizes.get(str(folder), 0) + size
                yield (str(path), str(path.parent), path.name, node["type"], size, node.get("mtime", ""))

        try:
            with connect(building) as db:
                db.executescript(INDEX)
                db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?)", rows())
                db.executemany(
                    "UPDATE files SET size = ? WHERE path = ? AND type = 'dir'",
                    ((size, path) for path, size in folder_sizes.items()),
                )
            building.replace(target)
        finally:
            building.unlink(missing_ok=True)
        return files, total

    def write_changes(self, repo: str, snapshot_id: str, previous_id: str, diff: Iterable[tuple]) -> dict:
        """Store what differs from previous_id. With no previous snapshot, everything is new."""
        with connect(self.index_file(repo, snapshot_id)) as db:
            db.execute("DELETE FROM changes")
            if not previous_id:
                db.execute("INSERT INTO changes SELECT path, 'added', type, size, NULL FROM files")
            else:
                db.commit()
                db.execute("ATTACH DATABASE ? AS previous", (str(self.index_file(repo, previous_id)),))
                for path, modifier, _ in diff:
                    self._add_change(db, path, modifier)
            counts = dict(db.execute(
                "SELECT kind, COUNT(*) FROM changes WHERE type != 'dir' GROUP BY kind"
            ).fetchall())
        return {kind: counts.get(kind, 0) for kind in ("added", "modified", "removed")}

    @staticmethod
    def _add_change(db: sqlite3.Connection, path: str, modifier: str) -> None:
        now = db.execute("SELECT type, size FROM main.files WHERE path = ?", (path,)).fetchone()
        was = db.execute("SELECT type, size FROM previous.files WHERE path = ?", (path,)).fetchone()
        kind = {"+": "added", "-": "removed"}.get(modifier, "modified")
        shown = was if kind == "removed" else now
        if shown is None:
            return
        db.execute(
            "INSERT OR REPLACE INTO changes VALUES (?, ?, ?, ?, ?)",
            (path, kind, shown["type"], shown["size"], was["size"] if was and kind == "modified" else None),
        )
        # restic does not list the contents when a file and a folder swap places.
        if "T" in modifier:
            below = (path + "/", path + "0")  # "0" is the character after "/"
            for schema, kind in (("main", "added"), ("previous", "removed")):
                db.execute(
                    f"INSERT OR REPLACE INTO changes SELECT path, ?, type, size, NULL FROM {schema}.files"
                    " WHERE path >= ? AND path < ?",
                    (kind, *below),
                )

    def entry(self, repo: str, snapshot_id: str, path: str) -> dict | None:
        with connect(self.index_file(repo, snapshot_id)) as db:
            row = db.execute("SELECT * FROM files WHERE path = ?", (path,)).fetchone()
        return dict(row) if row else None

    def list_folder(self, repo: str, snapshot_id: str, path: str, offset: int = 0) -> dict:
        with connect(self.index_file(repo, snapshot_id)) as db:
            return page(
                db,
                "SELECT * FROM files WHERE parent = ? ORDER BY type != 'dir', name COLLATE NOCASE",
                (path,), offset,
            )

    def start_folder(self, repo: str, snapshot_id: str) -> str:
        """Skip down through folders that only hold one other folder."""
        path = "/"
        with connect(self.index_file(repo, snapshot_id)) as db:
            while True:
                children = db.execute(
                    "SELECT path, type FROM files WHERE parent = ? LIMIT 2", (path,)
                ).fetchall()
                if len(children) != 1 or children[0]["type"] != "dir":
                    return path
                path = children[0]["path"]

    def search(self, repo: str, snapshot_id: str, text: str, offset: int = 0) -> dict:
        with connect(self.index_file(repo, snapshot_id)) as db:
            return page(
                db, "SELECT * FROM files WHERE name LIKE ? ESCAPE '\\' ORDER BY path", (like(text),), offset
            )

    def changes(
        self, repo: str, snapshot_id: str, kind: str = "", text: str = "", offset: int = 0
    ) -> dict:
        clauses, args = ["1"], []
        if kind:
            clauses.append("kind = ?")
            args.append(kind)
        if text:
            clauses.append("path LIKE ? ESCAPE '\\'")
            args.append(like(text))
        with connect(self.index_file(repo, snapshot_id)) as db:
            return page(
                db, f"SELECT * FROM changes WHERE {' AND '.join(clauses)} ORDER BY path", tuple(args), offset
            )

    def versions(self, repo: str, path: str) -> list[dict]:
        """This path as it appears in each snapshot, newest first."""
        found = []
        for snapshot in self.snapshots(repo):
            if snapshot["state"] != "ready":
                continue
            entry = self.entry(repo, snapshot["id"], path)
            if entry:
                found.append({
                    "snapshot": snapshot["id"], "time": snapshot["time"],
                    "type": entry["type"], "size": entry["size"], "mtime": entry["mtime"],
                })
        return found
