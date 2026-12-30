"""Backfill : enchaîne l'extraction sur une plage d'années (mai) ou de mois (ADR-004).

Aucune mécanique de reprise propre : chaque mois est un `job_run` idempotent.
Relancer la même commande saute les mois déjà en `success` et refait ceux en
`failed`, `partial` ou interrompus (`running`).
"""

import datetime
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from clients import JobAlreadyRunning
from core import BucketId
from jobs.sentinel.extract import (
    EXTRACTION_PIPELINE_VERSION,
    MONTHLY_BUCKET_RE,
    REFERENCE_MONTH,
    ExtractionStatus,
    extract_sentinel_data_by_aoi,
    latest_may_bucket,
)

logger = logging.getLogger(__name__)

YEAR_RE = re.compile(r"^\d{4}$")


def month_range(first: BucketId, last: BucketId) -> list[BucketId]:
    """Mois de `first` à `last` inclus, ex. ("2025-11", "2026-02") -> 4 mois."""
    for bucket in (first, last):
        if not MONTHLY_BUCKET_RE.fullmatch(bucket):
            raise ValueError(f"bucket mensuel attendu ('YYYY-MM'), reçu {bucket!r}")
    year, month = (int(part) for part in first.split("-"))
    end = tuple(int(part) for part in last.split("-"))
    if (year, month) > end:
        raise ValueError(f"plage vide : {first} est après {last}")
    months: list[BucketId] = []
    while (year, month) <= end:
        months.append(f"{year}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def year_range(first: str, last: str, today: datetime.date | None = None) -> list[BucketId]:
    """Mois de mai de `first` à `last` inclus, ex. ("2016", "2018") -> 3 mois de mai.

    Refuse une année dont le mois de mai n'est pas terminé : il serait extrait vide ou
    incomplet, marqué `success`, puis sauté par le run annuel.
    """
    for year in (first, last):
        if not YEAR_RE.fullmatch(year):
            raise ValueError(f"année attendue ('YYYY'), reçu {year!r}")
    if first > last:
        raise ValueError(f"plage vide : {first} est après {last}")
    latest = latest_may_bucket(today)
    if f"{last}-{REFERENCE_MONTH:02d}" > latest:
        raise ValueError(f"mai {last} n'est pas terminé (dernier disponible : {latest})")
    return [f"{year}-{REFERENCE_MONTH:02d}" for year in range(int(first), int(last) + 1)]


@dataclass
class BackfillReport:
    """Bilan d'un backfill : les mois à relancer (`failed`, `partial`) et ceux en cours ailleurs."""

    failed: list[BucketId] = field(default_factory=list)  # exception : run `failed`
    partial: list[BucketId] = field(default_factory=list)  # tuile(s) illisible(s)
    # Un autre run tient la clé (`JobAlreadyRunning`) : mois non confirmé, ni échec ni
    # succès. Volontairement hors de `to_retry` : le rejouer de force entrerait en collision
    # avec le run qui le traite ; il se vérifie une fois cet autre run terminé.
    running: list[BucketId] = field(default_factory=list)

    @property
    def to_retry(self) -> list[BucketId]:
        """Mois en échec ou incomplets, à rejouer : peut se réinjecter tel quel dans `months=`."""
        return sorted(self.failed + self.partial)


def backfill_sentinel(
    aoi_label: str,
    months: Sequence[BucketId],
    resolution: int,
    *,
    source_version: str = EXTRACTION_PIPELINE_VERSION,
    extract: Callable[..., ExtractionStatus] = extract_sentinel_data_by_aoi,
    **extract_kwargs: object,
) -> BackfillReport:
    """Lance l'extraction pour chaque mois de `months` ; renvoie le bilan par mois.

    `months` : une plage d'années (`year_range("2016", "2026")`, mois de mai), une
    plage de mois (`month_range("2016-01", "2026-09")`) ou une liste
    ciblée, typiquement `report.to_retry` d'un backfill précédent.

    Un mois en échec (`failed`) ou incomplet (`partial`, une tuile illisible)
    n'arrête pas le backfill : il est journalisé puis on passe au suivant.
    Relancer la même commande ne refait que ces mois (les autres sont sautés).
    Un mois qu'un autre run traite déjà (`running`) est signalé à part, sans être
    compté dans `to_retry`.
    """
    for bucket in months:
        if not MONTHLY_BUCKET_RE.fullmatch(bucket):
            raise ValueError(f"bucket mensuel attendu ('YYYY-MM'), reçu {bucket!r}")
    report = BackfillReport()
    log_ctx = {
        "aoi": aoi_label,
        "first": min(months, default=None),
        "last": max(months, default=None),
        "n_months": len(months),
    }
    logger.info(
        "sentinel backfill started", extra={"event": "sentinel.backfill_start", "context": log_ctx}
    )
    for bucket in months:
        try:
            status = extract(
                aoi_label=aoi_label,
                bucket=bucket,
                resolution=resolution,
                source_version=source_version,
                **extract_kwargs,
            )
        except JobAlreadyRunning:
            report.running.append(bucket)
            logger.warning(
                "sentinel backfill month running elsewhere",
                extra={
                    "event": "sentinel.backfill_month_running",
                    "context": {**log_ctx, "bucket": bucket},
                },
            )
            continue
        except Exception as e:  # frontière d'orchestration : un mois ne bloque pas les autres
            report.failed.append(bucket)
            logger.exception(
                "sentinel backfill month failed",
                extra={
                    "event": "sentinel.backfill_month_error",
                    "context": {**log_ctx, "bucket": bucket, "error": str(e)},
                },
            )
            continue
        if status == "partial":
            report.partial.append(bucket)
            logger.warning(
                "sentinel backfill month incomplete",
                extra={
                    "event": "sentinel.backfill_month_partial",
                    "context": {**log_ctx, "bucket": bucket},
                },
            )
    logger.info(
        "sentinel backfill finished",
        extra={
            "event": "sentinel.backfill_done",
            "context": {
                **log_ctx,
                "n_to_retry": len(report.to_retry),  # échecs + incomplets, sans `running`
                "failed": report.failed,
                "partial": report.partial,
                "running": report.running,
            },
        },
    )
    return report
