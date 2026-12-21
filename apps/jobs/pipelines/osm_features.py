"""
OSM human-pressure features per H3 zone + cleanup of the import schema (ticket #38).

Second stage of the OSM pipeline, after the import (#35):

    job_runs (osm_import_snapshot, success)   output_ref = {"schema", "source_version"}
       │ 1. imports not computed yet (no compute run in success/partial)
       ▼
    osm_tmp_{aoi}_{bucket}_{key}              buildings, roads, landuse (EPSG:4326)
       │ 2. per batch of H3 zones, measured in PostGIS in EPSG:2154 (clients.osm)
       │ 3. measures → ratios (0..1) and densities (m/km²)
       ▼
    osm_features_by_zone                      UPSERT (zone_id, bucket_id, source_version)
       │ 4. DROP SCHEMA osm_tmp_*             once the run is success or partial

Trigger: a daily systemd timer (`osm_compute_features`), no message queue. It
reads `job_runs`; the import's `output_ref` gives the schema (never rebuilt
from its name) and the import's source version.

Idempotence: one run per import, keyed on (AOI, bucket, source version, H3
resolution). The features' `source_version` combines the import version
(snapshot + `style.lua`) and `COMPUTE_VERSION`.

Per-zone errors: a batch whose query fails on the DATA (GEOS topology error,
invalid geometry: see `is_zone_data_error`) is replayed zone by zone; zones
that still fail go to `job_run_zone_errors` and the run ends `partial`. Those
failures are deterministic (same data, same query), so a `partial` run is
final: its rows are kept, the schema is dropped like after a success
(ADR-010). Any other error (timeout, lost connection, disk full, deadlock...)
fails the run (`failed`): the schema is kept, and the next timer retries it.

Consequence of the cleanup: the raw OSM data is gone once computed. Changing
`COMPUTE_VERSION` therefore needs a re-import (bump `STYLE_VERSION` in
`clients.osm`), exactly like changing the definitions in `style.lua`.

Limits to keep in mind when scoring with these features:
- OSM completeness grows over time (much less mapped in 2016): a rise between
  two buckets can be added mapping, not new construction. Compare years with
  care in the temporal dynamics sub-index.
- A cell straddling two Geofabrik extracts only sees the objects of the
  imported region: its values are underestimated near region borders.
"""

import datetime
import json
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from clients import (
    DatabaseConfigError,
    JobAlreadyRunning,
    JobAlreadySucceeded,
    OsmFeaturesByZone,
    RunRecord,
    drop_schema,
    get_run_status,
    get_runs,
    job_run,
    record_zone_errors,
    schema_exists,
    upsert,
)
from clients.osm import ZoneMeasures, grid_zone_ids, measure_zones
from core import compute_idempotency_key, load_aoi
from geo import compute_h3_cells
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from jobs.pipelines.osm_import import JOB_NAME as IMPORT_JOB_NAME

logger = logging.getLogger(__name__)

JOB_NAME = "osm_compute_features"

# Version of the computation below (what is measured, and how) — NOT a date.
# Bump it by hand when the measures change. The raw schemas are dropped after
# computation: a bump only takes effect on re-imported buckets (see module doc).
#   1 : building/landuse ratios with ST_Union, road densities in m/km² (#38).
COMPUTE_VERSION = "1"

# Zones measured per query. Small enough for a failing batch to be cheap to
# replay zone by zone, large enough to keep the round-trips low (IDF: ~18 k zones).
BATCH_SIZE = 500

# Compute runs after which the import is done: rows written, schema to drop.
DONE_STATUSES = ("success", "partial")

# SQLSTATE of the errors caused by the data of a zone, the only ones recorded
# per zone. PostGIS raises GEOS errors ("TopologyException", "invalid geometry")
# as XX000 (internal_error); class 22 is data_exception. Everything else is the
# infrastructure (57014 statement timeout, 53xxx disk/memory, 40P01 deadlock, a
# lost connection has none): retrying later can succeed, the run must fail.
_ZONE_DATA_SQLSTATES = ("XX000",)
_ZONE_DATA_SQLSTATE_CLASSES = ("22",)

_M2_PER_KM2 = 1_000_000
_SCOPE_PREFIX = "region:"

RunStatus = Literal["success", "partial", "skipped"]


class OsmFeaturesError(Exception):
    """The compute job cannot run on this import (contract with #35, missing grid)."""


@dataclass(frozen=True)
class OsmImport:
    """A successful OSM import (#35), as read from its `job_runs` row."""

    aoi_label: str
    bucket: str
    schema: str
    source_version: str

    @property
    def label(self) -> str:
        return f"{self.aoi_label}/{self.bucket}"


