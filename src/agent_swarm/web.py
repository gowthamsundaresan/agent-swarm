import asyncio
import os
import shutil
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import Manage, Post, Reply, Spawn, Team
from .runtime import Runtime
from .store import Row, Store

STATIC = Path(__file__).parent / "static"


def create_app(store: Store) -> FastAPI:
    runtime = Runtime(store)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with runtime.running():
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=STATIC))

    @app.get("/")
    def dashboard() -> FileResponse:
        return FileResponse(
            STATIC / "index.html",
            headers={
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
            },
        )

    @app.get("/state")
    def state() -> Row:
        state = store.snapshot()
        state["host"] = {
            "sandbox": runtime.can_run,
            "disk_free": shutil.disk_usage(store.path.parent).free,
            "load": round(os.getloadavg()[0], 2),
            "cpus": os.cpu_count(),
            "tasks": len(runtime.tasks),
        }
        return state

    @app.get("/events")
    async def stream() -> StreamingResponse:
        async def watch() -> AsyncGenerator[str]:
            last = None
            while True:
                with store.transaction(False) as db:
                    current = tuple(
                        db.execute("""SELECT (SELECT MAX(seq) FROM events),
                        (SELECT MAX(id) FROM trials WHERE revision IS NOT NULL), (SELECT max(ordinal) FROM domain.winners WHERE revision IS NOT NULL)""").fetchone()
                    )
                current += (store.report.revision if store.report else None,)
                if current != last:
                    yield "data: refresh\n\n"
                    last = current
                await asyncio.sleep(0.6)

        return StreamingResponse(
            watch(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/control")
    def control(
        request: Request, action: Team | Manage | Post | Reply | Spawn | str
    ) -> Response:
        if (
            request.headers.get("origin") != f"http://{request.headers['host']}"
            or request.headers.get("x-swarm") != "dashboard"
        ):
            raise HTTPException(403, "Use the local dashboard")
        try:
            if isinstance(action, str):
                if action not in ("pause", "resume"):
                    raise ValueError("Invalid operation")
                store.toggle(action == "pause")
            else:
                store.act("operator", action)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(status_code=204)

    return app
