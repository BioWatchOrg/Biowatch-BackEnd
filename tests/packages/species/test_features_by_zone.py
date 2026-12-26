"""Tests for species.features_by_zone (#39): pure aggregation, then the job on SQLite.

The job tests run the real queries, `job_run` and `upsert` on a SQLite file
(the `staging` schema is an attached database). `zones_hex` is a plain table
there: its geometry columns need PostGIS and the job only reads `zone_id`,
`aoi_id` and `resolution`. The PostGIS run (foreign keys, real types) is in
`test_features_by_zone_postgis.py`.
"""

import datetime
import json
import logging
import uuid
from types import SimpleNamespace

import pytest
from clients import (
    IucnTaxa,
    JobAlreadyRunning,
    JobRun,
    JobRunZoneError,
    SpeciesFeaturesByZone,
    SpeciesOccurrencesRaw,
)
from clients.db.session import get_sessionmaker
from sqlalchemy import create_engine, event, select, text

import species.features_by_zone as job
from species.features_by_zone import (
    MatchStats,
    SpeciesFeaturesError,
    SpeciesInputs,
    aggregate_species_by_zone,
    build_category_lookup,
    compute_species_features_by_zone,
    features_idempotency_key,
    resolve_inputs,
)

AOI = "idf"
RES = 8
INGESTED = datetime.datetime(2026, 12, 3, 2, 0, tzinfo=datetime.UTC)
SOURCE_VERSION = "gbif-2026-12-03_iucn-2026-1_compute-v1"

# ------------------------------------------------------------------ pure functions


def test_category_lookup_is_keyed_on_the_binomial():
    lookup = build_category_lookup([("Lutra lutra", "NT"), ("  Lamna   nasus ", "VU")])
    assert lookup == {"lutra lutra": "NT", "lamna nasus": "VU"}


def test_category_lookup_ignores_names_above_species_level():
    assert build_category_lookup([("Carnivora", "LC"), ("Lutra", "NT")]) == {}


@pytest.mark.parametrize("reverse", [False, True])
def test_category_lookup_prefers_the_species_level_assessment(reverse):
    taxa = [("Canis lupus", "LC"), ("Canis lupus ssp. italicus", "CR")]
    lookup = build_category_lookup(reversed(taxa) if reverse else taxa)
    assert lookup == {"canis lupus": "LC"}


@pytest.mark.parametrize("reverse", [False, True])
def test_category_lookup_keeps_the_most_threatened_of_two_subspecies(reverse):
    taxa = [
        ("Canis lupus ssp. a", "NT"),
        ("Canis lupus ssp. b", "EN"),
        ("Canis lupus ssp. c", "DD"),
    ]
    lookup = build_category_lookup(reversed(taxa) if reverse else taxa)
    assert lookup == {"canis lupus": "EN"}


def test_aggregate_counts_unique_species_per_zone():
    categories = {"lutra lutra": "NT", "lamna nasus": "VU", "parus major": "LC"}
    pairs = [
        ("z1", "Lutra lutra (Linnaeus, 1758)"),
        ("z1", "Lutra lutra"),  # same species, other spelling: counted once
        ("z1", "Lutra lutra lutra"),  # subspecies: still the same species
        ("z1", "Parus major Linnaeus, 1758"),  # LC: total only
        ("z1", "Vulpes vulpes (Linnaeus, 1758)"),  # not in the Red List: total only
        ("z1", "Passeriformes"),  # not a species: ignored
        ("z2", "Lamna nasus"),
    ]
    counts, stats = aggregate_species_by_zone(pairs, categories)

    assert counts == {
        "z1": {
            "species_total_count": 3,
            "species_cr_count": 0,
            "species_en_count": 0,
            "species_vu_count": 0,
            "species_nt_count": 1,
        },
        "z2": {
            "species_total_count": 1,
            "species_cr_count": 0,
            "species_en_count": 0,
            "species_vu_count": 1,
            "species_nt_count": 0,
        },
    }
    assert stats == MatchStats(
        species=4, matched=3, rejected_names=1, unmatched_sample=("vulpes vulpes",)
    )
    assert stats.unmatched == 1
    assert stats.match_rate == pytest.approx(0.75)


