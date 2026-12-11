"""Tests for clients.osm.features — guards that need no database.

The SQL measures are covered end to end on PostGIS in
`tests/apps/jobs/test_osm_features_postgis.py`.
"""

import pytest
from clients import InvalidSchemaName
from clients.osm import grid_zone_ids, measure_zones


def test_no_zone_means_no_query():
    # `session=None`: any query would blow up.
    assert measure_zones(None, "osm_tmp_idf_2016_0123abcd", []) == []  # type: ignore[arg-type]
    assert grid_zone_ids(None, []) == []  # type: ignore[arg-type]


@pytest.mark.parametrize("schema", ["public", "osm; DROP TABLE zones_hex", "OSM_TMP"])
def test_schema_name_is_validated_before_being_interpolated(schema):
    with pytest.raises(InvalidSchemaName):
        measure_zones(None, schema, ["z1"])  # type: ignore[arg-type]
