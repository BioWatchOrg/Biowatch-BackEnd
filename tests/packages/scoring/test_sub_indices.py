"""Tests for the scoring sub-indices (pure functions, no DB)."""

import math

import pytest

from scoring import (
    MIN_BATCH_SIZE,
    Bounds,
    OsmFeatures,
    SatelliteFeatures,
    SpeciesFeatures,
    biodiversity,
    compute_sub_indices,
    dynamic,
    human_pressure,
    species_vulnerability,
    vegetation,
)


def _osm(value):
    return OsmFeatures(
        building_area_ratio=value,
        road_density_major=value,
        road_density_all=value,
        urban_landuse_ratio=value,
    )


# --- human_pressure -------------------------------------------------------------


def test_human_pressure_ranks_zones_between_zero_and_one():
    osm = {"rural": _osm(0.0), "town": _osm(5.0), "city": _osm(10.0)}
    sat = {
        "rural": SatelliteFeatures(ndbi=-0.4),
        "town": SatelliteFeatures(ndbi=0.0),
        "city": SatelliteFeatures(ndbi=0.4),
    }
    result = human_pressure(osm, sat)
    assert result.scores["rural"] == 0.0
    assert result.scores["town"] == pytest.approx(0.5)
    assert result.scores["city"] == 1.0
    assert result.bounds["ndbi"] == Bounds(min=-0.4, max=0.4)


def test_human_pressure_applies_indicator_weights():
    # Only building_area_ratio separates the zones: it weighs 0.30 of the score.
    osm = {
        "a": OsmFeatures(0.0, 1.0, 1.0, 1.0),
        "b": OsmFeatures(1.0, 1.0, 1.0, 1.0),
    }
    result = human_pressure(osm, {})
    # Constant indicators normalize to 0; NDBI is missing everywhere and dropped.
    assert result.scores["a"] == 0.0
    assert result.scores["b"] == pytest.approx(0.30 / 0.80)


def test_human_pressure_ignores_invalid_satellite_row():
    osm = {"a": _osm(0.0), "b": _osm(0.0)}
    sat = {
        "a": SatelliteFeatures(ndbi=-0.5),
        "b": SatelliteFeatures(ndbi=0.5, is_valid_data=False),
    }
    result = human_pressure(osm, sat)
    assert result.bounds["ndbi"] == Bounds(min=-0.5, max=-0.5)


def test_human_pressure_zone_without_any_feature_is_none():
    result = human_pressure({"a": _osm(1.0)}, {"b": SatelliteFeatures()})
    assert result.scores["b"] is None


def test_human_pressure_zone_only_in_satellite_uses_ndbi():
    sat = {"a": SatelliteFeatures(ndbi=0.0), "b": SatelliteFeatures(ndbi=1.0)}
    result = human_pressure({}, sat)
    assert result.scores == {"a": 0.0, "b": 1.0}


# --- vegetation -----------------------------------------------------------------


def test_vegetation_combines_state_and_loss_with_shared_bounds():
    current = {"forest": SatelliteFeatures(ndvi=0.8), "cleared": SatelliteFeatures(ndvi=0.2)}
    reference = {"forest": SatelliteFeatures(ndvi=0.8), "cleared": SatelliteFeatures(ndvi=0.8)}
    result = vegetation(current, reference)
    assert result.bounds["ndvi"] == Bounds(min=0.2, max=0.8)
    # forest: state 1 - 1 = 0, no loss.
    assert result.scores["forest"] == 0.0
    # cleared: state 1 - 0 = 1, loss 1 - 0 = 1.
    assert result.scores["cleared"] == pytest.approx(1.0)