def test_aggregate_counts_each_threat_category_in_its_column():
    categories = {"a a": "CR", "b b": "EN", "c c": "VU", "d d": "NT", "e e": "CR", "f f": "EX"}
    pairs = [("z", name.capitalize()) for name in categories]
    counts, _ = aggregate_species_by_zone(pairs, categories)
    assert counts["z"] == {
        "species_total_count": 6,
        "species_cr_count": 2,
        "species_en_count": 1,
        "species_vu_count": 1,
        "species_nt_count": 1,
    }


def test_a_zone_without_any_species_level_name_gets_no_row():
    counts, stats = aggregate_species_by_zone([("z1", "Passeriformes"), ("z1", "Parus")], {})
    assert counts == {}
    assert stats.species == 0
    assert stats.rejected_names == 2
    assert stats.match_rate is None  # nothing to match: not 0 %


def test_unmatched_sample_is_capped_but_the_count_is_complete():
    pairs = [("z", f"Genus species{chr(97 + i)}") for i in range(15)]
    _, stats = aggregate_species_by_zone(pairs, {})
    assert stats.unmatched == 15
    assert len(stats.unmatched_sample) == 10
    assert stats.unmatched_sample[0] == "genus speciesa"  # sorted: stable across runs


def _inputs(**overrides) -> SpeciesInputs:
    values = {
        "aoi_label": AOI,
        "aoi_version": "v1",
        "resolution": RES,
        "gbif_ingested_on": datetime.date(2026, 12, 3),
        "iucn_version": "2026-1",
        "period_years": (2020,),
    }
    return SpeciesInputs(**{**values, **overrides})


def test_source_version_names_the_gbif_fetch_the_red_list_and_the_compute_version():
    assert _inputs().source_version == SOURCE_VERSION


@pytest.mark.parametrize(
    "overrides",
    [
        {"gbif_ingested_on": datetime.date(2027, 12, 2)},  # GBIF fetched again
        {"iucn_version": "2026-2"},  # new Red List
        {"aoi_version": "v2"},  # AOI redrawn
        {"resolution": 9},
        {"aoi_label": "bre"},
    ],
)
def test_idempotency_key_changes_with_every_input(overrides):
    assert features_idempotency_key(_inputs(**overrides), 2020) != features_idempotency_key(
        _inputs(), 2020
    )


def test_idempotency_key_is_per_year_and_deterministic():
    assert features_idempotency_key(_inputs(), 2020) == features_idempotency_key(_inputs(), 2020)
    assert features_idempotency_key(_inputs(), 2020) != features_idempotency_key(_inputs(), 2021)


def test_compute_version_is_part_of_the_source_version(monkeypatch):
    monkeypatch.setattr(job, "COMPUTE_VERSION", "2")
    assert _inputs().source_version.endswith("_compute-v2")


# ---------------------------------------------------------------- the job on SQLite


@pytest.fixture
def engine(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path}/main.db", future=True)

    @event.listens_for(eng, "connect")
    def _attach_staging(dbapi_conn, _record):
        dbapi_conn.execute(f"ATTACH DATABASE '{tmp_path}/staging.db' AS staging")

    for model in (JobRun, JobRunZoneError, SpeciesOccurrencesRaw, IucnTaxa, SpeciesFeaturesByZone):
        model.__table__.create(eng)
    with eng.begin() as conn:
        conn.execute(
            text("CREATE TABLE zones_hex (zone_id TEXT PRIMARY KEY, resolution INT, aoi_id TEXT)")
        )
    monkeypatch.setattr(
        job, "load_aoi", lambda label: SimpleNamespace(version="v1", default_res=RES)
    )
    return eng


def _add_zones(engine, *zone_ids, aoi=AOI, resolution=RES):
    with engine.begin() as conn:
        for zone_id in zone_ids:
            conn.execute(
                text("INSERT INTO zones_hex VALUES (:z, :r, :a)"),
                {"z": zone_id, "r": resolution, "a": aoi},
            )


def _add_occurrences(engine, *occurrences, aoi=AOI, ingested_at=INGESTED):
    """occurrences: (zone_id, scientific_name, event_date as 'YYYY-MM-DD')."""
    with get_sessionmaker(engine)() as s:
        for zone_id, name, day in occurrences:
            s.add(
                SpeciesOccurrencesRaw(
                    gbif_occurrence_id=uuid.uuid4().hex,
                    aoi_id=aoi,
                    event_date=datetime.date.fromisoformat(day),
                    scientific_name=name,
                    decimal_latitude=48.85,
                    decimal_longitude=2.35,
                    zone_id=zone_id,
                    ingested_at=ingested_at,
                )
            )
        s.commit()


