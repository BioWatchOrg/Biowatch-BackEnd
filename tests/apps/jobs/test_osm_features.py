"""Tests for jobs.pipelines.osm_features — contract with #35, metrics, partial, cleanup.

Real `job_runs` / `job_run_zone_errors` (SQLite, no geometry involved); the
PostGIS side (measures, zones_hex, schemas, UPSERT) is faked at the module
boundary. The SQL itself is covered against a real PostGIS in
`test_osm_features_postgis.py`.
"""

import datetime
import json
import logging
import uuid

import pytest
from clients import JobRun, JobRunZoneError, RunRecord, get_runs
from clients.db.session import get_sessionmaker
from clients.osm import ZoneMeasures
from sqlalchemy import create_engine, select
from sqlalchemy.exc import DBAPIError, OperationalError

from jobs.pipelines import osm_features
from jobs.pipelines.osm_features import (
    OsmFeaturesError,
    OsmImport,
    compute_osm_features,
    features_idempotency_key,
    is_zone_data_error,
    features_source_version,
    osm_compute_features_pending,
    parse_import,
    to_feature_row,
)

NOW = datetime.datetime(2026, 12, 4, tzinfo=datetime.UTC)
SCHEMA = "osm_tmp_idf_2016_0123abcd"
IMPORT_SV = "geofabrik_2016-01-01_style-v1"
IDF_2016 = OsmImport(aoi_label="idf", bucket="2016", schema=SCHEMA, source_version=IMPORT_SV)
CELL_M2 = 500_000.0  # 0.5 km²


class _PgError(Exception):
    """Stand-in for a psycopg error: message + SQLSTATE."""

    def __init__(self, message: str, sqlstate: str | None):
        super().__init__(message)
        self.sqlstate = sqlstate


def _db_error(message: str, sqlstate: str | None) -> DBAPIError:
    return DBAPIError("SELECT ...", {}, _PgError(message, sqlstate))


@pytest.mark.parametrize(
    ("sqlstate", "is_data"),
    [
        ("XX000", True),  # GEOS TopologyException, invalid geometry (checked on PostGIS 3.4)
        ("22023", True),  # data_exception class
        ("57014", False),  # statement timeout
        ("53100", False),  # disk full
        ("40P01", False),  # deadlock
        ("XX001", False),  # data corrupted: not the zone's fault
        (None, False),  # no SQLSTATE: driver/connection level
    ],
)
def test_only_errors_on_the_data_are_zone_errors(sqlstate, is_data):
    assert is_zone_data_error(_db_error("boom", sqlstate)) is is_data


def test_a_lost_connection_is_never_a_zone_error():
    error = _db_error("server closed the connection", "XX000")
    error.connection_invalidated = True
    assert is_zone_data_error(error) is False


def _measures(zone_id: str, **overrides: float) -> ZoneMeasures:
    values = {
        "cell_area_m2": CELL_M2,
        "building_area_m2": 100_000.0,
        "landuse_area_m2": 250_000.0,
        "road_length_major_m": 1_000.0,
        "road_length_all_m": 3_000.0,
        **overrides,
    }
    return ZoneMeasures(zone_id=zone_id, **values)


# --------------------------------------------------------------------------- pure


def test_to_feature_row_turns_measures_into_ratios_and_densities():
    row = to_feature_row(_measures("z1"), "2016", "sv", NOW)
    assert row == {
        "zone_id": "z1",
        "bucket_id": "2016",
        "source_version": "sv",
        "building_area_ratio": pytest.approx(0.2),
        "road_density_major": pytest.approx(2_000.0),  # 1 km over 0.5 km² → m/km²
        "road_density_all": pytest.approx(6_000.0),
        "urban_landuse_ratio": pytest.approx(0.5),
        "computed_at": NOW,
    }


