"""Species/biodiversity business logic (GBIF ingestion, aggregation per zone)."""

from .features_by_zone import (
    ComputeReport,
    SpeciesFeaturesError,
    compute_species_features_by_zone,
)
from .gbif_occurrences import update_gbif_occurrences
from .names import normalize_scientific_name

__all__ = [
    "ComputeReport",
    "SpeciesFeaturesError",
    "compute_species_features_by_zone",
    "normalize_scientific_name",
    "update_gbif_occurrences",
]
