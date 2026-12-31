import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    repos_dir: Path = Path("/repos")
    secrets_dir: Path = Path("/secrets")
    data_dir: Path = Path("/data")
    restores_dir: Path = Path("/restores")
    restic: str = "restic"
    scan_seconds: int = 300
    stale_hours: int = 48
    restore_uid: int = 99
    restore_gid: int = 100
    session_hours: int = 12

    @classmethod
    def from_env(cls, env=os.environ) -> "Settings":
        values = {}
        for name, field in cls.__dataclass_fields__.items():
            raw = env.get(f"REWIND_{name.upper()}")
            if raw:
                values[name] = field.type(raw)
        return cls(**values)

    @property
    def password_hash_file(self) -> Path:
        return self.secrets_dir / "admin.hash"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"