def test_ratios_are_clamped_to_one_against_float_noise():
    row = to_feature_row(
        _measures("z1", building_area_m2=CELL_M2 * (1 + 1e-12), landuse_area_m2=CELL_M2),
        "2016",
        "sv",
        NOW,
    )
    assert row["building_area_ratio"] == 1.0
    assert row["urban_landuse_ratio"] == 1.0


def test_zone_without_osm_object_gets_zeros():
    row = to_feature_row(
        _measures(
            "z1",
            building_area_m2=0,
            landuse_area_m2=0,
            road_length_major_m=0,
            road_length_all_m=0,
        ),
        "2016",
        "sv",
        NOW,
    )
    metrics = ("building_area_ratio", "road_density_major", "road_density_all")
    assert [row[k] for k in (*metrics, "urban_landuse_ratio")] == [0.0, 0.0, 0.0, 0.0]


def test_empty_cell_is_an_error():
    with pytest.raises(ValueError, match="cell area"):
        to_feature_row(_measures("z1", cell_area_m2=0), "2016", "sv", NOW)


def test_source_version_combines_import_and_compute_versions(monkeypatch):
    assert features_source_version(IMPORT_SV) == f"{IMPORT_SV}_compute-v1"
    key_v1 = features_idempotency_key(IDF_2016, 8)
    monkeypatch.setattr(osm_features, "COMPUTE_VERSION", "2")
    assert features_source_version(IMPORT_SV) == f"{IMPORT_SV}_compute-v2"
    assert features_idempotency_key(IDF_2016, 8) != key_v1


def test_idempotency_key_depends_on_import_and_resolution():
    key = features_idempotency_key(IDF_2016, 8)
    assert key == features_idempotency_key(IDF_2016, 8)
    assert key != features_idempotency_key(IDF_2016, 9)
    other_style = OsmImport("idf", "2016", "osm_tmp_idf_2016_ffffffff", "geofabrik_x_style-v2")
    assert key != features_idempotency_key(other_style, 8)


def _record(**overrides) -> RunRecord:
    values = {
        "run_id": uuid.uuid4(),
        "job_name": "osm_import_snapshot",
        "scope": "region:idf",
        "bucket_id": "2016",
        "status": "success",
        "idempotency_key": "k",
        "output_ref": json.dumps({"schema": SCHEMA, "source_version": IMPORT_SV}),
        **overrides,
    }
    return RunRecord(**values)


def test_parse_import_reads_the_schema_from_output_ref():
    assert parse_import(_record()) == IDF_2016


@pytest.mark.parametrize(
    "overrides",
    [
        {"output_ref": None},
        {"output_ref": "osm_tmp_idf_2016_0123abcd"},  # bare name, not the JSON contract
        {"output_ref": json.dumps({"schema": SCHEMA})},
        {"output_ref": json.dumps({"schema": "public", "source_version": "v"})},
        {"scope": "idf"},
        {"bucket_id": None},
    ],
)
def test_parse_import_rejects_runs_outside_the_contract(overrides):
    with pytest.raises(OsmFeaturesError):
        parse_import(_record(**overrides))


# ------------------------------------------------------------------- with job_runs


@pytest.fixture
def engine(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path}/runs.db", future=True)
    JobRun.__table__.create(eng)
    JobRunZoneError.__table__.create(eng)
    return eng


def _add_import(engine, aoi="idf", bucket="2016", schema=SCHEMA, status="success", **kw):
    with get_sessionmaker(engine)() as s:
        s.add(
            JobRun(
                run_id=uuid.uuid4(),
                job_name=kw.get("job_name", "osm_import_snapshot"),
                scope=f"region:{aoi}",
                bucket_id=bucket,
                status=status,
                started_at=kw.get("started_at", NOW),
                idempotency_key=uuid.uuid4().hex,
                output_ref=kw.get(
                    "output_ref", json.dumps({"schema": schema, "source_version": IMPORT_SV})
                ),
            )
        )
        s.commit()


def _compute_runs(engine):
    with get_sessionmaker(engine)() as s:
        return list(
            s.scalars(select(JobRun).where(JobRun.job_name == "osm_compute_features")).all()
        )


