"""Calcul des sous-indices et du score écologique : fonctions pures, sans DB ni réseau.

Le job de scoring (apps/jobs) lit les features via `clients`, appelle ces fonctions puis
écrit dans `stress_score_by_zone`. Formules et règles : packages/scoring/README.md.
"""

from scoring.biodiversity import SPECIES_STATUS_WEIGHTS, biodiversity, species_vulnerability
from scoring.dynamic import DYNAMIC_WEIGHTS, MIN_BATCH_SIZE, dynamic
from scoring.features import OsmFeatures, SatelliteFeatures, SpeciesFeatures
from scoring.global_score import (
    GLOBAL_SCORE_VERSION,
    METHODS,
    MVP_METHOD,
    compute_all_methods,
    compute_global_score,
    method_1_weighted,
    method_2_weighted,
    method_3_temporal,
    sensitivity,
)
from scoring.human_pressure import HUMAN_PRESSURE_WEIGHTS, human_pressure
from scoring.normalization import MIN_DELTA, Bounds, compute_bounds, normalize, normalize_all
from scoring.result import SubIndexResult
from scoring.sub_indices import (
    SUB_INDICES_VERSION,
    SubIndices,
    SubIndicesBatch,
    compute_sub_indices,
)
from scoring.vegetation import VEGETATION_LOSS_WEIGHT, VEGETATION_STATE_WEIGHT, vegetation
from scoring.weighting import weighted_mean

__all__ = [
    "Bounds",
    "GLOBAL_SCORE_VERSION",
    "METHODS",
    "MVP_METHOD",
    "DYNAMIC_WEIGHTS",
    "HUMAN_PRESSURE_WEIGHTS",
    "MIN_BATCH_SIZE",
    "MIN_DELTA",
    "OsmFeatures",
    "SPECIES_STATUS_WEIGHTS",
    "SUB_INDICES_VERSION",
    "SatelliteFeatures",
    "SpeciesFeatures",
    "SubIndexResult",
    "SubIndices",
    "SubIndicesBatch",
    "VEGETATION_LOSS_WEIGHT",
    "VEGETATION_STATE_WEIGHT",
    "biodiversity",
    "compute_all_methods",
    "compute_bounds",
    "compute_global_score",
    "compute_sub_indices",
    "dynamic",
    "human_pressure",
    "method_1_weighted",
    "method_2_weighted",
    "method_3_temporal",
    "normalize",
    "normalize_all",
    "sensitivity",
    "species_vulnerability",
    "vegetation",
    "weighted_mean",
]
