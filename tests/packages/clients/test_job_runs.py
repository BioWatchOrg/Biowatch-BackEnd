"""Tests for clients.db.job_runs — run lifecycle, idempotent skip/retry, zone errors."""

import pytest
from sqlalchemy import create_engine, func, select, text

from clients.db import (
    JobAlreadyRunning,
    JobAlreadySucceeded,
    JobRun,
    JobRunZoneError,
    get_failed_zones,
    get_run_status,
    job_run,
    record_zone_error,
    record_zone_errors,
)
from clients.db.job_runs import _advisory_key
from clients.db.session import get_sessionmaker

KEY = "abc123"


@pytest.fixture
def engine(tmp_path):
    """A file-backed SQLite engine (shared across connections) with the run tables."""
    eng = create_engine(f"sqlite:///{tmp_path}/runs.db", future=True)
    # job_runs / job_run_zone_errors carry no geometry, so SQLite is enough here.
    JobRun.__table__.create(eng)
    JobRunZoneError.__table__.create(eng)
    # A neutral table to observe commit/rollback of the session yielded by job_run.
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE probe (id INTEGER PRIMARY KEY, val TEXT)"))
    return eng


def _get_run(engine, key=KEY):
    with get_sessionmaker(engine)() as s:
        return s.scalar(select(JobRun).where(JobRun.idempotency_key == key))


def _count_runs(engine, key=KEY):
    with get_sessionmaker(engine)() as s:
        return s.scalar(
            select(func.count()).select_from(JobRun).where(JobRun.idempotency_key == key)
        )


