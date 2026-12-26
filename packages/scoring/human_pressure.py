"""Sous-indice de pression humaine : intensité de l'occupation humaine d'une zone."""

from collections.abc import Callable, Mapping

from geo import H3Cell

from scoring.features import OsmFeatures, SatelliteFeatures
from scoring.normalization import normalize_all
from scoring.result import SubIndexResult
from scoring.weighting import weighted_mean

HUMAN_PRESSURE_WEIGHTS: dict[str, float] = {
    "building_area_ratio": 0.30,
    "road_density_major": 0.20,
    "road_density_all": 0.10,
    "urban_landuse_ratio": 0.20,
    "ndbi": 0.20,
}

_EXTRACTORS: dict[str, Callable[[OsmFeatures, SatelliteFeatures], float | None]] = {
    "building_area_ratio": lambda osm, _: osm.building_area_ratio,
    "road_density_major": lambda osm, _: osm.road_density_major,
    "road_density_all": lambda osm, _: osm.road_density_all,
    "urban_landuse_ratio": lambda osm, _: osm.urban_landuse_ratio,
    "ndbi": lambda _, sat: sat.usable_ndbi,
}


def human_pressure(
    osm: Mapping[H3Cell, OsmFeatures],
    satellite: Mapping[H3Cell, SatelliteFeatures],
) -> SubIndexResult:
    """Pression humaine de chaque zone du lot.

    Chaque indicateur est normalisé min-max sur le lot, puis :
    `0.30 × bâti + 0.20 × routes majeures + 0.10 × toutes routes + 0.20 × urbain + 0.20 × NDBI`,
    poids renormalisés sur les indicateurs présents. Une zone absente d'une des deux
    sources n'a simplement pas ses indicateurs ; le NDBI d'une ligne `is_valid_data = false`
    est ignoré.
    """
    zones = list(dict.fromkeys([*osm, *satellite]))
    empty_osm, empty_sat = OsmFeatures(), SatelliteFeatures()
    normalized: dict[str, dict[H3Cell, float | None]] = {}
    result_bounds = {}
    for name, extract in _EXTRACTORS.items():
        raw = {z: extract(osm.get(z, empty_osm), satellite.get(z, empty_sat)) for z in zones}
        normalized[name], result_bounds[name] = normalize_all(raw)

    scores = {
        zone: weighted_mean(
            [(weight, normalized[name][zone]) for name, weight in HUMAN_PRESSURE_WEIGHTS.items()]
        )
        for zone in zones
    }
    return SubIndexResult(scores=scores, bounds=result_bounds)
