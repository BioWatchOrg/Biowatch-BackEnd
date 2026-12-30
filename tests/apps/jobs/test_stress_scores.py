"""Tests de jobs.pipelines.stress_scores (#46), sur SQLite.

Les vraies requêtes, `job_run`, `upsert` et `packages/scoring` tournent ; seule `zones_hex`
est une table simple (sa géométrie demande PostGIS). Clés étrangères et types PostgreSQL :
`test_stress_scores_postgis.py`.
"""

import datetime
import json
from types import SimpleNamespace

import pytest
from clients import (
    JobAlreadyRunning,
    JobRun,
    JobRunZoneError,
    OsmFeaturesByZone,
    SatelliteFeaturesByZone,
    SpeciesFeaturesByZone,
    StressScoreByZone,
)
from clients.db.session import get_sessionmaker
from sqlalchemy import create_engine, delete, select, text, update

import jobs.definitions as definitions
import jobs.pipelines.stress_scores as job
from jobs.cli import build_parser
from jobs.pipelines.stress_scores import StressScoreError, compute_stress_scores

ZONES = [f"z{i:02d}" for i in range(12)]  # >= MIN_BATCH_SIZE : la dynamique est calculable
T0 = datetime.datetime(2026, 12, 29, 12, 0, tzinfo=datetime.UTC)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path}/main.db", future=True)
    for model in (
        JobRun,
        JobRunZoneError,
        OsmFeaturesByZone,
        SatelliteFeaturesByZone,
        SpeciesFeaturesByZone,
        StressScoreByZone,
    ):
        model.__table__.create(eng)
    with eng.begin() as conn:
        conn.execute(
            text("CREATE TABLE zones_hex (zone_id TEXT PRIMARY KEY, resolution INT, aoi_id TEXT)")
        )
        for zone in ZONES:
            conn.execute(text("INSERT INTO zones_hex VALUES (:z, 8, 'idf')"), {"z": zone})
        conn.execute(text("INSERT INTO zones_hex VALUES ('other', 8, 'bre')"))
    monkeypatch.setattr(job, "load_aoi", lambda label: SimpleNamespace(version="v1", default_res=8))
    return eng


def _add(engine, *rows):
    with get_sessionmaker(engine)() as s:
        s.add_all(rows)
        s.commit()


def _satellite(bucket, ndvi_of, zones=ZONES, version="2.0.0", at=T0):
    return [
        SatelliteFeaturesByZone(
            zone_id=z,
            bucket_id=bucket,
            source_version=version,
            ndvi=ndvi_of(i),
            ndbi=0.0,
            is_valid_data=True,
            computed_at=at,
        )
        for i, z in enumerate(zones)
    ]


def _osm(year, zones=ZONES, version="osm-1", at=T0, ratio=lambda i: i / 11):
    return [
        OsmFeaturesByZone(
            zone_id=z,
            bucket_id=str(year),
            source_version=version,
            building_area_ratio=ratio(i),
            road_density_major=ratio(i),
            road_density_all=ratio(i),
            urban_landuse_ratio=ratio(i),
            computed_at=at,
        )
        for i, z in enumerate(zones)
    ]


def _species(year, zones=ZONES[1:], version="gbif-1", at=T0, cr=lambda i: i):
    return [
        SpeciesFeaturesByZone(
            zone_id=z,
            period_year=year,
            source_version=version,
            species_total_count=20,
            species_cr_count=cr(i),
            species_en_count=0,
            species_vu_count=0,
            species_nt_count=0,
            computed_at=at,
        )
        for i, z in enumerate(zones)
    ]


@pytest.fixture
def seeded(engine):
    """2025 complète ; 2024 sans référence satellite. z00 n'a pas d'observation GBIF."""
    _add(
        engine,
        *_satellite("2024-05", lambda i: 0.8),
        *_satellite("2025-05", lambda i: 0.8 if i else 0.3),  # z00 perd sa végétation
        *_satellite("2025-06", lambda i: 0.1),  # un autre mois ne doit pas être lu
        *_osm(2024),
        *_osm(2025),
        *_species(2024),
        *_species(2025),
    )
    return engine


def _scores(engine, year="2025"):
    with get_sessionmaker(engine)() as s:
        rows = s.scalars(select(StressScoreByZone).where(StressScoreByZone.bucket_id == year))
        return {(r.zone_id, r.score_method): r for r in rows}


def _runs(engine):
    with get_sessionmaker(engine)() as s:
        return list(s.scalars(select(JobRun).order_by(JobRun.started_at)))


def test_scores_every_zone_of_the_aoi_for_complete_years_only(seeded):
    report = compute_stress_scores("idf", engine=seeded)

    assert (report.computed, report.failed) == ([2025], [])
    assert report.incomplete == {2024: ["satellite_reference"]}
    scores = _scores(seeded)
    assert sorted(zone for zone, _ in scores) == ZONES  # ni zone oubliée, ni zone d'une autre AOI
    assert _scores(seeded, "2024") == {}


