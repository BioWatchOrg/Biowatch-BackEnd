"""compute_species_features_by_zone job: GBIF x IUCN -> species_features_by_zone (#39).

    staging.species_occurrences_raw     GBIF occurrences, zone_id already set (#33)
       │ 1. distinct (zone_id, scientific_name) of the AOI for one year
       │ 2. name -> binomial (`species.names`): unique species per zone
    staging.iucn_taxa                   Red List category per species (#34)
       │ 3. join on the binomial, count the species per threat category
       ▼
    species_features_by_zone            UPSERT (zone_id, period_year, source_version)

One run per (AOI, year). By default every year that has occurrences in staging
is computed, each in its own `job_run`: a year already in `success` is skipped,
a failed one is retried by relaunching the same command.

`source_version` says what a row was built from: the GBIF fetch (date of the
last ingestion of the AOI, read from the staging rows), the Red List version
and `COMPUTE_VERSION`. A new GBIF fetch or a new Red List therefore recomputes
every year under a new `source_version`; the previous rows are kept.

Reading rule (ADR-013): a reader picks ONE `source_version` per (AOI, year),
the one with the latest `computed_at` among the rows of the AOI's zones (join
on `zones_hex`), then reads every row of that version and no other. Never the
latest version per zone: a zone with no species left in the new fetch has no
row in the new version but keeps its old one, which would mix two fetches.

A row exists only for a zone with at least one species identified that year.
No row means "not observed", which is not "no species": never write zeros for
the other zones of the grid.

`vulnerability_weighted_score` is left NULL on purpose: the weighting of the
threat categories is a scoring choice and lives in `packages/scoring` only
(ADR-013). This job only provides the counts.

No `job_run_zone_errors` here: a year is aggregated in memory and written in
one transaction, so there is no step that can fail for one zone and not for
the others. A run is `success` or `failed`, never `partial`.
"""

import datetime
import json
import logging
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from clients import (
    IucnTaxa,
    JobAlreadyRunning,
    JobAlreadySucceeded,
    SpeciesFeaturesByZone,
    SpeciesOccurrencesRaw,
    ZonesHex,
    job_run,
    session_scope,
    upsert,
)
from core import AoiLabel, compute_idempotency_key, load_aoi
from sqlalchemy import Engine, extract, func, select
from sqlalchemy.orm import Session

from species.names import normalize_scientific_name

logger = logging.getLogger(__name__)

JOB_NAME = "compute_species_features_by_zone"

# Version of the computation below (name normalization, what is counted) — NOT
# a date. Bump it by hand when the result changes for the same inputs.
#   1 : unique species per zone and year, counts for CR / EN / VU / NT (#39).
COMPUTE_VERSION = "1"

# IUCN category -> column counting its species. The other categories (LC, DD,
# EX...) only count in `species_total_count`. Most threatened first.
THREAT_COLUMNS: dict[str, str] = {
    "CR": "species_cr_count",
    "EN": "species_en_count",
    "VU": "species_vu_count",
    "NT": "species_nt_count",
}

# Unmatched species named in the logs (the count is always complete).
_UNMATCHED_SAMPLE_SIZE = 10

RunStatus = Literal["success", "skipped"]


class SpeciesFeaturesError(Exception):
    """The job cannot run: an input is missing (GBIF staging, IUCN staging, H3 grid)."""


@dataclass(frozen=True)
class MatchStats:
    """How well the GBIF species of an AOI and a year matched the Red List."""

    species: int  # unique species (binomials) observed
    matched: int  # of which found in the Red List, whatever the category
    rejected_names: int  # distinct GBIF names not identified at species level
    unmatched_sample: tuple[str, ...] = ()

    @property
    def unmatched(self) -> int:
        return self.species - self.matched

    @property
    def match_rate(self) -> float | None:
        return self.matched / self.species if self.species else None


def build_category_lookup(taxa: Iterable[tuple[str, str]]) -> dict[str, str]:
    """
    (IUCN scientific name, category) rows -> {binomial: category}.

    Several IUCN taxa can share a binomial (a species and its subspecies). The
    species-level assessment wins; between two taxa of the same level, the
    most threatened category wins, so the result does not depend on row order.
    """
    severity = {category: rank for rank, category in enumerate(reversed(THREAT_COLUMNS), 1)}
    best: dict[str, tuple[tuple[bool, int], str]] = {}
    for name, category in taxa:
        binomial = normalize_scientific_name(name)
        if binomial is None:
            continue
        is_species = " ".join(name.split()).lower() == binomial
        priority = (is_species, severity.get(category, 0))
        if binomial not in best or priority > best[binomial][0]:
            best[binomial] = (priority, category)
    return {binomial: category for binomial, (_, category) in best.items()}


