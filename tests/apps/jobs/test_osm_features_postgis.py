"""End-to-end test of the OSM compute job on a real PostGIS (`TEST_DATABASE_URL`).

A fake import (#35) is staged by hand: one `job_runs` row in `success` and an
`osm_tmp_*` schema with the tables of `style.lua`. Objects are drawn in
Lambert-93 around the centroid of a Paris H3 cell, then stored in EPSG:4326
like osm2pgsql does, so the expected measures are known in metres.

Replayable on a reused database: everything is keyed on a dedicated bucket
(`2099`) and removed before and after the test.
"""

import datetime
import json
import uuid

import pytest
from clients import JobRun, OsmFeaturesByZone, ZonesHex
from clients.db.init_db import init_db
from clients.db.session import get_sessionmaker
from geo import cell_to_polygon, point_to_h3_cell
from sqlalchemy import create_engine, delete, select, text

from jobs.pipelines import osm_features
from jobs.pipelines.osm_features import osm_compute_features_pending

BUCKET = "2099"
SCHEMA = "osm_tmp_idf_2099_e2e00038"
IMPORT_SV = "e2e-test_style-v1"
RES = 8
BUSY = point_to_h3_cell(48.8566, 2.3522, RES)  # Paris centre
EMPTY = point_to_h3_cell(48.70, 2.10, RES)  # another cell, no OSM object in it


def _cleanup(engine):
    with get_sessionmaker(engine)() as s:
        s.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        s.execute(delete(OsmFeaturesByZone).where(OsmFeaturesByZone.bucket_id == BUCKET))
        s.execute(delete(JobRun).where(JobRun.bucket_id == BUCKET))
        s.commit()


def _stage_import(engine):
    """Zones, the import's `job_runs` row and its schema, as #35 leaves them."""
    with get_sessionmaker(engine)() as s:
        for zone in (BUSY, EMPTY):
            if s.get(ZonesHex, zone) is None:
                s.add(
                    ZonesHex(
                        zone_id=zone,
                        resolution=RES,
                        geom=f"SRID=4326;{cell_to_polygon(zone).wkt}",
                        aoi_id="idf",
                        aoi_version="e2e",
                    )
                )
        s.add(
            JobRun(
                run_id=uuid.uuid4(),
                job_name="osm_import_snapshot",
                scope="region:idf",
                bucket_id=BUCKET,
                status="success",
                started_at=datetime.datetime.now(datetime.UTC),
                idempotency_key=f"e2e-osm-import-{BUCKET}",
                output_ref=json.dumps({"schema": SCHEMA, "source_version": IMPORT_SV}),
            )
        )
        s.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        s.flush()
        s.execute(
            text(
                f"""
                CREATE TABLE {SCHEMA}.buildings (building text NOT NULL,
                    geom geometry(MultiPolygon, 4326) NOT NULL);
                CREATE TABLE {SCHEMA}.roads (highway text NOT NULL, is_major boolean NOT NULL,
                    geom geometry(LineString, 4326) NOT NULL);
                CREATE TABLE {SCHEMA}.landuse (landuse text NOT NULL,
                    geom geometry(MultiPolygon, 4326) NOT NULL);
                CREATE INDEX ON {SCHEMA}.buildings USING gist (geom);
                CREATE INDEX ON {SCHEMA}.roads USING gist (geom);
                CREATE INDEX ON {SCHEMA}.landuse USING gist (geom);
                """
            )
        )
        for insert in (
            f"INSERT INTO {SCHEMA}.buildings SELECT 'yes', ST_Multi(ST_Transform(g, 4326)) "
            "FROM box WHERE name LIKE 'b%'",
            f"INSERT INTO {SCHEMA}.landuse SELECT 'industrial', ST_Multi(ST_Transform(g, 4326)) "
            "FROM box WHERE name LIKE 'l%'",
            f"INSERT INTO {SCHEMA}.roads SELECT 'primary', is_major, ST_Transform(g, 4326) "
            "FROM line",
        ):
            s.execute(text(_OBJECTS + insert), {"zone": BUSY})
        s.commit()