def test_values_come_from_may_its_reference_and_the_scoring_package(seeded):
    compute_stress_scores("idf", engine=seeded)
    scores = _scores(seeded)

    lost = scores["z00", "m1_weighted"]
    assert lost.score_human_pressure == 0
    assert lost.score_vegetation == pytest.approx(1)  # état 1, perte 1
    assert lost.score_dynamic == pytest.approx(0.5)  # baisse de NDVI, NDBI stable
    assert lost.score_biodiversity is None  # pas d'observation : inconnu, pas 0
    assert lost.score_protection is None
    # Biodiversité retirée, poids renormalisés : (0.4 x 0 + 0.3 x 1) / 0.7
    assert lost.score_global == pytest.approx(0.3 / 0.7)

    urban = scores["z11", "m1_weighted"]
    # NDBI constant : 0 x 0.2 ; le reste de la pression humaine vaut 1.
    assert urban.score_human_pressure == pytest.approx(0.8)
    assert urban.score_vegetation == pytest.approx(0)
    assert urban.score_biodiversity == pytest.approx(1)
    assert urban.score_global == pytest.approx(0.4 * 0.8 + 0.3)


def test_a_second_launch_skips_and_does_not_duplicate(seeded):
    compute_stress_scores("idf", engine=seeded)
    before = {key: row.computed_at for key, row in _scores(seeded).items()}
    report = compute_stress_scores("idf", engine=seeded)

    assert (report.computed, report.skipped) == ([], [2025])
    assert {key: row.computed_at for key, row in _scores(seeded).items()} == before
    assert [run.status for run in _runs(seeded)] == ["success"]


def test_a_recomputed_source_with_the_same_version_recomputes_the_year(seeded):
    """Mois satellite incomplet puis relancé : même source_version, autres données."""
    compute_stress_scores("idf", engine=seeded)
    with get_sessionmaker(seeded)() as s:
        s.execute(
            update(SatelliteFeaturesByZone)
            .where(SatelliteFeaturesByZone.bucket_id == "2025-05")
            .values(ndvi=0.8, computed_at=T0 + datetime.timedelta(days=1))
        )
        s.commit()
    report = compute_stress_scores("idf", engine=seeded)

    assert report.computed == [2025]
    scores = _scores(seeded)
    assert len(scores) == len(ZONES)  # mis à jour en place
    assert scores["z00", "m1_weighted"].score_dynamic == 0
    assert scores["z00", "m1_weighted"].run_id == _runs(seeded)[-1].run_id


def test_only_the_latest_version_of_a_source_is_read(seeded):
    """ADR-014 : une zone absente du dernier fetch ne garde pas les comptes de l'ancien."""
    later = T0 + datetime.timedelta(days=1)
    _add(seeded, *_species(2025, zones=ZONES[2:], version="gbif-2", at=later))
    compute_stress_scores("idf", engine=seeded)
    assert _scores(seeded)["z01", "m1_weighted"].score_biodiversity is None


@pytest.mark.parametrize("years", [[2025], None])
def test_the_reference_must_come_from_the_same_extraction_version(engine, years):
    _add(
        engine,
        *_satellite("2024-05", lambda i: 0.8, version="1.0.0"),
        *_satellite("2025-05", lambda i: 0.8),
        *_osm(2025),
        *_species(2025),
    )
    if years:
        with pytest.raises(StressScoreError, match="2025 sans satellite_reference"):
            compute_stress_scores("idf", years, engine=engine)
    else:
        report = compute_stress_scores("idf", engine=engine)
        assert report.incomplete[2025] == ["satellite_reference"]
        assert report.computed == []
    assert _scores(engine) == {}


@pytest.mark.parametrize(
    ("model", "source"),
    [(SatelliteFeaturesByZone, "satellite"), (OsmFeaturesByZone, "osm")],
)
def test_a_source_covering_too_few_zones_makes_the_year_incomplete(seeded, model, source):
    """Mois satellite `partial` : les zones de la tuile illisible n'ont aucune ligne."""
    with get_sessionmaker(seeded)() as s:
        s.execute(
            delete(model).where(
                model.bucket_id.in_(["2025", "2025-05"]), model.zone_id.in_(ZONES[:3])
            )
        )
        s.commit()
    report = compute_stress_scores("idf", engine=seeded)
    assert report.computed == []
    assert report.incomplete[2025] == [f"{source} (75.0% des zones)"]


def test_a_few_missing_zones_are_tolerated(seeded, monkeypatch):
    """Une zone OSM en échec définitif (ADR-010) ne bloque pas l'année."""
    monkeypatch.setattr(job, "MIN_COVERAGE", 0.9)  # 11 zones sur 12
    with get_sessionmaker(seeded)() as s:
        s.execute(delete(OsmFeaturesByZone).where(OsmFeaturesByZone.zone_id == "z05"))
        s.commit()
    assert compute_stress_scores("idf", engine=seeded).computed == [2025]
    scores = _scores(seeded)
    assert len(scores) == len(ZONES)
    # Pression humaine tirée du seul NDBI satellite, constant ici.
    assert scores["z05", "m1_weighted"].score_human_pressure == 0


