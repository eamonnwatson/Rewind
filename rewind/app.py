"""The web API and the single-page interface."""

import hmac
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from rewind.auth import LoginLimit, Sessions, verify_password
from rewind.config import Settings
from rewind.indexer import Indexer
from rewind.store import Store
from rewind.transfers import TransferError, Transfers

STATIC = Path(__file__).parent / "static"
COOKIE = "rewind_session"
TICKET_SECONDS = 60
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class Login(BaseModel):
    password: str


class Selection(BaseModel):
    paths: list[str]


def create_app(settings: Settings, background: bool = True) -> FastAPI:
    try:
        password_hash = settings.password_hash_file.read_text()
    except OSError:
        raise SystemExit(
            f"No admin password. Create {settings.password_hash_file} with: python -m rewind hash-password"
        ) from None

    store = Store(settings.data_dir)
    indexer = Indexer(settings, store)
    transfers = Transfers(settings, store, indexer)
    sessions = Sessions(settings.session_hours * 3600)
    limit = LoginLimit()
    tickets: dict[str, tuple[float, str, str, list[str]]] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            threading.Thread(target=indexer.run_forever, daemon=True).start()
        yield

    app = FastAPI(title="Rewind", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.indexer = indexer

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    @app.exception_handler(TransferError)
    async def transfer_error(request: Request, error: TransferError):
        return JSONResponse({"detail": str(error)}, status_code=400)

    def signed_in(request: Request) -> str:
        token = request.cookies.get(COOKIE, "")
        csrf = sessions.csrf(token)
        if csrf is None:
            raise HTTPException(401, "sign in first")
        sent = request.headers.get("x-csrf-token", "")
        if request.method != "GET" and not hmac.compare_digest(sent.encode(), csrf.encode()):
            raise HTTPException(403, "missing or wrong CSRF token")
        return token

    def known_repo(repo: str) -> str:
        if repo not in indexer.repos():
            raise HTTPException(404, "no such repository")
        return repo

    def ready(snapshot_id: str, repo: str = Depends(known_repo)) -> tuple[str, str]:
        snapshot = store.snapshot(repo, snapshot_id)
        if not snapshot:
            raise HTTPException(404, "no such snapshot")
        if snapshot["state"] != "ready":
            raise HTTPException(409, "this snapshot has not been indexed yet")
        return repo, snapshot_id

    # Public ---------------------------------------------------------------------

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC, check_dir=False), name="static")

    @app.post("/api/login")
    def sign_in(body: Login, request: Request, response: Response):
        client = request.client.host if request.client else ""
        with limit.lock:  # one password check at a time keeps guessing slow
            if limit.blocked(client):
                raise HTTPException(429, "too many attempts, wait five minutes")
            if not verify_password(body.password, password_hash):
                limit.failed(client)
                raise HTTPException(401, "wrong password")
            limit.succeeded(client)
        token, csrf = sessions.create()
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=sessions.lifetime)
        return {"csrf": csrf}

    # Signed in -------------------------------------------------------------------

    api = APIRouter(prefix="/api", dependencies=[Depends(signed_in)])

    @api.get("/session")
    def session(request: Request):
        return {"csrf": sessions.csrf(request.cookies[COOKIE])}

    @api.post("/logout")
    def sign_out(request: Request, response: Response):
        sessions.end(request.cookies[COOKIE])
        response.delete_cookie(COOKIE)
        return {}

    @api.get("/repos")
    def repos():
        result = []
        for name in indexer.repos():
            snapshots = store.snapshots(name)
            latest = snapshots[0] if snapshots else None
            age = None
            if latest:
                age = (time.time() - datetime.fromisoformat(latest["time"]).timestamp()) / 3600
            result.append({
                "name": name, "snapshots": len(snapshots), "latest": latest, "age_hours": age,
                "stale": age is not None and age > settings.stale_hours,
                "stale_locks": len(indexer.stale_locks(name)), "error": store.repo_error(name),
            })
        return {"repos": result, "busy": indexer.busy}

    @api.post("/refresh")
    def refresh():
        indexer.wake.set()
        return {}

    @api.get("/repos/{repo}/snapshots")
    def snapshots(repo: str = Depends(known_repo)):
        return {"snapshots": store.snapshots(repo)}

    base = "/repos/{repo}/snapshots/{snapshot_id}"

    @api.get(base)
    def snapshot(key: tuple = Depends(ready)):
        return {**store.snapshot(*key), "start": store.start_folder(*key)}

    @api.get(base + "/files")
    def files(path: str = "/", offset: int = 0, key: tuple = Depends(ready)):
        return store.list_folder(*key, path, max(offset, 0))

    @api.get(base + "/search")
    def search(q: str, offset: int = 0, key: tuple = Depends(ready)):
        return store.search(*key, q, max(offset, 0))

    @api.get(base + "/changes")
    def changes(kind: str = "", q: str = "", offset: int = 0, key: tuple = Depends(ready)):
        return store.changes(*key, kind, q, max(offset, 0))

    @api.get("/repos/{repo}/versions")
    def versions(path: str, repo: str = Depends(known_repo)):
        return {"versions": store.versions(repo, path)}

    @api.post(base + "/downloads")
    def prepare_download(body: Selection, key: tuple = Depends(ready)):
        transfers.select(*key, body.paths)  # fail now, while the page can show why
        now = time.monotonic()
        for old in [t for t, value in tickets.items() if value[0] < now]:
            del tickets[old]
        ticket = secrets.token_urlsafe(24)
        tickets[ticket] = (now + TICKET_SECONDS, *key, body.paths)
        return {"ticket": ticket}

    @api.get("/downloads/{ticket}")
    def download(ticket: str):
        value = tickets.pop(ticket, None)
        if not value or value[0] < time.monotonic():
            raise HTTPException(404, "this download link has expired")
        prepared = transfers.download(*value[1:])
        disposition = f"attachment; filename*=UTF-8''{quote(prepared.name, safe='')}"
        return StreamingResponse(
            prepared.chunks(), media_type="application/octet-stream",
            headers={"Content-Disposition": disposition},
        )

    @api.post(base + "/restore")
    def restore(body: Selection, key: tuple = Depends(ready)):
        return transfers.restore(*key, body.paths)

    @api.get("/jobs")
    def jobs():
        return {"jobs": transfers.list_jobs()}

    app.include_router(api)
    return app
