"""Définitions des jobs exposés en CLI.

Ce module ne contient PAS de logique métier : il se contente de mapper une
sous-commande CLI vers une fonction de `packages/*` ou d'un pipeline de
`jobs.pipelines`. L'idempotence et le
`job_run(...)` restent gérés dans la fonction métier appelée.

Importer ce module a pour effet de peupler le registre (`register(...)`).

Chaque job déclare sa fréquence de lancement (`schedule`, voir `jobs.registry`) :
c'est elle qui génère son timer systemd en prod. `None` = lancé à la main. Ne
planifier un job que si sa documentation fixe la fréquence.
"""

import logging
from argparse import ArgumentParser, Namespace

from clients import DEFAULT_IO_THREADS, init_db
from core import load_aoi, resolve_env
from geo import generate_h3_grid
from protected_areas import DEFAULT_MAX_CLOSED_SHARE, PROTECTED_AREA_TYPES
from scoring import METHODS, MVP_METHOD
from species import (
    SpeciesFeaturesError,
    compute_species_features_by_zone,
    update_gbif_occurrences,
)

from jobs.exit_codes import EXIT_ALREADY_RUNNING
from jobs.pipelines import update_iucn_taxonomy, update_protected_areas
from jobs.pipelines.osm_features import osm_compute_features_pending
from jobs.pipelines.osm_import import osm_import_scheduled, osm_import_snapshot
from jobs.pipelines.stress_scores import StressScoreError, compute_stress_scores
from jobs.registry import Job, register
from jobs.sentinel import (
    EXTRACTION_PIPELINE_VERSION,
    backfill_sentinel,
    extract_sentinel_data_by_aoi,
    latest_may_bucket,
    month_range,
    previous_month_bucket,
    year_range,
)

logger = logging.getLogger(__name__)


def _configure_generate_h3_grid(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--resolution",
        type=int,
        default=None,
        help="Résolution H3 (entier). Par défaut : le default_res de l'AOI.",
    )


def _run_generate_h3_grid(args: Namespace) -> None:
    generate_h3_grid(aoi_label=args.aoi, resolution=args.resolution)


register(
    Job(
        name="generate_h3_grid",
        help="Génère la grille H3 d'une AOI et la persiste dans zones_hex.",
        run=_run_generate_h3_grid,
        configure=_configure_generate_h3_grid,
        # Lancé à la main, une fois par AOI : la grille ne change que si l'AOI change.
        schedule=None,
    )
)


def _configure_update_gbif_occurrences(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )


def _run_update_gbif_occurrences(args: Namespace) -> None:
    update_gbif_occurrences(aoi_label=args.aoi)


register(
    Job(
        name="update_gbif_occurrences",
        help=(
            "Récupère les occurrences GBIF pour une AOI sur une fenêtre glissante "
            "de 10 ans et les stocke dans staging.species_occurrences_raw."
        ),
        run=_run_update_gbif_occurrences,
        configure=_configure_update_gbif_occurrences,
    )
)


# AOI du run annuel planifié : choix produit, pas un défaut technique (même AOI
# que extract_sentinel_annual).
GBIF_ANNUAL_AOI = "idf"


def _run_update_gbif_occurrences_annual(args: Namespace) -> None:
    # Un job planifié est lancé sans argument : l'AOI est fixée ici. L'année N
    # (fenêtre [N-9, N]) est celle du jour du run, calculée par le package.
    update_gbif_occurrences(aoi_label=GBIF_ANNUAL_AOI)


register(
    Job(
        name="update_gbif_occurrences_annual",
        help=(
            "Run annuel planifié : update_gbif_occurrences sur l'AOI idf, fenêtre "
            "[N-9, N] de l'année en cours."
        ),
        run=_run_update_gbif_occurrences_annual,
        # Cadence annuelle (ADR-003, update 2026-10-09) : une fois par an, en décembre pour que
        # l'année N soit presque complète dans la fenêtre [N-9, N]. Les nuits du
        # 1er au 7 servent de retry : la clé d'idempotence contient l'année, un
        # run déjà en success est sauté jusqu'à l'année suivante.
        schedule="*-12-01..07 02:00:00 Europe/Paris",
        # Premier run prod (21/12/2026, IDF, 4,35 M de lignes) : pic de 646 Mo, cache
        # disque compris. Marge de ~50 %, le volume GBIF croît chaque année.
        memory_max="1G",
    )
)


