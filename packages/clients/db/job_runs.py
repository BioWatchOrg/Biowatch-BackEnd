"""
Ready-made helpers around the `job_runs` / `job_run_zone_errors` tables.

Implements the idempotence contract from CLAUDE.md:
- a deterministic idempotency_key identifies a unit of work;
- a run already in `success` is skipped (raises `JobAlreadySucceeded`);
- a run in `failed` / `partial` / `running` is retried (reused), unless another run of
  the same key is alive: a PostgreSQL advisory lock, held for the whole run, then makes
  `job_run` raise `JobAlreadyRunning` without touching the existing run (a `running` row
  with no lock holder is a dead run: it is resumed);
- normal completion marks `success`, or `partial` if per-zone errors were
  recorded during the block; an exception marks `failed`, records the error and
  re-raises;
- partial per-zone failures go to `job_run_zone_errors` for targeted retry.
"""

import datetime
import hashlib
import logging
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Engine, delete, func, select, text
from sqlalchemy.orm import Session

from ..logs import run_id_var
from .models import JobRun, JobRunZoneError
from .session import get_engine, get_sessionmaker, session_scope

logger = logging.getLogger(__name__)

RETRYABLE_STATUSES = ("failed", "partial", "running")
# Zones par requête dans `record_zone_errors` : reste loin de la limite de
# paramètres liés de PostgreSQL (65535) et de SQLite.
_ZONE_BATCH = 1000


class JobAlreadySucceeded(Exception):
    """Raised by `job_run` when a run with the same idempotency_key already succeeded."""

    def __init__(self, idempotency_key: str, run_id: uuid.UUID):
        self.idempotency_key = idempotency_key
        self.run_id = run_id
        super().__init__(f"Job already succeeded for idempotency_key={idempotency_key}")


class JobAlreadyRunning(Exception):
    """Raised by `job_run` when another run holds the lock of this idempotency_key.

    Not a failure and not a success: the work is being done elsewhere right now.
    The existing `job_runs` row is left untouched.
    """

    def __init__(self, idempotency_key: str):
        self.idempotency_key = idempotency_key
        super().__init__(f"Job already running for idempotency_key={idempotency_key}")


@dataclass
class RunContext:
    """Handle on the active run, yielded by `job_run`."""

    run_id: uuid.UUID
    job_name: str
    scope: str
    idempotency_key: str
    bucket_id: str | None = None
    # Free-form pointer to what the run produced (e.g. a schema name). Set it
    # inside the `job_run` block; it is persisted with the final status.
    output_ref: str | None = None


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


# Préfixe du hash : évite toute collision avec d'autres usages de verrous advisory.
_LOCK_NAMESPACE = "biowatch:job_run:"


def _advisory_key(idempotency_key: str) -> int:
    """Clé de verrou advisory (entier signé 64 bits) dérivée de l'idempotency_key."""
    digest = hashlib.sha256((_LOCK_NAMESPACE + idempotency_key).encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@contextmanager
def _run_lock(engine: Engine | None, idempotency_key: str) -> Iterator[None]:
    """Tient un verrou advisory PostgreSQL pour cette clé pendant tout le run.

    Connexion dédiée en AUTOCOMMIT (aucune transaction ouverte pendant le run).
    Libération explicite : fermer la connexion ne fait que la rendre au pool, et un
    verrou de session survit au retour au pool. Hors PostgreSQL (tests SQLite) : no-op.

    Suppose une connexion directe à PostgreSQL : un pooler en mode transaction (PgBouncer)
    ne garde pas un verrou de session d'une requête à l'autre, le verrou n'y tiendrait pas.

    La connexion du verrou reste inactive pendant tout le run : elle n'a les keepalives TCP
    que si l'engine vient de `get_engine()`. Un appelant qui passe son propre `engine` doit
    le créer avec `connect_args=KEEPALIVE_CONNECT_ARGS` (`clients.db.session`), sinon le
    verrou n'a aucune protection contre une coupure silencieuse (NAT, pare-feu).
    """
    eng = engine or get_engine()
    if eng.dialect.name != "postgresql":
        yield
        return

    lock_key = _advisory_key(idempotency_key)
    conn = eng.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        acquired = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": lock_key}).scalar()
    except BaseException:
        # BaseException : un Ctrl+C pendant l'acquisition ne doit pas laisser la connexion ouverte.
        conn.close()
        raise
    if not acquired:
        conn.close()
        raise JobAlreadyRunning(idempotency_key)
    try:
        yield
    finally:
        try:
            was_held = conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key}).scalar()
        except Exception as e:
            # Connexion cassée : on la jette, PostgreSQL libère alors le verrou. Elle a pu
            # tomber en cours de run : un autre run de la même clé a pu démarrer entre-temps.
            conn.invalidate()
            logger.error(
                "CLIENTS-DB-job_run : lock release failed, the lock connection was lost",
                extra={
                    "idempotency_key": idempotency_key,
                    "event": "job.lock_release_error",
                    "context": {"error": str(e)},
                },
            )
        else:
            if not was_held:
                # Connexion toujours là mais verrou plus à nous (session recyclée par un
                # proxy, par exemple) : le run n'était plus protégé.
                logger.error(
                    "CLIENTS-DB-job_run : lock was no longer held at release, "
                    "another run of the same key may have overlapped",
                    extra={"idempotency_key": idempotency_key, "event": "job.lock_lost"},
                )
        finally:
            conn.close()


