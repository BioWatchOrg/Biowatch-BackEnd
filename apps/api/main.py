"""Application FastAPI de BioWatch et point d'entrée du serveur.

Usage :
    uv run biowatch-api                 # env dev, 127.0.0.1:8000
    uv run biowatch-api --env prod      # sur le VPS (exige .env.prod)
    uv run python -m api                # équivalent

L'API n'expose que des résultats déjà calculés par les jobs (voir CLAUDE.md,
"Rôle de l'API"). Organisation par domaine, un sous-package par domaine :

    api/<domaine>/router.py    routes FastAPI, sans logique : délèguent au service
    api/<domaine>/service.py   logique du domaine ; lit la base via `clients`
    api/<domaine>/schemas.py   modèles Pydantic des requêtes / réponses

Un domaine métier s'ajoute dans `_v1_router()` (préfixe `/v1`). `/health` est
hors version : c'est une sonde d'infrastructure, pas un contrat avec le frontend.
"""

import logging
import os
from argparse import ArgumentParser
from typing import NoReturn

import uvicorn
from clients import InvalidLogLevelError, setup_logging
from core import (
    ENV_VAR,
    ENVS,
    EnvFileNotFoundError,
    UnknownEnvError,
    load_env_file,
    normalize_env,
    resolve_env,
)
from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api import health
from api.errors import ErrorResponse, register_error_handlers
from api.middleware import REQUEST_ID_HEADER, RequestContextMiddleware
from api.settings import ApiConfigError, ApiSettings, load_settings

logger = logging.getLogger(__name__)

SERVICE_NAME = "biowatch-api"
API_V1_PREFIX = "/v1"


def _v1_router() -> APIRouter:
    """Routes métier versionnées. Brancher ici les routers des domaines (`zones`, ...)."""
    return APIRouter(
        prefix=API_V1_PREFIX,
        responses={
            400: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
        },
    )


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    """Construit l'app. Sans effet de bord : ni lecture de `.env`, ni accès DB."""
    settings = settings or ApiSettings()
    app = FastAPI(title="BioWatch API", version="0.1.0")
    register_error_handlers(app)

    app.include_router(health.router)
    app.include_router(_v1_router())

    # Le dernier ajouté est le plus externe : CORS enveloppe le contexte de
    # requête, donc même un 500 produit par le middleware porte les en-têtes
    # CORS et reste lisible par le frontend.
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=[REQUEST_ID_HEADER],
    )
    return app


class _DropColorMessage(logging.Filter):
    """Retire `color_message` (doublon du message avec codes ANSI) des logs d'uvicorn.

    uvicorn le passe en `extra` ; le formatter JSON le rangerait dans `context`,
    illisible dans Logdy. Le message en clair reste dans `message`.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.__dict__.pop("color_message", None)
        return True


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(prog="biowatch-api", description="Serveur de l'API BioWatch.")
    parser.add_argument(
        "--env",
        type=normalize_env,
        choices=ENVS,
        default=None,
        help="Environnement cible. Défaut : BIOWATCH_ENV, sinon 'dev'.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Active les logs DEBUG (dev). En prod, laisser le défaut (LOG_LEVEL / INFO).",
    )
    return parser


def _exit_on_config_error(env: str | None, error: Exception) -> NoReturn:
    """Erreur de config attendue : un event JSON en WARNING, puis sortie 1 sans traceback."""
    logger.warning(
        "configuration error",
        extra={"event": "api.config_error", "context": {"env": env, "error": str(error)}},
    )
    raise SystemExit(f"{SERVICE_NAME}: {error}") from error


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        env = resolve_env(args.env)
        # Même ordre que `biowatch-jobs` : le dotenv avant `setup_logging` (qui lit
        # LOG_LEVEL) et avant la config de l'API. En prod, pas de `.env.prod` ⇒ refus.
        load_env_file(env)
        setup_logging(service=SERVICE_NAME, level="DEBUG" if args.debug else None)
        settings = load_settings()
    except (UnknownEnvError, EnvFileNotFoundError, InvalidLogLevelError, ApiConfigError) as e:
        setup_logging(service=SERVICE_NAME, level="WARNING")
        _exit_on_config_error(args.env or os.environ.get(ENV_VAR), e)

    logging.getLogger("uvicorn.error").addFilter(_DropColorMessage())
    logger.info(
        "api start",
        extra={
            "event": "api.start",
            "context": {
                "env": env,
                "host": settings.host,
                "port": settings.port,
                "cors_origins": list(settings.cors_origins),
            },
        },
    )
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        # Logging déjà configuré par `setup_logging` : uvicorn ne pose pas ses
        # propres handlers texte, ses logs passent en JSON par le logger racine.
        log_config=None,
        # Le log d'accès est `api.request` (middleware), avec le request_id.
        access_log=False,
        server_header=False,
    )