def _configure_compute_species_features(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--period_year",
        type=int,
        default=None,
        help="Ne calculer que cette année (YYYY). Par défaut : toutes les années "
        "présentes dans staging.species_occurrences_raw pour l'AOI.",
    )
    parser.add_argument(
        "--iucn_version",
        default=None,
        help="Version de la Red List à joindre (ex. '2026-1'). Par défaut : la plus "
        "récente de staging.iucn_taxa.",
    )


def _run_compute_species_features(args: Namespace) -> None:
    try:
        report = compute_species_features_by_zone(
            aoi_label=args.aoi,
            period_years=None if args.period_year is None else [args.period_year],
            iucn_version=args.iucn_version,
        )
    except SpeciesFeaturesError as e:
        # Entrée manquante (staging GBIF ou IUCN vide) : erreur attendue, pas un bug.
        raise SystemExit(f"compute_species_features_by_zone : {e}") from e
    if report.failed:
        # Code de sortie != 0 : visible par systemd / le shell. Relancer la même
        # commande ne refait que ces années (les autres sont déjà en success).
        raise SystemExit(
            f"compute_species_features_by_zone : années en échec, à relancer : "
            f"{', '.join(map(str, report.failed))} ; "
            f"en cours ailleurs : {', '.join(map(str, report.running)) or 'aucune'}"
        )
    if report.running:
        # Rien en échec : seulement des années qu'un autre run calcule déjà. Même code que
        # les autres jobs (75), pour qu'une unité systemd (`SuccessExitStatus=75`) l'ignore.
        logger.warning(
            "compute_species_features_by_zone : years running elsewhere, nothing failed",
            extra={
                "event": "species_features.running_elsewhere",
                "context": {"aoi": args.aoi, "running": report.running},
            },
        )
        raise SystemExit(EXIT_ALREADY_RUNNING)


register(
    Job(
        name="compute_species_features_by_zone",
        help=(
            "Joint GBIF et IUCN et compte les espèces par zone et par année "
            "dans species_features_by_zone."
        ),
        run=_run_compute_species_features,
        configure=_configure_compute_species_features,
        # Lancé à la main après update_gbif_occurrences_annual (1er-7 décembre) et
        # après update_iucn_taxonomy (15-21 janvier) : chacun change la source_version.
        # Le ticket #39 ne fixe pas de fréquence, le timer reste à décider.
        schedule=None,
    )
)


def _run_init_db(args: Namespace) -> None:
    init_db()


register(
    Job(
        name="init_db",
        help="Initialise le schéma de la base clients (extensions + tables).",
        run=_run_init_db,
        # Lancé à la main après un déploiement qui modifie le schéma.
        schedule=None,
    )
)


def _run_extract_sentinel(args: Namespace) -> None:
    bucket = args.bucket_id or previous_month_bucket()
    status = extract_sentinel_data_by_aoi(
        aoi_label=args.aoi,
        bucket=bucket,
        resolution=args.h3_res,
        source_version=args.source_version,
        io_threads=args.io_threads,
    )
    if status == "partial":
        # Code de sortie != 0 : systemd marque l'unité en échec (visible, alertable).
        # Le timer retente le mois les nuits suivantes ; à la main, relancer la commande.
        raise SystemExit(
            f"extract_sentinel : {bucket} incomplet (tuile(s) illisible(s)), à relancer"
        )


def _configure_extract_sentinel(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--bucket_id",
        default=None,
        help="Mois traité, 'YYYY-MM' (ex: '2025-05'). Par défaut : le mois précédent.",
    )
    parser.add_argument(
        "--h3_res",
        type=int,
        default=8,
        help="Résolution H3 (entier). Par défaut : le default_res de l'AOI.",
    )
    parser.add_argument(
        "--source_version",
        default=EXTRACTION_PIPELINE_VERSION,
        help="Version du pipeline d'extraction, pas une date "
        f"(défaut : {EXTRACTION_PIPELINE_VERSION}, la version courante du code).",
    )
    parser.add_argument(
        "--io_threads",
        type=int,
        default=DEFAULT_IO_THREADS,
        help=f"Lectures d'images parallèles par bloc de pixels (défaut : {DEFAULT_IO_THREADS}).",
    )