def test_species_may_cover_few_zones(seeded):
    """Sans observation, une zone n'a pas de ligne : ce n'est pas une source incomplète."""
    with get_sessionmaker(seeded)() as s:
        s.execute(delete(SpeciesFeaturesByZone).where(SpeciesFeaturesByZone.zone_id != "z11"))
        s.commit()
    assert compute_stress_scores("idf", engine=seeded).computed == [2025]


def test_methods_are_stored_side_by_side(seeded):
    compute_stress_scores("idf", engine=seeded)
    report = compute_stress_scores("idf", method="m3_temporal", engine=seeded)
    assert report.computed == [2025]
    scores = _scores(seeded)
    assert len(scores) == 2 * len(ZONES)
    m1, m3 = scores["z00", "m1_weighted"], scores["z00", "m3_temporal"]
    assert m3.score_global == pytest.approx(0.7 * m1.score_global + 0.3 * m1.score_dynamic)


def test_an_explicit_incomplete_year_is_refused_before_any_run(seeded):
    with get_sessionmaker(seeded)() as s:
        s.execute(delete(SpeciesFeaturesByZone).where(SpeciesFeaturesByZone.period_year == 2025))
        s.commit()
    with pytest.raises(StressScoreError, match="2025 sans species"):
        compute_stress_scores("idf", [2025], engine=seeded)
    assert _runs(seeded) == []


def test_a_single_year_with_a_missing_source_is_refused_before_any_run(seeded):
    with get_sessionmaker(seeded)() as s:
        inputs = job.resolve_year(s, "idf", 8, 2024)
    with pytest.raises(StressScoreError, match=r"2024 .*\(satellite_reference\)"):
        job.compute_stress_scores_for_year("idf", 2024, inputs, engine=seeded)
    assert _runs(seeded) == []


def test_no_complete_year_is_a_warning_not_an_error(engine, caplog):
    assert compute_stress_scores("idf", engine=engine).incomplete == {}  # aucun mois de mai
    _add(engine, *_satellite("2025-05", lambda i: 0.8))
    report = compute_stress_scores("idf", engine=engine)

    assert report.incomplete == {2025: ["osm", "satellite_reference", "species"]}
    events = [r for r in caplog.records if r.event == "stress_scores.nothing_to_compute"]
    assert [r.levelname for r in events] == ["WARNING", "WARNING"]
    assert _runs(engine) == []


def test_the_scheduled_job_exits_0_when_no_year_is_complete(engine, monkeypatch):
    """Sinon l'unité systemd passerait en échec tous les mois."""
    monkeypatch.setattr(
        definitions,
        "compute_stress_scores",
        lambda **kwargs: compute_stress_scores(**kwargs, engine=engine),
    )
    _add(engine, *_satellite("2025-05", lambda i: 0.8))
    args = build_parser().parse_args(["compute_stress_scores_monthly"])
    args._run(args)  # pas de SystemExit


def test_a_missing_grid_is_an_error(engine):
    with pytest.raises(StressScoreError, match="generate_h3_grid"):
        compute_stress_scores("unknown", engine=engine)


def test_a_failed_year_writes_nothing_and_does_not_stop_the_others(seeded, monkeypatch):
    _add(seeded, *_satellite("2023-05", lambda i: 0.8))  # 2024 devient complète
    real = job.compute_sub_indices
    calls = []

    def flaky(zones, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real(zones, **kwargs)

    monkeypatch.setattr(job, "compute_sub_indices", flaky)
    report = compute_stress_scores("idf", engine=seeded)
    assert (report.failed, report.computed) == ([2024], [2025])
    assert _scores(seeded, "2024") == {}

    retry = compute_stress_scores("idf", engine=seeded)
    assert (retry.computed, retry.skipped) == ([2024], [2025])


def test_a_year_running_elsewhere_is_reported_apart(seeded, monkeypatch):
    def locked(*args, **kwargs):
        raise JobAlreadyRunning("key")

    monkeypatch.setattr(job, "job_run", locked)
    report = compute_stress_scores("idf", engine=seeded)
    assert (report.running, report.failed) == ([2025], [])


def test_the_run_records_its_sources_and_normalization_bounds(seeded):
    compute_stress_scores("idf", engine=seeded)
    trace = json.loads(_runs(seeded)[0].output_ref)
    assert trace["sources"]["satellite"].startswith("2025-05@2.0.0@")
    assert trace["sources"]["satellite_reference"].startswith("2024-05@2.0.0@")
    assert trace["bounds"]["vegetation.ndvi"] == [0.3, 0.8]