def aggregate_species_by_zone(
    pairs: Iterable[tuple[str, str]],
    categories: Mapping[str, str],
) -> tuple[dict[str, dict[str, int]], MatchStats]:
    """
    (zone_id, GBIF scientific name) pairs of one year -> counts per zone.

    Pure. A species is counted once per zone, however many occurrences or name
    variants (authorship, subspecies) it has. Names not identified at species
    level are ignored. Returns `{zone_id: {count column: value}}` for the
    zones with at least one species, and the match statistics over all zones.
    """
    binomials: dict[str, str | None] = {}
    species_by_zone: dict[str, set[str]] = defaultdict(set)
    for zone_id, name in pairs:
        if name not in binomials:
            binomials[name] = normalize_scientific_name(name)
        binomial = binomials[name]
        if binomial is not None:
            species_by_zone[zone_id].add(binomial)

    counts: dict[str, dict[str, int]] = {}
    for zone_id, zone_species in species_by_zone.items():
        row = {"species_total_count": len(zone_species)}
        row.update(dict.fromkeys(THREAT_COLUMNS.values(), 0))
        for binomial in zone_species:
            column = THREAT_COLUMNS.get(categories.get(binomial, ""))
            if column is not None:
                row[column] += 1
        counts[zone_id] = row

    all_species: set[str] = set().union(*species_by_zone.values())
    unmatched = sorted(all_species - categories.keys())
    stats = MatchStats(
        species=len(all_species),
        matched=len(all_species) - len(unmatched),
        rejected_names=sum(1 for binomial in binomials.values() if binomial is None),
        unmatched_sample=tuple(unmatched[:_UNMATCHED_SAMPLE_SIZE]),
    )
    return counts, stats


@dataclass(frozen=True)
class SpeciesInputs:
    """What a compute run reads, resolved once before any `job_run`."""

    aoi_label: str
    aoi_version: str
    resolution: int
    gbif_ingested_on: datetime.date  # last GBIF ingestion of the AOI (UTC)
    iucn_version: str  # Red List version, e.g. "2026-1"
    period_years: tuple[int, ...]  # years with occurrences in staging, ascending

    @property
    def source_version(self) -> str:
        return (
            f"gbif-{self.gbif_ingested_on.isoformat()}"
            f"_iucn-{self.iucn_version}"
            f"_compute-v{COMPUTE_VERSION}"
        )


def _red_list_order(version: str) -> tuple[int, int]:
    """Sort key of a Red List version ("2026-1" -> (2026, 1)); unknown formats sort first."""
    year, _, edition = version.partition("-")
    return (int(year), int(edition)) if year.isdigit() and edition.isdigit() else (0, 0)


def _utc_date(timestamp: datetime.datetime) -> datetime.date:
    if timestamp.tzinfo is None:  # SQLite returns naive datetimes
        return timestamp.date()
    return timestamp.astimezone(datetime.UTC).date()


def resolve_inputs(
    aoi_label: AoiLabel,
    iucn_version: str | None = None,
    engine: Engine | None = None,
) -> SpeciesInputs:
    """
    Read what the staging tables hold for an AOI, without creating any run.

    `iucn_version` pins a Red List version; by default the latest one in
    `staging.iucn_taxa`. Raises `SpeciesFeaturesError` if GBIF has no
    occurrence for the AOI or if the Red List (or the pinned version) is missing.
    """
    aoi = load_aoi(aoi_label)
    year = extract("year", SpeciesOccurrencesRaw.event_date)
    with session_scope(engine) as session:
        years = session.execute(
            select(year, func.max(SpeciesOccurrencesRaw.ingested_at))
            .where(SpeciesOccurrencesRaw.aoi_id == aoi_label)
            .group_by(year)
        ).all()
        versions = set(session.scalars(select(IucnTaxa.source_version).distinct()).all())
    if not years:
        raise SpeciesFeaturesError(
            f"no GBIF occurrence for {aoi_label} in staging.species_occurrences_raw: "
            f"run update_gbif_occurrences first"
        )
    if not versions:
        raise SpeciesFeaturesError("staging.iucn_taxa is empty: run update_iucn_taxonomy first")
    if iucn_version is None:
        iucn_version = max(versions, key=_red_list_order)
    elif iucn_version not in versions:
        raise SpeciesFeaturesError(
            f"Red List version {iucn_version!r} not in staging.iucn_taxa "
            f"(available: {', '.join(sorted(versions, key=_red_list_order))})"
        )
    return SpeciesInputs(
        aoi_label=aoi_label,
        aoi_version=aoi.version,
        resolution=aoi.default_res,
        gbif_ingested_on=_utc_date(max(ingested_at for _, ingested_at in years)),
        iucn_version=iucn_version,
        period_years=tuple(sorted(int(y) for y, _ in years)),
    )


