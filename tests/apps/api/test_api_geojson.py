"""Schemas GeoJSON communs : validation et sortie conformes à la RFC 7946."""

import json

import pytest
from api.geojson import Feature, FeatureCollection
from geo import cell_to_geojson
from pydantic import BaseModel, ValidationError

CELL = "8928308280fffff"


class ZoneProperties(BaseModel):
    score: float


def test_a_zone_feature_collection_serialises_as_geojson():
    geometry = cell_to_geojson(CELL)
    collection = FeatureCollection[ZoneProperties](
        features=[Feature[ZoneProperties](id=CELL, geometry=geometry, properties={"score": 0.4})]
    )

    # Sortie JSON (celle que reçoit le client) : les tuples de `geo` deviennent des listes.
    assert json.loads(collection.model_dump_json()) == {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": CELL,
                "geometry": json.loads(json.dumps(geometry)),
                "properties": {"score": 0.4},
            }
        ],
    }


def test_a_feature_may_have_no_geometry():
    feature = Feature[ZoneProperties](geometry=None, properties=ZoneProperties(score=1))

    assert feature.model_dump()["geometry"] is None


def test_properties_are_validated_by_the_endpoint_model():
    with pytest.raises(ValidationError):
        Feature[ZoneProperties](geometry=None, properties={"score": "élevé"})


@pytest.mark.parametrize(
    "geometry",
    [
        {"type": "Circle", "coordinates": [0, 0]},
        {"type": "Point"},
        {"type": "Point", "coordinates": [0, 0], "crs": "EPSG:2154"},
    ],
)
def test_invalid_geometry_is_rejected(geometry):
    with pytest.raises(ValidationError):
        Feature[ZoneProperties](geometry=geometry, properties={"score": 0})


def test_openapi_schema_names_the_properties_model():
    schema = FeatureCollection[ZoneProperties].model_json_schema()

    assert "ZoneProperties" in str(schema)