def _start_run(
    job_name: str,
    scope: str,
    idempotency_key: str,
    bucket_id: str | None,
    engine: Engine | None,
) -> RunContext:
    """Create a new run, or reuse a retryable one. Raise if already succeeded."""
    succeeded_run_id: uuid.UUID | None = None
    with session_scope(engine) as session:
        existing = session.scalar(select(JobRun).where(JobRun.idempotency_key == idempotency_key))

        if existing is not None and existing.status == "success":
            succeeded_run_id = existing.run_id
        elif existing is not None:
            # Retry: reset the existing run in place (failed / partial / running).
            existing.status = "running"
            existing.started_at = _now()
            existing.ended_at = None
            existing.error_message = None
            existing.output_ref = None
            run_id = existing.run_id
            # Purge the previous attempt's per-zone errors so the new attempt's
            # success/partial verdict reflects only this run.
            session.execute(delete(JobRunZoneError).where(JobRunZoneError.run_id == run_id))
        else:
            run_id = uuid.uuid4()
            session.add(
                JobRun(
                    run_id=run_id,
                    job_name=job_name,
                    scope=scope,
                    bucket_id=bucket_id,
                    status="running",
                    started_at=_now(),
                    idempotency_key=idempotency_key,
                )
            )

    # Raised outside `session_scope`: a skip is the normal outcome of a re-run
    # (e.g. the monthly timer's retry nights), not a DB error to roll back and
    # log at ERROR level.
    if succeeded_run_id is not None:
        raise JobAlreadySucceeded(idempotency_key, succeeded_run_id)

    return RunContext(
        run_id=run_id,
        job_name=job_name,
        scope=scope,
        idempotency_key=idempotency_key,
        bucket_id=bucket_id,
    )


def _count_zone_errors(run_id: uuid.UUID, engine: Engine | None) -> int:
    with session_scope(engine) as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(JobRunZoneError)
                .where(JobRunZoneError.run_id == run_id)
            )
            or 0
        )


def _finish_run(
    run_id: uuid.UUID,
    status: str,
    error_message: str | None,
    engine: Engine | None,
    output_ref: str | None = None,
):
    with session_scope(engine) as session:
        run = session.get(JobRun, run_id)
        if run is None:  # pragma: no cover - defensive
            return
        run.status = status
        run.ended_at = _now()
        run.error_message = error_message
        run.output_ref = output_ref


