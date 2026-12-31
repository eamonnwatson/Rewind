"""Measure index size and build time for a large made-up snapshot."""

import sys
import tempfile
import time
from pathlib import Path

from rewind.store import Store


def nodes(files: int):
    seen = set()
    for number in range(files):
        parts = ["Users", "someone", "Library", f"Application Support {number % 40}"]
        parts.append(f"cache-{number % 4000}")
        for depth in range(1, len(parts) + 1):
            path = "/" + "/".join(parts[:depth])
            if path not in seen:
                seen.add(path)
                yield {"path": path, "type": "dir", "mtime": "2026-12-01T10:00:00.123456789-04:00"}
        yield {
            "path": f"/{'/'.join(parts)}/document-{number:07}.dat", "type": "file", "size": 1234,
            "mtime": "2026-12-01T10:00:00.123456789-04:00",
        }


def main() -> None:
    files = int(sys.argv[1]) if len(sys.argv) > 1 else 500_000
    with tempfile.TemporaryDirectory() as data:
        store = Store(Path(data))
        started = time.monotonic()
        store.write_index("repo", "snapshot", nodes(files))
        built = time.monotonic() - started
        size = store.index_file("repo", "snapshot").stat().st_size
        started = time.monotonic()
        store.search("repo", "snapshot", "no such name")
        searched = time.monotonic() - started
    print(f"{files} files: index {size / 1e6:.0f} MB, built in {built:.0f} s, full search {searched:.1f} s")


if __name__ == "__main__":
    main()