def parse_import(run: RunRecord) -> OsmImport:
    """
    Read the import contract from a `job_runs` row of `osm_import_snapshot`.

    The schema comes from `output_ref` as is: its name ends with a prefix of
    the import's idempotency key and must never be rebuilt here.
    """
    if not run.scope.startswith(_SCOPE_PREFIX) or not run.bucket_id:
        raise OsmFeaturesError(
            f"import run {run.run_id}: unexpected scope/bucket ({run.scope!r}, {run.bucket_id!r})"
        )
    try:
        ref = json.loads(run.output_ref or "")
        schema, source_version = ref["schema"], ref["source_version"]
    except (ValueError, TypeError, KeyError) as e:
        raise OsmFeaturesError(
            f"import run {run.run_id}: output_ref is not "
            f'{{"schema": ..., "source_version": ...}} ({run.output_ref!r})'
        ) from e
    if not isinstance(schema, str) or not schema.startswith("osm_tmp_"):
        raise OsmFeaturesError(f"import run {run.run_id}: not an osm_tmp_* schema ({schema!r})")
    return OsmImport(
        aoi_label=run.scope.removeprefix(_SCOPE_PREFIX),
        bucket=run.bucket_id,
        schema=schema,
        source_version=str(source_version),
    )


def features_source_version(import_source_version: str) -> str:
    """Import version (snapshot + style) + compute version: what a row was built from."""
    return f"{import_source_version}_compute-v{COMPUTE_VERSION}"


def features_idempotency_key(imp: OsmImport, resolution: int) -> str:
    return compute_idempotency_key(
        job_name=JOB_NAME,
        scope=f"{_SCOPE_PREFIX}{imp.aoi_label}",
        period=imp.bucket,
        source_version=features_source_version(imp.source_version),
        resolution=resolution,
    )


def _ratio(part_m2: float, whole_m2: float) -> float:
    # ST_Union keeps the true ratio <= 1; the clamp only absorbs float noise.
    return min(1.0, max(0.0, part_m2 / whole_m2))


def to_feature_row(
    measures: ZoneMeasures,
    bucket: str,
    source_version: str,
    computed_at: datetime.datetime,
) -> dict[str, Any]:
    """Raw measures (m², m) → one `osm_features_by_zone` row (ratios 0..1, m/km²)."""
    if measures.cell_area_m2 <= 0:
        raise ValueError(f"zone {measures.zone_id}: cell area is {measures.cell_area_m2} m²")
    cell_km2 = measures.cell_area_m2 / _M2_PER_KM2
    return {
        "zone_id": measures.zone_id,
        "bucket_id": bucket,
        "source_version": source_version,
        "building_area_ratio": _ratio(measures.building_area_m2, measures.cell_area_m2),
        "road_density_major": measures.road_length_major_m / cell_km2,
        "road_density_all": measures.road_length_all_m / cell_km2,
        "urban_landuse_ratio": _ratio(measures.landuse_area_m2, measures.cell_area_m2),
        "computed_at": computed_at,
    }


def is_zone_data_error(error: DBAPIError) -> bool:
    """True if the error comes from the measured data (deterministic), not the infrastructure."""
    if error.connection_invalidated:
        return False
    sqlstate = getattr(error.orig, "sqlstate", None)
    if not isinstance(sqlstate, str):
        return False
    return sqlstate in _ZONE_DATA_SQLSTATES or sqlstate[:2] in _ZONE_DATA_SQLSTATE_CLASSES


def _db_error_message(error: DBAPIError) -> str:
    """First line of the database error, without the SQL statement and its parameters."""
    return str(error.orig or error).strip().splitlines()[0]


def _measure_batch(
    session: Session, schema: str, batch: Sequence[str]
) -> tuple[list[ZoneMeasures], dict[str, str]]:
    """
    Measure a batch of zones; on a data error, replay it zone by zone.

    Each query runs in a savepoint: a failing one leaves the job's transaction
    usable. Returns the measures and the zones that failed alone (zone → error).
    Infrastructure errors are re-raised: the whole run fails and is retried.
    """
    try:
        with session.begin_nested():
            return measure_zones(session, schema, batch), {}
    except DBAPIError as e:
        if not is_zone_data_error(e):
            raise
        logger.warning(
            "OSM measure failed for a batch, retrying zone by zone",
            extra={
                "event": "osm_features.batch_failed",
                "context": {"n_zones": len(batch), "error": _db_error_message(e)},
            },
        )
    measures: list[ZoneMeasures] = []
    failed: dict[str, str] = {}
    for zone_id in batch:
        try:
            with session.begin_nested():
                measures.extend(measure_zones(session, schema, [zone_id]))
        except DBAPIError as e:
            if not is_zone_data_error(e):
                raise
            failed[zone_id] = _db_error_message(e)
    return measures, failed


