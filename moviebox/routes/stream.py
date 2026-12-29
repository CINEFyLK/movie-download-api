import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse, Response
from .. import upstream
from ..config import HTTP2_AVAILABLE
from ..helpers import srt_to_vtt, pick_mp4_stream, build_stream_payload, build_cdn_headers

router = APIRouter()


@router.get("/api/stream/{subject_id}")
async def get_stream_sources(subject_id: str, detail_path: str, se: int = 1, ep: int = 1):
    stream = await upstream.resolve_stream(subject_id, detail_path, se, ep)
    return build_stream_payload(stream, subject_id, se, ep)


@router.get("/api/stream/{subject_id}/captions")
async def get_captions(subject_id: str, detail_path: str, se: int = 1, ep: int = 1):
    stream = await upstream.resolve_stream(subject_id, detail_path, se, ep)
    captions = await upstream.resolve_captions(subject_id, detail_path, se, ep)
    return {
        "subject_id": subject_id,
        "se": stream.get("resolved_se", se),
        "ep": stream.get("resolved_ep", ep),
        "count": len(captions),
        "captions": captions,
    }


@router.get("/api/stream/{subject_id}/proxy")
async def proxy_stream(
    subject_id: str,
    request: Request,
    detail_path: str,
    se: int = 1,
    ep: int = 1,
    res: str = "best",
):
    stream = await upstream.resolve_stream(subject_id, detail_path, se, ep)
    data = stream["data"]
    picked = pick_mp4_stream(data.get("streams") or [], res)
    if not picked:
        raise HTTPException(502, detail=f"No MP4 source for res={res}.")
    stream_url = picked.get("url")
    if not stream_url:
        raise HTTPException(502, detail="Selected source has no URL")

    req_headers = build_cdn_headers(picked)
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = httpx.AsyncClient(http2=HTTP2_AVAILABLE, follow_redirects=True, timeout=60.0)
    upstream_req = client.build_request("GET", stream_url, headers=req_headers)
    upstream_resp = await client.send(upstream_req, stream=True)
    if upstream_resp.status_code >= 400:
        await upstream_resp.aclose()
        await client.aclose()
        raise HTTPException(502, detail=f"Upstream stream error: {upstream_resp.status_code}")

    async def body_iter():
        try:
            async for chunk in upstream_resp.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()

    fwd = {
        h: upstream_resp.headers[h]
        for h in ("content-length", "content-type", "accept-ranges",
                  "content-range", "etag", "last-modified")
        if h in upstream_resp.headers
    }

    return StreamingResponse(
        body_iter(),
        status_code=upstream_resp.status_code,
        headers=fwd,
        media_type=upstream_resp.headers.get("content-type", "video/mp4"),
    )


@router.get("/api/stream/{subject_id}/subtitles/{lang}")
async def get_subtitles_vtt(subject_id: str, lang: str, detail_path: str, se: int = 1, ep: int = 1):
    captions = await upstream.resolve_captions(subject_id, detail_path, se, ep)
    match = next((c for c in captions if (c.get("lan") or "").lower() == lang.lower()), None)
    if not match:
        raise HTTPException(404, detail=f"No caption for language: {lang}")
    srt_url = match.get("url")
    if not srt_url or not srt_url.startswith("https://"):
        raise HTTPException(502, detail="Invalid caption URL")
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
        r = await c.get(srt_url, headers=build_cdn_headers())
    if r.status_code != 200:
        raise HTTPException(502, detail=f"Caption fetch failed: {r.status_code}")
    return Response(
        content=srt_to_vtt(r.text),
        media_type="text/vtt",
        headers={"Content-Disposition": f'inline; filename="{lang}.vtt"'},
    )