"""Job compute_stress_scores : features en base -> scores par zone et par année (#46, ADR-015).

    osm_features_by_zone        année N                    ┐
    satellite_features_by_zone  mai N, et mai N-1 (réf.)   ├─> scoring (calcul pur)
    species_features_by_zone    année N                    ┘        │
                                                                    ▼
    stress_score_by_zone        UPSERT (zone_id, bucket_id = "N", score_method)

Un `job_run` par (AOI, année, méthode). Toutes les zones de la grille ont une ligne ; un
sous-indice sans donnée exploitable vaut NULL, jamais 0 (ADR-012).

Une année n'est calculée que si ses quatre jeux de données existent : sans les espèces, par
exemple, la biodiversité serait retirée du score et l'année ne serait plus comparable aux
autres. OSM et le satellite doivent aussi couvrir presque toute l'AOI (`MIN_COVERAGE`).

Une seule `source_version` est lue par source et par période : celle au `computed_at` le plus
récent parmi les zones de l'AOI, jamais la plus récente par zone (ADR-014, point 5).
"""

import datetime
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from clients import (
    JobAlreadyRunning,
    JobAlreadySucceeded,
    OsmFeaturesByZone,
    SatelliteFeaturesByZone,
    SpeciesFeaturesByZone,
    StressScoreByZone,
    ZonesHex,
    job_run,
    session_scope,
    upsert,
)
from core import AoiLabel, compute_idempotency_key, load_aoi, previous_year_bucket_id
from geo import H3Cell
from scoring import (
    GLOBAL_SCORE_VERSION,
    MVP_METHOD,
    SUB_INDICES_VERSION,
    OsmFeatures,
    SatelliteFeatures,
    SpeciesFeatures,
    compute_global_score,
    compute_sub_indices,
)
from sqlalchemy import Engine, and_, func, select
from sqlalchemy.orm import Session

from jobs.sentinel.extract import REFERENCE_MONTH

logger = logging.getLogger(__name__)

STRESS_SCORES_JOB_NAME = "compute_stress_scores"

# Version de l'assemblage ci-dessous (quelles lignes sont lues), PAS une date. Les formules
# ont leurs propres versions dans `scoring`.
COMPUTE_VERSION = "1"

# Part minimale des zones de l'AOI qui doivent avoir une ligne OSM et satellite. Un mois
# satellite `partial` est enregistré sans les zones de sa tuile illisible : il ne doit pas
# passer pour complet. Pas 100 % : quelques zones OSM peuvent échouer définitivement (ADR-010).
# Les espèces n'ont pas de seuil : une zone sans observation n'a pas de ligne, et leur run
# écrit tout ou rien.
MIN_COVERAGE = 0.95

SCORE_COLUMNS = (
    "score_global",
    "score_human_pressure",
    "score_vegetation",
    "score_biodiversity",
    "score_dynamic",
    "score_protection",
)

FeatureTable = type[OsmFeaturesByZone] | type[SatelliteFeaturesByZone] | type[SpeciesFeaturesByZone]
RunStatus = Literal["success", "skipped"]


class StressScoreError(Exception):
    """Le job ne peut pas tourner : grille absente ou données d'entrée manquantes."""


@dataclass(frozen=True)
class SourceData:
    """Le jeu de lignes à lire pour une source et une période."""

    period: str | int  # valeur de `bucket_id` ou `period_year`
    source_version: str
    computed_at: datetime.datetime  # du dernier calcul de cette version
    coverage: float  # part des zones de l'AOI qui ont une ligne

    @property
    def fingerprint(self) -> str:
        """Change dès que la source est recalculée, même à `source_version` égale (mois
        incomplet relancé, par exemple) : le score doit alors être recalculé."""
        moment = self.computed_at
        if moment.tzinfo is not None:  # SQLite renvoie des dates naïves
            moment = moment.astimezone(datetime.UTC).replace(tzinfo=None)
        return f"{self.period}@{self.source_version}@{moment.isoformat()}"


