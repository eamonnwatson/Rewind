"""Read-only access to a restic repository through the restic binary."""

import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

EXIT_CODES = {10: "repository does not exist", 11: "repository is locked", 12: "wrong password"}


class ResticError(Exception):
    pass


def _failure(code: int, stderr: str) -> ResticError:
    detail = EXIT_CODES.get(code) or stderr.strip()[-500:] or f"restic exited with code {code}"
    return ResticError(detail)


class Restic:
    """Every command runs with --no-lock, so nothing is ever written to the repository."""

    def __init__(self, binary: str, repository: Path, password_file: Path, cache_dir: Path):
        self.repository = Path(repository)
        self._base = [
            str(binary),
            "--repo", str(repository),
            "--password-file", str(password_file),
            "--cache-dir", str(cache_dir),
            "--no-lock",
        ]

    def _environment(self) -> dict[str, str]:
        # Built from scratch so no stray RESTIC_* variable can redirect a command.
        keep = ("PATH", "HOME", "TMPDIR", "GOGC", "GOMEMLIMIT")
        return {name: os.environ[name] for name in keep if name in os.environ}

    def _run(self, *args: str) -> str:
        done = subprocess.run(
            [*self._base, *args], capture_output=True, text=True, errors="replace",
            env=self._environment(), check=False,
        )
        if done.returncode:
            raise _failure(done.returncode, done.stderr)
        return done.stdout

    def _lines(self, *args: str, quiet: bool = False) -> Iterator[dict]:
        """Stream JSON lines. Raises after the last line if restic failed.

        With quiet=True anything on stderr is a failure too: `diff` reports data it could
        not load there and still exits 0, which would look like "nothing changed".
        """
        with tempfile.TemporaryFile("w+") as errors:
            process = subprocess.Popen(
                [*self._base, *args],
                stdout=subprocess.PIPE, stderr=errors, text=True, errors="replace",
                env=self._environment(),
            )
            try:
                for line in process.stdout:
                    if line.startswith("{"):
                        yield json.loads(line)
                code = process.wait()
                errors.seek(0)
                complaints = errors.read()
                if code or (quiet and complaints.strip()):
                    raise _failure(code, complaints)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()

    def snapshots(self) -> list[dict]:
        return json.loads(self._run("snapshots", "--json"))

    def ls(self, snapshot_id: str) -> Iterator[dict]:
        for message in self._lines("ls", "--json", snapshot_id):
            if message.get("message_type", message.get("struct_type")) == "node":
                yield message

    def diff(self, older_id: str, newer_id: str) -> Iterator[tuple[str, str, bool]]:
        """Yield (path, modifier, is_directory) for everything that differs."""
        for message in self._lines("diff", "--json", older_id, newer_id, quiet=True):
            if message.get("message_type") == "change":
                path = message["path"]
                yield path.rstrip("/") or "/", message["modifier"], path.endswith("/")

    def dump(self, snapshot_id: str, path: str, archive: str | None = None) -> subprocess.Popen:
        """Start writing a file (or, with archive="zip", a folder) to the process's stdout."""
        options = []
        if archive:
            # Dump from the parent folder, so the archive does not repeat the whole path.
            options = ["-a", archive]
            parent, name = path.rsplit("/", 1)
            if parent:
                snapshot_id, path = f"{snapshot_id}:{parent}", f"/{name}"
        return subprocess.Popen(
            [*self._base, "dump", *options, snapshot_id, path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self._environment(),
        )

    def restore_folder(
        self, snapshot_id: str, path: str, target: Path, on_progress: Callable[[float], None] | None = None
    ) -> None:
        """Restore the contents of one folder into target."""
        source = f"{snapshot_id}:{path}"
        # Restores land on a file share. macOS attributes cannot be written on Linux at all.
        options = ["--exclude-xattr", "*", "--target", str(target)]
        for message in self._lines("restore", "--json", source, *options):
            if on_progress and message.get("message_type") == "status":
                on_progress(message.get("percent_done", 0.0))
