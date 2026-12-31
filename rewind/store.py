"""SQLite storage: one catalog, plus one immutable file index per snapshot.

Folder paths are stored once and files point at them, which keeps an index of hundreds of
thousands of files small. The first snapshot of a series stores no change rows: everything
in it is new, so the listing is read straight from its files.
"""

import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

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
CREATE TABLE folders (id INTEGER PRIMARY KEY, path TEXT UNIQUE);
CREATE TABLE files (
    folder INTEGER, name TEXT, type TEXT, size INTEGER, mtime TEXT,
    PRIMARY KEY (folder, name)) WITHOUT ROWID;
CREATE TABLE changes (
    path TEXT PRIMARY KEY, kind TEXT, type TEXT, size INTEGER, previous_size INTEGER) WITHOUT ROWID;
"""


def files_sql(schema: str = "main") -> str:
    """Every entry in an index, with its full path."""
    return (
        "SELECT CASE WHEN d.path = '/' THEN '/' || f.name ELSE d.path || '/' || f.name END AS path,"
        " d.path AS parent, f.name, f.type, f.size, f.mtime"
        f" FROM {schema}.files f JOIN {schema}.folders d ON d.id = f.folder"
    )


def compare_sql(kind: str, here: str, there: str) -> str:
    """Rows for the changes table: entries of one index set against another.

    "added" and "removed" are what `here` has and `there` lacks. "modified" is what both
    have but which differs. Folders are never modified, only added or removed.
    """
    path = "CASE WHEN d.path = '/' THEN '/' || f.name ELSE d.path || '/' || f.name END"
    joins = (
        f" FROM {here}.files f JOIN {here}.folders d ON d.id = f.folder"
        f" LEFT JOIN {there}.folders e ON e.path = d.path"
        f" LEFT JOIN {there}.files g ON g.folder = e.id AND g.name = f.name"
    )
    if kind != "modified":
        return f"SELECT {path}, '{kind}', f.type, f.size, NULL {joins} WHERE g.name IS NULL"
    return (
        f"SELECT {path}, 'modified', f.type, f.size, g.size {joins}"
        " WHERE g.name IS NOT NULL AND (f.type != g.type OR (f.type != 'dir' AND (f.size != g.size"
        # The same instant can be written with another UTC offset, so compare times as times.
        " OR (f.mtime != g.mtime AND julianday(f.mtime) IS NOT julianday(g.mtime)))))"
    )


def split(path: str) -> tuple[str, str]:
    parent, _, name = path.rpartition("/")
    return parent or "/", name


def fold(text: str) -> str:
    """Compare names the way a person would: macOS stores accents decomposed."""
    return unicodedata.normalize("NFC", text).casefold()


def like(text: str) -> str:
    escaped = fold(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@contextmanager
def connect(file: Path, read_only: bool = False):
    # Always a URI, so that a second index can be attached read-only.
    mode = "ro" if read_only else "rwc"  # "ro" never recreates an index that was just removed
    db = sqlite3.connect(f"{Path(file).absolute().as_uri()}?mode={mode}", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.create_function("fold", 1, fold, deterministic=True)
    try:
        with db:
            yield db
    finally:
        db.close()


def page(db: sqlite3.Connection, query: str, args: tuple, offset: int) -> dict:
    rows = [dict(r) for r in db.execute(f"{query} LIMIT {PAGE + 1} OFFSET ?", (*args, offset))]
    return {"rows": rows[:PAGE], "next": offset + PAGE if len(rows) > PAGE else None}


class SnapshotGone(Exception):
    pass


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

    @contextmanager
    def reading(self, repo: str, snapshot_id: str):
        file = self.index_file(repo, snapshot_id)
        try:
            with connect(file, read_only=True) as db:
                yield db
        except sqlite3.OperationalError:
            if file.exists():
                raise
            raise SnapshotGone("that snapshot has been removed") from None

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
            # Comparisons made against it are no longer true.
            db.execute(
                "UPDATE snapshots SET compared_to = NULL, added = NULL, modified = NULL, removed = NULL"
                " WHERE repo = ? AND compared_to = ?",
                (repo, snapshot_id),
            )
        self.index_file(repo, snapshot_id).unlink(missing_ok=True)

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> dict:
        snapshot = dict(row)
        for name in ("paths", "tags", "excludes", "summary"):
            snapshot[name] = json.loads(snapshot[name])
        return snapshot

    def snapshots(self, repo: str) -> list[dict]:
        """Newest first. Times carry UTC offsets, so they cannot be ordered as text."""
        with connect(self.catalog) as db:
            rows = db.execute(
                "SELECT * FROM snapshots WHERE repo = ? ORDER BY julianday(time) DESC, id", (repo,)
            )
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

    # Building an index --------------------------------------------------------

    def write_index(self, repo: str, snapshot_id: str, nodes: Iterable[dict]) -> tuple[int, int]:
        """Build the index beside its final name, so a failed run leaves nothing behind."""
        target = self.index_file(repo, snapshot_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        building = target.with_suffix(".building")
        building.unlink(missing_ok=True)
        folders: dict[str, int] = {}
        sizes: dict[str, int] = {}
        files = total = 0

        try:
            with connect(building) as db:
                db.executescript(INDEX)

                def folder_id(path: str) -> int:
                    if path not in folders:
                        folders[path] = len(folders) + 1
                        db.execute("INSERT INTO folders VALUES (?, ?)", (folders[path], path))
                    return folders[path]

                def rows():
                    nonlocal files, total
                    for node in nodes:
                        parent, name = split(node["path"])
                        size = node.get("size", 0)
                        if node["type"] == "file":
                            files += 1
                            total += size
                            above = parent
                            while above != "/":
                                sizes[above] = sizes.get(above, 0) + size
                                above = split(above)[0]
                        elif node["type"] == "dir":
                            folder_id(node["path"])
                        mtime = re.sub(r"\.\d+", "", node.get("mtime", ""))  # whole seconds
                        yield folder_id(parent), name, node["type"], size, mtime

                db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)", rows())
                db.executemany(
                    "UPDATE files SET size = ? WHERE folder = ? AND name = ? AND type = 'dir'",
                    (
                        (size, folders.get(split(path)[0]), split(path)[1])
                        for path, size in sizes.items()
                    ),
                )
            building.replace(target)
        finally:
            building.unlink(missing_ok=True)
        return files, total

    def write_changes(self, repo: str, snapshot_id: str, previous_id: str) -> dict:
        """Store what differs from previous_id. With no previous snapshot nothing needs storing.

        The two indexes are compared here rather than by `restic diff`, which needs more memory
        than a NAS can spare on a large repository. A file counts as modified when its type,
        size or modification time differs, which is how restic picks what to read again.
        """
        with connect(self.index_file(repo, snapshot_id)) as db:
            if previous_id:
                previous = self.index_file(repo, previous_id).absolute().as_uri() + "?mode=ro"
                db.execute("ATTACH DATABASE ? AS previous", (previous,))
            db.execute("DELETE FROM main.changes")
            if previous_id:
                db.execute(f"INSERT INTO main.changes {compare_sql('added', 'main', 'previous')}")
                db.execute(f"INSERT INTO main.changes {compare_sql('modified', 'main', 'previous')}")
                db.execute(f"INSERT INTO main.changes {compare_sql('removed', 'previous', 'main')}")
                query = "SELECT kind, COUNT(*) FROM main.changes WHERE type != 'dir' GROUP BY kind"
            else:
                query = "SELECT 'added', COUNT(*) FROM main.files WHERE type != 'dir'"
            counts = dict(db.execute(query).fetchall())
        return {kind: counts.get(kind, 0) for kind in ("added", "modified", "removed")}

    # Reading an index ---------------------------------------------------------

    def entry(self, repo: str, snapshot_id: str, path: str) -> dict | None:
        parent, name = split(path)
        with self.reading(repo, snapshot_id) as db:
            row = db.execute(f"{files_sql()} WHERE d.path = ? AND f.name = ?", (parent, name)).fetchone()
        return dict(row) if row else None

    def list_folder(self, repo: str, snapshot_id: str, path: str, offset: int = 0) -> dict:
        with self.reading(repo, snapshot_id) as db:
            return page(
                db,
                f"{files_sql()} WHERE d.path = ? ORDER BY f.type != 'dir', f.name COLLATE NOCASE",
                (path,), offset,
            )

    def start_folder(self, repo: str, snapshot_id: str) -> str:
        """Skip down through folders that only hold one other folder."""
        path = "/"
        with self.reading(repo, snapshot_id) as db:
            while True:
                children = db.execute(f"{files_sql()} WHERE d.path = ? LIMIT 2", (path,)).fetchall()
                if len(children) != 1 or children[0]["type"] != "dir":
                    return path
                path = children[0]["path"]

    def search(self, repo: str, snapshot_id: str, text: str, offset: int = 0) -> dict:
        with self.reading(repo, snapshot_id) as db:
            return page(
                db,
                f"{files_sql()} WHERE fold(f.name) LIKE ? ESCAPE '\\' ORDER BY d.path, f.name",
                (like(text),), offset,
            )

    def changes(
        self, repo: str, snapshot_id: str, kind: str = "", text: str = "", offset: int = 0
    ) -> dict:
        snapshot = self.snapshot(repo, snapshot_id)
        if not snapshot or snapshot["compared_to"] is None:
            return {"rows": [], "next": None}
        if snapshot["compared_to"]:
            source = "changes"
        else:  # first of its series: every entry is new
            source = (
                "(SELECT path, 'added' AS kind, type, size, NULL AS previous_size"
                f" FROM ({files_sql()}))"
            )
        clauses, args = ["1"], []
        if kind:
            clauses.append("kind = ?")
            args.append(kind)
        if text:
            clauses.append("fold(path) LIKE ? ESCAPE '\\'")
            args.append(like(text))
        with self.reading(repo, snapshot_id) as db:
            return page(
                db, f"SELECT * FROM {source} WHERE {' AND '.join(clauses)} ORDER BY path",
                tuple(args), offset,
            )

    def versions(self, repo: str, path: str) -> list[dict]:
        """This path as it appears in each snapshot, newest first."""
        found = []
        for snapshot in self.snapshots(repo):
            if snapshot["state"] != "ready":
                continue
            try:
                entry = self.entry(repo, snapshot["id"], path)
            except SnapshotGone:
                continue
            if entry:
                found.append({
                    "snapshot": snapshot["id"], "time": snapshot["time"],
                    "type": entry["type"], "size": entry["size"], "mtime": entry["mtime"],
                })
        return found