register(
    Job(
        name="extract_sentinel",
        help="Calcule les indices Sentinel-2 mensuels d'une AOI (Planetary Computer, ADR-004).",
        run=_run_extract_sentinel,
        configure=_configure_extract_sentinel,
        # Lancé à la main (un mois, une AOI au choix). Le run annuel planifié
        # est extract_sentinel_annual, ci-dessous.
        schedule=None,
    )
)


# AOI du run annuel planifié : choix produit, pas un défaut technique.
SENTINEL_ANNUAL_AOI = "idf"


def _run_extract_sentinel_annual(args: Namespace) -> None:
    # Un job planifié est lancé sans argument : ses paramètres sont fixés ici.
    # Dernier mois de mai terminé (et non le mois précédent : un lancement à la main hors
    # de juin traiterait un autre mois), et la résolution de référence de l'AOI
    # (`default_res` du registre des AOI) plutôt qu'une copie qui divergerait.
    _run_extract_sentinel(
        Namespace(
            aoi=SENTINEL_ANNUAL_AOI,
            bucket_id=latest_may_bucket(),
            h3_res=load_aoi(SENTINEL_ANNUAL_AOI).default_res,
            source_version=EXTRACTION_PIPELINE_VERSION,
            io_threads=DEFAULT_IO_THREADS,
        )
    )


register(
    Job(
        name="extract_sentinel_annual",
        help="Run annuel planifié : extract_sentinel sur l'AOI idf pour le dernier mois de mai.",
        run=_run_extract_sentinel_annual,
        # ADR-004 (update 2026-12-30) : chaque nuit du 5 au 10 juin. Le 5 laisse au catalogue le temps
        # d'ingérer les dernières images du mois ; les nuits suivantes servent de
        # retry (un mois déjà en success est sauté par l'idempotence de job_run).
        schedule="*-06-05..10 01:30:00 Europe/Paris",
        # Pic mesuré ~1,8 Go pour l'IDF (#99) : au-delà, le noyau tue ce job,
        # jamais PostgreSQL ni l'API.
        memory_max="2200M",
    )
)


def _run_backfill_sentinel(args: Namespace) -> None:
    if args.months:
        months = [m.strip() for m in args.months.split(",") if m.strip()]
    elif args.from_bucket and args.to_bucket:
        # Bornes en années ('2016') : le mois de mai de chaque année. Sinon, mois par mois.
        if len(args.from_bucket) != len(args.to_bucket):
            raise SystemExit(
                f"backfill_sentinel : --from et --to doivent avoir le même format (deux années "
                f"'YYYY' ou deux mois 'YYYY-MM'), reçu {args.from_bucket!r} et {args.to_bucket!r}"
            )
        by_year = len(args.from_bucket) == len("YYYY")
        months = (year_range if by_year else month_range)(args.from_bucket, args.to_bucket)
    else:
        raise SystemExit("backfill_sentinel : donner --from et --to, ou --months")
    report = backfill_sentinel(
        args.aoi,
        months,
        args.h3_res,
        source_version=args.source_version,
        io_threads=args.io_threads,
    )
    broken = report.to_retry
    if broken:
        # Code de sortie 1 : visible par systemd / le shell. Relancer la même
        # commande ne refait que ces mois (les autres sont déjà en success). Les mois
        # « en cours ailleurs » sont listés mais pas dans la commande : les rejouer
        # entrerait de nouveau en collision avec le run qui les traite.
        raise SystemExit(
            f"backfill_sentinel : {len(broken)} mois à relancer "
            f"(échec : {', '.join(report.failed) or 'aucun'} ; "
            f"incomplets : {', '.join(report.partial) or 'aucun'} ; "
            f"en cours ailleurs : {', '.join(report.running) or 'aucun'}).\n"
            f"Pour ne relancer que ceux-là : uv run biowatch-jobs --env {resolve_env()} "
            f"backfill_sentinel --aoi {args.aoi} --h3_res {args.h3_res} --months {','.join(broken)}"
        )
    if report.running:
        # Rien en échec : seulement des mois qu'un autre run traite. Même code que le job
        # unique (75), pour qu'une unité systemd (`SuccessExitStatus=75`) l'ignore.
        logger.warning(
            "backfill_sentinel : months running elsewhere, nothing failed",
            extra={
                "event": "backfill_sentinel.running_elsewhere",
                "context": {"aoi": args.aoi, "running": report.running},
            },
        )
        raise SystemExit(EXIT_ALREADY_RUNNING)


