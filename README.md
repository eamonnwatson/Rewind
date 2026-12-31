# Rewind

Browse, compare and restore [restic](https://restic.net) backups from a web app.
Repositories are only ever read.

## What it does

- Lists every snapshot with its new, changed and removed files, data added and duration.
- Shows what each backup changed compared with the one before it.
- Browses and searches any snapshot, not only the latest.
- Shows every version of a file across snapshots.
- Downloads files and folders (folders and selections as zip), or restores them into a new folder.
- Flags stale locks, which usually mean cleanup on the source machine is failing.

It does not schedule backups, prune, or unlock anything.

## Stack

Python 3.13, FastAPI, SQLite, plain HTML and JavaScript, and restic 0.20.0 in one container.

## Layout

| Path | Contents |
|---|---|
| `rewind/restic.py` | The only code that runs restic, always with `--no-lock` |
| `rewind/indexer.py`, `rewind/store.py` | One SQLite index per snapshot, and what changed |
| `rewind/transfers.py` | Downloads and restores |
| `rewind/app.py`, `rewind/auth.py` | Web API and password login |
| `rewind/static/` | The interface |
| `tests/` | Tests against real temporary restic repositories |
| `docs/design.md` | Design decisions and limits |
| `deploy/` | Unraid container template |

## Development

Needs Python 3.13 or newer and a `restic` binary on `PATH` (or set `RESTIC_BIN`).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/ruff check .
```
