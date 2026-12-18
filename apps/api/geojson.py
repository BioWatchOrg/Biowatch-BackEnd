"""Schemas Pydantic des réponses GeoJSON (RFC 7946), communs aux endpoints métier.

Génériques sur les propriétés : chaque endpoint déclare le modèle de ses
`properties` et obtient un schéma OpenAPI précis.

    class ZoneProperties(BaseModel):
        score: float

    @router.get("/zones/at-risk", response_model=FeatureCollection[ZoneProperties])

La géométrie reste celle que produit `geo` (`geo.cell_to_geojson`, dict GeoJSON
en EPSG:4326) : seuls son `type` et la présence de `coordinates` sont validés,
la forme des coordonnées est la responsabilité de `geo`.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

GeometryType = Literal[
    "Point",
    "MultiPoint",
    "LineString",
    "MultiLineString",
    "Polygon",
    "MultiPolygon",
]


class Geometry(BaseModel):
    """Géométrie GeoJSON (hors `GeometryCollection`, que BioWatch ne produit pas)."""

    model_config = ConfigDict(extra="forbid")

    type: GeometryType
    coordinates: list[Any]


class Feature[PropertiesT: BaseModel](BaseModel):
    """Une entité GeoJSON : une zone H3, un site... `id` = `zone_id` pour une zone."""

    type: Literal["Feature"] = "Feature"
    id: str | None = None
    geometry: Geometry | None
    properties: PropertiesT


class FeatureCollection[PropertiesT: BaseModel](BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[Feature[PropertiesT]]