# Objects drawn in metres around the centroid of BUSY (hexagon inradius ~ 400 m).
_OBJECTS = """
WITH c AS (
    SELECT ST_X(p) AS x, ST_Y(p) AS y FROM (
        SELECT ST_Centroid(ST_Transform(geom, 2154)) AS p FROM zones_hex WHERE zone_id = :zone
    ) t
),
box AS (
    SELECT name, ST_MakeEnvelope(c.x + x0, c.y + y0, c.x + x1, c.y + y1, 2154) AS g
    FROM c, (VALUES
        -- two overlapping 100 x 100 m buildings: union = 150 x 100 m
        ('b1', -50, -50, 50, 50), ('b2', 0, -50, 100, 50),
        -- two landuses both covering the whole cell: ratio 1, not 2
        ('l1', -5000, -5000, 5000, 5000), ('l2', -4000, -4000, 4000, 4000)
    ) v(name, x0, y0, x1, y1)
),
line AS (
    SELECT is_major, ST_SetSRID(
        ST_MakeLine(ST_MakePoint(c.x + x0, c.y + y0), ST_MakePoint(c.x + x1, c.y + y1)), 2154
    ) AS g
    FROM c, (VALUES
        (true, -100, 0, 100, 0),        -- major, 200 m inside the cell
        (false, 0, -100, 0, 100),       -- minor, 200 m inside the cell
        (true, 3000, 3000, 3500, 3000)  -- major, outside the cell
    ) v(is_major, x0, y0, x1, y1)
)
"""


@pytest.fixture
def engine(postgis_url, monkeypatch):
    eng = create_engine(postgis_url, future=True)
    init_db(eng)
    _cleanup(eng)
    # The AOI is the whole IDF: restrict it to the two staged cells.
    monkeypatch.setattr(osm_features, "compute_h3_cells", lambda aoi, res: [BUSY, EMPTY])
    yield eng
    _cleanup(eng)


def _rows(engine) -> dict[str, OsmFeaturesByZone]:
    with get_sessionmaker(engine)() as s:
        rows = s.scalars(select(OsmFeaturesByZone).where(OsmFeaturesByZone.bucket_id == BUCKET))
        return {r.zone_id: r for r in rows}


def _schema_exists(engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.scalar(
                text("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = :n)"),
                {"n": SCHEMA},
            )
        )


def test_compute_measures_in_lambert93_upserts_and_drops_the_schema(engine):
    _stage_import(engine)
    with engine.connect() as conn:
        cell_km2 = (
            conn.scalar(
                text("SELECT ST_Area(ST_Transform(geom, 2154)) FROM zones_hex WHERE zone_id = :z"),
                {"z": BUSY},
            )
            / 1e6
        )

    report = osm_compute_features_pending(bucket=BUCKET, engine=engine)

    assert report.computed == [f"idf/{BUCKET}"]
    rows = _rows(engine)
    busy, empty = rows[BUSY], rows[EMPTY]
    assert busy.source_version == f"{IMPORT_SV}_compute-v1"
    # Overlapping buildings merged before measuring: 150 x 100 m, not 2 x 100 x 100 m.
    assert busy.building_area_ratio == pytest.approx(15_000 / (cell_km2 * 1e6), rel=1e-3)
    # Two landuses over the whole cell: merged then clipped → exactly the cell.
    assert busy.urban_landuse_ratio == pytest.approx(1.0, rel=1e-6)
    # m/km²; the road outside the cell is not counted.
    assert busy.road_density_major == pytest.approx(200 / cell_km2, rel=1e-3)
    assert busy.road_density_all == pytest.approx(400 / cell_km2, rel=1e-3)
    assert (
        empty.building_area_ratio,
        empty.urban_landuse_ratio,
        empty.road_density_major,
        empty.road_density_all,
    ) == (0, 0, 0, 0)
    assert not _schema_exists(engine)

    # Next timer: nothing left to do, no duplicate.
    again = osm_compute_features_pending(bucket=BUCKET, engine=engine)
    assert again.computed == [] and again.missing_schema == []
    assert len(_rows(engine)) == 2
