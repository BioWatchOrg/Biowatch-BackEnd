"""Entrées des sous-indices : features d'une zone pour une période.

Les noms de champs sont ceux des colonnes des tables de features : le job de scoring
construit ces objets à partir des lignes lues via `clients`, le scoring ne lit jamais la
base. Toute valeur peut être `None` (feature absente).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class OsmFeatures:
    """Une ligne de `osm_features_by_zone`."""

    building_area_ratio: float | None = None
    road_density_major: float | None = None
    road_density_all: float | None = None
    urban_landuse_ratio: float | None = None


@dataclass(frozen=True)
class SatelliteFeatures:
    """Une ligne de `satellite_features_by_zone` (indices utilisés par le scoring)."""

    ndvi: float | None = None
    ndbi: float | None = None
    is_valid_data: bool = True

    @property
    def usable_ndvi(self) -> float | None:
        """NDVI, ou `None` si la ligne est marquée peu fiable (`is_valid_data = false`)."""
        return self.ndvi if self.is_valid_data else None

    @property
    def usable_ndbi(self) -> float | None:
        """NDBI, ou `None` si la ligne est marquée peu fiable (`is_valid_data = false`)."""
        return self.ndbi if self.is_valid_data else None


@dataclass(frozen=True)
class SpeciesFeatures:
    """Une ligne de `species_features_by_zone` (comptes d'espèces par statut IUCN)."""

    species_nt_count: int | None = None
    species_vu_count: int | None = None
    species_en_count: int | None = None
    species_cr_count: int | None = None