def _zone_errors(engine):
    with get_sessionmaker(engine)() as s:
        return {e.zone_id: e.error_message for e in s.scalars(select(JobRunZoneError)).all()}


@pytest.fixture
def fakes(monkeypatch):
    """Fake the PostGIS side and record what happened."""

    class Fakes:
        schemas: set[str] = {SCHEMA}
        aoi_cells: list[str] = ["z1", "z2", "z3"]
        grid: set[str] = {"z1", "z2", "z3"}
        broken: dict[str, str] = {}  # zone → data error (XX000) when measured
        infra_error: DBAPIError | None = None  # raised by any measure
        measures: dict[str, ZoneMeasures] = {}
        upserted: list[dict] = []
        dropped: list[str] = []
        measure_calls: list[list[str]] = []
        crash_schema: str | None = None  # any measure on it raises a non-DB error

    f = Fakes()
    f.schemas, f.broken, f.upserted, f.dropped, f.measure_calls = {SCHEMA}, {}, [], [], []
    f.infra_error = None
    f.measures = {}

    def measure_zones(session, schema, zone_ids):
        f.measure_calls.append(list(zone_ids))
        if schema == f.crash_schema:
            raise RuntimeError("worker crashed")
        if f.infra_error is not None:
            raise f.infra_error
        for zone_id in zone_ids:
            if zone_id in f.broken:
                raise _db_error(f.broken[zone_id] + "\nCONTEXT: x", "XX000")
        return [f.measures.get(z, _measures(z)) for z in zone_ids]

    def drop_schema(name, engine=None):
        f.schemas.discard(name)
        f.dropped.append(name)

    monkeypatch.setattr(osm_features, "measure_zones", measure_zones)
    monkeypatch.setattr(
        osm_features, "grid_zone_ids", lambda s, ids: sorted(z for z in ids if z in f.grid)
    )
    monkeypatch.setattr(osm_features, "compute_h3_cells", lambda aoi, res: list(f.aoi_cells))
    monkeypatch.setattr(osm_features, "schema_exists", lambda n, e=None: n in f.schemas)
    monkeypatch.setattr(osm_features, "drop_schema", drop_schema)
    monkeypatch.setattr(
        osm_features, "upsert", lambda session, model, rows: f.upserted.extend(rows)
    )
    return f


def test_compute_upserts_every_zone_then_drops_the_schema(engine, fakes):
    assert compute_osm_features(IDF_2016, engine=engine) == "success"

    assert [r["zone_id"] for r in fakes.upserted] == ["z1", "z2", "z3"]
    assert {r["source_version"] for r in fakes.upserted} == {f"{IMPORT_SV}_compute-v1"}
    assert {r["bucket_id"] for r in fakes.upserted} == {"2016"}
    assert fakes.dropped == [SCHEMA]
    (run,) = _compute_runs(engine)
    assert run.status == "success"
    assert run.scope == "region:idf"
    assert run.bucket_id == "2016"
    assert json.loads(run.output_ref) == {
        "source_version": f"{IMPORT_SV}_compute-v1",
        "import_schema": SCHEMA,
        "zones": 3,
        "failed_zones": 0,
    }


def test_zones_are_measured_in_batches(engine, fakes, monkeypatch):
    monkeypatch.setattr(osm_features, "BATCH_SIZE", 2)
    compute_osm_features(IDF_2016, engine=engine)
    assert fakes.measure_calls == [["z1", "z2"], ["z3"]]


def test_a_failing_batch_is_replayed_zone_by_zone_and_the_run_is_partial(engine, fakes):
    fakes.broken = {"z2": "GEOSIntersects: TopologyException"}

    assert compute_osm_features(IDF_2016, engine=engine) == "partial"

    assert fakes.measure_calls == [["z1", "z2", "z3"], ["z1"], ["z2"], ["z3"]]
    assert [r["zone_id"] for r in fakes.upserted] == ["z1", "z3"]
    # Only the first line of the DB error, never the SQL statement.
    assert _zone_errors(engine) == {"z2": "GEOSIntersects: TopologyException"}
    (run,) = _compute_runs(engine)
    assert run.status == "partial"
    assert json.loads(run.output_ref)["failed_zones"] == 1
    # Deterministic failures: retrying would not help, the raw data is dropped.
    assert fakes.dropped == [SCHEMA]