def _add_taxa(engine, version, *taxa):
    """taxa: (scientific_name, category)."""
    with get_sessionmaker(engine)() as s:
        start = s.scalar(select(IucnTaxa.iucn_taxon_id).order_by(IucnTaxa.iucn_taxon_id.desc()))
        for i, (name, category) in enumerate(taxa, (start or 0) + 1):
            s.add(
                IucnTaxa(
                    iucn_taxon_id=i,
                    source_version=version,
                    scientific_name=name,
                    category=category,
                    assessment_id=i,
                )
            )
        s.commit()


def _features(engine) -> dict[tuple[str, int, str], SpeciesFeaturesByZone]:
    with get_sessionmaker(engine)() as s:
        rows = s.scalars(select(SpeciesFeaturesByZone)).all()
        return {(r.zone_id, r.period_year, r.source_version): r for r in rows}


def _runs(engine) -> list[JobRun]:
    with get_sessionmaker(engine)() as s:
        return list(s.scalars(select(JobRun).order_by(JobRun.bucket_id)).all())


@pytest.fixture
def staged(engine):
    """A grid of two zones, a Red List and the occurrences of 2020 and 2021."""
    _add_zones(engine, "z1", "z2")
    _add_taxa(
        engine,
        "2026-1",
        ("Lutra lutra", "NT"),
        ("Lamna nasus", "VU"),
        ("Acipenser sturio", "CR"),
        ("Parus major", "LC"),
    )
    _add_occurrences(
        engine,
        ("z1", "Lutra lutra (Linnaeus, 1758)", "2020-01-01"),
        ("z1", "Lutra lutra (Linnaeus, 1758)", "2020-07-14"),  # seen twice: one species
        ("z1", "Parus major Linnaeus, 1758", "2020-12-31"),
        ("z1", "Vulpes vulpes (Linnaeus, 1758)", "2020-03-02"),  # not in the Red List
        ("z1", "Passeriformes", "2020-03-02"),  # not a species
        ("z2", "Acipenser sturio Linnaeus, 1758", "2020-05-05"),
        ("z2", "Lamna nasus (Bonnaterre, 1788)", "2021-05-05"),  # another year
    )
    return engine


def test_resolve_inputs_reads_years_gbif_fetch_and_latest_red_list(staged):
    _add_taxa(staged, "2025-2", ("Lutra lutra", "LC"))
    _add_taxa(staged, "2025-10", ("Lutra lutra", "LC"))  # after 2025-2: numeric, not text order
    _add_occurrences(staged, ("zb", "Lutra lutra", "1999-01-01"), aoi="bre")  # another AOI

    inputs = resolve_inputs(AOI, engine=staged)

    assert inputs == SpeciesInputs(
        aoi_label=AOI,
        aoi_version="v1",
        resolution=RES,
        gbif_ingested_on=datetime.date(2026, 12, 3),
        iucn_version="2026-1",
        period_years=(2020, 2021),
    )
    assert resolve_inputs(AOI, iucn_version="2025-10", engine=staged).iucn_version == "2025-10"


def test_gbif_fetch_date_is_the_latest_ingestion_in_utc(staged):
    # History kept outside the refetched window has an older ingestion date.
    _add_occurrences(
        staged, ("z1", "Lutra lutra", "2012-01-01"), ingested_at=datetime.datetime(2022, 12, 1)
    )
    assert resolve_inputs(AOI, engine=staged).gbif_ingested_on == datetime.date(2026, 12, 3)
    paris = datetime.timezone(datetime.timedelta(hours=1))
    just_after_midnight = datetime.datetime(2027, 1, 1, 0, 30, tzinfo=paris)
    assert job._utc_date(just_after_midnight) == datetime.date(2026, 12, 31)


def test_resolve_inputs_refuses_missing_inputs(engine):
    with pytest.raises(SpeciesFeaturesError, match="update_gbif_occurrences"):
        resolve_inputs(AOI, engine=engine)
    _add_occurrences(engine, ("z1", "Lutra lutra", "2020-01-01"))
    with pytest.raises(SpeciesFeaturesError, match="update_iucn_taxonomy"):
        resolve_inputs(AOI, engine=engine)
    _add_taxa(engine, "2026-1", ("Lutra lutra", "NT"))
    with pytest.raises(SpeciesFeaturesError, match="'2019-1' not in staging.iucn_taxa"):
        resolve_inputs(AOI, iucn_version="2019-1", engine=engine)
    assert _runs(engine) == []  # refused before any run is created


