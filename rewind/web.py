"""Small pieces of HTTP plumbing: request limits, security headers and safe streaming."""

from collections.abc import Generator

import anyio
from fastapi.responses import JSONResponse, StreamingResponse

LOGIN_BYTES = 4 * 1024
BODY_BYTES = 2 * 1024**2
SEND_TIMEOUT = 300

HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
_RAW_HEADERS = [(name.lower().encode(), value.encode()) for name, value in HEADERS.items()]


class Guard:
    """Refuses oversized bodies before anything reads them, and adds the security headers.

    FastAPI reads a whole body before it checks who is asking, so without this anyone on
    the network could exhaust the container's memory.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *_RAW_HEADERS]
            await send(message)

        limit = LOGIN_BYTES if scope["path"] == "/api/login" else BODY_BYTES
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > limit:
                response = JSONResponse({"detail": "request is too large"}, status_code=413)
                return await response(scope, receive, send_with_headers)

        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send_with_headers)


class ClosingStream(StreamingResponse):
    """Closes its generator however the response ends.

    Starlette leaves an abandoned generator for the garbage collector, which would keep
    restic running and its slot taken. A client that stops reading is cut off too.
    """

    def __init__(self, chunks: Generator[bytes], send_timeout: float = SEND_TIMEOUT, **options):
        super().__init__(chunks, **options)
        self.chunks = chunks
        self.send_timeout = send_timeout

    async def __call__(self, scope, receive, send):
        async def send_in_time(message):
            with anyio.fail_after(self.send_timeout):
                await send(message)

        try:
            await super().__call__(scope, receive, send_in_time)
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(self.chunks.close)
