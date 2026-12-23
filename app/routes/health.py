"""Health check endpoints."""

import logging
from typing import Any, Dict

from fastapi import APIRouter, Response

from core.config import get_config
from core.database import get_pool

router = APIRouter()
logger = logging.getLogger(__name__)

PING_STEP_SECONDS = 1.5


@router.get("/")
async def health_check(response: Response) -> dict[str, Any]:
    """Report service health, answering 503 when the configured database is unreachable."""
    status, database = "healthy", "not_configured"
    if get_config().database_url:
        try:
            async with get_pool().acquire(timeout=PING_STEP_SECONDS) as conn:
                await conn.fetchval("SELECT 1", timeout=PING_STEP_SECONDS)
            database = "healthy"
        except Exception:
            logger.warning("Health check: database ping failed", exc_info=True)
            response.status_code = 503
            status = database = "unhealthy"
    return {
        "status": status,
        "service": "kb-service",
        "version": "0.1.0",
        "database": database,
    }


@router.get("/detailed")
async def detailed_health_check() -> Dict[str, Any]:
    """Detailed health check including system components."""
    from ..main import gateway

    config = get_config()
    components: Dict[str, Any] = {}
    overall_status = "healthy"

    # LLM Gateway
    try:
        if gateway is None:
            components["llm_gateway"] = {"status": "unhealthy", "error": "Not initialized"}
            overall_status = "unhealthy"
        else:
            providers = gateway.get_available_providers()
            components["llm_gateway"] = {
                "status": "healthy" if providers else "degraded",
                "providers": providers,
            }
            if not providers:
                overall_status = "degraded"
    except Exception as e:
        components["llm_gateway"] = {"status": "unhealthy", "error": str(e)}
        overall_status = "unhealthy"

    # PostgreSQL
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        components["database"] = {"status": "healthy"}
    except Exception as e:
        components["database"] = {"status": "unhealthy", "error": str(e)}
        if overall_status == "healthy":
            overall_status = "degraded"

    # KB (quick chunk count)
    try:
        pool = get_pool()
        async with pool.acquire() as conn:
            count = await conn.fetchval("SELECT COUNT(*) FROM kb_chunks")
        components["kb"] = {"status": "healthy", "chunks": count}
    except Exception as e:
        components["kb"] = {"status": "unhealthy", "error": str(e)}
        if overall_status == "healthy":
            overall_status = "degraded"

    return {
        "status": overall_status,
        "service": "kb-service",
        "version": "0.1.0",
        "components": components,
    }