def _compute_rows(
    session: Session,
    imp: OsmImport,
    zone_ids: Sequence[str],
    source_version: str,
) -> tuple[int, dict[str, str]]:
    """Measure every zone batch by batch and UPSERT the rows. Returns (rows, failed zones)."""
    computed_at = datetime.datetime.now(datetime.UTC)
    n_rows = 0
    failed: dict[str, str] = {}
    for start in range(0, len(zone_ids), BATCH_SIZE):
        batch = zone_ids[start : start + BATCH_SIZE]
        measures, batch_failed = _measure_batch(session, imp.schema, batch)
        failed.update(batch_failed)
        rows = []
        for m in measures:
            try:
                rows.append(to_feature_row(m, imp.bucket, source_version, computed_at))
            except ValueError as e:
                failed[m.zone_id] = str(e)
        upsert(session, OsmFeaturesByZone, rows)
        n_rows += len(rows)
        logger.info(
            "OSM features batch computed",
            extra={
                "event": "osm_features.batch_done",
                "context": {
                    "import": imp.label,
                    "done": min(start + BATCH_SIZE, len(zone_ids)),
                    "total": len(zone_ids),
                    "failed": len(failed),
                },
            },
        )
    return n_rows, failed


def _record_failures(run_id: Any, failed: dict[str, str], engine: Engine | None) -> None:
    by_message: dict[str, list[str]] = defaultdict(list)
    for zone_id, message in failed.items():
        by_message[message].append(zone_id)
    for message, zones in by_message.items():
        record_zone_errors(run_id, zones, message, engine)


def compute_osm_features(imp: OsmImport, engine: Engine | None = None) -> RunStatus:
    """
    Compute `osm_features_by_zone` for one import, then drop its schema.

    Returns "success" / "partial" (schema dropped in both cases), or "skipped"
    when a previous run already succeeded. Raises (run `failed`, schema kept
    for the next attempt) if the schema or the H3 grid is missing, or on any
    error that is not a per-zone measure failure.
    """
    aoi = load_aoi(imp.aoi_label)
    resolution = aoi.default_res
    source_version = features_source_version(imp.source_version)
    key = features_idempotency_key(imp, resolution)
    log_ctx = {
        "aoi": imp.aoi_label,
        "bucket": imp.bucket,
        "schema": imp.schema,
        "resolution": resolution,
        "source_version": source_version,
    }
    started = time.monotonic()
    try:
        with job_run(
            JOB_NAME,
            scope=f"{_SCOPE_PREFIX}{imp.aoi_label}",
            idempotency_key=key,
            bucket_id=imp.bucket,
            engine=engine,
        ) as (run, session):
            if not schema_exists(imp.schema, engine):
                raise OsmFeaturesError(
                    f"schema {imp.schema} not found: re-import {imp.label} (osm_import_snapshot)"
                )
            aoi_zones = compute_h3_cells(imp.aoi_label, resolution)
            zone_ids = grid_zone_ids(session, aoi_zones)
            if not zone_ids:
                raise OsmFeaturesError(
                    f"no zone of {imp.aoi_label} at resolution {resolution} in zones_hex: "
                    f"run generate_h3_grid first"
                )
            if len(zone_ids) < len(aoi_zones):
                logger.warning(
                    "some AOI zones are missing from zones_hex, they are not computed",
                    extra={
                        "event": "osm_features.zones_missing",
                        "context": {**log_ctx, "missing": len(aoi_zones) - len(zone_ids)},
                    },
                )
            n_rows, failed = _compute_rows(session, imp, zone_ids, source_version)
            _record_failures(run.run_id, failed, engine)
            run.output_ref = json.dumps(
                {
                    "source_version": source_version,
                    "import_schema": imp.schema,
                    "zones": n_rows,
                    "failed_zones": len(failed),
                }
            )
            status: RunStatus = "partial" if failed else "success"
            # Inside the block: the log carries the run_id (reset on exit).
            logger.info(
                "OSM features computed",
                extra={
                    "event": "osm_features.done",
                    "idempotency_key": key,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "context": {
                        **log_ctx,
                        "status": status,
                        "zones": n_rows,
                        "failed_zones": len(failed),
                    },
                },
            )
    except JobAlreadySucceeded:
        logger.info(
            "OSM features already computed, skipping",
            extra={"event": "osm_features.skip", "idempotency_key": key, "context": log_ctx},
        )
        drop_schema(imp.schema, engine)
        return "skipped"

    # Only after the run is committed: a crash before this line keeps the raw
    # data, and the next run drops it (import already computed, schema left).
    drop_schema(imp.schema, engine)
    return status


