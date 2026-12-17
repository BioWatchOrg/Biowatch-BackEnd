"""Sous-indice de dynamique temporelle : dégradation récente (baisse NDVI, hausse NDBI)."""

from collections.abc import Mapping

from geo import H3Cell

from scoring.features import SatelliteFeatures
from scoring.normalization import normalize_all
from scoring.result import SubIndexResult
from scoring.weighting import weighted_mean

DYNAMIC_WEIGHTS: dict[str, float] = {"ndvi_decline": 0.5, "ndbi_increase": 0.5}


def _positive_delta(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0.0, end - start)


def dynamic(
    current: Mapping[H3Cell, SatelliteFeatures],
    reference: Mapping[H3Cell, SatelliteFeatures],
) -> SubIndexResult:
    """Dégradation récente de chaque zone de `current` par rapport à `reference`.

    `reference` est la même période un an plus tôt (`core.previous_year_bucket_id`).

    - `baisse_ndvi = max(0, ndvi_reference − ndvi_actuel)`
    - `hausse_ndbi = max(0, ndbi_actuel − ndbi_reference)`
    - chaque variation est normalisée min-max sur le lot, puis
      `score = 0.5 × baisse_ndvi + 0.5 × hausse_ndbi`, poids renormalisés.

    Une variation demande les deux périodes : sans référence, le score est `None`.
    """
    empty = SatelliteFeatures()
    decline = {
        zone: _positive_delta(sat.usable_ndvi, reference.get(zone, empty).usable_ndvi)
        for zone, sat in current.items()
    }
    increase = {
        zone: _positive_delta(reference.get(zone, empty).usable_ndbi, sat.usable_ndbi)
        for zone, sat in current.items()
    }
    decline_norm, decline_bounds = normalize_all(decline)
    increase_norm, increase_bounds = normalize_all(increase)
    scores = {
        zone: weighted_mean(
            [
                (DYNAMIC_WEIGHTS["ndvi_decline"], decline_norm[zone]),
                (DYNAMIC_WEIGHTS["ndbi_increase"], increase_norm[zone]),
            ]
        )
        for zone in current
    }
    return SubIndexResult(
        scores=scores,
        bounds={"ndvi_decline": decline_bounds, "ndbi_increase": increase_bounds},
    )
