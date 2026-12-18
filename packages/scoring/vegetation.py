"""Sous-indice de végétation / dégradation : état du couvert végétal et perte récente."""

from collections.abc import Mapping

from geo import H3Cell

from scoring.features import SatelliteFeatures
from scoring.normalization import MIN_DELTA, clean, compute_bounds, normalize
from scoring.result import SubIndexResult
from scoring.weighting import weighted_mean

VEGETATION_STATE_WEIGHT = 0.4
VEGETATION_LOSS_WEIGHT = 0.6


def vegetation(
    current: Mapping[H3Cell, SatelliteFeatures],
    reference: Mapping[H3Cell, SatelliteFeatures],
) -> SubIndexResult:
    """Dégradation de la végétation de chaque zone de `current`.

    `reference` est la même période un an plus tôt (`core.previous_year_bucket_id`).
    Le NDVI actuel et le NDVI de référence sont normalisés avec les **mêmes** bornes
    (calculées sur les deux périodes du lot), sinon leur différence n'aurait pas de sens :

    - `perte = max(0, ndvi_reference_norm − ndvi_actuel_norm)`, comptée 0 si la baisse
      brute `ndvi_reference − ndvi_actuel` est inférieure à `MIN_DELTA` (bruit) ;
    - `score = 0.4 × (1 − ndvi_actuel_norm) + 0.6 × perte`

    Sans NDVI de référence, la perte est inconnue et le score vaut l'état seul
    (poids renormalisés) ; sans NDVI actuel, le score est `None`.

    Lot homogène (étendue du NDVI sur les deux périodes inférieure à `MIN_DELTA`) : l'état
    est **inconnu** (`None`), pas 0 ni 1. L'état est inversé (`1 − ndvi_norm`) : sans cette
    règle, une forêt saine homogène sortirait en dégradation maximale à cause d'un écart de
    bruit. Le score vaut alors la perte seule (0, aucune baisse significative possible) si la
    référence existe, `None` sinon.
    """
    empty = SatelliteFeatures()
    now = {zone: clean(current[zone].usable_ndvi) for zone in current}
    before = {zone: clean(reference.get(zone, empty).usable_ndvi) for zone in current}
    bounds = compute_bounds([*now.values(), *before.values()])

    homogeneous = bounds is not None and bounds.max - bounds.min < MIN_DELTA
    scores: dict[H3Cell, float | None] = {}
    for zone in current:
        now_norm = normalize(now[zone], bounds)
        before_norm = normalize(before[zone], bounds)
        if now_norm is None:
            scores[zone] = None
            continue
        loss = _loss(now[zone], before[zone], now_norm, before_norm)
        state = None if homogeneous else 1.0 - now_norm
        scores[zone] = weighted_mean(
            [(VEGETATION_STATE_WEIGHT, state), (VEGETATION_LOSS_WEIGHT, loss)]
        )
    return SubIndexResult(scores=scores, bounds={"ndvi": bounds})


def _loss(
    now: float | None, before: float | None, now_norm: float, before_norm: float | None
) -> float | None:
    """Perte normalisée, 0 si la baisse brute est du bruit, `None` sans référence."""
    if before is None or now is None or before_norm is None:
        return None
    if before - now < MIN_DELTA:
        return 0.0
    return max(0.0, before_norm - now_norm)