@dataclass(frozen=True)
class YearInputs:
    """Ce qu'une année lit, résolu avant tout `job_run`. `None` = source absente."""

    osm: SourceData | None
    satellite: SourceData | None
    satellite_reference: SourceData | None
    species: SourceData | None

    @property
    def missing(self) -> list[str]:
        """Sources absentes, ou qui couvrent trop peu de zones (`MIN_COVERAGE`)."""
        missing = []
        for name, source in vars(self).items():
            if source is None:
                missing.append(name)
            elif name != "species" and source.coverage < MIN_COVERAGE:
                missing.append(f"{name} ({source.coverage:.1%} des zones)")
        return missing


def satellite_bucket(year: int) -> str:
    """Mois satellite qui représente l'année (ADR-004) : 2025 -> "2025-05"."""
    return f"{year}-{REFERENCE_MONTH:02d}"


def _period_column(table: FeatureTable) -> Any:
    return table.period_year if table is SpeciesFeaturesByZone else table.bucket_id  # type: ignore[union-attr]


def _latest_source(
    session: Session,
    table: FeatureTable,
    aoi_label: str,
    resolution: int,
    period: str | int,
    source_version: str | None = None,
) -> SourceData | None:
    """Version au `computed_at` le plus récent pour l'AOI et la période, ou `None`."""
    query = (
        select(table.source_version, table.computed_at)
        .join(ZonesHex, ZonesHex.zone_id == table.zone_id)
        .where(
            ZonesHex.aoi_id == aoi_label,
            ZonesHex.resolution == resolution,
            _period_column(table) == period,
        )
        .order_by(table.computed_at.desc(), table.source_version.desc())
        .limit(1)
    )
    if source_version is not None:
        query = query.where(table.source_version == source_version)
    row = session.execute(query).first()
    if row is None:
        return None
    # Zones de l'AOI, et parmi elles celles qui ont une ligne de cette version.
    total, covered = session.execute(
        select(func.count(ZonesHex.zone_id), func.count(table.zone_id))
        .select_from(ZonesHex)
        .outerjoin(
            table,
            and_(
                table.zone_id == ZonesHex.zone_id,
                _period_column(table) == period,
                table.source_version == row[0],
            ),
        )
        .where(ZonesHex.aoi_id == aoi_label, ZonesHex.resolution == resolution)
    ).one()
    return SourceData(period, row[0], row[1], coverage=covered / total)


def resolve_year(session: Session, aoi_label: str, resolution: int, year: int) -> YearInputs:
    """Cherche les données de l'année, sans créer de run."""
    bucket = satellite_bucket(year)
    satellite = _latest_source(session, SatelliteFeaturesByZone, aoi_label, resolution, bucket)
    return YearInputs(
        osm=_latest_source(session, OsmFeaturesByZone, aoi_label, resolution, str(year)),
        satellite=satellite,
        # Même version que le mois courant : deux méthodes d'extraction ne se comparent pas,
        # leur écart passerait pour une perte de végétation.
        satellite_reference=satellite
        and _latest_source(
            session,
            SatelliteFeaturesByZone,
            aoi_label,
            resolution,
            previous_year_bucket_id(bucket),
            satellite.source_version,
        ),
        species=_latest_source(session, SpeciesFeaturesByZone, aoi_label, resolution, year),
    )


def _satellite_years(session: Session, aoi_label: str, resolution: int) -> list[int]:
    """Années dont le mois de mai est en base pour l'AOI, dans l'ordre."""
    buckets = session.scalars(
        select(SatelliteFeaturesByZone.bucket_id)
        .join(ZonesHex, ZonesHex.zone_id == SatelliteFeaturesByZone.zone_id)
        .where(
            ZonesHex.aoi_id == aoi_label,
            ZonesHex.resolution == resolution,
            SatelliteFeaturesByZone.bucket_id.like(f"____-{REFERENCE_MONTH:02d}"),
        )
        .distinct()
    )
    return sorted(int(bucket[:4]) for bucket in buckets)


def _read_rows(session: Session, table: FeatureTable, source: SourceData) -> dict[H3Cell, Any]:
    # Pas de filtre AOI : `compute_sub_indices` ignore les zones hors du lot.
    rows: Any = session.scalars(
        select(table).where(
            _period_column(table) == source.period, table.source_version == source.source_version
        )
    )
    return {row.zone_id: row for row in rows}


def _satellite_features(session: Session, source: SourceData) -> dict[H3Cell, SatelliteFeatures]:
    return {
        zone: SatelliteFeatures(ndvi=row.ndvi, ndbi=row.ndbi, is_valid_data=row.is_valid_data)
        for zone, row in _read_rows(session, SatelliteFeaturesByZone, source).items()
    }


