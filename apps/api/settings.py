"""Configuration de l'API, lue dans les variables d'environnement.

Aucune valeur n'est codée en dur : les origines CORS et l'adresse d'écoute
viennent de `.env.<env>` (chargé par l'entrypoint via `core.load_env_file`) ou
de l'environnement du process (systemd sur le VPS).

- `API_CORS_ORIGINS` : origines du frontend autorisées, séparées par des
  virgules (ex. `http://localhost:5173,https://biowatch.example`). Vide ⇒
  aucune origine autorisée : le navigateur bloque les appels cross-origin.
- `API_HOST` : adresse d'écoute. Défaut `127.0.0.1` : l'API n'est jamais
  exposée directement, Nginx (ou un tunnel SSH en dev) la sert.
- `API_PORT` : port d'écoute. Défaut `8000`.
"""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

CORS_ORIGINS_VAR = "API_CORS_ORIGINS"
HOST_VAR = "API_HOST"
PORT_VAR = "API_PORT"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


class ApiConfigError(ValueError):
    """Variable de configuration de l'API invalide (erreur de config, pas un bug)."""


@dataclass(frozen=True)
class ApiSettings:
    cors_origins: tuple[str, ...] = ()
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT


def parse_cors_origins(raw: str | None) -> tuple[str, ...]:
    """`"http://a:5173, https://b.fr"` → `("http://a:5173", "https://b.fr")`.

    Chaque origine doit être `http(s)://hôte[:port]`, sans chemin : le
    navigateur envoie l'en-tête `Origin` sous cette forme, une URL avec chemin
    ou un `/` final ne correspondrait jamais. `*` est refusé : les origines
    autorisées sont une liste explicite.
    """
    origins: list[str] = []
    for item in (raw or "").split(","):
        origin = item.strip()
        if not origin:
            continue
        parts = urlsplit(origin)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path:
            raise ApiConfigError(
                f"{CORS_ORIGINS_VAR} : origine invalide {origin!r} "
                "(attendu : http(s)://hôte[:port], sans chemin ni '/' final)."
            )
        origins.append(origin)
    return tuple(dict.fromkeys(origins))


def _parse_port(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise ApiConfigError(f"{PORT_VAR} invalide : {raw!r} (attendu : entier 1-65535).")
    return port


def load_settings() -> ApiSettings:
    """Lit la configuration dans `os.environ`. À appeler après `load_env_file`."""
    return ApiSettings(
        cors_origins=parse_cors_origins(os.environ.get(CORS_ORIGINS_VAR)),
        host=(os.environ.get(HOST_VAR) or "").strip() or DEFAULT_HOST,
        port=_parse_port(os.environ.get(PORT_VAR)),
    )
