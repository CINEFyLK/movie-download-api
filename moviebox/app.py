import asyncio
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import providers, state
from .config import API_VERSION, CORS_ORIGINS, REQUEST_TIMEOUT
from .exceptions import MovieboxError
from .routes import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=10.0),
        limits=httpx.Limits(
            max_connections=50,
            max_keepalive_connections=20,
            keepalive_expiry=30.0,
        ),
        follow_redirects=True,
    )
    state.probe_task = asyncio.create_task(providers.probe_loop())
    try:
        yield
    finally:
        if state.probe_task is not None:
            state.probe_task.cancel()
            try:
                await state.probe_task
            except asyncio.CancelledError:
                pass
            state.probe_task = None
        if state.client is not None:
            await state.client.aclose()
            state.client = None


app = FastAPI(
    title="MovieBox API Pro",
    description="Pure REST API for moviebox.ph.",
    version=API_VERSION,
    contact={"name": "Faisal", "url": "https://github.com/faisaljs"},
    license_info={
        "name": "MIT",
        "url": "https://github.com/faisaljs/Moviebox-API/blob/main/LICENSE",
    },
    lifespan=lifespan,
)


@app.exception_handler(MovieboxError)
async def moviebox_error_handler(request: Request, exc: MovieboxError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


@app.middleware("http")
async def reject_cross_origin_mutations(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin:
            scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
            same_origin = f"{scheme}://{request.headers.get('host', request.url.netloc)}"
            if origin.rstrip("/") not in {same_origin.rstrip("/"), *CORS_ORIGINS}:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-origin mutations are not allowed"},
                )
    return await call_next(request)


if CORS_ORIGINS:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "Authorization"],
    )

app.include_router(router)