def scores_idempotency_key(
    aoi_label: str, aoi_version: str, resolution: int, year: int, method: str, inputs: YearInputs
) -> str:
    """Clé fonction des données lues et des versions de calcul : une source recalculée ou une
    formule modifiée relance l'année, sinon elle est sautée."""
    sources = "+".join(
        f"{name}:{source.fingerprint}" for name, source in vars(inputs).items() if source
    )
    return compute_idempotency_key(
        job_name=STRESS_SCORES_JOB_NAME,
        scope=aoi_label,
        period=str(year),
        source_version=(
            f"{sources}+aoi{aoi_version}+method-{method}+sub-v{SUB_INDICES_VERSION}"
            f"+global-v{GLOBAL_SCORE_VERSION}+compute-v{COMPUTE_VERSION}"
        ),
        resolution=resolution,
    )


def compute_stress_scores_for_year(
    aoi_label: AoiLabel,
    year: int,
    inputs: YearInputs,
    method: str = MVP_METHOD,
    engine: Engine | None = None,
) -> RunStatus:
    """Calcule et écrit les scores d'une AOI pour une année.

    `inputs` vient de `resolve_year`. Lève `StressScoreError` si une source manque.

    Une source recalculée entre `resolve_year` et la lecture ci-dessous donne un score à jour
    sous l'ancienne clé : le passage suivant voit un autre `computed_at` et refait l'année.
    """
    osm, satellite, reference, species = (
        inputs.osm,
        inputs.satellite,
        inputs.satellite_reference,
        inputs.species,
    )
    # Les `is None` sont déjà dans `missing` : ils sont là pour le typage.
    if inputs.missing or osm is None or satellite is None or reference is None or species is None:
        raise StressScoreError(f"{year} : données manquantes ({', '.join(inputs.missing)})")
    aoi = load_aoi(aoi_label)
    key = scores_idempotency_key(aoi_label, aoi.version, aoi.default_res, year, method, inputs)
    log_ctx: dict[str, Any] = {
        "aoi": aoi_label,
        "year": year,
        "resolution": aoi.default_res,
        "score_method": method,
    }
    started = time.monotonic()
    try:
        with job_run(
            STRESS_SCORES_JOB_NAME,
            scope=aoi_label,
            idempotency_key=key,
            bucket_id=str(year),
            engine=engine,
        ) as (run, session):
            zones = list(
                session.scalars(
                    select(ZonesHex.zone_id)
                    .where(ZonesHex.aoi_id == aoi_label, ZonesHex.resolution == aoi.default_res)
                    .order_by(ZonesHex.zone_id)
                )
            )
            batch = compute_sub_indices(
                zones,
                osm={
                    zone: OsmFeatures(
                        building_area_ratio=row.building_area_ratio,
                        road_density_major=row.road_density_major,
                        road_density_all=row.road_density_all,
                        urban_landuse_ratio=row.urban_landuse_ratio,
                    )
                    for zone, row in _read_rows(session, OsmFeaturesByZone, osm).items()
                },
                satellite=_satellite_features(session, satellite),
                satellite_reference=_satellite_features(session, reference),
                species={
                    zone: SpeciesFeatures(
                        species_nt_count=row.species_nt_count,
                        species_vu_count=row.species_vu_count,
                        species_en_count=row.species_en_count,
                        species_cr_count=row.species_cr_count,
                    )
                    for zone, row in _read_rows(session, SpeciesFeaturesByZone, species).items()
                },
            )
            computed_at = datetime.datetime.now(datetime.UTC)
            rows: list[dict[str, Any]] = [
                {
                    "zone_id": zone,
                    "bucket_id": str(year),
                    "score_method": method,
                    "score_global": compute_global_score(sub_indices, method),
                    **vars(sub_indices),
                    "run_id": run.run_id,
                    "computed_at": computed_at,
                }
                for zone, sub_indices in batch.by_zone.items()
            ]
            upsert(session, StressScoreByZone, rows)

            # De quoi expliquer un score plus tard : sources lues et bornes de normalisation.
            trace = {
                "sources": {name: source.fingerprint for name, source in vars(inputs).items()},
                "bounds": {
                    name: None if bounds is None else [bounds.min, bounds.max]
                    for name, bounds in batch.bounds.items()
                },
            }
            run.output_ref = json.dumps(trace)
            logger.info(
                "stress scores computed",
                extra={
                    "event": "stress_scores.done",
                    "idempotency_key": key,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "context": {
                        **log_ctx,
                        **trace,
                        "zones": len(rows),
                        "zones_with": {
                            column: sum(row[column] is not None for row in rows)
                            for column in SCORE_COLUMNS
                        },
                    },
                },
            )
    except JobAlreadySucceeded:
        logger.info(
            "stress scores already computed from the same data, skipping",
            extra={"event": "stress_scores.skip", "idempotency_key": key, "context": log_ctx},
        )
        return "skipped"
    return "success"


