"""Logique du domaine `health`.

Volontairement sans accès DB : la sonde dit que le process répond, pas que la
base est joignable. Une base indisponible ne doit pas faire redémarrer l'API en
boucle (systemd, supervision) ; l'état de la base relève d'une autre sonde.
"""

from api.health.schemas import HealthResponse


def get_health() -> HealthResponse:
    return HealthResponse(status="ok")
