"""End-to-end test of compute_species_features_by_zone on a real PostGIS (`TEST_DATABASE_URL`).

Covers what SQLite cannot: the foreign key of `species_features_by_zone` to
`zones_hex`, the `staging` schema and the PostgreSQL types (`timestamptz`,
`EXTRACT`). Replayable on a reused database: everything is keyed on a
dedicated AOI label and Red List version, removed before and after the test.
"""

import datetime
from types import SimpleNamespace

import pytest
from clients import IucnTaxa, JobRun, SpeciesFeaturesByZone, SpeciesOccurrencesRaw, ZonesHex
from clients.db.init_db import init_db
from clients.db.session import get_sessionmaker
from geo import cell_to_polygon, point_to_h3_cell
from sqlalchemy import create_engine, delete, select

import species.features_by_zone as job
from species.features_by_zone import compute_species_features_by_zone

AOI = "e2e-species-39"
RED_LIST = "1900-1"  # fictitious, older than any real version
# Cells in the middle of the Atlantic, at a resolution no AOI uses: `zones_hex` is keyed
# on `zone_id` alone, so they must not collide with a grid or with another test's zones.
RES = 6
ZONE_A = point_to_h3_cell(0.0, -30.0, RES)
ZONE_B = point_to_h3_cell(1.0, -30.0, RES)
OFF_GRID = point_to_h3_cell(2.0, -30.0, RES)  # has occurrences, not in zones_hex
INGESTED = datetime.datetime(2026, 12, 3, 23, 30, tzinfo=datetime.UTC)
SOURCE_VERSION = f"gbif-2026-12-03_iucn-{RED_LIST}_compute-v{job.COMPUTE_VERSION}"


def _cleanup(engine):
    with get_sessionmaker(engine)() as s:
        zones = select(ZonesHex.zone_id).where(ZonesHex.aoi_id == AOI)
        s.execute(delete(SpeciesFeaturesByZone).where(SpeciesFeaturesByZone.zone_id.in_(zones)))
        s.execute(delete(SpeciesOccurrencesRaw).where(SpeciesOccurrencesRaw.aoi_id == AOI))
        s.execute(delete(IucnTaxa).where(IucnTaxa.source_version == RED_LIST))
        s.execute(delete(JobRun).where(JobRun.scope == AOI))
        s.execute(delete(ZonesHex).where(ZonesHex.aoi_id == AOI))
        s.commit()


@pytest.fixture
def engine(postgis_url, monkeypatch):
    eng = create_engine(postgis_url, future=True)
    init_db(eng)
    _cleanup(eng)
    # The AOI label is not in the registry: only its version and resolution are read.
    monkeypatch.setattr(
        job, "load_aoi", lambda label: SimpleNamespace(version="e2e", default_res=RES)
    )
    yield eng
    _cleanup(eng)


def _stage(engine):
    occurrences = [
        (ZONE_A, "Lutra lutra (Linnaeus, 1758)", "2020-03-01"),
        (ZONE_A, "Lutra lutra (Linnaeus, 1758)", "2020-09-01"),
        (ZONE_A, "Vulpes vulpes (Linnaeus, 1758)", "2020-12-31"),
        (ZONE_B, "Acipenser sturio Linnaeus, 1758", "2020-01-01"),
        (ZONE_B, "Lamna nasus (Bonnaterre, 1788)", "2021-01-01"),
        (OFF_GRID, "Lamna nasus (Bonnaterre, 1788)", "2020-06-01"),
    ]
    taxa = [("Lutra lutra", "NT"), ("Acipenser sturio", "CR"), ("Lamna nasus", "VU")]
    with get_sessionmaker(engine)() as s:
        for zone in (ZONE_A, ZONE_B):
            s.add(
                ZonesHex(
                    zone_id=zone,
                    resolution=RES,
                    geom=f"SRID=4326;{cell_to_polygon(zone).wkt}",
                    aoi_id=AOI,
                    aoi_version="e2e",
                )
            )
        for i, (zone, name, day) in enumerate(occurrences):
            s.add(
                SpeciesOccurrencesRaw(
                    gbif_occurrence_id=f"e2e-39-{i}",
                    aoi_id=AOI,
                    event_date=datetime.date.fromisoformat(day),
                    scientific_name=name,
                    decimal_latitude=48.85,
                    decimal_longitude=2.35,
                    zone_id=zone,
                    ingested_at=INGESTED,
                )
            )
        for i, (name, category) in enumerate(taxa):
            s.add(
                IucnTaxa(
                    iucn_taxon_id=-(i + 1),
                    source_version=RED_LIST,
                    scientific_name=name,
                    category=category,
                    assessment_id=i,
                )
            )
        s.commit()


def _features(engine):
    with get_sessionmaker(engine)() as s:
        zones = select(ZonesHex.zone_id).where(ZonesHex.aoi_id == AOI)
        rows = s.scalars(
            select(SpeciesFeaturesByZone).where(SpeciesFeaturesByZone.zone_id.in_(zones))
        ).all()
        return {(r.zone_id, r.period_year): r for r in rows}


def _runs(engine):
    with get_sessionmaker(engine)() as s:
        return [
            (r.bucket_id, r.status)
            for r in s.scalars(select(JobRun).where(JobRun.scope == AOI).order_by(JobRun.bucket_id))
        ]


def test_job_is_idempotent_against_postgres(engine):
    _stage(engine)

    first = compute_species_features_by_zone(AOI, iucn_version=RED_LIST, engine=engine)
    second = compute_species_features_by_zone(AOI, iucn_version=RED_LIST, engine=engine)

    assert (first.computed, first.failed) == ([2020, 2021], [])
    assert (second.computed, second.skipped) == ([], [2020, 2021])
    assert _runs(engine) == [("2020", "success"), ("2021", "success")]

    rows = _features(engine)
    assert set(rows) == {(ZONE_A, 2020), (ZONE_B, 2020), (ZONE_B, 2021)}  # OFF_GRID left out
    assert {r.source_version for r in rows.values()} == {SOURCE_VERSION}
    zone_a = rows[ZONE_A, 2020]
    assert (zone_a.species_total_count, zone_a.species_nt_count) == (2, 1)
    assert (zone_a.species_cr_count, zone_a.species_en_count, zone_a.species_vu_count) == (0, 0, 0)
    assert rows[ZONE_B, 2020].species_cr_count == 1
    assert rows[ZONE_B, 2021].species_vu_count == 1
    assert all(r.vulnerability_weighted_score is None for r in rows.values())
