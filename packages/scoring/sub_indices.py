"""Point d'entrée du job de scoring : tous les sous-indices d'un lot de zones."""

from collections.abc import Mapping
from dataclasses import dataclass

from geo import H3Cell

from scoring.biodiversity import biodiversity
from scoring.dynamic import dynamic
from scoring.features import OsmFeatures, SatelliteFeatures, SpeciesFeatures
from scoring.human_pressure import human_pressure
from scoring.normalization import Bounds
from scoring.vegetation import vegetation

# Version des formules des sous-indices : à incrémenter dès qu'une formule, un poids ou
# une règle de valeur manquante change, pour distinguer les scores calculés avant/après.
SUB_INDICES_VERSION = "1"


@dataclass(frozen=True)
class SubIndices:
    """Sous-indices d'une zone, dans [0, 1] ou `None` (aucune donnée exploitable).

    Les champs portent les noms des colonnes de `stress_score_by_zone`.
    `score_protection` reste `None` tant que le sous-indice de protection (V1) n'existe pas.
    """

    score_human_pressure: float | None
    score_vegetation: float | None
    score_biodiversity: float | None
    score_dynamic: float | None
    score_protection: float | None = None


@dataclass(frozen=True)
class SubIndicesBatch:
    """Sous-indices par zone, et bornes de normalisation par `sous-indice.indicateur`."""

    by_zone: dict[H3Cell, SubIndices]
    bounds: dict[str, Bounds | None]


def compute_sub_indices(
    zones: list[H3Cell],
    *,
    osm: Mapping[H3Cell, OsmFeatures],
    satellite: Mapping[H3Cell, SatelliteFeatures],
    satellite_reference: Mapping[H3Cell, SatelliteFeatures],
    species: Mapping[H3Cell, SpeciesFeatures],
    protection: Mapping[H3Cell, float | None] | None = None,
) -> SubIndicesBatch:
    """Calcule les sous-indices de `zones` (un lot = une AOI × un bucket).

    Les features des autres zones éventuellement présentes dans les mappings sont
    ignorées : seules `zones` servent à la normalisation. Une zone sans feature pour une
    source obtient `None` sur les sous-indices de cette source.
    `satellite_reference` = mêmes zones, même période un an plus tôt.
    """

    def restrict[T](features: Mapping[H3Cell, T]) -> dict[H3Cell, T]:
        return {zone: features[zone] for zone in zones if zone in features}

    satellite_now = {zone: satellite.get(zone, SatelliteFeatures()) for zone in zones}
    reference = restrict(satellite_reference)
    results = {
        "human_pressure": human_pressure(restrict(osm), restrict(satellite)),
        "vegetation": vegetation(satellite_now, reference),
        "biodiversity": biodiversity(restrict(species)),
        "dynamic": dynamic(satellite_now, reference),
    }
    protection = protection or {}
    by_zone = {
        zone: SubIndices(
            score_human_pressure=results["human_pressure"].scores.get(zone),
            score_vegetation=results["vegetation"].scores.get(zone),
            score_biodiversity=results["biodiversity"].scores.get(zone),
            score_dynamic=results["dynamic"].scores.get(zone),
            score_protection=protection.get(zone),
        )
        for zone in zones
    }
    bounds = {
        f"{sub_index}.{indicator}": indicator_bounds
        for sub_index, result in results.items()
        for indicator, indicator_bounds in result.bounds.items()
    }
    return SubIndicesBatch(by_zone=by_zone, bounds=bounds)
