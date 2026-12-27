"""Tests for scoring.global_score."""

import pytest

from scoring import (
    METHODS,
    MVP_METHOD,
    SubIndices,
    compute_all_methods,
    compute_global_score,
    method_1_weighted,
    method_2_weighted,
    method_3_temporal,
    sensitivity,
)

FULL = SubIndices(
    score_human_pressure=0.8,
    score_vegetation=0.5,
    score_biodiversity=0.4,
    score_dynamic=0.2,
    score_protection=0.0,
)
EMPTY = SubIndices(None, None, None, None)


def test_sensitivity_combines_biodiversity_and_protection():
    assert sensitivity(FULL) == pytest.approx(0.28)


def test_sensitivity_ignores_missing_protection():
    assert sensitivity(SubIndices(0.1, 0.1, 0.4, 0.1)) == pytest.approx(0.4)


def test_method_1():
    assert method_1_weighted(FULL) == pytest.approx(0.4 * 0.8 + 0.3 * 0.5 + 0.3 * 0.28)


def test_method_2():
    assert method_2_weighted(FULL) == pytest.approx(0.5 * 0.8 + 0.3 * 0.5 + 0.2 * 0.28)


def test_method_3():
    assert method_3_temporal(FULL) == pytest.approx(0.7 * method_1_weighted(FULL) + 0.3 * 0.2)


def test_missing_sub_index_renormalizes_weights():
    sub = SubIndices(0.8, None, 0.4, None)
    assert method_1_weighted(sub) == pytest.approx((0.4 * 0.8 + 0.3 * 0.4) / 0.7)


def test_method_3_without_trend_equals_method_1():
    sub = SubIndices(0.8, 0.5, 0.4, None)
    assert method_3_temporal(sub) == pytest.approx(method_1_weighted(sub))


def test_method_3_without_current_is_none():
    assert method_3_temporal(SubIndices(None, None, None, 0.9)) is None


@pytest.mark.parametrize("method", sorted(METHODS))
def test_no_data_gives_none(method):
    assert compute_global_score(EMPTY, method) is None


@pytest.mark.parametrize("method", sorted(METHODS))
def test_score_stays_in_unit_interval_and_is_reproducible(method):
    one = SubIndices(1.0, 1.0, 1.0, 1.0, 1.0)
    zero = SubIndices(0.0, 0.0, 0.0, 0.0, 0.0)
    assert compute_global_score(one, method) == pytest.approx(1.0)
    assert compute_global_score(zero, method) == 0.0
    assert compute_global_score(FULL, method) == compute_global_score(FULL, method)


def test_default_method_is_mvp():
    assert compute_global_score(FULL) == compute_global_score(FULL, MVP_METHOD)
    assert MVP_METHOD in METHODS


def test_compute_all_methods_compares_methods():
    assert set(compute_all_methods(FULL)) == set(METHODS)


def test_unknown_method_raises():
    with pytest.raises(ValueError, match="inconnue"):
        compute_global_score(FULL, "nope")
