# MovieBox API (Backend)

A structured Python package and REST API for [moviebox.ph](https://moviebox.ph), designed to be dropped into your own project.

It talks directly to the upstream JSON API (`h5-api.aoneroom.com/wefeed-h5api-bff`) — no HTML scraping, no headless browser. It handles guest token harvesting, mirror failover with circuit breakers, encrypted `play/v2` session negotiation/decryption plus `/subject/download` merging (to return real full-length MP4s instead of the 23-second "service update" decoy that plain `/subject/play` returns to anonymous callers), Range-aware MP4 downloads/proxying, and subtitle conversion (SRT → VTT).

Originally based on [faisaljs/Moviebox-API](https://github.com/faisaljs/Moviebox-API) (MIT License).

## Project structure

```
.
├── main.py                  Thin entry point to run the FastAPI server (uvicorn)
├── moviebox/                Self-contained package — copy this folder into your project
│   ├── __init__.py          Exports MovieboxClient, MovieboxError, start_client, close_client
│   ├── client.py            High-level async client (search, detail, streams, download MP4)
│   ├── exceptions.py        MovieboxError (plain Python exception, no FastAPI dependency)
│   ├── app.py               FastAPI app, lifespan, middleware, MovieboxError -> HTTP handler
│   ├── config.py            Environment settings, headers, constants
│   ├── env_loader.py        .env loading
│   ├── state.py             Shared HTTP client, token cache, stream/home caches
│   ├── providers.py         Provider health tracking, circuit breaker, background probing
│   ├── upstream.py          Token harvest, failover requests, stream/caption resolution
│   ├── play_crypto.py       ECDH/HKDF session, HMAC signing & AES-GCM decryption for play/v2
│   ├── helpers.py           Item/stream normalizers, decoy filter, CDN headers, srt_to_vtt
│   └── routes/              HTTP endpoints (APIRouter handlers only)
│       ├── __init__.py
│       ├── home.py
│       ├── catalog.py
│       ├── search.py
│       ├── stream.py
│       ├── providers.py
│       └── health.py        /health
├── requirements.txt
├── .env.example
├── .gitignore
└── LICENSE
```

The core modules (`client`, `upstream`, `play_crypto`, `providers`, `state`, `helpers`) never import FastAPI and raise `MovieboxError` on failures. FastAPI is only used in `app.py` and `routes/`.

## 1. Use as a Python library (no web server needed)

Ideal for a downloader script, CLI, or desktop app. Requires only `httpx`, `python-dotenv`, and `pycryptodome` (plus `h2` if you want HTTP/2) from `requirements.txt` — `fastapi`/`uvicorn` are only needed if you also run the server.

Copy the `moviebox/` folder into your project, then:

```python
import asyncio
from moviebox import MovieboxClient, MovieboxError

async def main():
    async with MovieboxClient() as mb:
        # 1. Search titles
        results = await mb.search("The Matrix")
        for item in results["items"]:
            print(item["name"], item["slug"], item["subject_id"])

        if not results["items"]:
            return
        movie = results["items"][0]
        sid, slug = movie["subject_id"], movie["slug"]

        # 2. List available resolutions / stream URLs (use se=0, ep=0 for movies; auto-fallback built in)
        info = await mb.streams(sid, slug, se=0, ep=0)
        for s in info["sources"]:
            print(s["resolution"], s["url"])

        # 3. Direct download with upstream headers handled (writes .mp4.part then renames)
        path = await mb.download(
            sid, slug, "downloads/matrix.mp4",
            se=0, ep=0, res="best",
            on_progress=lambda done, total: print(f"\r{done:,} / {total or '?'} bytes", end=""),
        )
        print("\nSaved to:", path)

        # 4. Subtitles
        caps = await mb.captions(sid, slug, se=0, ep=0)
        print("Subtitles:", [c.get("lan") for c in caps])

asyncio.run(main())
```

`MovieboxClient` methods:

| Method | Returns | Purpose |
| --- | --- | --- |
| `search(query, page=1)` | `dict` | Normalized search results (`items[]` with `name`, `slug`, `subject_id`, `poster_url`) |
| `suggestions(query, enrich=False)` | `list[dict]` | Typeahead suggestions |
| `detail(slug)` | `dict` | Raw detail payload (seasons, episodes, cast, artwork, etc.) |
| `home()` | `list` | Home feed operating list |
| `streams(subject_id, detail_path, se=1, ep=1)` | `dict` | Normalized sources (`sources[]`, `hls`, `dash`, `has_resource`) |
| `best_source(subject_id, detail_path, se=1, ep=1, res="best")` | `dict` | Single best MP4 stream entry |
| `download(subject_id, detail_path, output_path, ...)` | `Path` | Streams MP4 to disk (atomic `.part` rename, progress callback) |
| `captions(subject_id, detail_path, se=1, ep=1)` | `list` | Caption entries |
| `bff_request(path, method="GET", payload=None)` | `dict` | Raw upstream API call with failover |

All methods raise `MovieboxError` (with `.detail` and `.status_code`) on upstream failures — never `fastapi.HTTPException`.

## 2. Run as a standalone REST server

Requires Python 3.10+.

```bash
pip install -r requirements.txt
python main.py            # on Windows, if python isn't on PATH: py main.py
```

Binds to `http://127.0.0.1:8000` by default:

- `http://127.0.0.1:8000/docs` — Swagger UI
- `http://127.0.0.1:8000/health` — liveness, cache stats, provider health

Configuration via environment or `.env` (see `.env.example`): `PORT`, `MOVIEBOX_BIND_HOST`, `REQUEST_TIMEOUT`, `CORS_ORIGINS`, `MOVIEBOX_HOST`, `MOVIEBOX_HOSTS`, etc.

## 3. Mount into an existing FastAPI app

```python
from fastapi import FastAPI
from moviebox.app import lifespan
from moviebox.routes import router

app = FastAPI(lifespan=lifespan)
app.include_router(router, prefix="/moviebox")  # prefix optional
```

Using `lifespan` ensures the shared `httpx.AsyncClient` and provider probe loop are started and cleanly shut down with your server. (If you manage `state.client` yourself and run without lifespan, remember `MovieboxClient` methods auto-initialize `state.client` on demand.)

## REST endpoints

### Home & catalog

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/home` | Featured sections and banners |
| `GET` | `/home/all` | Flattened, deduplicated home feed |
| `GET` | `/sections` | List every home section |
| `GET` | `/browse/{section}` | Browse items matching a home section title |
| `GET` | `/movies` | Movie catalog (filter with home fallback) |
| `GET` | `/tv-series` | TV series catalog |
| `GET` | `/animation` | Anime/animation catalog |

### Search & metadata

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/search?q=...` | Full-text search (`?page=1`) |
| `GET` | `/search/suggest?q=...` | Typeahead suggestions (`?enrich=true` includes slugs) |
| `GET` | `/detail/{slug}` | Full metadata: episodes, seasons, cast, artwork, trailer |

### Streams, downloading & subtitles

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/stream/{subject_id}` | Direct MP4 URLs (plus HLS/DASH manifests) |
| `GET` | `/api/stream/{subject_id}/proxy` | Range-aware MP4 passthrough (handles upstream Referer headers) |
| `GET` | `/api/stream/{subject_id}/captions` | Subtitle/caption list |
| `GET` | `/api/stream/{subject_id}/subtitles/{lang}` | Subtitle converted to VTT inline |

Query params for `/api/stream/*`: `detail_path` (from `/search` or `/detail/{slug}`), `se` (season, default `1`, use `0` for movies — auto-fallback built in), `ep` (episode, default `1`). `/proxy` also accepts `res` (`best`, `1080p`, `720p`, etc.).

**Direct CDN downloads:** the returned MP4 URLs (`*.hakunaymatata.com`) are full-length, seekable files (HTTP `Range` supported for resume). They reject browser User-Agents and `moviebox.ph` Referers with HTTP 429/403 — requests must use:

```
User-Agent: okhttp/4.12.0
Referer: https://sportslive.wine
```

`MovieboxClient.download()` and the `/proxy` endpoint send these headers (and any per-stream sign headers) automatically. If you pass `sources[].url` to an external downloader such as `curl` or `aria2c`, pass those two headers along, e.g.:

```bash
curl -L -A "okhttp/4.12.0" -H "Referer: https://sportslive.wine" -o movie.mp4 "<url>"
```

### Providers & health

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness, cache sizes, provider status |
| `GET` | `/providers` | Detailed provider health and circuit breaker state |
| `POST` | `/providers/probe` | Force-probe all mirrors now |
| `POST` | `/providers/reset` | Reset circuit breakers |
| `GET` | `/api/hosts` | Legacy host status summary |

## Notes

- **Stateless:** tokens, player domain, and home/stream lists are cached in memory only (with TTLs) and reset when the client/server shuts down. There is no database.
- **Security:** the REST server has no built-in authentication. Keep `MOVIEBOX_BIND_HOST=127.0.0.1` unless you put it behind an authenticated reverse proxy.
- **Legal / ToS:** this calls a third-party private API unaffiliated with this project. You are responsible for how you use it.

## License

MIT — see [LICENSE](LICENSE). Original project by Faisal ([@faisaljs](https://github.com/faisaljs)).
