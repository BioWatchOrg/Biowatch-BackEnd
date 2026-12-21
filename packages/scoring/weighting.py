"""Moyenne pondérée tolérante aux valeurs manquantes."""

from collections.abc import Sequence


def weighted_mean(terms: Sequence[tuple[float, float | None]]) -> float | None:
    """Moyenne des termes `(poids, valeur)` présents, poids renormalisés.

    Un terme dont la valeur est `None` est retiré et les poids restants sont
    renormalisés : 0.4 × a + 0.6 × `None` vaut `a`. Si aucun terme n'est présent, le
    résultat est `None`, jamais 0.
    """
    if any(weight <= 0 for weight, _ in terms):
        raise ValueError("Les poids d'une moyenne pondérée doivent être strictement positifs.")
    present = [(weight, value) for weight, value in terms if value is not None]
    total_weight = sum(weight for weight, _ in present)
    if not present:
        return None
    return sum(weight * value for weight, value in present) / total_weight
