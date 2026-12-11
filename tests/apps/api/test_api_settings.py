"""Configuration de l'API lue dans l'environnement (CORS, hôte, port)."""

import pytest
from api.settings import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ApiConfigError,
    ApiSettings,
    load_settings,
    parse_cors_origins,
)


@pytest.mark.parametrize("raw", [None, "", " , ,"])
def test_no_cors_origin_by_default(raw):
    assert parse_cors_origins(raw) == ()


def test_cors_origins_are_split_trimmed_and_deduplicated():
    raw = " http://localhost:5173 ,https://biowatch.example,http://localhost:5173"

    assert parse_cors_origins(raw) == ("http://localhost:5173", "https://biowatch.example")


@pytest.mark.parametrize(
    "origin",
    ["*", "localhost:5173", "ftp://biowatch.example", "https://biowatch.example/", "https://"],
)
def test_invalid_cors_origin_is_a_config_error(origin):
    with pytest.raises(ApiConfigError, match="API_CORS_ORIGINS"):
        parse_cors_origins(origin)


def test_defaults_listen_on_localhost_only(monkeypatch):
    for var in ("API_CORS_ORIGINS", "API_HOST", "API_PORT"):
        monkeypatch.delenv(var, raising=False)

    assert load_settings() == ApiSettings(cors_origins=(), host="127.0.0.1", port=8000)
    assert (DEFAULT_HOST, DEFAULT_PORT) == ("127.0.0.1", 8000)


def test_settings_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("API_CORS_ORIGINS", "https://biowatch.example")
    monkeypatch.setenv("API_HOST", " 0.0.0.0 ")
    monkeypatch.setenv("API_PORT", "8010")

    assert load_settings() == ApiSettings(
        cors_origins=("https://biowatch.example",), host="0.0.0.0", port=8010
    )


@pytest.mark.parametrize("port", ["abc", "0", "70000", "-1"])
def test_invalid_port_is_a_config_error(monkeypatch, port):
    monkeypatch.setenv("API_PORT", port)

    with pytest.raises(ApiConfigError, match="API_PORT"):
        load_settings()
