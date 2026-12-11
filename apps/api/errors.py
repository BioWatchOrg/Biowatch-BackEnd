"""Erreurs de l'API : un seul format de corps JSON, quel que soit le statut.

    {"error": {"status": 404, "code": "not_found", "message": "...",
               "request_id": "...", "details": []}}

- 400 `invalid_parameters` : paramètres de requête invalides (validation
  FastAPI/Pydantic, renvoyée en 400 et non en 422) ou `BadRequestError` levée
  par un service.
- 404 `not_found` : route inconnue, ou `NotFoundError` levée par un service
  (zone inconnue...).
- 500 `internal_error` : exception non gérée. Le message ne dit rien de la
  cause (elle est dans les logs, retrouvable par `request_id`) ; le
  `RequestContextMiddleware` produit cette réponse, voir `api.middleware`.

Les services lèvent `NotFoundError` / `BadRequestError` ; les routers ne
construisent jamais de réponse d'erreur à la main.
"""

from http import HTTPStatus
from collections.abc import Mapping
from typing import Any

from clients import request_id_var
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

INTERNAL_ERROR_MESSAGE = "Erreur interne du serveur."


class ErrorDetail(BaseModel):
    """Un paramètre invalide : où (`loc`) et pourquoi."""

    loc: list[str | int]
    message: str
    type: str


class ErrorInfo(BaseModel):
    status: int
    code: str
    message: str
    request_id: str | None = None
    details: list[ErrorDetail] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    """Corps de toutes les réponses d'erreur de l'API (à citer dans `responses=` des routes)."""

    error: ErrorInfo


class ApiError(Exception):
    """Erreur métier attendue, levée par un service et rendue telle quelle au client."""

    status: int = HTTPStatus.BAD_REQUEST
    code: str = "bad_request"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BadRequestError(ApiError):
    status = HTTPStatus.BAD_REQUEST
    code = "invalid_parameters"


class NotFoundError(ApiError):
    status = HTTPStatus.NOT_FOUND
    code = "not_found"


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:  # statut hors de la liste standard
        return "Error"


def _code_for(status: int) -> str:
    """404 → `not_found`, 405 → `method_not_allowed`..., à partir de la phrase HTTP."""
    if status == HTTPStatus.BAD_REQUEST:
        return BadRequestError.code
    return _phrase(status).lower().replace(" ", "_").replace("-", "_")


def error_response(
    status: int,
    code: str,
    message: str,
    details: list[ErrorDetail] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """Réponse JSON au format commun ; `request_id` vient de la requête en cours."""
    body = ErrorResponse(
        error=ErrorInfo(
            status=status,
            code=code,
            message=message,
            request_id=request_id_var.get(),
            details=details or [],
        )
    )
    return JSONResponse(status_code=status, content=body.model_dump(), headers=headers)


async def _api_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ApiError)
    return error_response(int(exc.status), exc.code, exc.message)


async def _validation_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    # Seulement loc / msg / type : `input` et `ctx` peuvent contenir des objets
    # non sérialisables, ou renvoyer au client des données qu'il n'a pas à voir.
    details = [
        ErrorDetail(loc=list(err.get("loc", ())), message=err.get("msg", ""), type=err["type"])
        for err in exc.errors()
    ]
    return error_response(
        HTTPStatus.BAD_REQUEST, BadRequestError.code, "Paramètres de requête invalides.", details
    )


async def _http_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    message: Any = exc.detail
    if not isinstance(message, str) or not message:
        message = _phrase(exc.status_code)
    return error_response(exc.status_code, _code_for(exc.status_code), message, headers=exc.headers)


def register_error_handlers(app: FastAPI) -> None:
    """Branche les handlers 400 / 404 / 4xx sur l'app (le 500 est dans le middleware)."""
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
