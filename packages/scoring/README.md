# packages/scoring

Calcul des sous-indices du score de stress écologique. Fonctions **pures** : elles reçoivent
les features d'un lot de zones (une AOI × un bucket) et renvoient des scores dans [0, 1].
Pas de DB ni de réseau : le job de scoring lit les features via `clients`, appelle
`compute_sub_indices`, puis écrit `stress_score_by_zone`. Choix de méthode : ADR-012.

## Utilisation

```python
from core import previous_year_bucket_id
from scoring import OsmFeatures, SatelliteFeatures, SpeciesFeatures, compute_sub_indices

batch = compute_sub_indices(
    zones,                                     # zones du lot (AOI × bucket)
    osm={z: OsmFeatures(...)},                 # osm_features_by_zone
    satellite={z: SatelliteFeatures(...)},     # satellite_features_by_zone, bucket courant
    satellite_reference={z: ...},              # même table, previous_year_bucket_id(bucket)
    species={z: SpeciesFeatures(...)},         # species_features_by_zone
)
batch.by_zone[z].score_vegetation             # champs = colonnes de stress_score_by_zone
batch.bounds["vegetation.ndvi"]               # bornes min/max utilisées (traçabilité)
```

## Normalisation

`norm(x) = (x − min) / (max − min)`, min/max sur les zones du lot, ramené dans [0, 1].
Lot constant (`max == min`) : 0, sauf l'état de végétation (inversé) qui vaut `None` sur un
lot homogène (étendue du NDVI < `MIN_DELTA`).

## Formules

| Sous-indice | Formule (indicateurs normalisés) |
| --- | --- |
| Pression humaine | `0.30 bâti + 0.20 routes majeures + 0.10 toutes routes + 0.20 urbain + 0.20 NDBI` |
| Végétation | `0.4 (1 − ndvi) + 0.6 perte`, `perte = max(0, ndvi_ref − ndvi)` (bornes communes aux deux périodes), baisse brute < `MIN_DELTA` (0,05) comptée 0 |
| Biodiversité | `norm(1·NT + 2·VU + 3·EN + 4·CR)` |
| Dynamique | `0.5 norm(baisse_ndvi) + 0.5 norm(hausse_ndbi)`, variation < `MIN_DELTA` (0,05) comptée 0 |
| Protection | `None` jusqu'à la V1 (passé tel quel via `protection=`) |

`*_ref` = même période un an plus tôt.

## Valeurs manquantes

- Un indicateur absent (`None`, NaN, ou ligne satellite `is_valid_data = false`) est retiré,
  les poids restants sont renormalisés.
- Aucun indicateur exploitable : le sous-indice vaut `None`, jamais 0.
- Végétation sans référence : état seul. Lot de NDVI homogène (étendue < 0,05) : perte seule
  (0) si la référence existe, `None` sinon.
- Dynamique sans référence, ou avec une valeur NaN / infinie : `None`. Moins de `MIN_BATCH_SIZE` (10) zones avec une variation
  calculable : `None` pour tout le lot.
- Biodiversité : un compte manquant rend la zone `None` ; une zone observée sans espèce
  menacée a des comptes à 0 et obtient 0.

`SUB_INDICES_VERSION` est à incrémenter à chaque changement de formule, de poids ou de règle.