@contextmanager
def job_run(
    job_name: str,
    scope: str,
    idempotency_key: str,
    bucket_id: str | None = None,
    engine: Engine | None = None,
) -> Iterator[tuple[RunContext, Session]]:
    """
    Wrap a job body with run traceability, idempotence and a managed session.

        try:
            with job_run("satellite_ingest", scope="idf", idempotency_key=key) as (run, session):
                upsert(session, SatelliteFeaturesByZone, rows)  # committed at clean exit
        except JobAlreadySucceeded:
            return  # nothing to do, a previous run already succeeded

    The yielded `session` is the transaction for the job's data writes:
    - clean exit → the session is **committed**, then the run is marked `success`
      (or `partial` if a per-zone error was recorded via `record_zone_error`);
    - exception → the session is **rolled back** (data reverted), then the run is
      marked `failed` with the error message and the exception is re-raised.

    Concurrency: a PostgreSQL advisory lock per idempotency_key is held for the whole
    run (dedicated autocommit connection, released by PostgreSQL if the process dies).
    If another run of the same key is alive, `JobAlreadyRunning` is raised **before**
    any write: callers let it reach the CLI (exit 75) rather than swallowing it. No-op
    outside PostgreSQL.

    The exclusion is **best-effort**. If the lock connection drops mid-run (SSH tunnel
    cut, NAT timeout), PostgreSQL frees the lock and a second run of the same key can
    start while this one keeps writing. Nothing stops this run: it is only detected at
    release, logged at ERROR (`job.lock_release_error` / `job.lock_lost`), and the run
    still ends `success` / `partial` as usual. TCP keepalives reduce the risk of a drop
    caused by a NAT / firewall forgetting an idle connection, but only on the engine built
    by `get_engine()`: a caller passing its own `engine` must create it with
    `connect_args=clients.db.session.KEEPALIVE_CONNECT_ARGS`. They do not help through an
    SSH tunnel (`ssh -L`) whose remote leg drops: the local end keeps answering the probes.
    Use `-o ServerAliveInterval=30 -o ExitOnForwardFailure=yes` on the tunnel.

    Set `run.output_ref` inside the block to record what the run produced (e.g.
    a schema name); it is persisted with the `success` / `partial` status.

    The run status is written in a **separate** transaction, so it is persisted
    even when the data session rolls back. Both `partial` and `failed` runs are
    retryable (see `get_failed_zones` for targeted retry).
    """
    with _run_lock(engine, idempotency_key):
        run = _start_run(job_name, scope, idempotency_key, bucket_id, engine)
        # Expose the run_id to every log emitted inside the block (see ContextFilter).
        run_id_token = run_id_var.set(str(run.run_id))
        logger.info(
            "CLIENTS-DB-job_run : run started",
            extra={"idempotency_key": idempotency_key, "event": "job.start"},
        )
        started = _now()
        session = get_sessionmaker(engine)()
        try:
            yield run, session
            session.commit()
        except Exception as exc:
            try:
                session.rollback()
                _finish_run(run.run_id, "failed", str(exc), engine)
            except Exception:
                logger.exception(
                    "failed to record 'failed' status",
                    extra={"event": "job.status_write_error"},
                )
            logger.error(
                "CLIENTS-DB-job_run : run failed",
                extra={
                    "idempotency_key": idempotency_key,
                    "event": "job.failed",
                    "duration_ms": int((_now() - started).total_seconds() * 1000),
                },
            )
            raise
        else:
            # Per-zone errors recorded during the block downgrade success to partial.
            status = "partial" if _count_zone_errors(run.run_id, engine) else "success"
            _finish_run(run.run_id, status, None, engine, output_ref=run.output_ref)
            logger.info(
                "CLIENTS-DB-job_run : run %s" % status,
                extra={
                    "idempotency_key": idempotency_key,
                    "event": "job.%s" % status,
                    "duration_ms": int((_now() - started).total_seconds() * 1000),
                },
            )
        finally:
            session.close()
            run_id_var.reset(run_id_token)


def record_zone_error(
    run_id: uuid.UUID,
    zone_id: str,
    error_message: str,
    engine: Engine | None = None,
) -> None:
    """
    Record a per-zone failure for the run, enabling targeted retry.

    Idempotent on (run_id, zone_id): re-recording the same zone updates the
    message instead of duplicating the row.
    """
    with session_scope(engine) as session:
        session.merge(
            JobRunZoneError(
                run_id=run_id,
                zone_id=zone_id,
                error_message=error_message,
                failed_at=_now(),
            )
        )
    logger.warning(
        "CLIENTS-DB-record_zone_error : zone failed",
        extra={"run_id": str(run_id), "zone_id": zone_id, "event": "job.zone_error"},
    )


