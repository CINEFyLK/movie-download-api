import time
from fastapi import APIRouter
from .. import state, providers
from ..config import API_VERSION, DEFAULT_HOST, KNOWN_HOSTS

router = APIRouter()


@router.get("/health")
async def health():
    now = time.time()
    providers_health = {
        h: {
            "alive": st["alive"],
            "latency_ms": int(st["avg_latency_ms"]),
            "fails": st["consecutive_failures"],
            "circuit_open": st["circuit_open_until"] > now,
        }
        for h, st in providers.provider_state.items()
    }
    pool = state.client._transport._pool if state.client is not None else None
    return {
        "status": "ok",
        "version": API_VERSION,
        "default_host": DEFAULT_HOST,
        "known_hosts": KNOWN_HOSTS,
        "providers": providers_health,
        "tokens_cached": len(state.bearer_tokens),
        "domain_cached": state.domain_cache["value"],
        "domain_expires_in": max(0, int(state.domain_cache["expires"] - now)),
        "stream_cache_size": len(state.stream_cache),
        "home_cache_size": len(state.home_cache),
        "client_pool_connections": len(pool.connections) if pool is not None else None,
    }
