"""One admin password, server-side sessions and a limit on wrong guesses."""

import base64
import hashlib
import hmac
import secrets
import threading
import time

N, R, P = 2**14, 8, 1
ATTEMPTS, WINDOW = 5, 300


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    parts = [base64.b64encode(b).decode() for b in (salt, _derive(password, salt, N, R, P))]
    return "$".join(["scrypt", str(N), str(R), str(P), *parts])


def verify_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, expected = stored.strip().split("$")
        actual = _derive(password, base64.b64decode(salt), int(n), int(r), int(p))
        return hmac.compare_digest(actual, base64.b64decode(expected))
    except ValueError:
        return False


class Sessions:
    """Held in memory, so restarting the app signs everyone out."""

    def __init__(self, lifetime_seconds: int):
        self.lifetime = lifetime_seconds
        self._sessions: dict[str, tuple[str, float]] = {}

    def create(self) -> tuple[str, str]:
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self._sessions[token] = (csrf, time.monotonic() + self.lifetime)
        return token, csrf

    def csrf(self, token: str) -> str | None:
        session = self._sessions.get(token)
        if not session or session[1] < time.monotonic():
            self._sessions.pop(token, None)
            return None
        return session[0]

    def end(self, token: str) -> None:
        self._sessions.pop(token, None)


class LoginLimit:
    def __init__(self):
        self._failures: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def blocked(self, client: str) -> bool:
        recent = [t for t in self._failures.get(client, []) if time.monotonic() - t < WINDOW]
        self._failures[client] = recent
        return len(recent) >= ATTEMPTS

    def failed(self, client: str) -> None:
        self._failures.setdefault(client, []).append(time.monotonic())

    def succeeded(self, client: str) -> None:
        self._failures.pop(client, None)
