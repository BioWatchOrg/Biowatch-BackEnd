"""Sous-indice de végétation / dégradation : état du couvert végétal et perte récente."""

from collections.abc import Mapping

from geo import H3Cell

from scoring.features import SatelliteFeatures
from scoring.normalization import compute_bounds, normalize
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

    - `perte = max(0, ndvi_reference_norm − ndvi_actuel_norm)`
    - `score = 0.4 × (1 − ndvi_actuel_norm) + 0.6 × perte`

    Sans NDVI de référence, la perte est inconnue et le score vaut l'état seul
    (poids renormalisés) ; sans NDVI actuel, le score est `None`.

    Lot constant (même NDVI partout, `max == min`) : l'état est **inconnu** (`None`), pas
    0 ni 1. L'état est inversé (`1 − ndvi_norm`) : avec la règle générale « lot constant :
    0 », une forêt saine homogène sortirait en dégradation maximale. Le score vaut alors la
    perte seule (0, puisque rien n'a bougé) si la référence existe, `None` sinon.
    """
    empty = SatelliteFeatures()
    now = {zone: current[zone].usable_ndvi for zone in current}
    before = {zone: reference.get(zone, empty).usable_ndvi for zone in current}
    bounds = compute_bounds([*now.values(), *before.values()])

    constant = bounds is not None and bounds.max == bounds.min
    scores: dict[H3Cell, float | None] = {}
    for zone in current:
        now_norm = normalize(now[zone], bounds)
        before_norm = normalize(before[zone], bounds)
        if now_norm is None:
            scores[zone] = None
            continue
        loss = max(0.0, before_norm - now_norm) if before_norm is not None else None
        state = None if constant else 1.0 - now_norm
        scores[zone] = weighted_mean(
            [(VEGETATION_STATE_WEIGHT, state), (VEGETATION_LOSS_WEIGHT, loss)]
        )
    return SubIndexResult(scores=scores, bounds={"ndvi": bounds})