def _configure_backfill_sentinel(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--from",
        dest="from_bucket",
        help="Début de la plage : une année 'YYYY' (son mois de mai) ou un mois 'YYYY-MM'. Avec --to.",
    )
    parser.add_argument(
        "--to",
        dest="to_bucket",
        help="Fin incluse de la plage, au même format que --from.",
    )
    parser.add_argument(
        "--months",
        help="Liste de mois à (re)lancer, séparés par des virgules (ex: '2016-04,2019-07') — "
        "à la place de --from/--to, typiquement les mois signalés par un backfill précédent.",
    )
    parser.add_argument("--h3_res", type=int, default=8, help="Résolution H3 (défaut : 8).")
    parser.add_argument(
        "--source_version",
        default=EXTRACTION_PIPELINE_VERSION,
        help=f"Version du pipeline d'extraction (défaut : {EXTRACTION_PIPELINE_VERSION}).",
    )
    parser.add_argument(
        "--io_threads",
        type=int,
        default=DEFAULT_IO_THREADS,
        help=f"Lectures d'images parallèles par bloc de pixels (défaut : {DEFAULT_IO_THREADS}).",
    )


register(
    Job(
        name="backfill_sentinel",
        help="Extrait les indices Sentinel-2 sur une plage d'années (mai) ou de mois (reprise auto).",
        run=_run_backfill_sentinel,
        configure=_configure_backfill_sentinel,
        # Historique 2016 → aujourd'hui (un mois de mai par an) : lancé à la main, hors VPS.
        schedule=None,
    )
)


def _configure_osm_import_snapshot(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--bucket",
        required=True,
        help="Bucket annuel (YYYY) : importe le snapshot Geofabrik du 1er janvier.",
    )
    parser.add_argument(
        "--link",
        action="append",
        default=None,
        help="URL .pbf à importer à la place du mapping Geofabrik (répétable).",
    )


def _run_osm_import_snapshot(args: Namespace) -> None:
    osm_import_snapshot(aoi_label=args.aoi, bucket=args.bucket, links=args.link)


register(
    Job(
        name="osm_import_snapshot",
        help="Importe un snapshot OSM (Geofabrik) d'une AOI dans osm_tmp_{aoi}_{bucket}_{clé}.",
        run=_run_osm_import_snapshot,
        configure=_configure_osm_import_snapshot,
        schedule=None,
    )
)


def _configure_osm_import_scheduled(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--bucket",
        default=None,
        help="Bucket annuel (YYYY). Par défaut : l'année en cours.",
    )


def _run_osm_import_scheduled(args: Namespace) -> None:
    osm_import_scheduled(bucket=args.bucket)


register(
    Job(
        name="osm_import_scheduled",
        help="Job planifié (mensuel) : importe la prochaine région OSM pas encore importée.",
        run=_run_osm_import_scheduled,
        configure=_configure_osm_import_scheduled,
        # 1 région par mois. Le 5 plutôt que le 1er : en janvier, le snapshot
        # Geofabrik du 1er janvier doit être publié avant qu'on le demande.
        schedule="*-*-05 03:00:00 Europe/Paris",
    )
)


def _configure_osm_compute_features(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        default=None,
        help="Ne traiter que les imports de cette AOI. Par défaut : tous.",
    )
    parser.add_argument(
        "--bucket",
        default=None,
        help="Ne traiter que les imports de ce bucket annuel (YYYY). Par défaut : tous.",
    )


def _run_osm_compute_features(args: Namespace) -> None:
    report = osm_compute_features_pending(aoi_label=args.aoi, bucket=args.bucket)
    if report.failed or report.partial:
        # Code de sortie != 0 : systemd marque l'unité en échec (visible, alertable).
        # Un import en échec garde son schéma et est retenté au prochain timer ;
        # un import partiel est définitif (zones dans job_run_zone_errors).
        raise SystemExit(
            f"osm_compute_features : en échec (retentés au prochain run) : "
            f"{', '.join(report.failed) or 'aucun'} ; "
            f"partiels (voir job_run_zone_errors) : {', '.join(report.partial) or 'aucun'} ; "
            f"en cours ailleurs : {', '.join(report.running) or 'aucun'}"
        )
    if report.running:
        # Rien en échec : seulement des imports qu'un autre run calcule déjà. Même code que
        # les autres jobs (75), pour qu'une unité systemd (`SuccessExitStatus=75`) l'ignore.
        logger.warning(
            "osm_compute_features : imports running elsewhere, nothing failed",
            extra={
                "event": "osm_compute_features.running_elsewhere",
                "context": {"running": report.running},
            },
        )
        raise SystemExit(EXIT_ALREADY_RUNNING)