def test_vegetation_gain_is_not_a_negative_loss():
    current = {"a": SatelliteFeatures(ndvi=0.8), "b": SatelliteFeatures(ndvi=0.4)}
    reference = {"a": SatelliteFeatures(ndvi=0.4), "b": SatelliteFeatures(ndvi=0.4)}
    result = vegetation(current, reference)
    # a gained NDVI: loss = 0, state = 1 - 1 = 0.
    assert result.scores["a"] == 0.0
    # b: state = 1 - 0 = 1, loss = 0 -> 0.4.
    assert result.scores["b"] == pytest.approx(0.4)


def test_vegetation_without_reference_uses_state_only():
    current = {"a": SatelliteFeatures(ndvi=0.2), "b": SatelliteFeatures(ndvi=0.6)}
    result = vegetation(current, {})
    assert result.scores["a"] == pytest.approx(1.0)
    assert result.scores["b"] == 0.0


def test_vegetation_constant_batch_is_not_max_degradation():
    healthy = SatelliteFeatures(ndvi=0.85)
    # Alone, or in a homogeneous batch, without reference: state is unknown.
    assert vegetation({"a": healthy}, {}).scores == {"a": None}
    assert vegetation({"a": healthy, "b": healthy}, {}).scores == {"a": None, "b": None}


def test_vegetation_constant_batch_with_reference_scores_no_loss():
    healthy = SatelliteFeatures(ndvi=0.85)
    assert vegetation({"a": healthy}, {"a": healthy}).scores == {"a": 0.0}


def test_vegetation_noise_on_homogeneous_batch_is_not_max_degradation():
    # A 0.01 NDVI move in a year is noise, not a degradation, alone or in a homogeneous batch.
    zones = [f"z{i}" for i in range(5)]
    current = dict.fromkeys(zones, SatelliteFeatures(ndvi=0.85))
    reference = dict.fromkeys(zones, SatelliteFeatures(ndvi=0.86))
    assert set(vegetation(current, reference).scores.values()) == {0.0}
    assert vegetation({"a": current["z0"]}, {"a": reference["z0"]}).scores == {"a": 0.0}


def test_vegetation_near_constant_batch_without_reference_is_none():
    current = {"a": SatelliteFeatures(ndvi=0.85), "b": SatelliteFeatures(ndvi=0.84)}
    assert vegetation(current, {}).scores == {"a": None, "b": None}


def test_vegetation_small_raw_loss_counts_as_no_loss():
    current = {"a": SatelliteFeatures(ndvi=0.78), "b": SatelliteFeatures(ndvi=0.2)}
    reference = {"a": SatelliteFeatures(ndvi=0.8), "b": SatelliteFeatures(ndvi=0.2)}
    # a: state 1 - (0.58 / 0.6), loss of 0.02 is noise -> state only weighted with 0 loss.
    expected = 0.4 * (1 - 0.58 / 0.6)
    assert vegetation(current, reference).scores["a"] == pytest.approx(expected)


def test_vegetation_without_current_ndvi_is_none():
    current = {"a": SatelliteFeatures(ndvi=None), "b": SatelliteFeatures(ndvi=0.5)}
    reference = {"a": SatelliteFeatures(ndvi=0.7)}
    assert vegetation(current, reference).scores["a"] is None


def test_vegetation_invalid_current_row_is_none():
    current = {"a": SatelliteFeatures(ndvi=0.5, is_valid_data=False)}
    assert vegetation(current, {}).scores["a"] is None


# --- biodiversity ---------------------------------------------------------------


def test_species_vulnerability_weights_threat_status():
    features = SpeciesFeatures(
        species_nt_count=1, species_vu_count=1, species_en_count=1, species_cr_count=1
    )
    assert species_vulnerability(features) == 10.0


def test_species_vulnerability_partial_counts_is_none():
    assert species_vulnerability(SpeciesFeatures(species_nt_count=3)) is None


