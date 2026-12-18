"""Sous-indice de sensibilité biodiversité : gravité des statuts de menace présents."""

from collections.abc import Mapping

from geo import H3Cell

from scoring.features import SpeciesFeatures
from scoring.normalization import normalize_all
from scoring.result import SubIndexResult

SPECIES_STATUS_WEIGHTS: dict[str, int] = {
    "species_nt_count": 1,
    "species_vu_count": 2,
    "species_en_count": 3,
    "species_cr_count": 4,
}


def species_vulnerability(features: SpeciesFeatures) -> float | None:
    """Score brut `1 × NT + 2 × VU + 3 × EN + 4 × CR`.

    `None` si un des comptes manque : un compte partiel sous-estimerait la zone.
    """
    counts = {name: getattr(features, name) for name in SPECIES_STATUS_WEIGHTS}
    if any(count is None for count in counts.values()):
        return None
    return float(sum(weight * counts[name] for name, weight in SPECIES_STATUS_WEIGHTS.items()))


def biodiversity(species: Mapping[H3Cell, SpeciesFeatures]) -> SubIndexResult:
    """Sensibilité biodiversité de chaque zone du lot : score brut normalisé min-max.

    Une zone sans ligne d'espèces ne doit pas être passée (ou passée avec des comptes
    `None`) : elle obtient `None`. Une zone observée sans espèce menacée a des comptes
    à 0 et obtient 0.
    """
    raw = {zone: species_vulnerability(features) for zone, features in species.items()}
    scores, bounds = normalize_all(raw)
    return SubIndexResult(scores=scores, bounds={"species_vulnerability": bounds})