def test_job_writes_the_counts_per_zone_and_year(staged):
    report = compute_species_features_by_zone(AOI, engine=staged)

    assert (report.computed, report.skipped, report.failed) == ([2020, 2021], [], [])
    rows = _features(staged)
    assert set(rows) == {
        ("z1", 2020, SOURCE_VERSION),
        ("z2", 2020, SOURCE_VERSION),
        ("z2", 2021, SOURCE_VERSION),
    }
    z1 = rows["z1", 2020, SOURCE_VERSION]
    assert (z1.species_total_count, z1.species_nt_count) == (3, 1)
    assert (z1.species_cr_count, z1.species_en_count, z1.species_vu_count) == (0, 0, 0)
    z2 = rows["z2", 2020, SOURCE_VERSION]
    assert (z2.species_total_count, z2.species_cr_count, z2.species_vu_count) == (1, 1, 0)
    assert rows["z2", 2021, SOURCE_VERSION].species_vu_count == 1
    # The weighting lives in `scoring` only (ADR-014).
    assert all(r.vulnerability_weighted_score is None for r in rows.values())


def test_job_traces_one_successful_run_per_year(staged):
    compute_species_features_by_zone(AOI, engine=staged)

    runs = _runs(staged)
    assert [(r.job_name, r.scope, r.bucket_id, r.status) for r in runs] == [
        ("compute_species_features_by_zone", AOI, "2020", "success"),
        ("compute_species_features_by_zone", AOI, "2021", "success"),
    ]
    assert json.loads(runs[0].output_ref) == {
        "source_version": SOURCE_VERSION,
        "zones": 2,
        "species": 4,
        "matched_species": 3,
        "unmatched_species": 1,
        "match_rate": 0.75,
        "rejected_names": 1,
    }


def test_job_logs_the_match_rate_and_the_unmatched_species(staged, caplog):
    with caplog.at_level(logging.INFO, logger=job.__name__):
        compute_species_features_by_zone(AOI, period_years=[2020], engine=staged)

    done = next(r for r in caplog.records if r.event == "species_features.done")
    assert done.context["match_rate"] == 0.75
    assert done.context["unmatched_species"] == 1
    assert done.context["unmatched_sample"] == ["vulpes vulpes"]
    assert done.context["period_year"] == 2020
    assert done.idempotency_key and done.duration_ms >= 0


def test_relaunching_skips_the_years_already_computed(staged):
    compute_species_features_by_zone(AOI, engine=staged)
    before = {key: row.computed_at for key, row in _features(staged).items()}

    report = compute_species_features_by_zone(AOI, engine=staged)

    assert (report.computed, report.skipped) == ([], [2020, 2021])
    assert len(_runs(staged)) == 2
    assert {key: row.computed_at for key, row in _features(staged).items()} == before


def test_a_new_red_list_adds_rows_and_keeps_the_previous_ones(staged):
    compute_species_features_by_zone(AOI, engine=staged)
    _add_taxa(staged, "2026-2", ("Lutra lutra", "EN"))  # uplisted

    report = compute_species_features_by_zone(AOI, period_years=[2020], engine=staged)

    assert report.computed == [2020]
    rows = _features(staged)
    new_version = "gbif-2026-12-03_iucn-2026-2_compute-v1"
    assert rows["z1", 2020, SOURCE_VERSION].species_nt_count == 1
    assert rows["z1", 2020, new_version].species_nt_count == 0
    assert rows["z1", 2020, new_version].species_en_count == 1


def test_a_new_gbif_fetch_recomputes_under_a_new_source_version(staged):
    compute_species_features_by_zone(AOI, period_years=[2021], engine=staged)
    _add_occurrences(
        staged,
        ("z2", "Lutra lutra", "2021-06-01"),
        ingested_at=datetime.datetime(2027, 12, 2, 2, 0, tzinfo=datetime.UTC),
    )

    report = compute_species_features_by_zone(AOI, period_years=[2021], engine=staged)

    assert report.computed == [2021]
    rows = _features(staged)
    assert rows["z2", 2021, SOURCE_VERSION].species_total_count == 1
    assert rows["z2", 2021, "gbif-2027-12-02_iucn-2026-1_compute-v1"].species_total_count == 2