@pytest.mark.parametrize(
    "error",
    [
        _db_error("canceling statement due to statement timeout", "57014"),
        OperationalError("SELECT ...", {}, _PgError("server closed the connection", None)),
    ],
)
def test_an_infrastructure_error_fails_the_run_and_keeps_the_schema(engine, fakes, error):
    """Review #107: a timeout must never end `partial` with the raw data dropped."""
    fakes.infra_error = error
    with pytest.raises(DBAPIError):
        compute_osm_features(IDF_2016, engine=engine)

    (run,) = _compute_runs(engine)
    assert run.status == "failed"
    assert _zone_errors(engine) == {}
    assert fakes.measure_calls == [["z1", "z2", "z3"]]  # no zone-by-zone replay
    assert SCHEMA in fakes.schemas and fakes.dropped == []


def test_an_infrastructure_error_during_the_replay_fails_the_run(engine, fakes, monkeypatch):
    fakes.broken = {"z2": "TopologyException"}
    real = osm_features.measure_zones
    calls = {"n": 0}

    def measure(session, schema, zone_ids):
        calls["n"] += 1
        if calls["n"] == 3:  # batch, z1, then the connection drops on z2
            raise _db_error("terminating connection", "57P01")
        return real(session, schema, zone_ids)

    monkeypatch.setattr(osm_features, "measure_zones", measure)
    with pytest.raises(DBAPIError):
        compute_osm_features(IDF_2016, engine=engine)
    assert _compute_runs(engine)[0].status == "failed"
    assert SCHEMA in fakes.schemas


def test_a_zone_with_an_empty_cell_is_a_zone_error(engine, fakes):
    fakes.measures = {"z1": _measures("z1", cell_area_m2=0)}
    assert compute_osm_features(IDF_2016, engine=engine) == "partial"
    assert list(_zone_errors(engine)) == ["z1"]


def test_aoi_zones_missing_from_the_grid_are_skipped(engine, fakes, caplog):
    fakes.grid = {"z1", "z3"}
    assert compute_osm_features(IDF_2016, engine=engine) == "success"
    assert [r["zone_id"] for r in fakes.upserted] == ["z1", "z3"]
    assert any(r.event == "osm_features.zones_missing" for r in caplog.records)


def test_no_grid_fails_and_keeps_the_schema(engine, fakes):
    fakes.grid = set()
    with pytest.raises(OsmFeaturesError, match="generate_h3_grid"):
        compute_osm_features(IDF_2016, engine=engine)
    (run,) = _compute_runs(engine)
    assert run.status == "failed"
    assert fakes.dropped == [] and SCHEMA in fakes.schemas


def test_missing_schema_fails_the_run(engine, fakes):
    fakes.schemas = set()
    with pytest.raises(OsmFeaturesError, match="re-import"):
        compute_osm_features(IDF_2016, engine=engine)
    assert _compute_runs(engine)[0].status == "failed"


