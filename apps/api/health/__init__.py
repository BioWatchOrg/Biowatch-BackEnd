"""Domaine `health` : sonde de vie du process API (Nginx, systemd, supervision)."""

from api.health.router import router

__all__ = ["router"]