@dataclass
class ComputeReport:
    """What a scheduled run did, per import (`aoi/bucket`)."""

    computed: list[str] = field(default_factory=list)
    partial: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Another run holds this import's key (`JobAlreadyRunning`, #102): neither failed nor
    # done. Its schema is kept (the other run needs it); a later run finds it computed.
    running: list[str] = field(default_factory=list)
    # Never computed and schema gone: needs a re-import (human action).
    missing_schema: list[str] = field(default_factory=list)
    # Computed by an older COMPUTE_VERSION only, schema dropped since: expected
    # after a bump, recomputed on re-import. Not a warning (would fire nightly).
    outdated: list[str] = field(default_factory=list)
    # Schema of an already computed import, dropped now (cleanup retry).
    cleaned: list[str] = field(default_factory=list)


def _computed_import_schemas(engine: Engine | None) -> set[str]:
    """Import schemas already computed by any compute version (from `output_ref`)."""
    schemas: set[str] = set()
    for run in get_runs(JOB_NAME, statuses=DONE_STATUSES, engine=engine):
        try:
            schemas.add(json.loads(run.output_ref or "")["import_schema"])
        except (ValueError, TypeError, KeyError):
            continue
    return schemas


def osm_compute_features_pending(
    aoi_label: str | None = None,
    bucket: str | None = None,
    engine: Engine | None = None,
) -> ComputeReport:
    """
    Scheduled entrypoint: compute every successful import not computed yet.

    Also finishes the cleanup of imports already computed whose schema is
    still there (drop failed after the run was committed). `aoi_label` and
    `bucket` restrict the imports considered (manual runs). One import failing
    does not stop the others: it is reported in `failed` and retried next time.
    """
    report = ComputeReport()
    computed_schemas = _computed_import_schemas(engine)
    for run in get_runs(IMPORT_JOB_NAME, engine=engine):
        try:
            imp = parse_import(run)
        except OsmFeaturesError as e:
            logger.warning(
                "OSM import run does not follow the #35 contract, ignored",
                extra={"event": "osm_features.invalid_import", "context": {"error": str(e)}},
            )
            continue
        if (aoi_label and imp.aoi_label != aoi_label) or (bucket and imp.bucket != bucket):
            continue
        log_ctx = {"import": imp.label, "schema": imp.schema}
        try:
            key = features_idempotency_key(imp, load_aoi(imp.aoi_label).default_res)
            if get_run_status(key, engine) in DONE_STATUSES:
                if schema_exists(imp.schema, engine):
                    drop_schema(imp.schema, engine)
                    report.cleaned.append(imp.label)
                continue
            if not schema_exists(imp.schema, engine):
                if imp.schema in computed_schemas:
                    report.outdated.append(imp.label)
                    continue
                logger.warning(
                    "OSM import not computed and its schema is gone: re-import needed",
                    extra={"event": "osm_features.schema_missing", "context": log_ctx},
                )
                report.missing_schema.append(imp.label)
                continue
            status = compute_osm_features(imp, engine)
        except DatabaseConfigError:
            raise
        except JobAlreadyRunning:
            # Not a failure of the import: someone else is computing it right now. Keep
            # going with the other imports, the CLI exits 75 if nothing else is left.
            report.running.append(imp.label)
            logger.warning(
                "OSM features already being computed by another run, skipping",
                extra={"event": "osm_features.import_running", "context": log_ctx},
            )
            continue
        except Exception as e:
            logger.error(
                "OSM features computation failed, will be retried",
                extra={
                    "event": "osm_features.import_failed",
                    "context": {**log_ctx, "error": str(e)},
                },
            )
            report.failed.append(imp.label)
            continue
        (report.partial if status == "partial" else report.computed).append(imp.label)

    logger.info(
        "OSM features scheduled run finished",
        extra={
            "event": "osm_features.summary",
            "context": {
                "computed": report.computed,
                "partial": report.partial,
                "failed": report.failed,
                "running": report.running,
                "missing_schema": report.missing_schema,
                "cleaned": report.cleaned,
                "outdated": len(report.outdated),
            },
        },
    )
    return report
