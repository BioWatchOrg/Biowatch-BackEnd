"""Résultat d'un sous-indice sur un lot de zones."""

from dataclasses import dataclass, field

from geo import H3Cell

from scoring.normalization import Bounds


@dataclass(frozen=True)
class SubIndexResult:
    """Score par zone dans [0, 1] (`None` si la zone n'a aucune donnée exploitable).

    `bounds` garde, par indicateur, les bornes min / max de normalisation utilisées sur le
    lot : de quoi expliquer et reproduire un score.
    """

    scores: dict[H3Cell, float | None]
    bounds: dict[str, Bounds | None] = field(default_factory=dict)
