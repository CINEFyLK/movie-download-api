import asyncio
import httpx

from .exceptions import MovieboxError

client: httpx.AsyncClient | None = None
bearer_tokens: dict[str, tuple[str, float]] = {}
bearer_lock = asyncio.Lock()
domain_cache: dict = {"value": None, "expires": 0.0}
home_cache: dict = {}
stream_cache: dict = {}
play_sessions: dict = {}
play_session_lock = asyncio.Lock()
probe_task: asyncio.Task | None = None


def require_client() -> httpx.AsyncClient:
    if client is None:
        raise MovieboxError("HTTP client is not initialized", status_code=503)
    return client
