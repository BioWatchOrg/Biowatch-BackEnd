"""Méthodes de combinaison des sous-indices en indice global de stress (#43).

Fonctions pures : elles reçoivent les `SubIndices` d'une zone × période et renvoient le
score global dans [0, 1] (ou `None` si aucun sous-indice n'est exploitable). Les trois
méthodes ont la même signature, de quoi les appeler depuis le job de scoring (`METHODS`,
`compute_global_score`) et les comparer dans les tests de validation (`compute_all_methods`).
"""

from collections.abc import Callable, Mapping

from scoring.sub_indices import SubIndices
from scoring.weighting import weighted_mean

# Version des méthodes globales : à incrémenter dès qu'un poids ou une règle change.
GLOBAL_SCORE_VERSION = "1"

# Méthode retenue pour le MVP (clé de `METHODS`, valeur écrite dans `score_method`).
MVP_METHOD = "m1_weighted"

# Poids (pression humaine, végétation, sensibilité).
METHOD_1_WEIGHTS = (0.4, 0.3, 0.3)
METHOD_2_WEIGHTS = (0.5, 0.3, 0.2)
# Sensibilité = 0.7 × biodiversité + 0.3 × protection (ADR-012, point 5).
SENSITIVITY_BIODIVERSITY_WEIGHT = 0.7
SENSITIVITY_PROTECTION_WEIGHT = 0.3
# Méthode 3 : 0.7 × score actuel (méthode 1) + 0.3 × tendance (sous-indice dynamique).
CURRENT_WEIGHT = 0.7
TREND_WEIGHT = 0.3

GlobalScoreMethod = Callable[[SubIndices], float | None]


def sensitivity(sub_indices: SubIndices) -> float | None:
    """Sensibilité : biodiversité et protection, la protection absente est ignorée."""
    return weighted_mean(
        [
            (SENSITIVITY_BIODIVERSITY_WEIGHT, sub_indices.score_biodiversity),
            (SENSITIVITY_PROTECTION_WEIGHT, sub_indices.score_protection),
        ]
    )


def _weighted(sub_indices: SubIndices, weights: tuple[float, float, float]) -> float | None:
    human, vegetation, sens = weights
    return weighted_mean(
        [
            (human, sub_indices.score_human_pressure),
            (vegetation, sub_indices.score_vegetation),
            (sens, sensitivity(sub_indices)),
        ]
    )


def method_1_weighted(sub_indices: SubIndices) -> float | None:
    """Méthode 1 : `0.4·PressionHumaine + 0.3·Végétation + 0.3·Sensibilité`."""
    return _weighted(sub_indices, METHOD_1_WEIGHTS)


def method_2_weighted(sub_indices: SubIndices) -> float | None:
    """Méthode 2 : pondérations alternatives `0.5 / 0.3 / 0.2`."""
    return _weighted(sub_indices, METHOD_2_WEIGHTS)


def method_3_temporal(sub_indices: SubIndices) -> float | None:
    """Méthode 3 : `0.7·ScoreActuel + 0.3·Tendance` (actuel = méthode 1, tendance = dynamique).

    Sans tendance, le score vaut le score actuel (poids renormalisés) ; sans score actuel,
    la tendance seule n'est pas un score de stress : le résultat est `None`.
    """
    current = method_1_weighted(sub_indices)
    if current is None:
        return None
    return weighted_mean([(CURRENT_WEIGHT, current), (TREND_WEIGHT, sub_indices.score_dynamic)])


METHODS: Mapping[str, GlobalScoreMethod] = {
    "m1_weighted": method_1_weighted,
    "m2_weighted": method_2_weighted,
    "m3_temporal": method_3_temporal,
}


def compute_global_score(sub_indices: SubIndices, method: str = MVP_METHOD) -> float | None:
    """Score global d'une zone selon `method` (clé de `METHODS`)."""
    try:
        function = METHODS[method]
    except KeyError:
        raise ValueError(f"Méthode inconnue : {method!r} (attendu : {sorted(METHODS)}).") from None
    return function(sub_indices)


def compute_all_methods(sub_indices: SubIndices) -> dict[str, float | None]:
    """Score de la zone pour chaque méthode, pour les comparer (validation #45)."""
    return {name: function(sub_indices) for name, function in METHODS.items()}
