"""Routes du domaine `health`. Le router ne fait que déléguer au service."""

from fastapi import APIRouter

from api.health.schemas import HealthResponse
from api.health.service import get_health

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return get_health()