register(
    Job(
        name="osm_compute_features",
        help=(
            "Calcule osm_features_by_zone pour les imports OSM réussis pas encore calculés, "
            "puis supprime leur schéma osm_tmp_*."
        ),
        run=_run_osm_compute_features,
        configure=_configure_osm_compute_features,
        # Chaque nuit : ne fait rien tant qu'aucun import n'est en success (l'import
        # mensuel tourne le 5 à 03:00 ; s'il n'a pas fini à 05:00, ce sera le lendemain).
        # Un calcul en échec est retenté la nuit suivante, son schéma étant conservé.
        schedule="*-*-* 05:00:00 Europe/Paris",
    )
)


def _run_update_iucn_taxonomy(args: Namespace) -> None:
    update_iucn_taxonomy()


register(
    Job(
        name="update_iucn_taxonomy",
        help="Importe la Red List IUCN (espèces de France) dans staging.iucn_taxa.",
        run=_run_update_iucn_taxonomy,
        # Annuel (ADR-003, update 2026-10-09 : « annuel max »). Les nuits du 15 au 21 janvier servent
        # de retry : la clé d'idempotence contient la version de la Red List, une
        # version déjà importée est sautée (un seul appel API).
        schedule="*-01-15..21 04:00:00 Europe/Paris",
    )
)


def _run_update_protected_areas(args: Namespace) -> None:
    statuses = update_protected_areas(
        aoi_label=args.aoi,
        area_types=args.type,
        resolution=args.h3_res,
        max_closed_share=args.max_closed_share,
    )
    to_retry = [
        f"{area_type} ({status})"
        for area_type, status in statuses.items()
        if status in ("failed", "partial")
    ]
    if to_retry:
        # Code de sortie != 0 : systemd marque l'unité en échec (visible, alertable).
        # Relancer la même commande ne refait que ces types (les autres sont en success).
        raise SystemExit(f"update_protected_areas : à relancer pour {', '.join(to_retry)}")
    running = [area_type for area_type, status in statuses.items() if status == "running"]
    if running:
        # Rien en échec : seulement des types qu'un autre run traite déjà. Même code que
        # les autres jobs (75), pour qu'une unité systemd (`SuccessExitStatus=75`) l'ignore.
        logger.warning(
            "update_protected_areas : types running elsewhere, nothing failed",
            extra={
                "event": "update_protected_areas.running_elsewhere",
                "context": {"running": running},
            },
        )
        raise SystemExit(EXIT_ALREADY_RUNNING)


def _configure_update_protected_areas(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--type",
        action="append",
        choices=PROTECTED_AREA_TYPES,
        default=None,
        help="Type d'aire protégée à traiter (répétable). Par défaut : les trois.",
    )
    parser.add_argument(
        "--h3_res",
        type=int,
        default=None,
        help="Résolution H3 (entier). Par défaut : le default_res de l'AOI.",
    )
    parser.add_argument(
        "--max_closed_share",
        type=float,
        default=DEFAULT_MAX_CLOSED_SHARE,
        help="Part maximale des zones qu'une nouvelle édition peut fermer avant que le run "
        f"échoue sans rien écrire (défaut : {DEFAULT_MAX_CLOSED_SHARE}). 1 désactive le garde-fou.",
    )


register(
    Job(
        name="update_protected_areas",
        help="Met à jour protected_areas_by_zone (Natura 2000, réserves, ZNIEFF I) depuis l'INPN.",
        run=_run_update_protected_areas,
        configure=_configure_update_protected_areas,
        # Lancé à la main (une AOI, un type au choix). Le run mensuel planifié
        # est update_protected_areas_monthly, ci-dessous.
        schedule=None,
    )
)


