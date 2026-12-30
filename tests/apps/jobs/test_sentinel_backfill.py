"""Tests for jobs.sentinel.backfill."""

import datetime

import pytest
from clients import JobAlreadyRunning

from jobs.sentinel import BackfillReport, backfill_sentinel, month_range, year_range


def test_month_range_crosses_years():
    assert month_range("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]


def test_month_range_single_month():
    assert month_range("2016-01", "2016-01") == ["2016-01"]


def test_month_range_full_history_length():
    assert len(month_range("2016-01", "2026-09")) == 10 * 12 + 9


@pytest.mark.parametrize(("first", "last"), [("2016", "2016-03"), ("2016-01", "2016-13")])
def test_month_range_rejects_non_monthly(first, last):
    with pytest.raises(ValueError, match="mensuel"):
        month_range(first, last)


def test_month_range_rejects_reversed_range():
    with pytest.raises(ValueError, match="plage vide"):
        month_range("2026-02", "2025-11")


def test_year_range_gives_may_of_each_year():
    assert year_range("2016", "2018") == ["2016-05", "2017-05", "2018-05"]


@pytest.mark.parametrize(("first", "last"), [("2016-05", "2018"), ("2016", "18")])
def test_year_range_rejects_non_yearly(first, last):
    with pytest.raises(ValueError, match="année attendue"):
        year_range(first, last)


def test_year_range_rejects_reversed_range():
    with pytest.raises(ValueError, match="plage vide"):
        year_range("2018", "2016")


def test_year_range_rejects_a_may_that_is_not_over():
    """Extrait trop tôt, ce mois serait vide mais `success`, donc sauté par le run de juin."""
    with pytest.raises(ValueError, match="mai 2027 n'est pas terminé"):
        year_range("2026", "2027", today=datetime.date(2027, 5, 31))
    assert year_range("2026", "2027", today=datetime.date(2027, 6, 1)) == ["2026-05", "2027-05"]


def test_backfill_runs_every_month_in_order():
    calls = []

    def extract(**kw):
        calls.append(kw)
        return "success"

    report = backfill_sentinel(
        "idf", month_range("2016-01", "2016-03"), 8, extract=extract, io_threads=4
    )
    assert report.to_retry == []
    assert [call["bucket"] for call in calls] == ["2016-01", "2016-02", "2016-03"]
    assert calls[0] == {
        "aoi_label": "idf",
        "bucket": "2016-01",
        "resolution": 8,
        "source_version": "2.0.0",
        "io_threads": 4,
    }


def test_backfill_continues_after_a_failed_month():
    done = []

    def extract(**kw):
        if kw["bucket"] == "2016-02":
            raise RuntimeError("tunnel SSH coupé")
        done.append(kw["bucket"])
        return "success"

    report = backfill_sentinel("idf", month_range("2016-01", "2016-03"), 8, extract=extract)
    assert report.failed == ["2016-02"]
    assert report.partial == []
    assert done == ["2016-01", "2016-03"]


def test_backfill_reports_partial_months():
    """Régression : un mois incomplet (tuile illisible) passait pour réussi."""
    statuses = {"2016-01": "success", "2016-02": "partial", "2016-03": "skipped"}

    report = backfill_sentinel(
        "idf", month_range("2016-01", "2016-03"), 8, extract=lambda **kw: statuses[kw["bucket"]]
    )
    assert report.partial == ["2016-02"]
    assert report.failed == []
    assert report.to_retry == ["2016-02"]


def test_to_retry_merges_failed_and_partial_in_order_and_leaves_running_out():
    """`to_retry` se réinjecte tel quel dans `months=` : un mois en cours ailleurs y
    retomberait en collision, il reste donc dans `running`."""
    report = BackfillReport(failed=["2019-07"], partial=["2016-02", "2020-01"], running=["2018-03"])
    assert report.to_retry == ["2016-02", "2019-07", "2020-01"]
    assert report.running == ["2018-03"]


def test_backfill_reports_months_running_elsewhere_and_continues():
    """Un autre run tient ce mois : ni échec ni succès, à relancer ; les autres mois passent."""
    done = []

    def extract(**kw):
        if kw["bucket"] == "2016-02":
            raise JobAlreadyRunning("k")
        done.append(kw["bucket"])
        return "success"

    report = backfill_sentinel("idf", month_range("2016-01", "2016-03"), 8, extract=extract)
    assert report.running == ["2016-02"]
    assert report.failed == []
    assert report.to_retry == []  # ni échec ni incomplet : rien à rejouer de force
    assert done == ["2016-01", "2016-03"]


def test_backfill_all_months_running_elsewhere_is_not_a_retry():
    def extract(**kw):
        raise JobAlreadyRunning("k")

    report = backfill_sentinel("idf", month_range("2016-01", "2016-03"), 8, extract=extract)
    assert report.running == ["2016-01", "2016-02", "2016-03"]
    assert report.failed == []
    assert report.to_retry == []


def test_backfill_targeted_months_only():
    """Relance ciblée : seuls les mois donnés sont traités, dans l'ordre donné."""
    calls = []

    def extract(**kw):
        calls.append(kw["bucket"])
        return "success"

    backfill_sentinel("idf", ["2016-02", "2019-07"], 8, extract=extract)
    assert calls == ["2016-02", "2019-07"]


def test_backfill_rejects_non_monthly_month():
    with pytest.raises(ValueError, match="mensuel"):
        backfill_sentinel("idf", ["2016-02", "2019"], 8, extract=lambda **kw: "success")


def test_backfill_does_not_swallow_keyboard_interrupt():
    def extract(**kw):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        backfill_sentinel("idf", month_range("2016-01", "2016-02"), 8, extract=extract)