def features_idempotency_key(inputs: SpeciesInputs, period_year: int) -> str:
    # The AOI version is in the key, not in the rows: a new AOI shape changes
    # the grid and the GBIF fetch, the same year must then be computed again.
    return compute_idempotency_key(
        job_name=JOB_NAME,
        scope=inputs.aoi_label,
        period=str(period_year),
        source_version=f"{inputs.source_version}+aoi{inputs.aoi_version}",
        resolution=inputs.resolution,
    )


def _grid_zone_ids(session: Session, aoi_label: str, resolution: int) -> set[str]:
    """Zones of the AOI in `zones_hex`: the only ones a feature row can point to (FK)."""
    return set(
        session.scalars(
            select(ZonesHex.zone_id).where(
                ZonesHex.aoi_id == aoi_label, ZonesHex.resolution == resolution
            )
        ).all()
    )


def _occurrence_pairs(session: Session, aoi_label: str, period_year: int) -> list[tuple[str, str]]:
    """Distinct (zone_id, scientific_name) of the AOI's occurrences dated in `period_year`."""
    rows = session.execute(
        select(SpeciesOccurrencesRaw.zone_id, SpeciesOccurrencesRaw.scientific_name)
        .where(
            SpeciesOccurrencesRaw.aoi_id == aoi_label,
            SpeciesOccurrencesRaw.event_date >= datetime.date(period_year, 1, 1),
            SpeciesOccurrencesRaw.event_date < datetime.date(period_year + 1, 1, 1),
        )
        .distinct()
    ).all()
    return [(zone_id, name) for zone_id, name in rows]


def _iucn_taxa(session: Session, iucn_version: str) -> list[tuple[str, str]]:
    rows = session.execute(
        select(IucnTaxa.scientific_name, IucnTaxa.category).where(
            IucnTaxa.source_version == iucn_version
        )
    ).all()
    return [(name, category) for name, category in rows]


