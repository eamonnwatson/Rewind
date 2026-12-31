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

## First run

Build the image, then set the password once. This needs `/secrets` writable, so it is a
one-off container rather than a command inside the running one:

```bash
docker build -t rewind:local .
docker run --rm -it -v /path/to/secrets:/secrets rewind:local set-password
```

Put each repository's password in `/path/to/secrets/<name>` (mode 600), where `<name>`
matches the folder the repository is mounted at under `/repos`. The Unraid template in
`deploy/` has the mounts and container limits.

The first scan indexes each repository's newest backup first, then works backwards, so
recent backups are usable while older ones are still being read.

## Versions

`MAJOR.MINOR.YYDDD`: the last part is the year and day of year of the release.

## Development

Needs Python 3.13 or newer and a `restic` binary on `PATH` (or set `RESTIC_BIN`).

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/ruff check .
```

## Licence

[MIT](LICENSE)
