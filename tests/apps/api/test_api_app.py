"""App FastAPI : /health, format d'erreur commun, request_id, logs JSON, CORS."""

import json

import pytest
from api.errors import BadRequestError, NotFoundError, _code_for
from api.main import create_app
from api.settings import ApiSettings
from clients import request_id_var, setup_logging
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

FRONT = "http://localhost:5173"


def _app_with_test_routes() -> FastAPI:
    """L'app réelle + des routes de test qui déclenchent chaque type d'erreur."""
    app = create_app(ApiSettings(cors_origins=(FRONT,)))
    router = APIRouter(prefix="/v1/_test")

    @router.get("/zones/{zone_id}")
    def zone(zone_id: str, limit: int = 10) -> dict:
        if zone_id == "unknown":
            raise NotFoundError(f"zone {zone_id} inconnue")
        if zone_id == "bad":
            raise BadRequestError("bbox hors de l'AOI")
        return {"zone_id": zone_id, "limit": limit, "request_id": request_id_var.get()}

    @router.get("/conflict")
    def conflict() -> dict:
        raise HTTPException(status_code=409, detail={"reason": "objet, pas texte"})

    @router.get("/boom")
    def boom() -> dict:
        raise RuntimeError("secret interne : mot de passe=xyz")

    app.include_router(router)
    return app


@pytest.fixture
def client() -> TestClient:
    # raise_server_exceptions=False : on veut voir la réponse 500, pas l'exception.
    return TestClient(_app_with_test_routes(), raise_server_exceptions=False)


def _events(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def _assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"status", "code", "message", "request_id", "details"}
    assert error["status"] == status
    assert error["code"] == code
    assert error["request_id"] == response.headers["X-Request-ID"]
    return error


def test_health_returns_ok(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_does_not_touch_the_database(monkeypatch):
    import clients.db.session as session

    def no_db(*args, **kwargs):
        raise AssertionError("/health ne doit pas accéder à la base")

    monkeypatch.setattr(session, "get_engine", no_db)
    monkeypatch.setattr(session, "session_scope", no_db)

    assert TestClient(create_app()).get("/health").status_code == 200


def test_each_request_gets_its_own_request_id(client):
    first = client.get("/health").headers["X-Request-ID"]
    second = client.get("/health").headers["X-Request-ID"]

    assert first and second and first != second


def test_request_id_is_visible_to_the_endpoint_and_reset_after(client):
    response = client.get("/v1/_test/zones/abc")

    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    assert request_id_var.get() is None


def test_unknown_route_is_a_structured_404(client):
    error = _assert_error(client.get("/v1/nope"), 404, "not_found")

    assert error["details"] == []


def test_not_found_error_from_a_service_is_a_structured_404(client):
    error = _assert_error(client.get("/v1/_test/zones/unknown"), 404, "not_found")

    assert error["message"] == "zone unknown inconnue"


def test_bad_request_error_from_a_service_is_a_structured_400(client):
    error = _assert_error(client.get("/v1/_test/zones/bad"), 400, "invalid_parameters")

    assert error["message"] == "bbox hors de l'AOI"


def test_invalid_query_parameter_is_a_400_not_a_422(client):
    error = _assert_error(
        client.get("/v1/_test/zones/abc", params={"limit": "dix"}), 400, "invalid_parameters"
    )

    assert error["details"] == [
        {
            "loc": ["query", "limit"],
            "message": error["details"][0]["message"],
            "type": "int_parsing",
        }
    ]


def test_wrong_method_keeps_the_common_format(client):
    _assert_error(client.post("/health"), 405, "method_not_allowed")


def test_http_exception_without_text_detail_uses_the_status_phrase(client):
    error = _assert_error(client.get("/v1/_test/conflict"), 409, "conflict")

    assert error["message"] == "Conflict"


def test_lifespan_events_pass_through_the_middleware():
    with TestClient(create_app()) as client:  # le context manager déclenche le lifespan
        assert client.get("/health").status_code == 200


def test_unhandled_error_is_a_structured_500_without_internals(client):
    error = _assert_error(client.get("/v1/_test/boom"), 500, "internal_error")

    assert "secret" not in json.dumps(error)


def test_unhandled_error_is_logged_with_its_request_id(client, capsys):
    setup_logging(service="biowatch-api", level="INFO")

    response = client.get("/v1/_test/boom")

    events = _events(capsys.readouterr().out)
    error = next(e for e in events if e["event"] == "api.unhandled_error")
    assert error["level"] == "ERROR"
    assert error["context"]["request_id"] == response.headers["X-Request-ID"]
    assert "RuntimeError" in error["error"]
    access = next(e for e in events if e["event"] == "api.request")
    assert access["context"]["status"] == 500


def test_each_request_is_logged_as_json_with_request_id_and_duration(client, capsys):
    setup_logging(service="biowatch-api", level="INFO")

    response = client.get("/health")

    [access] = [e for e in _events(capsys.readouterr().out) if e["event"] == "api.request"]
    assert access["service"] == "biowatch-api"
    assert access["context"]["request_id"] == response.headers["X-Request-ID"]
    assert access["context"]["method"] == "GET"
    assert access["context"]["path"] == "/health"
    assert access["context"]["status"] == 200
    assert isinstance(access["context"]["duration_ms"], int)


def test_error_after_response_start_is_reraised(capsys):
    """Les en-têtes sont partis : pas de second envoi, l'exception remonte au serveur."""
    from api.middleware import RequestContextMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("coupure en plein streaming")

    setup_logging(service="biowatch-api", level="INFO")
    client = TestClient(RequestContextMiddleware(app))

    with pytest.raises(RuntimeError, match="streaming"):
        client.get("/stream")
    access = next(e for e in _events(capsys.readouterr().out) if e["event"] == "api.request")
    assert access["context"]["status"] == 200


def test_cors_allows_the_configured_origin(client):
    response = client.options(
        "/health",
        headers={"Origin": FRONT, "Access-Control-Request-Method": "GET"},
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == FRONT


def test_cors_rejects_an_unknown_origin(client):
    response = client.options(
        "/health",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )

    assert "access-control-allow-origin" not in response.headers


def test_cors_exposes_the_request_id_even_on_a_500(client):
    response = client.get("/v1/_test/boom", headers={"Origin": FRONT})

    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == FRONT
    assert "x-request-id" in response.headers["access-control-expose-headers"].lower()


def test_no_origin_is_allowed_by_default():
    response = TestClient(create_app()).get("/health", headers={"Origin": FRONT})

    assert "access-control-allow-origin" not in response.headers


@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "invalid_parameters"), (404, "not_found"), (405, "method_not_allowed"), (599, "error")],
)
def test_error_code_is_derived_from_the_status(status, code):
    assert _code_for(status) == code