def compute_species_features_for_year(
    inputs: SpeciesInputs,
    period_year: int,
    engine: Engine | None = None,
) -> RunStatus:
    """
    Compute `species_features_by_zone` for one AOI and one year.

    Returns "success", or "skipped" when a run of the same inputs already
    succeeded. Raises (run `failed`, nothing written) if the H3 grid is
    missing or if the year has no usable occurrence.
    """
    source_version = inputs.source_version
    key = features_idempotency_key(inputs, period_year)
    log_ctx: dict[str, Any] = {
        "aoi": inputs.aoi_label,
        "period_year": period_year,
        "resolution": inputs.resolution,
        "source_version": source_version,
    }
    started = time.monotonic()
    try:
        with job_run(
            JOB_NAME,
            scope=inputs.aoi_label,
            idempotency_key=key,
            bucket_id=str(period_year),
            engine=engine,
        ) as (run, session):
            grid = _grid_zone_ids(session, inputs.aoi_label, inputs.resolution)
            if not grid:
                raise SpeciesFeaturesError(
                    f"no zone of {inputs.aoi_label} at resolution {inputs.resolution} "
                    f"in zones_hex: run generate_h3_grid first"
                )
            pairs = _occurrence_pairs(session, inputs.aoi_label, period_year)
            # Staging has no FK to zones_hex: a zone ingested before the grid
            # was regenerated can be gone. It cannot be written, nor recorded
            # in job_run_zone_errors (same FK): it is left out and logged.
            off_grid = {zone_id for zone_id, _ in pairs} - grid
            if off_grid:
                logger.warning(
                    "occurrences on zones missing from zones_hex, they are not computed",
                    extra={
                        "event": "species_features.zones_off_grid",
                        "context": {**log_ctx, "zones": len(off_grid)},
                    },
                )
            categories = build_category_lookup(_iucn_taxa(session, inputs.iucn_version))
            counts, stats = aggregate_species_by_zone(
                (pair for pair in pairs if pair[0] in grid), categories
            )
            if not counts:
                raise SpeciesFeaturesError(
                    f"no species to write for {inputs.aoi_label} in {period_year}: "
                    f"{len(pairs)} zone/name pairs read, {len(off_grid)} zones missing from "
                    f"zones_hex, {stats.rejected_names} names above species level"
                )
            computed_at = datetime.datetime.now(datetime.UTC)
            rows = [
                {
                    "zone_id": zone_id,
                    "period_year": period_year,
                    "source_version": source_version,
                    **zone_counts,
                    # Written explicitly: the weighting belongs to `scoring` (module doc).
                    "vulnerability_weighted_score": None,
                    "computed_at": computed_at,
                }
                for zone_id, zone_counts in counts.items()
            ]
            upsert(session, SpeciesFeaturesByZone, rows)

            match_ctx = {
                "zones": len(rows),
                "species": stats.species,
                "matched_species": stats.matched,
                "unmatched_species": stats.unmatched,
                "match_rate": stats.match_rate,
                "rejected_names": stats.rejected_names,
            }
            run.output_ref = json.dumps({"source_version": source_version, **match_ctx})
            if stats.matched == 0:
                # Thousands of species and not one in the Red List: the join is
                # broken (naming convention, wrong Red List), not the data.
                logger.warning(
                    "no GBIF species matched the IUCN Red List",
                    extra={"event": "species_features.no_match", "context": log_ctx},
                )
            # Inside the block: the log carries the run_id (reset on exit).
            logger.info(
                "species features computed",
                extra={
                    "event": "species_features.done",
                    "idempotency_key": key,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "context": {
                        **log_ctx,
                        **match_ctx,
                        "unmatched_sample": list(stats.unmatched_sample),
                    },
                },
            )
    except JobAlreadySucceeded:
        logger.info(
            "species features already computed, skipping",
            extra={"event": "species_features.skip", "idempotency_key": key, "context": log_ctx},
        )
        return "skipped"
    return "success"


@dataclass
class ComputeReport:
    """What a launch did, per year."""

    computed: list[int] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    # Another run holds this year's key (`JobAlreadyRunning`): neither failed nor done.
    running: list[int] = field(default_factory=list)


def compute_species_features_by_zone(
    aoi_label: AoiLabel,
    period_years: Sequence[int] | None = None,
    iucn_version: str | None = None,
    engine: Engine | None = None,
) -> ComputeReport:
    """
    Compute `species_features_by_zone` for an AOI, one run per year.

    `period_years` restricts the years (default: every year with occurrences
    in staging). One year failing does not stop the others: it is reported in
    `failed` and retried by relaunching, the years in `success` being skipped.
    Raises `SpeciesFeaturesError` before any run if an input table is empty.
    """
    inputs = resolve_inputs(aoi_label, iucn_version, engine)
    report = ComputeReport()
    for period_year in period_years if period_years is not None else inputs.period_years:
        log_ctx = {"aoi": aoi_label, "period_year": period_year}
        try:
            status = compute_species_features_for_year(inputs, period_year, engine)
        except JobAlreadyRunning:
            report.running.append(period_year)
            logger.warning(
                "species features already being computed by another run, skipping",
                extra={"event": "species_features.year_running", "context": log_ctx},
            )
            continue
        except Exception as e:
            logger.error(
                "species features computation failed, relaunch to retry",
                extra={
                    "event": "species_features.year_failed",
                    "context": {**log_ctx, "error": str(e)},
                },
            )
            report.failed.append(period_year)
            continue
        (report.skipped if status == "skipped" else report.computed).append(period_year)

    logger.info(
        "species features launch finished",
        extra={
            "event": "species_features.summary",
            "context": {
                "aoi": aoi_label,
                "source_version": inputs.source_version,
                "computed": report.computed,
                "skipped": report.skipped,
                "failed": report.failed,
                "running": report.running,
            },
        },
    )
    return report