@dataclass
class StressScoresReport:
    """Bilan d'un lancement, par année."""

    computed: list[int] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    # Un autre run calcule cette année : ni échec ni succès.
    running: list[int] = field(default_factory=list)
    # Année sans toutes ses données -> sources manquantes ou trop partielles. Pas un échec.
    incomplete: dict[int, list[str]] = field(default_factory=dict)


def compute_stress_scores(
    aoi_label: AoiLabel,
    years: Sequence[int] | None = None,
    method: str = MVP_METHOD,
    engine: Engine | None = None,
) -> StressScoresReport:
    """Calcule `stress_score_by_zone` pour une AOI, un run par année.

    Par défaut, toutes les années dont le mois de mai est en base ; celles à qui il manque
    une source sont signalées dans `incomplete`. Une année en échec n'arrête pas les autres.
    Sans `years`, n'avoir aucune année calculable n'est pas une erreur (WARNING) : le run
    planifié attend ses données. Lève `StressScoreError` avant tout run si la grille est
    absente ou si une année demandée dans `years` est incomplète.
    """
    resolution = load_aoi(aoi_label).default_res
    report = StressScoresReport()
    with session_scope(engine) as session:
        grid = select(ZonesHex.zone_id).where(
            ZonesHex.aoi_id == aoi_label, ZonesHex.resolution == resolution
        )
        has_grid = session.scalar(grid.limit(1)) is not None
        candidates = _satellite_years(session, aoi_label, resolution) if years is None else years
        inputs = {year: resolve_year(session, aoi_label, resolution, year) for year in candidates}

    if not has_grid:
        raise StressScoreError(
            f"aucune zone de {aoi_label} en résolution {resolution} dans zones_hex : "
            f"lancer generate_h3_grid"
        )
    report.incomplete = {year: found.missing for year, found in inputs.items() if found.missing}
    if report.incomplete:
        logger.info(
            "years with missing sources are not scored",
            extra={
                "event": "stress_scores.incomplete_years",
                "context": {"aoi": aoi_label, "incomplete": report.incomplete},
            },
        )
    if years is not None and report.incomplete:
        details = " ; ".join(
            f"{year} sans {', '.join(missing)}" for year, missing in report.incomplete.items()
        )
        raise StressScoreError(f"données manquantes : {details}")
    if len(report.incomplete) == len(inputs):
        logger.warning(
            "no year has all its data, nothing to score",
            extra={"event": "stress_scores.nothing_to_compute", "context": {"aoi": aoi_label}},
        )

    for year, found in inputs.items():
        if found.missing:
            continue
        log_ctx = {"aoi": aoi_label, "year": year}
        try:
            status = compute_stress_scores_for_year(aoi_label, year, found, method, engine)
        except JobAlreadyRunning:
            report.running.append(year)
            logger.warning(
                "stress scores already being computed by another run, skipping",
                extra={"event": "stress_scores.year_running", "context": log_ctx},
            )
        except Exception as e:  # frontière d'orchestration : une année ne bloque pas les autres
            report.failed.append(year)
            logger.exception(
                "stress scores computation failed, relaunch to retry",
                extra={
                    "event": "stress_scores.year_failed",
                    "context": {**log_ctx, "error": str(e)},
                },
            )
        else:
            (report.skipped if status == "skipped" else report.computed).append(year)
    logger.info(
        "stress scores launch finished",
        extra={
            "event": "stress_scores.summary",
            "context": {"aoi": aoi_label, "score_method": method, **vars(report)},
        },
    )
    return report
