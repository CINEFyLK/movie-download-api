import re
import json
import time
import asyncio
import httpx
from .config import (
    API_BASE, PLAY_ORIGIN, DEFAULT_HOST, DEFAULT_HEADERS,
    DOMAIN_TTL, RETRY_BACKOFF, PROVIDER_PROBE_TIMEOUT,
    SITE_THIEF_HEADERS,
)
from .exceptions import MovieboxError
from .helpers import is_decoy_stream, is_playable_stream, pick_mp4_stream
from .play_crypto import fetch_play_v2
from . import state, providers


STREAM_CACHE_TTL = 30.0
HOME_CACHE_TTL = 300.0
HOME_CACHE_MAX = 32


class _ProviderError(Exception):
    pass


def _add_host_param(path: str, host: str) -> str:
    if "?" in path:
        base, query = path.split("?", 1)
        params = [p for p in query.split("&") if p and not p.startswith("host=")]
        return f"{base}?{'&'.join(params)}&host={host}" if params else f"{base}?host={host}"
    return f"{path}?host={host}"


async def _fetch_token(host: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=PROVIDER_PROBE_TIMEOUT) as c:
            resp = await c.get(
                f"{API_BASE}/home?host={host}",
                headers={
                    "User-Agent": DEFAULT_HEADERS["User-Agent"],
                    "Referer": DEFAULT_HEADERS["Referer"],
                },
            )
    except Exception as e:
        print(f"[fetch_token] {host}: request failed: {type(e).__name__}: {e}")
        return ""

    if resp.status_code != 200:
        print(f"[fetch_token] {host}: HTTP {resp.status_code}")
        return ""

    x_user = resp.headers.get("x-user")
    if x_user:
        try:
            data = json.loads(x_user)
            token = data.get("token")
            if token:
                state.bearer_tokens[host] = (token, time.time())
                return token
        except json.JSONDecodeError:
            pass

    cookie = resp.headers.get("set-cookie", "")
    m = re.search(r"token=([^;]+)", cookie)
    if m:
        token = m.group(1)
        state.bearer_tokens[host] = (token, time.time())
        return token

    print(f"[fetch_token] {host}: no token. headers={dict(resp.headers)}")
    return ""


async def get_bearer_token(host: str) -> str:
    cached = state.bearer_tokens.get(host)
    if cached:
        return cached[0]
    async with state.bearer_lock:
        cached = state.bearer_tokens.get(host)
        if cached:
            return cached[0]
        return await _fetch_token(host)


def _capture_rotated_token(host: str, resp: httpx.Response) -> str | None:
    x_user = resp.headers.get("x-user")
    if not x_user:
        return None
    try:
        token = json.loads(x_user).get("token")
        if token:
            state.bearer_tokens[host] = (token, time.time())
            return token
    except json.JSONDecodeError:
        pass
    return None


async def _request_once(
    url: str, method: str, payload: dict | None, headers: dict,
) -> httpx.Response:
    client = state.require_client()
    try:
        if method == "POST":
            return await client.post(url, headers=headers, json=payload)
        return await client.get(url, headers=headers)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
        raise _ProviderError(type(e).__name__) from e