def record_zone_errors(
    run_id: uuid.UUID,
    zone_ids: Sequence[str],
    error_message: str,
    engine: Engine | None = None,
) -> None:
    """
    Record the same failure for many zones at once (e.g. every zone of a tile
    that could not be read), in a single transaction.

    Same contract as `record_zone_error` — idempotent on (run_id, zone_id), the
    message is updated in place — but a handful of round-trips instead of one
    transaction per zone: thousands of zones over an SSH tunnel otherwise take
    minutes. One summary log line instead of one per zone.
    """
    unique_zones = list(dict.fromkeys(zone_ids))
    if not unique_zones:
        return
    failed_at = _now()
    with session_scope(engine) as session:
        for start in range(0, len(unique_zones), _ZONE_BATCH):
            batch = unique_zones[start : start + _ZONE_BATCH]
            session.execute(
                delete(JobRunZoneError).where(
                    JobRunZoneError.run_id == run_id, JobRunZoneError.zone_id.in_(batch)
                )
            )
            session.add_all(
                JobRunZoneError(
                    run_id=run_id, zone_id=zone, error_message=error_message, failed_at=failed_at
                )
                for zone in batch
            )
    logger.warning(
        "CLIENTS-DB-record_zone_errors : zones failed",
        extra={
            "run_id": str(run_id),
            "event": "job.zone_errors",
            "context": {"n_zones": len(unique_zones), "error": error_message},
        },
    )


def get_failed_zones(idempotency_key: str, engine: Engine | None = None) -> list[str]:
    """
    Return the zone_ids that failed on the last run for this idempotency_key.

    Use this for targeted retry: read the failed zones BEFORE re-entering
    `job_run` (a retry purges the previous attempt's per-zone errors). Returns an
    empty list if no run exists yet or none of its zones failed.
    """
    with session_scope(engine) as session:
        run = session.scalar(select(JobRun).where(JobRun.idempotency_key == idempotency_key))
        if run is None:
            return []
        return list(
            session.scalars(
                select(JobRunZoneError.zone_id).where(JobRunZoneError.run_id == run.run_id)
            ).all()
        )


@dataclass(frozen=True)
class RunRecord:
    """Read-only view of a `job_runs` row, detached from any session."""

    run_id: uuid.UUID
    job_name: str
    scope: str
    bucket_id: str | None
    status: str
    idempotency_key: str
    output_ref: str | None


def get_runs(
    job_name: str,
    statuses: Sequence[str] = ("success",),
    engine: Engine | None = None,
) -> list[RunRecord]:
    """
    Return every run of `job_name` whose status is in `statuses`, oldest first.

    Read-only, like `get_run_status`: lets a downstream job find the outputs it
    has to consume (e.g. the OSM compute job reads the successful imports and
    their `output_ref`) without a message queue.
    """
    with session_scope(engine) as session:
        runs = session.scalars(
            select(JobRun)
            .where(JobRun.job_name == job_name, JobRun.status.in_(statuses))
            .order_by(JobRun.started_at, JobRun.run_id)
        ).all()
        return [
            RunRecord(
                run_id=run.run_id,
                job_name=run.job_name,
                scope=run.scope,
                bucket_id=run.bucket_id,
                status=run.status,
                idempotency_key=run.idempotency_key,
                output_ref=run.output_ref,
            )
            for run in runs
        ]


def get_run_status(idempotency_key: str, engine: Engine | None = None) -> str | None:
    """
    Return the status of the run for this idempotency_key, or None if no run exists.

    Read-only: lets a scheduler decide what to launch next without entering
    `job_run` (which would create a run as a side effect).
    """
    with session_scope(engine) as session:
        return session.scalar(
            select(JobRun.status).where(JobRun.idempotency_key == idempotency_key)
        )
