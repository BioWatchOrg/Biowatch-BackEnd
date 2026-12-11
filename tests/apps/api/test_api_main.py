"""Point d'entrée `biowatch-api` : chargement de l'env, logging, lancement d'uvicorn."""

import json
import logging
import runpy

import pytest
from api import main as api_main
from core import ENV_VAR
from fastapi import FastAPI


@pytest.fixture
def uvicorn_calls(monkeypatch) -> list[dict]:
    """Remplace `uvicorn.run` : on vérifie ce qui serait lancé, sans ouvrir de port."""
    calls: list[dict] = []
    monkeypatch.setattr(
        api_main.uvicorn, "run", lambda app, **kwargs: calls.append({"app": app, **kwargs})
    )
    return calls


def _events(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def _clear_api_env(monkeypatch) -> None:
    for var in (ENV_VAR, "API_CORS_ORIGINS", "API_HOST", "API_PORT", "LOG_LEVEL"):
        monkeypatch.delenv(var, raising=False)


def test_starts_uvicorn_on_localhost_with_json_logging(
    monkeypatch, project_root, capsys, uvicorn_calls
):
    _clear_api_env(monkeypatch)

    api_main.main([])

    [call] = uvicorn_calls
    assert isinstance(call["app"], FastAPI)
    assert (call["host"], call["port"]) == ("127.0.0.1", 8000)
    # uvicorn ne reconfigure pas le logging et ne double pas le log d'accès.
    assert call["log_config"] is None
    assert call["access_log"] is False
    [start] = [e for e in _events(capsys.readouterr().out) if e["event"] == "api.start"]
    assert start["service"] == "biowatch-api"
    assert start["context"]["env"] == "dev"


def test_uvicorn_logs_drop_their_ansi_color_message(monkeypatch, project_root, capsys):
    _clear_api_env(monkeypatch)

    def fake_run(app, **kwargs):
        logging.getLogger("uvicorn.error").info(
            "Started server process [%d]",
            42,
            extra={"color_message": "Started server process [\x1b[36m%d\x1b[0m]"},
        )

    monkeypatch.setattr(api_main.uvicorn, "run", fake_run)

    api_main.main([])

    [started] = [e for e in _events(capsys.readouterr().out) if e["logger"] == "uvicorn.error"]
    assert started["message"] == "Started server process [42]"
    assert "color_message" not in started.get("context", {})


def test_settings_come_from_the_env_file(monkeypatch, project_root, capsys, uvicorn_calls):
    _clear_api_env(monkeypatch)
    (project_root / ".env.dev").write_text(
        "API_PORT=8010\nAPI_CORS_ORIGINS=http://localhost:5173\nLOG_LEVEL=WARNING\n"
    )

    api_main.main([])

    assert uvicorn_calls[0]["port"] == 8010
    # LOG_LEVEL du fichier appliqué : le log INFO de démarrage n'est pas émis.
    assert not any(e["event"] == "api.start" for e in _events(capsys.readouterr().out))


def test_prod_without_env_file_refuses_to_start(monkeypatch, project_root, capsys, uvicorn_calls):
    _clear_api_env(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        api_main.main(["--env", "prod"])

    assert ".env.prod" in str(exc.value)
    assert uvicorn_calls == []
    events = _events(capsys.readouterr().out)
    assert [(e["event"], e["level"]) for e in events] == [("api.config_error", "WARNING")]


@pytest.mark.parametrize(
    ("var", "value", "match"),
    [
        ("API_CORS_ORIGINS", "*", "API_CORS_ORIGINS"),
        ("API_PORT", "http", "API_PORT"),
        ("LOG_LEVEL", "VERBOSE", "LOG_LEVEL"),
        (ENV_VAR, "staging", "staging"),
    ],
)
def test_config_error_exits_cleanly(monkeypatch, project_root, uvicorn_calls, var, value, match):
    _clear_api_env(monkeypatch)
    monkeypatch.setenv(var, value)

    with pytest.raises(SystemExit, match=match):
        api_main.main([])

    assert uvicorn_calls == []


def test_python_dash_m_api_runs_main(monkeypatch):
    called = []
    monkeypatch.setattr(api_main, "main", lambda: called.append(True))

    runpy.run_module("api", run_name="__main__")

    assert called == [True]
