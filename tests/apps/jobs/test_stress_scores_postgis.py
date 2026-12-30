"""compute_stress_scores de bout en bout sur un vrai PostGIS (`TEST_DATABASE_URL`).

Couvre ce que SQLite ne voit pas : clés étrangères vers `zones_hex` et `job_runs`, types
`timestamptz`. Rejouable : tout est rattaché à une AOI dédiée, supprimée avant et après.
"""

from types import SimpleNamespace

import pytest
from clients import (
    JobRun,
    OsmFeaturesByZone,
    SatelliteFeaturesByZone,
    SpeciesFeaturesByZone,
    StressScoreByZone,
    ZonesHex,
)
from clients.db.init_db import init_db
from clients.db.session import get_sessionmaker
from geo import cell_to_polygon, point_to_h3_cell
from sqlalchemy import create_engine, delete, select

import jobs.pipelines.stress_scores as job
from jobs.pipelines.stress_scores import compute_stress_scores

AOI = "e2e-scores-46"
RES = 6
# Au milieu de l'Atlantique, loin des zones des autres tests.
ZONES = [point_to_h3_cell(float(i), -35.0, RES) for i in range(3)]


def _cleanup(engine):
    with get_sessionmaker(engine)() as s:
        zones = select(ZonesHex.zone_id).where(ZonesHex.aoi_id == AOI)
        for model in (
            StressScoreByZone,
            OsmFeaturesByZone,
            SatelliteFeaturesByZone,
            SpeciesFeaturesByZone,
        ):
            s.execute(delete(model).where(model.zone_id.in_(zones)))
        s.execute(delete(JobRun).where(JobRun.scope == AOI))
        s.execute(delete(ZonesHex).where(ZonesHex.aoi_id == AOI))
        s.commit()


@pytest.fixture
def engine(postgis_url, monkeypatch):
    eng = create_engine(postgis_url, future=True)
    init_db(eng)
    _cleanup(eng)
    monkeypatch.setattr(
        job, "load_aoi", lambda label: SimpleNamespace(version="e2e", default_res=RES)
    )
    yield eng
    _cleanup(eng)


def test_job_is_idempotent_against_postgres(engine):
    with get_sessionmaker(engine)() as s:
        for zone in ZONES:
            s.add(
                ZonesHex(
                    zone_id=zone,
                    resolution=RES,
                    geom=f"SRID=4326;{cell_to_polygon(zone).wkt}",
                    aoi_id=AOI,
                    aoi_version="e2e",
                )
            )
        s.flush()
        for i, zone in enumerate(ZONES):
            for bucket, ndvi in (("2024-05", 0.8), ("2025-05", 0.8 - 0.2 * i)):
                s.add(
                    SatelliteFeaturesByZone(
                        zone_id=zone, bucket_id=bucket, source_version="2.0.0", ndvi=ndvi, ndbi=0.1
                    )
                )
            s.add(
                OsmFeaturesByZone(
                    zone_id=zone, bucket_id="2025", source_version="v1", building_area_ratio=i / 2
                )
            )
        s.add(
            SpeciesFeaturesByZone(
                zone_id=ZONES[0],
                period_year=2025,
                source_version="v1",
                species_cr_count=1,
                species_en_count=0,
                species_vu_count=0,
                species_nt_count=0,
            )
        )
        s.commit()

    first = compute_stress_scores(AOI, engine=engine)
    second = compute_stress_scores(AOI, engine=engine)

    assert (first.computed, first.failed) == ([2025], [])
    assert (second.computed, second.skipped) == ([], [2025])
    with get_sessionmaker(engine)() as s:
        run = s.scalars(select(JobRun).where(JobRun.scope == AOI)).one()
        rows = s.scalars(
            select(StressScoreByZone).where(StressScoreByZone.zone_id.in_(ZONES))
        ).all()
    assert run.status == "success"
    assert len(rows) == 3
    assert {row.run_id for row in rows} == {run.run_id}
    by_zone = {row.zone_id: row for row in rows}
    assert by_zone[ZONES[2]].score_vegetation == pytest.approx(1)
    assert by_zone[ZONES[2]].score_biodiversity is None