async def _attempt(
    host: str, path: str, method: str, payload: dict | None,
) -> tuple[dict, float]:
    client = state.require_client()
    client.cookies.clear()

    token = await get_bearer_token(host)
    headers = {**DEFAULT_HEADERS}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{API_BASE}{_add_host_param(path, host)}"
    start = time.time()

    resp = await _request_once(url, method, payload, headers)
    if (rotated := _capture_rotated_token(host, resp)):
        headers["Authorization"] = f"Bearer {rotated}"

    is_auth_fail = resp.status_code == 401
    if not is_auth_fail and resp.status_code == 400:
        try:
            body = resp.json()
            if isinstance(body, dict) and "invalid token" in (body.get("message") or "").lower():
                is_auth_fail = True
        except (json.JSONDecodeError, ValueError):
            pass

    if is_auth_fail:
        state.bearer_tokens.pop(host, None)
        state.require_client().cookies.clear()
        token = await get_bearer_token(host)
        if token:
            headers["Authorization"] = f"Bearer {token}"
            resp = await _request_once(url, method, payload, headers)
            _capture_rotated_token(host, resp)

    if resp.status_code == 429:
        ra = resp.headers.get("retry-after")
        delay = float(ra) if ra and ra.isdigit() else RETRY_BACKOFF
        await asyncio.sleep(min(delay, 5.0))
        resp = await _request_once(url, method, payload, headers)

    if resp.status_code != 200:
        raise _ProviderError(f"HTTP {resp.status_code}")

    try:
        data = resp.json()
    except json.JSONDecodeError as e:
        raise _ProviderError("non-JSON response") from e

    return data, (time.time() - start) * 1000


async def bff_request(
    path: str,
    method: str = "GET",
    payload: dict | None = None,
    preferred_host: str | None = None,
    strict_host: bool = False,
) -> dict:
    candidates = providers.ordered_candidates(preferred_host, strict_host)
    if not candidates:
        raise MovieboxError("No providers available", status_code=503)

    last_error: str | None = None
    for host in candidates:
        try:
            data, elapsed_ms = await _attempt(host, path, method, payload)
        except _ProviderError as e:
            providers.mark_failure(host, str(e))
            last_error = f"{host}: {e}"
            if strict_host and host == preferred_host:
                break
            continue
        providers.mark_success(host, elapsed_ms)
        return data

    raise MovieboxError(
        f"All {len(candidates)} providers failed. Last: {last_error}",
        status_code=502,
    )


async def get_home_operating_list(host: str | None = DEFAULT_HOST) -> list:
    h = host or DEFAULT_HOST
    now = time.time()
    cached = state.home_cache.get(h)
    if cached and now < cached[1]:
        return cached[0]
    data = await bff_request("/home", preferred_host=host)
    ops = data.get("data", {}).get("operatingList", []) or []
    if len(state.home_cache) > HOME_CACHE_MAX:
        for k in [k for k, v in state.home_cache.items() if v[1] <= now]:
            state.home_cache.pop(k, None)
    state.home_cache[h] = (ops, now + HOME_CACHE_TTL)
    return ops


async def get_player_domain(force_refresh: bool = False) -> str:
    now = time.time()
    if not force_refresh and state.domain_cache["value"] and now < state.domain_cache["expires"]:
        return state.domain_cache["value"]
    data = await bff_request("/media-player/get-domain")
    domain = (data.get("data") or "https://netfilm.world").rstrip("/")
    state.domain_cache["value"] = domain
    state.domain_cache["expires"] = now + DOMAIN_TTL
    return domain


def build_player_referer(domain: str, detail_path: str, subject_id: str, se: int, ep: int) -> str:
    return (
        f"{domain}/spa/videoPlayPage/movies/{detail_path}"
        f"?id={subject_id}&type=/movie/detail&detailSe={se}&detailEp={ep}&lang=en"
    )


async def _play_v2_attempt(subject_id: str, detail_path: str, se: int, ep: int) -> tuple[dict, str, str]:
    """Resolve real streams via encrypted `/subject/play/v2` (anonymous session)."""
    client = state.require_client()
    origin = PLAY_ORIGIN
    ref_se = se if se else ""
    ref_ep = ep if se else ""
    referer = (
        f"{origin}/movies/{detail_path or subject_id}"
        f"?id={subject_id}&type=/movie/detail&detailSe={ref_se}&detailEp={ref_ep}&lang=en"
    )
    headers = {
        "Cookie": "token=",
        "Accept": "application/json",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "x-client-info": json.dumps({"timezone": "Asia/Colombo"}, separators=(",", ":")),
        "x-source": "",
        "Referer": referer,
        "Origin": origin,
        "X-Request-Lang": "en",
    }
    entries: list[tuple[str, str]] = []
    if subject_id:
        entries.append(("subjectId", str(subject_id)))
    if detail_path:
        entries.append(("detailPath", str(detail_path)))
    entries.extend([("se", str(se)), ("ep", str(ep))])

    status, body = await fetch_play_v2(client, origin, entries, headers)
    if status != 200 or body.get("code") != 0 or not isinstance(body.get("data"), dict):
        raise MovieboxError(
            f"play/v2 HTTP {status} code={body.get('code')}",
            status_code=502,
        )
    return body["data"], referer, origin