def _probe_count(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT COUNT(*) FROM probe")).scalar()


def test_creates_run_and_marks_success(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, bucket_id="2024-Q1", engine=engine):
        pass
    run = _get_run(engine)
    assert run.status == "success"
    assert run.ended_at is not None
    assert run.error_message is None


def test_marks_failed_and_reraises(engine):
    with pytest.raises(ValueError, match="boom"):
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
            raise ValueError("boom")
    run = _get_run(engine)
    assert run.status == "failed"
    assert "boom" in run.error_message
    assert run.ended_at is not None


def test_failed_status_write_error_does_not_mask_the_job_error(engine, monkeypatch, caplog):
    """Si écrire le statut `failed` échoue aussi, l'erreur du job reste celle qui remonte.

    La ligne reste `running` (reprise au prochain run) et l'échec d'écriture est journalisé.
    """
    import logging

    import clients.db.job_runs as job_runs_module

    def broken_finish(*args, **kwargs):
        raise RuntimeError("status write failed")

    monkeypatch.setattr(job_runs_module, "_finish_run", broken_finish)

    with caplog.at_level(logging.ERROR, logger="clients.db.job_runs"):
        with pytest.raises(ValueError, match="boom"):
            with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
                raise ValueError("boom")

    assert _get_run(engine).status == "running"
    assert "job.status_write_error" in [getattr(r, "event", None) for r in caplog.records]


def test_yielded_session_commits_on_success(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        session.execute(text("INSERT INTO probe (val) VALUES ('x')"))
    assert _probe_count(engine) == 1  # committed at clean exit
    assert _get_run(engine).status == "success"


def test_yielded_session_rolls_back_on_failure(engine):
    with pytest.raises(ValueError):
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
            session.execute(text("INSERT INTO probe (val) VALUES ('x')"))
            raise ValueError("boom")
    assert _probe_count(engine) == 0  # data reverted...
    assert _get_run(engine).status == "failed"  # ...but the failed status persists


def test_skips_when_already_succeeded(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
        pass

    executed = False
    with pytest.raises(JobAlreadySucceeded) as exc:
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
            executed = True  # pragma: no cover - must never run
    assert executed is False
    assert exc.value.idempotency_key == KEY
    assert _count_runs(engine) == 1  # no duplicate run created


def test_retries_a_failed_run_in_place(engine):
    with pytest.raises(ValueError):
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
            raise ValueError("first attempt fails")
    first_id = _get_run(engine).run_id

    # Same key again: failed → retryable, must NOT raise JobAlreadySucceeded.
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
        pass

    run = _get_run(engine)
    assert run.status == "success"
    assert run.run_id == first_id  # reused, not a new row
    assert _count_runs(engine) == 1


def test_zone_errors_downgrade_success_to_partial(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        record_zone_error(run.run_id, "zone-a", "no valid pixels", engine=engine)
    run = _get_run(engine)
    assert run.status == "partial"
    assert run.error_message is None  # partial is not a hard failure


def test_get_failed_zones_lists_failed_zones(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        record_zone_error(run.run_id, "zone-a", "boom", engine=engine)
        record_zone_error(run.run_id, "zone-b", "boom", engine=engine)
    assert set(get_failed_zones(KEY, engine=engine)) == {"zone-a", "zone-b"}


def test_get_failed_zones_empty_when_no_run(engine):
    assert get_failed_zones("does-not-exist", engine=engine) == []


def test_retry_of_partial_clears_previous_zone_errors(engine):
    # First attempt: partial (zone-a failed).
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        record_zone_error(run.run_id, "zone-a", "boom", engine=engine)
    assert _get_run(engine).status == "partial"
    first_id = _get_run(engine).run_id

    # Retry reuses the run; a clean pass this time must resolve to success with
    # no stale zone errors left behind.
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
        pass

    run = _get_run(engine)
    assert run.status == "success"
    assert run.run_id == first_id
    with get_sessionmaker(engine)() as s:
        remaining = s.scalars(select(JobRunZoneError)).all()
    assert remaining == []  # previous attempt's zone errors were purged


def test_record_zone_error_is_idempotent(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        record_zone_error(run.run_id, "zone-a", "nodata", engine=engine)
        record_zone_error(run.run_id, "zone-a", "nodata again", engine=engine)  # same zone
        record_zone_error(run.run_id, "zone-b", "timeout", engine=engine)

    with get_sessionmaker(engine)() as s:
        errors = s.scalars(select(JobRunZoneError)).all()
        by_zone = {e.zone_id: e.error_message for e in errors}

    assert len(errors) == 2  # zone-a de-duplicated
    assert by_zone["zone-a"] == "nodata again"  # message updated in place
    assert by_zone["zone-b"] == "timeout"


def test_output_ref_is_persisted_on_success(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, _):
        run.output_ref = "osm_tmp_idf_2016"
    assert _get_run(engine).output_ref == "osm_tmp_idf_2016"


def test_output_ref_is_not_persisted_on_failure(engine):
    with pytest.raises(ValueError):
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, _):
            run.output_ref = "osm_tmp_idf_2016"
            raise ValueError("boom")
    assert _get_run(engine).output_ref is None


def test_get_run_status_reflects_the_run(engine):
    assert get_run_status(KEY, engine=engine) is None
    with pytest.raises(ValueError):
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
            raise ValueError("boom")
    assert get_run_status(KEY, engine=engine) == "failed"
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
        pass
    assert get_run_status(KEY, engine=engine) == "success"


def test_record_zone_errors_batch(engine):
    zones = [f"zone-{i}" for i in range(2500)]  # plusieurs lots de 1000
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        record_zone_error(run.run_id, "zone-0", "old message", engine=engine)
        record_zone_errors(run.run_id, [*zones, "zone-1"], "tile 31UDP unreadable", engine=engine)

    run = _get_run(engine)
    assert run.status == "partial"
    with get_sessionmaker(engine)() as s:
        errors = s.scalars(select(JobRunZoneError)).all()
    assert len(errors) == 2500  # pas de doublon, zone-1 en double dans l'entrée
    assert {e.error_message for e in errors} == {"tile 31UDP unreadable"}  # mis à jour


def test_record_zone_errors_empty_is_noop(engine):
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine) as (run, session):
        record_zone_errors(run.run_id, [], "nothing", engine=engine)
    assert _get_run(engine).status == "success"


def test_skip_of_succeeded_job_logs_no_error(engine, caplog):
    """Régression : un skip (cas normal d'une relance) était journalisé en ERROR
    par session_scope (`db.session_error`), d'où de fausses alertes."""
    import logging

    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
        pass
    with caplog.at_level(logging.INFO), pytest.raises(JobAlreadySucceeded):
        with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
            pass  # pragma: no cover
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_advisory_key_is_stable_distinct_and_int64():
    assert _advisory_key("abc") == _advisory_key("abc")
    assert _advisory_key("abc") != _advisory_key("abd")
    for key in ("abc", "abd", ""):
        assert -(2**63) <= _advisory_key(key) < 2**63


def test_no_lock_on_sqlite_running_run_is_still_resumed(engine):
    """SQLite has no advisory lock: the lock is a no-op, a `running` run is resumed."""
    with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
        try:
            with job_run("ingest", scope="idf", idempotency_key=KEY, engine=engine):
                pass
        except JobAlreadyRunning:  # pragma: no cover - must not happen on SQLite
            pytest.fail("no advisory lock expected on SQLite")
    assert _count_runs(engine) == 1
    assert _get_run(engine).status == "success"
