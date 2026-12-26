"""Normalisation min-max des indicateurs : `score = (valeur - min) / (max - min)`.

Les bornes sont celles du lot de zones scorées ensemble (même AOI, même bucket), passé
en argument. Elles sont renvoyées avec le résultat pour que le score reste traçable.
"""

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from geo import H3Cell


# Écart absolu de NDVI / NDBI en dessous duquel une différence est du bruit (capteur,
# nuages résiduels). Sans ce seuil, le min-max donnerait le rang maximum à un écart de 0,01.
# Il ne s'applique qu'aux variations et au NDVI, là où l'unité est celle d'un indice
# spectral : `normalize()` ne l'utilise pas (biodiversité et OSM ont d'autres unités).
# - dynamique et perte de NDVI : une variation plus petite compte 0. Une variation au-dessus
#   du seuil est un vrai signal et garde son rang, même si c'est la seule du lot (elle vaut
#   alors 1) ;
# - état de végétation : un lot dont l'étendue du NDVI est plus petite est homogène, l'état
#   vaut `None`.
# Les niveaux (NDBI de la pression humaine) ne passent pas par ce seuil : seul un lot
# strictement constant vaut 0.
MIN_DELTA = 0.05


@dataclass(frozen=True)
class Bounds:
    """Bornes min / max d'un indicateur sur le lot de zones."""

    min: float
    max: float


def clean(value: float | None) -> float | None:
    """`None` pour une valeur absente ou non finie (NaN, ±inf), la valeur sinon."""
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def compute_bounds(values: Iterable[float | None]) -> Bounds | None:
    """Bornes des valeurs présentes ; `None` si aucune valeur n'est exploitable."""
    present = [v for v in (clean(value) for value in values) if v is not None]
    if not present:
        return None
    return Bounds(min=min(present), max=max(present))


def normalize(value: float | None, bounds: Bounds | None) -> float | None:
    """Valeur ramenée dans [0, 1] selon `bounds`.

    - valeur ou bornes absentes : `None` (une donnée manquante n'est jamais un 0) ;
    - `max == min` (toutes les zones égales) : 0, aucune zone ne se distingue ;
    - une valeur hors bornes est ramenée dans [0, 1].
    """
    value = clean(value)
    if value is None or bounds is None:
        return None
    span = bounds.max - bounds.min
    if span == 0:
        return 0.0
    return min(1.0, max(0.0, (value - bounds.min) / span))


def normalize_all(
    values: Mapping[H3Cell, float | None],
) -> tuple[dict[H3Cell, float | None], Bounds | None]:
    """Normalise un indicateur sur tout le lot ; renvoie les valeurs et les bornes utilisées."""
    bounds = compute_bounds(values.values())
    return {zone: normalize(value, bounds) for zone, value in values.items()}, bounds