async def _download_attempt(subject_id: str, detail_path: str, se: int, ep: int, referer: str) -> list[dict]:
    """Fetch `/subject/download` entries (often unlocks extra MP4 qualities like 360p/480p)."""
    client = state.require_client()
    params = {"se": str(se), "ep": str(ep)}
    if subject_id:
        params["subjectId"] = str(subject_id)
    if detail_path:
        params["detailPath"] = str(detail_path)
    headers = [*SITE_THIEF_HEADERS, (b"referer", referer.encode("ascii", errors="ignore"))]
    try:
        resp = await client.get(f"{API_BASE}/subject/download", params=params, headers=headers)
        if resp.status_code != 200:
            return []
        body = resp.json()
        if not isinstance(body, dict) or body.get("code") != 0:
            return []
        downloads = (body.get("data") or {}).get("downloads") or []
        return downloads if isinstance(downloads, list) else []
    except Exception:
        return []


def _normalize_download_item(item: dict) -> dict:
    res = item.get("resolution")
    if res is None:
        res = item.get("resolutions")
    return {
        "format": item.get("format") or "MP4",
        "id": str(item.get("id")) if item.get("id") is not None else "",
        "url": item.get("url") or "",
        "resolutions": str(res) if res is not None else "",
        "size": str(item.get("size") or "0"),
        "duration": item.get("duration"),
        "codecName": item.get("codecName") or item.get("codec"),
        "signCookie": item.get("signCookie") or "",
        "signHeaderKey": item.get("signHeaderKey") or "",
        "vipLocked": bool(item.get("vipLocked")),
    }


def _res_num(item: dict) -> int:
    try:
        return int(str(item.get("resolutions") or "0").split(",")[0])
    except ValueError:
        return 0


def _merge_mp4_streams(play_streams: list, download_items: list) -> list[dict]:
    merged: list[dict] = []
    seen_res: set[str] = set()
    candidates = list(play_streams or []) + [
        _normalize_download_item(d) for d in (download_items or []) if isinstance(d, dict)
    ]
    for s in candidates:
        if not is_playable_stream(s) or s.get("vipLocked"):
            continue
        res_key = str(s.get("resolutions") or "")
        if res_key and res_key in seen_res:
            continue
        if res_key:
            seen_res.add(res_key)
        merged.append(s)
    merged.sort(key=_res_num, reverse=True)
    return merged


async def _fetch_candidate(subject_id: str, detail_path: str, cse: int, cep: int) -> dict:
    data, referer, origin = await _play_v2_attempt(subject_id, detail_path, cse, cep)
    downloads = await _download_attempt(subject_id, detail_path, cse, cep, referer)

    merged = _merge_mp4_streams(data.get("streams") or [], downloads)
    hls = [h for h in (data.get("hls") or []) if not is_decoy_stream(h)]
    dash = [d for d in (data.get("dash") or []) if not is_decoy_stream(d)]

    data["streams"] = merged
    data["hls"] = hls
    data["dash"] = dash
    data["hasResource"] = bool(data.get("hasResource", False)) and bool(merged or hls or dash)
    return {
        "domain": origin,
        "referer": referer,
        "data": data,
        "se": cse,
        "ep": cep,
        "resolved_se": cse,
        "resolved_ep": cep,
    }


