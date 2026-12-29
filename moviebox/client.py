import asyncio
from pathlib import Path
from typing import Callable

import httpx

from . import state, upstream
from .config import DEFAULT_HOST, HTTP2_AVAILABLE, REQUEST_TIMEOUT
from .exceptions import MovieboxError
from .helpers import build_cdn_headers, build_stream_payload, pick_mp4_stream


def _create_http_client(timeout: float = REQUEST_TIMEOUT) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=10.0),
        limits=httpx.Limits(
            max_connections=50,
            max_keepalive_connections=20,
            keepalive_expiry=30.0,
        ),
        follow_redirects=True,
    )


async def start_client() -> httpx.AsyncClient:
    """Initialize the shared HTTP client for standalone (non-server) usage."""
    if state.client is None:
        state.client = _create_http_client()
    return state.client


async def close_client() -> None:
    """Close and clear the shared HTTP client."""
    if state.client is not None:
        await state.client.aclose()
        state.client = None


class MovieboxClient:
    """Async client for searching, metadata, stream URLs, and MP4 downloads.

    Use as an async context manager so network connections are closed cleanly:

        async with MovieboxClient() as mb:
            results = await mb.search("The Matrix")
            sources = await mb.streams(subject_id, detail_path, se=0, ep=0)
            path = await mb.download(subject_id, detail_path, "matrix.mp4", se=0, ep=0)

    Works with or without `async with`; methods auto-initialize the shared
    HTTP client on first use. Raises MovieboxError on failures — never raises
    FastAPI HTTPException.
    """

    def __init__(self, host: str | None = None, timeout: float = REQUEST_TIMEOUT):
        self.host = host or DEFAULT_HOST
        self.timeout = timeout
        self._owns_client = False

    def _ensure_client(self) -> httpx.AsyncClient:
        if state.client is None:
            state.client = _create_http_client(self.timeout)
            self._owns_client = True
        return state.client

    async def __aenter__(self) -> "MovieboxClient":
        self._ensure_client()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._owns_client:
            await close_client()
            self._owns_client = False

    async def bff_request(
        self,
        path: str,
        method: str = "GET",
        payload: dict | None = None,
        host: str | None = None,
    ) -> dict:
        """Raw upstream BFF request with provider failover and token handling."""
        self._ensure_client()
        return await upstream.bff_request(
            path, method=method, payload=payload,
            preferred_host=host or self.host,
        )

    async def search(self, query: str, page: int = 1, host: str | None = None) -> dict:
        h = host or self.host
        data = await self.bff_request(
            "/subject/search", method="POST",
            payload={"keyword": query, "page": page, "perPage": 20},
            host=h,
        )
        inner = data.get("data", {}) or {}
        raw = inner.get("items") or inner.get("list") or []
        items = [
            {
                "name": sub.get("title"),
                "poster_url": (sub.get("cover") or {}).get("url"),
                "slug": sub.get("detailPath"),
                "subject_id": sub.get("subjectId"),
            }
            for sub in raw
        ]
        pager = inner.get("pager", {}) or {}
        total = pager.get("totalCount") or inner.get("total") or len(items)
        return {"query": query, "host": h, "page": page, "total": total, "items": items}

    async def suggestions(self, query: str, enrich: bool = False, host: str | None = None) -> list[dict]:
        h = host or self.host
        data = await self.bff_request(
            "/subject/search-suggest", method="POST",
            payload={"keyword": query, "perPage": 10}, host=h,
        )
        inner = data.get("data", {}) or {}
        raw = inner.get("items") or inner.get("list") or []
        titles: list[str] = []
        for item in raw:
            title = (
                (item.get("subject") or {}).get("title")
                or item.get("word")
                or item.get("title")
                or item.get("keyword")
            )
            if title and title not in titles:
                titles.append(title)

        if not enrich:
            return [{"title": t} for t in titles]

        async def _enrich(title: str) -> dict:
            try:
                res = await self.bff_request(
                    "/subject/search", method="POST",
                    payload={"keyword": title, "page": 1, "perPage": 1}, host=h,
                )
                raw_items = (res.get("data") or {}).get("items") or (res.get("data") or {}).get("list") or []
                if raw_items:
                    sub = raw_items[0]
                    return {
                        "title": sub.get("title") or title,
                        "slug": sub.get("detailPath"),
                        "subject_id": sub.get("subjectId"),
                    }
            except Exception:
                pass
            return {"title": title, "slug": None, "subject_id": None}

        return list(await asyncio.gather(*(_enrich(t) for t in titles)))

    async def detail(self, slug: str, host: str | None = None) -> dict:
        return await self.bff_request(f"/detail?detailPath={slug}", host=host or self.host)

    async def home(self, host: str | None = None) -> list:
        self._ensure_client()
        return await upstream.get_home_operating_list(host or self.host)

    async def streams(self, subject_id: str, detail_path: str, se: int = 1, ep: int = 1) -> dict:
        """Resolve available video sources (MP4 URLs, HLS/DASH manifests)."""
        self._ensure_client()
        stream = await upstream.resolve_stream(subject_id, detail_path, se, ep)
        return build_stream_payload(stream, subject_id, se, ep)

    async def best_source(
        self, subject_id: str, detail_path: str, se: int = 1, ep: int = 1, res: str = "best",
    ) -> dict:
        """Pick the best matching MP4 source dict (raises MovieboxError if none)."""
        self._ensure_client()
        stream = await upstream.resolve_stream(subject_id, detail_path, se, ep)
        picked = pick_mp4_stream(stream["data"].get("streams") or [], res)
        if not picked or not picked.get("url"):
            raise MovieboxError(
                f"No MP4 source found for res={res} (se={se}, ep={ep}).",
                status_code=404,
            )
        return picked

    async def captions(self, subject_id: str, detail_path: str, se: int = 1, ep: int = 1) -> list:
        self._ensure_client()
        return await upstream.resolve_captions(subject_id, detail_path, se, ep)

    async def download(
        self,
        subject_id: str,
        detail_path: str,
        output_path: str | Path,
        se: int = 1,
        ep: int = 1,
        res: str = "best",
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> Path:
        """Download an MP4 directly with upstream headers and Range support.

        Writes to `<output_path>.part` first and renames on completion. `on_progress`
        receives `(downloaded_bytes, total_bytes_or_None)` per chunk.
        """
        self._ensure_client()
        source = await self.best_source(subject_id, detail_path, se=se, ep=ep, res=res)
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_name(out_path.name + ".part")

        headers = build_cdn_headers(source)

        try:
            async with httpx.AsyncClient(
                http2=HTTP2_AVAILABLE, follow_redirects=True, timeout=httpx.Timeout(30.0, read=120.0),
            ) as client:
                async with client.stream("GET", source["url"], headers=headers) as resp:
                    if resp.status_code >= 400:
                        raise MovieboxError(
                            f"Upstream download failed: HTTP {resp.status_code}",
                            status_code=502,
                        )
                    length = resp.headers.get("content-length")
                    total = int(length) if length and length.isdigit() else None
                    downloaded = 0
                    with open(tmp_path, "wb") as f:
                        async for chunk in resp.aiter_bytes(256 * 1024):
                            f.write(chunk)
                            downloaded += len(chunk)
                            if on_progress:
                                on_progress(downloaded, total)
            tmp_path.replace(out_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        return out_path
