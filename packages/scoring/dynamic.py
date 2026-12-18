"""Sous-indice de dynamique temporelle : dégradation récente (baisse NDVI, hausse NDBI)."""

from collections.abc import Mapping

from geo import H3Cell

from scoring.features import SatelliteFeatures
from scoring.normalization import Bounds, normalize_all
from scoring.result import SubIndexResult
from scoring.weighting import weighted_mean

DYNAMIC_WEIGHTS: dict[str, float] = {"ndvi_decline": 0.5, "ndbi_increase": 0.5}

# Variation absolue en dessous de laquelle une baisse NDVI / hausse NDBI est du bruit
# (capteur, nuages résiduels) et compte comme 0 : sans ce seuil, le min-max donnerait le
# rang maximum à une variation de 0,01 dans un lot stable.
MIN_DELTA = 0.05

# Nombre minimal de zones avec une variation calculable : en dessous, un classement min-max
# n'a pas de sens (une zone seule vaudrait toujours 0, même après une forte chute) et
# l'indicateur vaut `None` pour tout le lot.
MIN_BATCH_SIZE = 10


def _positive_delta(start: float | None, end: float | None) -> float | None:
    """`end − start` si c'est une hausse d'au moins `MIN_DELTA`, 0 sinon ; `None` si inconnu."""
    if start is None or end is None:
        return None
    delta = end - start
    return delta if delta >= MIN_DELTA else 0.0


def _normalize_deltas(
    deltas: dict[H3Cell, float | None],
) -> tuple[dict[H3Cell, float | None], Bounds | None]:
    """Normalise les variations, ou `None` partout si trop peu de zones en ont une."""
    if sum(delta is not None for delta in deltas.values()) < MIN_BATCH_SIZE:
        return dict.fromkeys(deltas), None
    return normalize_all(deltas)


def dynamic(
    current: Mapping[H3Cell, SatelliteFeatures],
    reference: Mapping[H3Cell, SatelliteFeatures],
) -> SubIndexResult:
    """Dégradation récente de chaque zone de `current` par rapport à `reference`.

    `reference` est la même période un an plus tôt (`core.previous_year_bucket_id`).

    - `baisse_ndvi = ndvi_reference − ndvi_actuel`, `hausse_ndbi = ndbi_actuel − ndbi_reference`,
      ramenées à 0 si elles sont inférieures à `MIN_DELTA` (bruit, ou amélioration) ;
    - chaque variation est normalisée min-max sur le lot, puis
      `score = 0.5 × baisse_ndvi + 0.5 × hausse_ndbi`, poids renormalisés.

    Une variation demande les deux périodes : sans référence, le score est `None`. Si moins
    de `MIN_BATCH_SIZE` zones ont une variation calculable, la variation vaut `None` pour
    tout le lot (classement relatif non significatif).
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
    decline_norm, decline_bounds = _normalize_deltas(decline)
    increase_norm, increase_bounds = _normalize_deltas(increase)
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