def test_occurrences_of_other_aois_and_other_resolutions_are_left_out(staged):
    _add_occurrences(staged, ("z1", "Lamna nasus", "2020-02-02"), aoi="bre")
    _add_zones(staged, "z9", resolution=9)  # same AOI, another resolution: not its grid
    _add_occurrences(staged, ("z9", "Lamna nasus", "2020-02-02"))

    compute_species_features_by_zone(AOI, period_years=[2020], engine=staged)

    rows = _features(staged)
    assert rows["z1", 2020, SOURCE_VERSION].species_vu_count == 0
    assert ("z9", 2020, SOURCE_VERSION) not in rows


def test_zones_missing_from_the_grid_are_left_out_and_logged(staged, caplog):
    _add_occurrences(staged, ("gone", "Lamna nasus", "2020-02-02"))

    with caplog.at_level(logging.WARNING, logger=job.__name__):
        report = compute_species_features_by_zone(AOI, period_years=[2020], engine=staged)

    assert report.computed == [2020]
    assert ("gone", 2020, SOURCE_VERSION) not in _features(staged)
    warning = next(r for r in caplog.records if r.event == "species_features.zones_off_grid")
    assert warning.context["zones"] == 1
    # The species of a left-out zone is not in the statistics of what was written.
    assert json.loads(_runs(staged)[0].output_ref)["species"] == 4


def test_a_year_that_fails_is_reported_and_retried_on_the_next_launch(staged):
    # 2019 only has a zone that is not in the grid any more: nothing to write.
    _add_occurrences(staged, ("gone", "Lamna nasus", "2019-02-02"))

    report = compute_species_features_by_zone(AOI, engine=staged)

    assert (report.computed, report.failed) == ([2020, 2021], [2019])
    failed = _runs(staged)[0]
    assert (failed.bucket_id, failed.status) == ("2019", "failed")
    assert "1 zones missing from zones_hex" in failed.error_message

    _add_zones(staged, "gone")  # grid regenerated
    report = compute_species_features_by_zone(AOI, engine=staged)

    assert (report.computed, report.skipped, report.failed) == ([2019], [2020, 2021], [])
    assert [r.status for r in _runs(staged)] == ["success"] * 3  # the failed run was reused


def test_a_requested_year_without_occurrence_fails_without_writing(staged):
    report = compute_species_features_by_zone(AOI, period_years=[2015], engine=staged)

    assert report.failed == [2015]
    assert "0 zone/name pairs read" in _runs(staged)[0].error_message
    assert _features(staged) == {}


def test_job_fails_when_the_grid_is_missing(engine):
    _add_taxa(engine, "2026-1", ("Lutra lutra", "NT"))
    _add_occurrences(engine, ("z1", "Lutra lutra", "2020-01-01"))

    report = compute_species_features_by_zone(AOI, engine=engine)

    assert report.failed == [2020]
    assert "run generate_h3_grid first" in _runs(engine)[0].error_message


def test_job_warns_when_no_species_matches_the_red_list(engine, caplog):
    _add_zones(engine, "z1")
    _add_taxa(engine, "2026-1", ("Lamna nasus", "VU"))
    _add_occurrences(engine, ("z1", "Lutra lutra", "2020-01-01"))

    with caplog.at_level(logging.WARNING, logger=job.__name__):
        report = compute_species_features_by_zone(AOI, engine=engine)

    assert report.computed == [2020]  # the counts are still valid: 1 species, none threatened
    assert any(r.event == "species_features.no_match" for r in caplog.records)
    assert _features(engine)["z1", 2020, SOURCE_VERSION].species_total_count == 1


def test_a_year_computed_by_another_run_is_reported_as_running(staged, monkeypatch):
    real = job.compute_species_features_for_year

    def fake(inputs, period_year, engine=None):
        if period_year == 2020:
            raise JobAlreadyRunning("key-2020")
        return real(inputs, period_year, engine)

    monkeypatch.setattr(job, "compute_species_features_for_year", fake)

    report = compute_species_features_by_zone(AOI, engine=staged)

    assert (report.running, report.computed, report.failed) == ([2020], [2021], [])
