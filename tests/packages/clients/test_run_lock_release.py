"""Libération du verrou advisory de `job_run` (#102), sans base : connexion simulée.

Les tests PostGIS (`test_job_runs_lock.py`) couvrent le chemin nominal ; ici on couvre
les chemins que la base ne sait pas provoquer à la demande : unlock qui échoue
(connexion cassée) et unlock qui répond « pas détenu » (verrou perdu en cours de run).
Ces tests tournent en CI sans PostGIS.
"""

import logging
from unittest.mock import MagicMock

import pytest

from clients.db import JobAlreadyRunning
from clients.db.job_runs import _run_lock


def _fake_engine(*results):
    """Engine PostgreSQL factice : chaque `execute` renvoie / lève le résultat suivant.

    `results` : une valeur (retour de `.scalar()`) ou une exception (levée par `execute`).
    Renvoie (engine, conn).
    """
    conn = MagicMock()
    answers = []
    for item in results:
        if isinstance(item, BaseException):
            answers.append(item)
        else:
            res = MagicMock()
            res.scalar.return_value = item
            answers.append(res)
    conn.execute.side_effect = answers
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.connect.return_value.execution_options.return_value = conn
    return engine, conn


def _events(caplog) -> list[tuple[str, str]]:
    return [(r.event, r.levelname) for r in caplog.records if hasattr(r, "event")]


def test_unlock_failure_invalidates_the_connection_and_logs_an_error(caplog):
    engine, conn = _fake_engine(True, RuntimeError("connection dropped"))

    with caplog.at_level(logging.WARNING, logger="clients.db.job_runs"):
        with _run_lock(engine, "k1"):
            pass

    conn.invalidate.assert_called_once()
    conn.close.assert_called_once()
    assert ("job.lock_release_error", "ERROR") in _events(caplog)


def test_unlock_reporting_not_held_logs_a_lost_lock_error(caplog):
    """`pg_advisory_unlock` = false : le verrou n'était plus à nous, un autre run a pu chevaucher."""
    engine, conn = _fake_engine(True, False)

    with caplog.at_level(logging.WARNING, logger="clients.db.job_runs"):
        with _run_lock(engine, "k1"):
            pass

    conn.close.assert_called_once()
    assert ("job.lock_lost", "ERROR") in _events(caplog)


def test_clean_release_logs_nothing_and_closes(caplog):
    engine, conn = _fake_engine(True, True)

    with caplog.at_level(logging.WARNING, logger="clients.db.job_runs"):
        with _run_lock(engine, "k1"):
            pass

    conn.close.assert_called_once()
    conn.invalidate.assert_not_called()
    assert _events(caplog) == []


def test_unlock_still_runs_when_the_body_raises(caplog):
    engine, conn = _fake_engine(True, True)

    with pytest.raises(ValueError, match="boom"):
        with _run_lock(engine, "k1"):
            raise ValueError("boom")

    assert conn.execute.call_count == 2  # acquire + unlock
    conn.close.assert_called_once()


def test_acquire_error_closes_the_connection_and_reraises():
    """Base injoignable à l'acquisition : la connexion est rendue, l'erreur remonte telle quelle."""
    engine, conn = _fake_engine(RuntimeError("db down"))

    with pytest.raises(RuntimeError, match="db down"):
        with _run_lock(engine, "k1"):
            pytest.fail("the body must not run")  # pragma: no cover

    conn.close.assert_called_once()
    assert conn.execute.call_count == 1  # jamais de unlock d'un verrou qu'on n'a pas pris


def test_interrupt_during_acquire_still_closes_the_connection():
    """Ctrl+C pendant l'acquisition (`KeyboardInterrupt`, pas une `Exception`) : pas de fuite."""
    engine, conn = _fake_engine(KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        with _run_lock(engine, "k1"):
            pytest.fail("the body must not run")  # pragma: no cover

    conn.close.assert_called_once()


def test_lock_not_acquired_raises_and_closes_without_unlocking():
    engine, conn = _fake_engine(False)

    with pytest.raises(JobAlreadyRunning):
        with _run_lock(engine, "k1"):
            pytest.fail("the body must not run")  # pragma: no cover

    assert conn.execute.call_count == 1  # acquire only: never unlock a lock we do not hold
    conn.close.assert_called_once()
