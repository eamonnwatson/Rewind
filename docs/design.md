# Design

## Mounts

| Path | Purpose | Access |
|---|---|---|
| `/repos/<name>` | One restic repository each | read-only |
| `/secrets/<name>` | That repository's password | read-only |
| `/secrets/admin.hash` | Login password hash (`python -m rewind set-password`) | read-only |
| `/data` | Indexes, restic cache, temporary files | read-write |
| `/restores` | Restored files | read-write |

Mount repositories one by one, never a parent folder that may hold other secrets.

## How it works

1. Every five minutes, compare the file names in each repository's `snapshots/` folder with the catalog.
2. Index each new snapshot once with `restic ls`. Snapshots are immutable, so browsing needs no restic call.
3. Compare it with the previous retained snapshot from the same host and folders using `restic diff`.
4. When a snapshot is pruned, drop its index and redo the comparison that depended on it.

At most two restic processes used for indexing, restores and downloads run at once.

## Security

- One admin password (scrypt), server-side sessions, CSRF token, login rate limit.
- File names from backups are untrusted: the interface only ever adds them as text.
- Downloads are always sent as attachments.
- The container runs as root to read root-owned repositories; drop all capabilities except
  `CHOWN`, `DAC_OVERRIDE` and `FOWNER`.
- Plain HTTP. Keep it on a trusted network or behind a TLS proxy. Do not forward the port.

## Limits

- Cannot restore straight back onto the machine that was backed up.
- Snapshots do not record files that failed to read, so skipped files cannot be listed.
- Patterns from `--exclude-file` are not recorded in snapshots.
- Without `--no-lock` restic would write to the repository, so a prune running during a read can
  make that operation fail. Try again.
- Symbolic links are restored only as part of their folder, and are left out of multi-item zips.
- Sessions and the list of restores are held in memory and clear on restart.
