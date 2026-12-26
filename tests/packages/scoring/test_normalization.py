"""Tests for scoring.normalization and scoring.weighting."""

import math

import pytest

from scoring import Bounds, compute_bounds, normalize, normalize_all, weighted_mean


def test_normalize_applies_min_max_formula():
    assert normalize(15.0, Bounds(min=10.0, max=20.0)) == pytest.approx(0.5)


def test_normalize_bounds_map_to_zero_and_one():
    bounds = Bounds(min=-0.2, max=0.8)
    assert normalize(-0.2, bounds) == 0.0
    assert normalize(0.8, bounds) == 1.0


def test_normalize_clamps_out_of_bounds_values():
    bounds = Bounds(min=0.0, max=1.0)
    assert normalize(-1.0, bounds) == 0.0
    assert normalize(2.0, bounds) == 1.0


def test_normalize_constant_batch_gives_zero():
    assert normalize(3.0, Bounds(min=3.0, max=3.0)) == 0.0


@pytest.mark.parametrize("value", [None, math.nan, math.inf])
def test_normalize_missing_value_stays_missing(value):
    assert normalize(value, Bounds(min=0.0, max=1.0)) is None


def test_normalize_without_bounds_is_missing():
    assert normalize(0.5, None) is None


def test_compute_bounds_ignores_missing_and_non_finite():
    assert compute_bounds([None, 2.0, math.nan, -1.0, math.inf]) == Bounds(min=-1.0, max=2.0)


def test_compute_bounds_without_values_is_none():
    assert compute_bounds([None, math.nan]) is None
    assert compute_bounds([]) is None


def test_normalize_all_returns_scores_and_bounds():
    scores, bounds = normalize_all({"a": 0.0, "b": 5.0, "c": 10.0, "d": None})
    assert bounds == Bounds(min=0.0, max=10.0)
    assert scores == {"a": 0.0, "b": 0.5, "c": 1.0, "d": None}


def test_weighted_mean_all_present():
    assert weighted_mean([(0.4, 1.0), (0.6, 0.5)]) == pytest.approx(0.7)


def test_weighted_mean_renormalizes_over_present_terms():
    assert weighted_mean([(0.4, 0.8), (0.6, None)]) == pytest.approx(0.8)


def test_weighted_mean_all_missing_is_none_not_zero():
    assert weighted_mean([(0.4, None), (0.6, None)]) is None


def test_weighted_mean_rejects_non_positive_weight():
    with pytest.raises(ValueError):
        weighted_mean([(0.0, 1.0), (1.0, 1.0)])
