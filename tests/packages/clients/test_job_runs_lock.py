"""Tests PostGIS du verrou advisory de `job_run` (#102).

Les verrous advisory sont propres à PostgreSQL : deux `job_run` imbriqués de même
clé ouvrent deux connexions du pool, donc deux sessions distinctes, sans thread.
Skippés en local sans `TEST_DATABASE_URL` (fixture `postgis_url`).
"""

import datetime
import uuid

import pytest
from geoalchemy2.shape import from_shape
from shapely.geometry import box
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.pool import NullPool

from clients.db import (
    JobAlreadyRunning,
    JobAlreadySucceeded,
    JobRun,
    JobRunZoneError,
    ZonesHex,
    job_run,
    record_zone_error,
)
from clients.db.init_db import init_db
from clients.db.job_runs import _advisory_key
from clients.db.session import get_sessionmaker


@pytest.fixture
def pg_engine(postgis_url):
    engine = create_engine(postgis_url, future=True)
    init_db(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def key(pg_engine):
    """Clé unique par test ; sert aussi de `zone_id` (FK de `job_run_zone_errors`).

    Les lignes créées (`job_runs`, erreurs de zone, `zones_hex`) sont supprimées ensuite.
    """
    k = f"lock-{uuid.uuid4().hex}"
    with get_sessionmaker(pg_engine)() as session:
        session.add(
            ZonesHex(
                zone_id=k,
                resolution=5,
                geom=from_shape(box(0, 0, 1, 1), srid=4326),
                aoi_id="lock-test",
                aoi_version="0",
            )
        )
        session.commit()
    yield k
    with get_sessionmaker(pg_engine)() as session:
        run_ids = session.scalars(
            select(JobRun.run_id).where(JobRun.idempotency_key.like(f"{k}%"))
        ).all()
        session.execute(delete(JobRunZoneError).where(JobRunZoneError.run_id.in_(run_ids)))
        session.execute(delete(JobRun).where(JobRun.idempotency_key.like(f"{k}%")))
        session.execute(delete(ZonesHex).where(ZonesHex.zone_id == k))
        session.commit()


def _lock_is_free(postgis_url: str, key: str) -> bool:
    """Le verrou de `key` est-il libre ? Vu depuis une session toute neuve.

    `NullPool` : une vraie nouvelle connexion à chaque appel. Avec un pool, on
    pourrait récupérer la connexion qui détient encore le verrou, et les verrous
    advisory sont réentrants dans une même session : le test passerait à tort.
    """
    k = _advisory_key(key)
    engine = create_engine(postgis_url, future=True, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": k}).scalar()
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": k})
            return bool(got)
    finally:
        engine.dispose()


def _snapshot(engine, key: str):
    """(statut, started_at, nb d'erreurs de zone) de la ligne `job_runs` de `key`."""
    with get_sessionmaker(engine)() as session:
        run = session.scalar(select(JobRun).where(JobRun.idempotency_key == key))
        assert run is not None
        n_errors = session.scalar(
            select(func.count())
            .select_from(JobRunZoneError)
            .where(JobRunZoneError.run_id == run.run_id)
        )
        return run.status, run.started_at, n_errors


def test_second_run_same_key_raises_and_leaves_run_untouched(pg_engine, postgis_url, key):
    with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine) as (run, _session):
        record_zone_error(run.run_id, key, "boom", pg_engine)
        before = _snapshot(pg_engine, key)
        assert not _lock_is_free(postgis_url, key)

        with pytest.raises(JobAlreadyRunning) as exc:
            with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
                pytest.fail("the body of the second run must not execute")  # pragma: no cover

        assert exc.value.idempotency_key == key
        assert _snapshot(pg_engine, key) == before  # statut, started_at, erreurs de zone
        assert not _lock_is_free(postgis_url, key)  # le refus n'a pas libéré le verrou du 1er


def test_running_run_without_lock_is_resumed(pg_engine, key):
    """Run mort (crash) : ligne `running`, aucun verrou tenu → reprise comme avant."""
    with get_sessionmaker(pg_engine)() as session:
        session.add(
            JobRun(
                run_id=uuid.uuid4(),
                job_name="ingest",
                scope="idf",
                status="running",
                started_at=datetime.datetime.now(datetime.UTC),
                idempotency_key=key,
            )
        )
        session.commit()

    with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
        pass

    with get_sessionmaker(pg_engine)() as session:
        runs = session.scalars(select(JobRun).where(JobRun.idempotency_key == key)).all()
    assert [r.status for r in runs] == ["success"]


def test_different_keys_do_not_block(pg_engine, key):
    with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
        with job_run("ingest", scope="idf", idempotency_key=f"{key}-b", engine=pg_engine):
            pass


def test_lock_is_released_after_success(pg_engine, postgis_url, key):
    with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
        pass
    assert _lock_is_free(postgis_url, key)


def test_lock_is_released_after_exception(pg_engine, postgis_url, key):
    with pytest.raises(ValueError, match="boom"):
        with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
            raise ValueError("boom")
    assert _lock_is_free(postgis_url, key)


def test_lock_is_released_after_skip_on_succeeded_run(pg_engine, postgis_url, key):
    with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
        pass
    with pytest.raises(JobAlreadySucceeded):
        with job_run("ingest", scope="idf", idempotency_key=key, engine=pg_engine):
            pass  # pragma: no cover
    assert _lock_is_free(postgis_url, key)