# AOI du run mensuel planifié : choix produit, pas un défaut technique.
PROTECTED_AREAS_MONTHLY_AOI = "idf"


def _run_update_protected_areas_monthly(args: Namespace) -> None:
    # Un job planifié est lancé sans argument : ses paramètres sont fixés ici.
    _run_update_protected_areas(
        Namespace(
            aoi=PROTECTED_AREAS_MONTHLY_AOI,
            type=None,
            h3_res=None,
            max_closed_share=DEFAULT_MAX_CLOSED_SHARE,
        )
    )


register(
    Job(
        name="update_protected_areas_monthly",
        help="Run mensuel planifié : update_protected_areas sur l'AOI idf, les trois types.",
        run=_run_update_protected_areas_monthly,
        # ADR-011 : le 12 de chaque mois, hors des nuits Sentinel (5 au 10) et de
        # l'import OSM (le 5). Une archive inchangée est sautée après un simple HEAD ;
        # un type en échec est retenté le mois suivant.
        schedule="*-*-12 03:00:00 Europe/Paris",
        # Pic mesuré ~300 Mo pour l'IDF (trois types, résolution 8). Au premier run prod
        # (21/12/2026), le cgroup a touché 450M : le cache disque des archives (137 à
        # 233 Mo chacune) compte dans le plafond. Relevé à 700M pour garder de la marge
        # quand les archives INPN grossissent.
        memory_max="700M",
    )
)


def _run_compute_stress_scores(args: Namespace) -> None:
    try:
        report = compute_stress_scores(
            aoi_label=args.aoi,
            years=None if args.year is None else [args.year],
            method=args.method,
        )
    except StressScoreError as e:
        # Données d'entrée manquantes : erreur attendue, pas un bug.
        raise SystemExit(f"compute_stress_scores : {e}") from e
    if report.failed:
        # Code de sortie != 0 : visible par systemd / le shell. Relancer la même
        # commande ne refait que ces années (les autres sont déjà en success).
        raise SystemExit(
            f"compute_stress_scores : années en échec, à relancer : "
            f"{', '.join(map(str, report.failed))} ; "
            f"en cours ailleurs : {', '.join(map(str, report.running)) or 'aucune'}"
        )
    if report.running:
        # Rien en échec : même code que les autres jobs (75), ignoré par systemd.
        raise SystemExit(EXIT_ALREADY_RUNNING)


def _configure_compute_stress_scores(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--aoi",
        required=True,
        help="Label de l'AOI (voir packages/core/aoi/aoi_registry.json).",
    )
    parser.add_argument(
        "--year",
        type=int,
        default=None,
        help="Ne calculer que cette année (YYYY). Par défaut : toutes les années qui ont "
        "toutes leurs données.",
    )
    parser.add_argument(
        "--method",
        choices=sorted(METHODS),
        default=MVP_METHOD,
        help=f"Méthode du score global, écrite dans score_method (défaut : {MVP_METHOD}).",
    )


register(
    Job(
        name="compute_stress_scores",
        help="Calcule les scores de stress écologique par zone et par année (stress_score_by_zone).",
        run=_run_compute_stress_scores,
        configure=_configure_compute_stress_scores,
        # Lancé à la main (une AOI, une année au choix). Le run planifié est
        # compute_stress_scores_monthly, ci-dessous.
        schedule=None,
    )
)


# AOI du run planifié : choix produit, pas un défaut technique.
STRESS_SCORES_AOI = "idf"


def _run_compute_stress_scores_monthly(args: Namespace) -> None:
    # Un job planifié est lancé sans argument : ses paramètres sont fixés ici.
    _run_compute_stress_scores(Namespace(aoi=STRESS_SCORES_AOI, year=None, method=MVP_METHOD))


register(
    Job(
        name="compute_stress_scores_monthly",
        help="Run planifié : compute_stress_scores sur l'AOI idf, toutes les années complètes.",
        run=_run_compute_stress_scores_monthly,
        # ADR-015 : le score est annuel, mais ses sources arrivent à des dates différentes
        # (OSM en janvier, satellite en juin, espèces en décembre). Le 20 de chaque mois, on
        # calcule les années devenues complètes et celles dont une source a changé ; les
        # autres sont sautées par l'idempotence.
        schedule="*-*-20 03:00:00 Europe/Paris",
    )
)
