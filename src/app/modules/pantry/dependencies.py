"""Inyección de dependencias para el módulo pantry."""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings_dependency
from app.core.database import get_db_session
from app.core.rate_limit import RateLimiter, RateLimitPolicy
from app.modules.pantry.service import PantryService
from app.modules.users.dependencies import client_ip, get_rate_limiter
from app.shared.adapters.vision import build_vision_analyzer
from app.shared.ports import VisionAnalyzer


async def get_pantry_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> PantryService:
    """Provee la instancia de PantryService inyectando la sesión de BD activa."""
    return PantryService(session)


async def get_vision_analyzer(
    settings: Annotated[Settings, Depends(settings_dependency)],
) -> VisionAnalyzer:
    """Provee el adaptador activo del puerto VisionAnalyzer según VISION_BACKEND."""
    return build_vision_analyzer(settings)


async def enforce_vision_rate_limit(
    request: Request,
    settings: Annotated[Settings, Depends(settings_dependency)],
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> None:
    """Rate limit por IP para el endpoint de análisis de imagen con IA."""
    policy = RateLimitPolicy(
        name="vision_ip",
        max_attempts=settings.vision_rate_limit_max_attempts,
        window_seconds=settings.vision_rate_limit_window_seconds,
    )
    await limiter.check(client_ip(request), policy)


PantryServiceDep = Annotated[PantryService, Depends(get_pantry_service)]
VisionAnalyzerDep = Annotated[VisionAnalyzer, Depends(get_vision_analyzer)]