def test_an_unexpected_error_fails_the_run_and_keeps_the_schema(engine, fakes, monkeypatch):
    def boom(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(osm_features, "upsert", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        compute_osm_features(IDF_2016, engine=engine)
    assert _compute_runs(engine)[0].status == "failed"
    assert SCHEMA in fakes.schemas


def test_already_computed_import_is_skipped_and_its_schema_dropped(engine, fakes):
    compute_osm_features(IDF_2016, engine=engine)
    fakes.schemas.add(SCHEMA)  # drop failed after the commit last time
    fakes.upserted.clear()

    assert compute_osm_features(IDF_2016, engine=engine) == "skipped"
    assert fakes.upserted == []
    assert SCHEMA not in fakes.schemas
    assert len(_compute_runs(engine)) == 1


# ------------------------------------------------------------- scheduled entrypoint


def test_get_runs_lists_only_successes_of_the_job_oldest_first(engine):
    _add_import(engine, bucket="2017", started_at=NOW)
    _add_import(engine, bucket="2016", started_at=NOW - datetime.timedelta(days=30))
    _add_import(engine, bucket="2018", status="failed")
    _add_import(engine, bucket="2019", job_name="generate_h3_grid")

    runs = get_runs("osm_import_snapshot", engine=engine)
    assert [r.bucket_id for r in runs] == ["2016", "2017"]
    runs = get_runs("osm_import_snapshot", statuses=("success", "failed"), engine=engine)
    assert {r.bucket_id for r in runs} == {"2016", "2017", "2018"}


def test_pending_computes_successful_imports_only(engine, fakes):
    _add_import(engine)
    _add_import(engine, bucket="2017", schema="osm_tmp_idf_2017_aaaaaaaa", status="running")

    report = osm_compute_features_pending(engine=engine)

    assert report.computed == ["idf/2016"]
    assert report.failed == report.partial == report.missing_schema == []
    assert fakes.dropped == [SCHEMA]


def test_pending_does_nothing_once_computed(engine, fakes):
    _add_import(engine)
    osm_compute_features_pending(engine=engine)
    fakes.upserted.clear()

    report = osm_compute_features_pending(engine=engine)

    assert report.computed == [] and report.cleaned == []
    assert fakes.upserted == []
    assert len(_compute_runs(engine)) == 1


def test_pending_finishes_the_cleanup_of_computed_imports(engine, fakes):
    _add_import(engine)
    osm_compute_features_pending(engine=engine)
    fakes.schemas.add(SCHEMA)  # the drop failed after the run was committed

    report = osm_compute_features_pending(engine=engine)

    assert report.cleaned == ["idf/2016"]
    assert SCHEMA not in fakes.schemas


def test_pending_does_not_retry_a_partial_import(engine, fakes):
    _add_import(engine)
    fakes.broken = {"z2": "boom"}
    assert osm_compute_features_pending(engine=engine).partial == ["idf/2016"]
    fakes.measure_calls.clear()

    report = osm_compute_features_pending(engine=engine)
    assert report.partial == [] and fakes.measure_calls == []


def test_pending_reports_imports_whose_schema_is_gone(engine, fakes, caplog):
    _add_import(engine)
    fakes.schemas = set()

    report = osm_compute_features_pending(engine=engine)

    assert report.missing_schema == ["idf/2016"]
    assert _compute_runs(engine) == []  # no failed run recorded for it
    assert any(r.event == "osm_features.schema_missing" for r in caplog.records)


def test_pending_is_quiet_about_imports_computed_by_an_older_version(
    engine, fakes, monkeypatch, caplog
):
    """Review #107: after a COMPUTE_VERSION bump, old imports must not warn every night."""
    _add_import(engine)
    osm_compute_features_pending(engine=engine)  # v1 computed, schema dropped
    monkeypatch.setattr(osm_features, "COMPUTE_VERSION", "2")
    caplog.clear()

    report = osm_compute_features_pending(engine=engine)

    assert report.outdated == ["idf/2016"]
    assert report.missing_schema == []
    assert not any(r.event == "osm_features.schema_missing" for r in caplog.records)


def test_done_log_carries_the_run_id(engine, fakes, caplog):
    from clients.logs.logger_config import ContextFilter

    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(ContextFilter())  # what setup_logging installs in prod
    compute_osm_features(IDF_2016, engine=engine)
    (done,) = [r for r in caplog.records if r.event == "osm_features.done"]
    assert done.run_id == str(_compute_runs(engine)[0].run_id)


def test_pending_failure_on_one_import_does_not_block_the_others(engine, fakes):
    other = "osm_tmp_idf_2017_bbbbbbbb"
    _add_import(engine, bucket="2016", started_at=NOW - datetime.timedelta(days=1))
    _add_import(engine, bucket="2017", schema=other)
    fakes.schemas.add(other)
    fakes.crash_schema = SCHEMA

    report = osm_compute_features_pending(engine=engine)

    assert report.failed == ["idf/2016"]
    assert report.computed == ["idf/2017"]
    assert SCHEMA in fakes.schemas  # kept for the retry
    assert other not in fakes.schemas


def test_pending_import_running_elsewhere_is_reported_not_failed(
    engine, fakes, monkeypatch, caplog
):
    """Un autre run tient la clé de cet import (#102) : ni échec ni ERROR, les autres continuent."""
    from contextlib import contextmanager

    from clients import JobAlreadyRunning

    other = "osm_tmp_idf_2017_bbbbbbbb"
    _add_import(engine, bucket="2016", started_at=NOW - datetime.timedelta(days=1))
    _add_import(engine, bucket="2017", schema=other)
    fakes.schemas.add(other)

    real_job_run = osm_features.job_run

    @contextmanager
    def job_run_with_a_live_run_on_2016(*args, **kwargs):
        if kwargs.get("bucket_id") == "2016":
            raise JobAlreadyRunning(kwargs["idempotency_key"])
        with real_job_run(*args, **kwargs) as handle:
            yield handle

    monkeypatch.setattr(osm_features, "job_run", job_run_with_a_live_run_on_2016)

    report = osm_compute_features_pending(engine=engine)

    assert report.running == ["idf/2016"]
    assert report.failed == []
    assert report.computed == ["idf/2017"]  # l'import en cours ne bloque pas les autres
    assert SCHEMA in fakes.schemas  # son schéma reste, celui qui le calcule en a besoin
    assert [
        r.levelname
        for r in caplog.records
        if r.__dict__.get("event") == "osm_features.import_running"
    ] == ["WARNING"]
    assert not [
        r for r in caplog.records if r.__dict__.get("event") == "osm_features.import_failed"
    ]
    assert [r.bucket_id for r in _compute_runs(engine)] == ["2017"]  # aucun run `failed` créé


def test_pending_retries_a_failed_import(engine, fakes):
    _add_import(engine)
    fakes.grid = set()
    assert osm_compute_features_pending(engine=engine).failed == ["idf/2016"]

    fakes.grid = {"z1", "z2", "z3"}
    assert osm_compute_features_pending(engine=engine).computed == ["idf/2016"]
    (run,) = _compute_runs(engine)
    assert run.status == "success"


def test_pending_filters_on_aoi_and_bucket(engine, fakes):
    _add_import(engine, bucket="2016")
    _add_import(engine, bucket="2017", schema="osm_tmp_idf_2017_cccccccc")
    fakes.schemas.add("osm_tmp_idf_2017_cccccccc")

    assert osm_compute_features_pending(bucket="2017", engine=engine).computed == ["idf/2017"]
    assert osm_compute_features_pending(aoi_label="ara", engine=engine).computed == []
    assert osm_compute_features_pending(aoi_label="idf", engine=engine).computed == ["idf/2016"]


def test_pending_ignores_imports_outside_the_contract(engine, fakes, caplog):
    _add_import(engine, output_ref="not json")
    report = osm_compute_features_pending(engine=engine)
    assert report.computed == [] and report.failed == []
    assert any(r.event == "osm_features.invalid_import" for r in caplog.records)


def test_pending_lets_database_config_errors_through(engine, fakes, monkeypatch):
    from clients import DatabaseConfigError

    _add_import(engine)

    def no_db(*args, **kwargs):
        raise DatabaseConfigError("DATABASE_URL missing")

    monkeypatch.setattr(osm_features, "get_run_status", no_db)
    with pytest.raises(DatabaseConfigError):
        osm_compute_features_pending(engine=engine)
