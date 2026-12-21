"""
Raw OSM measures per H3 zone, computed in PostGIS from an `osm_tmp_*` schema (ticket #38).

The imported schema (#35) holds `buildings`, `roads` and `landuse` in EPSG:4326
with the GIST indexes created by osm2pgsql. Everything is measured in SQL: an
IDF import is ~3.3 M buildings, far too much to bring into Python.

- Candidate objects are found in EPSG:4326 (`ST_Intersects`, served by the
  osm2pgsql spatial indexes); each hexagon is reprojected to EPSG:2154 once per
  query (`cells` CTE), then objects are clipped and measured in metres.
- Polygons are merged (`ST_Union`) per cell before measuring, so overlapping
  buildings or landuse areas are never counted twice (a ratio stays <= 1).
- Road lengths are summed as is: two carriageways are two real roads.

Metric projection: EPSG:2154 (Lambert-93) is hard-coded. It is valid for
metropolitan France only, which is all the AOI registry holds today (the
mainland regions of `GEOFABRIK_REGIONS`). An overseas AOI would need its own
local projection (e.g. EPSG:2972 for Guyane) before being computed here.

This module only measures (m², m). Turning measures into ratios and densities
is the compute job's business (`jobs.pipelines.osm_features`).
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db.schemas import validate_schema_name

# Tables written by `style.lua` (#35) in the temporary schema.
OSM_TABLES = ("buildings", "roads", "landuse")


@dataclass(frozen=True)
class ZoneMeasures:
    """Raw measures of one H3 cell, in EPSG:2154 units (m², m)."""

    zone_id: str
    cell_area_m2: float
    building_area_m2: float
    landuse_area_m2: float
    road_length_major_m: float
    road_length_all_m: float


_MEASURE_SQL = """
WITH cells AS MATERIALIZED (
    SELECT zone_id, geom AS geom_wgs84, ST_Transform(geom, 2154) AS geom_l93
    FROM zones_hex
    WHERE zone_id = ANY(:zone_ids)
)
SELECT
    c.zone_id,
    ST_Area(c.geom_l93) AS cell_area_m2,
    COALESCE(b.area_m2, 0) AS building_area_m2,
    COALESCE(l.area_m2, 0) AS landuse_area_m2,
    COALESCE(r.major_m, 0) AS road_length_major_m,
    COALESCE(r.all_m, 0) AS road_length_all_m
FROM cells c
LEFT JOIN LATERAL (
    SELECT ST_Area(ST_Intersection(ST_Union(ST_Transform(x.geom, 2154)), c.geom_l93)) AS area_m2
    FROM {schema}.buildings x
    WHERE ST_Intersects(x.geom, c.geom_wgs84)
) b ON true
LEFT JOIN LATERAL (
    SELECT ST_Area(ST_Intersection(ST_Union(ST_Transform(x.geom, 2154)), c.geom_l93)) AS area_m2
    FROM {schema}.landuse x
    WHERE ST_Intersects(x.geom, c.geom_wgs84)
) l ON true
LEFT JOIN LATERAL (
    SELECT
        SUM(s.length_m) FILTER (WHERE s.is_major) AS major_m,
        SUM(s.length_m) AS all_m
    FROM (
        SELECT x.is_major, ST_Length(ST_Intersection(ST_Transform(x.geom, 2154), c.geom_l93))
            AS length_m
        FROM {schema}.roads x
        WHERE ST_Intersects(x.geom, c.geom_wgs84)
    ) s
) r ON true
ORDER BY c.zone_id
"""


def measure_zones(session: Session, schema: str, zone_ids: Sequence[str]) -> list[ZoneMeasures]:
    """
    Measure the OSM objects of `schema` inside each zone of `zone_ids`.

    Only zones present in `zones_hex` are returned (sorted by `zone_id`). A
    zone without any OSM object gets zeros, not a missing row: "no building"
    is a measure. Runs in the caller's session; wrap the call in a savepoint
    (`session.begin_nested()`) to survive a failing batch.
    """
    validate_schema_name(schema)
    if not zone_ids:
        return []
    result = session.execute(text(_MEASURE_SQL.format(schema=schema)), {"zone_ids": list(zone_ids)})
    return [
        ZoneMeasures(
            zone_id=row.zone_id,
            cell_area_m2=float(row.cell_area_m2),
            building_area_m2=float(row.building_area_m2),
            landuse_area_m2=float(row.landuse_area_m2),
            road_length_major_m=float(row.road_length_major_m),
            road_length_all_m=float(row.road_length_all_m),
        )
        for row in result
    ]


def grid_zone_ids(session: Session, zone_ids: Sequence[str]) -> list[str]:
    """The subset of `zone_ids` present in `zones_hex` (sorted)."""
    if not zone_ids:
        return []
    return list(
        session.scalars(
            text("SELECT zone_id FROM zones_hex WHERE zone_id = ANY(:zone_ids) ORDER BY zone_id"),
            {"zone_ids": list(zone_ids)},
        )
    )