def test_biodiversity_normalizes_raw_score():
    zero = SpeciesFeatures(0, 0, 0, 0)
    some = SpeciesFeatures(
        species_nt_count=2, species_vu_count=0, species_en_count=1, species_cr_count=0
    )
    many = SpeciesFeatures(
        species_nt_count=0, species_vu_count=0, species_en_count=0, species_cr_count=2
    )
    result = biodiversity({"none": zero, "some": some, "many": many, "unknown": SpeciesFeatures()})
    assert result.bounds["species_vulnerability"] == Bounds(min=0.0, max=8.0)
    assert result.scores == {
        "none": 0.0,
        "some": pytest.approx(5 / 8),
        "many": 1.0,
        "unknown": None,
    }


# --- dynamic --------------------------------------------------------------------


def _stable_zones(count):
    """`count` zones whose NDVI / NDBI did not move, to reach MIN_BATCH_SIZE."""
    sat = SatelliteFeatures(ndvi=0.7, ndbi=-0.3)
    zones = {f"stable{i}": sat for i in range(count)}
    return zones, dict(zones)


def test_dynamic_scores_ndvi_decline_and_ndbi_increase():
    current, reference = _stable_zones(MIN_BATCH_SIZE)
    current |= {
        "greener": SatelliteFeatures(ndvi=0.8, ndbi=-0.4),
        "built": SatelliteFeatures(ndvi=0.3, ndbi=0.1),
    }
    reference |= {
        "greener": SatelliteFeatures(ndvi=0.6, ndbi=-0.3),
        "built": SatelliteFeatures(ndvi=0.7, ndbi=-0.3),
    }
    result = dynamic(current, reference)
    assert result.scores["stable0"] == 0.0
    # An improvement is not a degradation.
    assert result.scores["greener"] == 0.0
    assert result.scores["built"] == 1.0
    assert result.bounds["ndvi_decline"] == Bounds(min=0.0, max=pytest.approx(0.4))


def test_dynamic_ignores_variations_below_min_delta():
    current, reference = _stable_zones(MIN_BATCH_SIZE)
    current |= {
        "noise": SatelliteFeatures(ndvi=0.69, ndbi=-0.29),
        "drop": SatelliteFeatures(ndvi=0.1, ndbi=0.3),
    }
    reference |= {
        "noise": SatelliteFeatures(ndvi=0.7, ndbi=-0.3),
        "drop": SatelliteFeatures(ndvi=0.8, ndbi=-0.2),
    }
    result = dynamic(current, reference)
    # A 0.01 move is sensor noise: it must not get the top rank.
    assert result.scores["noise"] == 0.0
    assert result.scores["drop"] == 1.0


def test_dynamic_only_noise_in_batch_scores_zero():
    current, reference = _stable_zones(MIN_BATCH_SIZE)
    current["noise"] = SatelliteFeatures(ndvi=0.69, ndbi=-0.29)
    reference["noise"] = SatelliteFeatures(ndvi=0.7, ndbi=-0.3)
    assert dynamic(current, reference).scores["noise"] == 0.0


def test_dynamic_single_variation_just_above_min_delta_gets_top_rank():
    current, reference = _stable_zones(MIN_BATCH_SIZE)
    current["slight_drop"] = SatelliteFeatures(ndvi=0.64, ndbi=-0.3)
    reference["slight_drop"] = SatelliteFeatures(ndvi=0.7, ndbi=-0.3)
    result = dynamic(current, reference)
    # Above MIN_DELTA the move is a signal, not noise: its NDVI decline takes the top rank
    # (1.0, weighted 0.5) even though it is only 0.06. No NDBI increase in the batch → 0.
    assert result.bounds["ndvi_decline"] == Bounds(min=0.0, max=pytest.approx(0.06))
    assert result.scores["slight_drop"] == pytest.approx(0.5)
    assert result.scores["stable0"] == 0.0


def test_human_pressure_near_constant_ndbi_is_not_thresholded():
    sat = {"a": SatelliteFeatures(ndbi=0.10), "b": SatelliteFeatures(ndbi=0.11)}
    result = human_pressure({}, sat)
    # MIN_DELTA only applies to variations: a level spreads over [0, 1] by min-max.
    assert result.scores["a"] == 0.0
    assert result.scores["b"] == 1.0