async def _resolve_stream_uncached(
    subject_id: str, detail_path: str, se: int, ep: int,
) -> dict:
    try:
        await get_player_domain(force_refresh=False)
    except Exception:
        pass

    candidates = [(se, ep)]
    if se == 0 and ep == 0:
        candidates.append((1, 1))
    elif se != 0 or ep != 0:
        candidates.append((0, 0))

    first_result: dict | None = None
    last_error = "unknown"

    for cse, cep in candidates:
        result = None
        for attempt in range(2):
            try:
                result = await _fetch_candidate(subject_id, detail_path, cse, cep)
                break
            except MovieboxError as e:
                last_error = e.detail
                if attempt == 0:
                    continue
            except Exception as e:
                last_error = str(e)
                if attempt == 0:
                    continue

        if result is None:
            continue
        if first_result is None:
            first_result = result
        if result["data"].get("hasResource"):
            return result

    if first_result is not None:
        first_result["resolved_se"] = se
        first_result["resolved_ep"] = ep
        return first_result

    raise MovieboxError(f"Stream resolution failed: {last_error}", status_code=502)


async def resolve_stream(subject_id: str, detail_path: str, se: int, ep: int) -> dict:
    key = (subject_id, detail_path, se, ep)
    now = time.time()

    hit = state.stream_cache.get(key)
    if hit and now < hit[1]:
        return hit[0]

    if len(state.stream_cache) > 64:
        stale = [k for k, v in state.stream_cache.items() if v[1] <= now]
        for k in stale:
            state.stream_cache.pop(k, None)

    result = await _resolve_stream_uncached(subject_id, detail_path, se, ep)
    state.stream_cache[key] = (result, now + STREAM_CACHE_TTL)
    return result


async def _fetch_captions_anonymous(
    subject_id: str, detail_path: str, stream_id: str, stream_format: str, referer: str,
) -> list:
    client = state.require_client()
    headers = {
        "Cookie": "token=",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
        "Referer": referer,
        "Accept": "application/json",
        "x-client-info": json.dumps({"timezone": "Asia/Colombo"}, separators=(",", ":")),
        "x-source": "",
    }
    params = {
        "format": stream_format,
        "id": stream_id,
        "subjectId": str(subject_id),
        "detailPath": detail_path or "",
    }
    resp = await client.get(f"{API_BASE}/subject/caption", params=params, headers=headers)
    if resp.status_code != 200:
        return []
    body = resp.json()
    inner = body.get("data", {}) if isinstance(body, dict) else {}
    caps = inner.get("captions", []) if isinstance(inner, dict) else inner
    return caps if isinstance(caps, list) else []


async def resolve_captions(subject_id: str, detail_path: str, se: int, ep: int) -> list:
    stream = await resolve_stream(subject_id, detail_path, se, ep)
    data = stream["data"]
    streams = data.get("streams") or []
    dash = data.get("dash") or []

    stream_id = None
    stream_format = "MP4"
    best_mp4 = pick_mp4_stream(streams, "best")
    if best_mp4:
        stream_id = best_mp4.get("id")
        stream_format = best_mp4.get("format") or "MP4"
    elif dash:
        stream_id = dash[0].get("id")
        stream_format = dash[0].get("format", "DASH")

    if not stream_id:
        return []
    stream_id = str(stream_id)

    try:
        caps = await _fetch_captions_anonymous(
            subject_id, detail_path or "", stream_id, stream_format, stream.get("referer") or f"{PLAY_ORIGIN}/",
        )
        if caps:
            return caps
    except Exception:
        pass

    cap_path = (
        f"/subject/caption?format={stream_format}&id={stream_id}"
        f"&subjectId={subject_id}&detailPath={detail_path or ''}"
    )
    cap_data = await bff_request(cap_path)
    inner = cap_data.get("data", {}) or {}
    return inner.get("captions", []) if isinstance(inner, dict) else inner