"""Middleware de contexte de requête : `request_id`, log d'accès JSON, filet 500.

Pour chaque requête HTTP :

1. un `request_id` est généré et posé dans `clients.request_id_var` : chaque log
   émis pendant la requête le porte (filtre de `clients.logs`), sans le passer à
   la main ;
2. la réponse porte l'en-tête `X-Request-ID` (le frontend peut le citer dans un
   rapport de bug, on retrouve alors les logs de la requête) ;
3. une ligne `api.request` est loggée à la fin (méthode, chemin, statut,
   `duration_ms`) ; c'est le log d'accès de l'API (celui d'uvicorn est coupé) ;
4. une exception non gérée est loggée en ERROR avec sa trace puis rendue en 500
   au format commun (`api.errors`).

Le 500 est produit ICI et non par un handler `Exception` de FastAPI : Starlette
exécute ce handler dans `ServerErrorMiddleware`, à l'extérieur de ce middleware,
donc après la remise à zéro du `request_id` : ni le log ni la réponse ne
l'auraient porté.

Middleware ASGI pur (pas `BaseHTTPMiddleware`) : la `ContextVar` est posée dans
la même tâche que l'endpoint, sans copie de contexte intermédiaire.
"""

import logging
import time
import uuid
from http import HTTPStatus

from clients import request_id_var
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.errors import INTERNAL_ERROR_MESSAGE, error_response

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex
        token = request_id_var.set(request_id)
        started = time.monotonic()
        status = HTTPStatus.INTERNAL_SERVER_ERROR.value
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            logger.exception(
                "unhandled error",
                extra={
                    "event": "api.unhandled_error",
                    "context": {"method": scope["method"], "path": scope["path"]},
                },
            )
            if response_started:
                # Les en-têtes sont partis : impossible d'envoyer un 500 propre,
                # le serveur coupe la connexion.
                raise
            response = error_response(
                HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", INTERNAL_ERROR_MESSAGE
            )
            await response(scope, receive, send_with_request_id)
        finally:
            logger.info(
                "request handled",
                extra={
                    "event": "api.request",
                    "context": {
                        "method": scope["method"],
                        "path": scope["path"],
                        "status": status,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    },
                },
            )
            request_id_var.reset(token)