def test_dynamic_nan_reference_is_missing_not_zero():
    current, reference = _stable_zones(MIN_BATCH_SIZE)
    current["z"] = SatelliteFeatures(ndvi=0.7, ndbi=-0.3)
    reference["z"] = SatelliteFeatures(ndvi=math.nan, ndbi=-math.inf)
    assert dynamic(current, reference).scores["z"] is None


def test_dynamic_small_batch_is_none_even_after_a_strong_drop():
    current = {"a": SatelliteFeatures(ndvi=0.1, ndbi=0.3)}
    reference = {"a": SatelliteFeatures(ndvi=0.8, ndbi=-0.2)}
    result = dynamic(current, reference)
    assert result.scores["a"] is None
    assert result.bounds == {"ndvi_decline": None, "ndbi_increase": None}


def test_dynamic_uses_available_delta_only():
    current, reference = _stable_zones(MIN_BATCH_SIZE)
    current["a"] = SatelliteFeatures(ndvi=0.3, ndbi=None)
    reference["a"] = SatelliteFeatures(ndvi=0.7, ndbi=0.0)
    result = dynamic(current, reference)
    assert result.scores["a"] == 1.0
    assert result.scores["stable0"] == 0.0


def test_dynamic_without_reference_is_none():
    result = dynamic({"a": SatelliteFeatures(ndvi=0.5, ndbi=0.0)}, {})
    assert result.scores["a"] is None


# --- compute_sub_indices --------------------------------------------------------


def test_compute_sub_indices_returns_one_entry_per_zone_with_null_protection():
    zones = ["a", "b"]
    batch = compute_sub_indices(
        zones,
        osm={"a": _osm(0.0), "b": _osm(1.0), "outside": _osm(100.0)},
        satellite={
            "a": SatelliteFeatures(ndvi=0.8, ndbi=-0.3),
            "b": SatelliteFeatures(ndvi=0.4, ndbi=0.1),
        },
        satellite_reference={
            "a": SatelliteFeatures(ndvi=0.8, ndbi=-0.3),
            "b": SatelliteFeatures(ndvi=0.8, ndbi=-0.3),
        },
        species={"a": SpeciesFeatures(0, 0, 0, 0), "b": SpeciesFeatures(0, 0, 0, 1)},
    )
    assert set(batch.by_zone) == {"a", "b"}
    a, b = batch.by_zone["a"], batch.by_zone["b"]
    assert (a.score_human_pressure, b.score_human_pressure) == (0.0, 1.0)
    assert (a.score_vegetation, b.score_vegetation) == (0.0, pytest.approx(1.0))
    assert (a.score_biodiversity, b.score_biodiversity) == (0.0, 1.0)
    # Two zones are below MIN_BATCH_SIZE: no relative dynamic ranking.
    assert (a.score_dynamic, b.score_dynamic) == (None, None)
    assert a.score_protection is None and b.score_protection is None
    # Zones outside the batch never weigh on the normalization.
    assert batch.bounds["human_pressure.building_area_ratio"] == Bounds(min=0.0, max=1.0)


def test_compute_sub_indices_zone_without_features_is_all_none():
    batch = compute_sub_indices(
        ["a", "empty"],
        osm={"a": _osm(1.0)},
        satellite={"a": SatelliteFeatures(ndvi=0.5, ndbi=0.0)},
        satellite_reference={},
        species={},
        protection={"a": 0.3},
    )
    empty = batch.by_zone["empty"]
    assert (
        empty.score_human_pressure,
        empty.score_vegetation,
        empty.score_biodiversity,
        empty.score_dynamic,
        empty.score_protection,
    ) == (None, None, None, None, None)
    assert batch.by_zone["a"].score_protection == 0.3
