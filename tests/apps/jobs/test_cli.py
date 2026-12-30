"""Tests pour jobs.cli — parser, puis `main()` de bout en bout.

Les tests de `build_parser` ne lancent rien (parse_args ne fait que fixer les
defaults). Les tests de `main` observent le comportement réel : variables
posées, niveau de log configuré, events JSON émis sur stdout, code de sortie —
avec un faux job quand le job importe peu, avec les vrais jobs enregistrés
quand c'est le trajet complet (CLI → job → `get_engine` → garde-fous) qui est
en jeu, et jusqu'à une vraie base avec `TEST_DATABASE_URL`.
"""

import json
import logging
import os

import pytest
from clients import JobAlreadyRunning
from core import ENV_VAR

import jobs.cli as cli
from jobs.cli import build_parser
from jobs.registry import Job, get_jobs

# Args factices valides pour les jobs qui ont des arguments obligatoires.
REQUIRED_ARGS = {
    "generate_h3_grid": ["--aoi", "paris", "--resolution", "8"],
    "update_gbif_occurrences": ["--aoi", "paris"],
    "compute_species_features_by_zone": ["--aoi", "paris"],
    "extract_sentinel": ["--aoi", "paris", "--bucket_id", "2025-05"],
    "backfill_sentinel": ["--aoi", "paris", "--months", "2016-01"],
    "osm_import_snapshot": ["--aoi", "idf", "--bucket", "2016"],
    "update_protected_areas": ["--aoi", "idf"],
    "compute_stress_scores": ["--aoi", "idf"],
}


def test_every_registered_job_is_a_subcommand():
    """Chaque job du registre est exposé et parse au moins avec `--help`.

    On teste le comportement public (parse_args) plutôt que d'introspecter les
    internes d'argparse : `--help` sort en SystemExit(0) si la sous-commande
    existe, sinon argparse sort en SystemExit(2) avant d'atteindre `--help`.
    """
    parser = build_parser()
    for name in get_jobs():
        with pytest.raises(SystemExit) as exc:
            parser.parse_args([name, "--help"])
        assert exc.value.code == 0


def test_each_job_dispatches_to_its_run():
    """Chaque sous-commande fixe `_run` sur le callable du job enregistré."""
    parser = build_parser()
    for name, job in get_jobs().items():
        # On donne des args factices valides selon le job connu.
        argv = [name, *REQUIRED_ARGS.get(name, [])]
        args = parser.parse_args(argv)
        assert args._run is job.run


def test_generate_h3_grid_parses_args():
    parser = build_parser()
    args = parser.parse_args(["generate_h3_grid", "--aoi", "paris", "--resolution", "8"])
    assert args.job == "generate_h3_grid"
    assert args.aoi == "paris"
    assert args.resolution == 8
    assert isinstance(args.resolution, int)


def test_generate_h3_grid_requires_aoi():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["generate_h3_grid"])


def test_generate_h3_grid_resolution_is_optional_defaults_to_none():
    """--resolution omis ⇒ None : generate_h3_grid retombera sur default_res."""
    parser = build_parser()
    args = parser.parse_args(["generate_h3_grid", "--aoi", "idf"])
    assert args.resolution is None


def test_generate_h3_grid_resolution_must_be_int():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["generate_h3_grid", "--aoi", "paris", "--resolution", "huit"])


def test_update_iucn_taxonomy_has_no_country_option():
    """MVP France uniquement : la table n'a pas de colonne pays."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(["update_iucn_taxonomy", "--country", "BE"])


def test_update_iucn_taxonomy_dispatches_to_the_pipeline(monkeypatch):
    import jobs.definitions as definitions

    calls: list[bool] = []
    monkeypatch.setattr(definitions, "update_iucn_taxonomy", lambda: calls.append(True))
    args = build_parser().parse_args(["update_iucn_taxonomy"])

    args._run(args)

    assert calls == [True]


def test_no_job_is_rejected():
    """`required=True` sur le sous-parser : appeler sans job échoue."""
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([])


def test_unknown_job_is_rejected():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["does_not_exist"])


def test_osm_import_snapshot_parses_args():
    parser = build_parser()
    args = parser.parse_args(
        [
            "osm_import_snapshot",
            "--aoi",
            "idf",
            "--bucket",
            "2016",
            "--link",
            "https://x/a.osm.pbf",
            "--link",
            "https://x/b.osm.pbf",
        ]
    )
    assert (args.aoi, args.bucket) == ("idf", "2016")
    assert args.link == ["https://x/a.osm.pbf", "https://x/b.osm.pbf"]


def test_osm_import_snapshot_defaults_to_no_links():
    args = build_parser().parse_args(["osm_import_snapshot", "--aoi", "idf", "--bucket", "2016"])
    assert args.link is None


def test_osm_import_snapshot_requires_aoi_and_bucket():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["osm_import_snapshot", "--aoi", "idf"])
    with pytest.raises(SystemExit):
        parser.parse_args(["osm_import_snapshot", "--bucket", "2016"])


def test_osm_jobs_have_no_env_option_of_their_own():
    """L'env est le `--env` global de la CLI (#18) : un `--env` de job l'écraserait."""
    parser = build_parser()
    args = parser.parse_args(["--env", "prod", "osm_import_scheduled"])
    assert args.env == "prod"
    for argv in (
        ["osm_import_scheduled", "--env", "prod"],
        ["osm_import_snapshot", "--aoi", "idf", "--bucket", "2016", "--env", "prod"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)


def test_osm_import_scheduled_defaults():
    args = build_parser().parse_args(["osm_import_scheduled"])
    assert args.bucket is None


def test_osm_jobs_call_their_pipeline(monkeypatch):
    import jobs.definitions as definitions

    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        definitions, "osm_import_snapshot", lambda **kw: calls.append(("snapshot", kw))
    )
    monkeypatch.setattr(
        definitions, "osm_import_scheduled", lambda **kw: calls.append(("scheduled", kw))
    )
    parser = build_parser()
    for argv in (
        ["osm_import_snapshot", "--aoi", "idf", "--bucket", "2016"],
        ["osm_import_scheduled", "--bucket", "2017"],
    ):
        args = parser.parse_args(argv)
        args._run(args)

    assert calls == [
        ("snapshot", {"aoi_label": "idf", "bucket": "2016", "links": None}),
        ("scheduled", {"bucket": "2017"}),
    ]


def test_env_flag_defaults_to_none_so_resolution_can_apply():
    """Sans `--env`, le parser laisse None : c'est `resolve_env` qui tranche."""
    parser = build_parser()
    args = parser.parse_args(["generate_h3_grid", "--aoi", "idf"])
    assert args.env is None


@pytest.mark.parametrize("value", ["dev", "prod"])
def test_env_flag_is_parsed(value):
    parser = build_parser()
    args = parser.parse_args(["--env", value, "generate_h3_grid", "--aoi", "idf"])
    assert args.env == value


@pytest.mark.parametrize("raw", ["PROD", " prod ", "Prod"])
def test_env_flag_is_normalized_like_the_variable(raw):
    """`--env PROD` et `BIOWATCH_ENV=PROD` doivent se comporter pareil."""
    parser = build_parser()
    args = parser.parse_args(["--env", raw, "generate_h3_grid", "--aoi", "idf"])
    assert args.env == "prod"


def test_unknown_env_is_rejected_by_the_parser():
    """`choices` refuse un env inconnu dès le parsing, avant tout accès DB."""
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--env", "staging", "generate_h3_grid", "--aoi", "idf"])


POSTGRES_VARS = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
)


def _fake_job(run):
    """Un job minimal enregistrable, pour piloter `main` sans job métier réel."""
    return {"fake_job": Job(name="fake_job", help="job de test", run=run)}


def _exit_status(exc: SystemExit) -> int:
    """Statut réel du process pour un `SystemExit`, avec la sémantique de l'interpréteur.

    `SystemExit("message")` affiche le message sur stderr et sort en 1 ;
    `exc.code` vaut alors la chaîne, donc `exc.code != 0` ne prouverait rien.
    """
    if exc.code is None:
        return 0
    if isinstance(exc.code, int):
        return exc.code
    return 1


def _json_events(stdout: str) -> list[dict]:
    """Lignes JSON émises par le logging sur stdout (ce que Logdy ingère)."""
    return [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]


def _no_connection(*_args, **_kwargs):
    raise AssertionError(
        "create_engine ne doit pas être appelé : refus attendu avant toute connexion"
    )


@pytest.fixture(autouse=True)
def _restore_root_logger():
    """`main()` configure réellement le logging : on rend le root logger intact ensuite."""
    root = logging.getLogger()
    saved_level, saved_handlers = root.level, list(root.handlers)
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def test_main_exports_the_env_before_dispatching(monkeypatch, project_root):
    """`main` pose BIOWATCH_ENV avant d'appeler le job.

    Invariant critique : `get_engine` est mis en cache dès le premier appel,
    donc l'env doit être fixé avant que le job ne touche la DB.
    """
    seen: dict[str, str | None] = {}

    def fake_run(_args):
        seen["env"] = os.environ.get(ENV_VAR)

    # Prod exige son fichier : on simule le VPS, où `.env.prod` existe.
    (project_root / ".env.prod").write_text("")
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(fake_run))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "--env", "prod", "fake_job"])

    cli.main()

    assert seen["env"] == "prod"


def test_log_level_from_env_file_is_applied_to_the_jobs(monkeypatch, project_root):
    """`LOG_LEVEL=WARNING` dans `.env.<env>` ⇒ le root logger tourne en WARNING.

    Régression : le dotenv n'était chargé qu'au premier accès DB, donc après la
    configuration du logging — `LOG_LEVEL` n'avait alors aucun effet sur les
    jobs, alors que `.env.dev.example` le documente comme un réglage actif. On
    observe le niveau réellement configuré, pas l'ordre des appels dans `main`.
    """
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    (project_root / ".env.dev").write_text("LOG_LEVEL=WARNING\n")
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(lambda _args: None))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "fake_job"])

    cli.main()

    assert logging.getLogger().level == logging.WARNING


def test_debug_flag_wins_over_the_env_file_level(monkeypatch, project_root):
    """`--debug` force DEBUG même si `.env.dev` dit WARNING (réglage ponctuel de dev)."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    (project_root / ".env.dev").write_text("LOG_LEVEL=WARNING\n")
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(lambda _args: None))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "--debug", "fake_job"])

    cli.main()

    assert logging.getLogger().level == logging.DEBUG


@pytest.mark.parametrize(
    "database_url",
    [None, "postgresql+psycopg://u:p@prod.internal:5432/biowatch_prod"],
    ids=["no-connection-var", "DATABASE_URL-exported"],
)
def test_prod_without_env_file_fails_before_db_access(
    monkeypatch, project_root, capsys, database_url
):
    """`--env prod` sans `.env.prod` ⇒ sortie propre, le job n'est jamais appelé.

    Scénario clé du ticket : la base prod ne doit pas être atteignable depuis
    un poste local. Le refus ne dépend pas des variables de connexion : même
    avec un `DATABASE_URL` déjà exporté dans le shell, on n'arrive pas au job
    (donc pas au premier `get_engine`). L'échec sort aussi en JSON sur stdout :
    sur le VPS, c'est la seule trace que Logdy verrait.
    """
    # `project_root` est vide : aucun .env.prod.
    monkeypatch.delenv(ENV_VAR, raising=False)
    if database_url is None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("DATABASE_URL", database_url)

    job_called = False

    def fake_run(_args):
        nonlocal job_called
        job_called = True

    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(fake_run))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "--env", "prod", "fake_job"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert job_called is False
    assert _exit_status(exc.value) == 1
    message = str(exc.value)
    assert ".env.prod" in message
    assert "prod" in message
    events = _json_events(capsys.readouterr().out)
    assert [(e["event"], e["level"]) for e in events] == [("cli.config_error", "WARNING")]


def test_unknown_env_from_variable_exits_cleanly(monkeypatch):
    """`BIOWATCH_ENV=staging` (hors flag, donc hors `choices` d'argparse) ⇒ pas de traceback."""
    monkeypatch.setenv(ENV_VAR, "staging")
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(lambda _args: None))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "fake_job"])

    with pytest.raises(SystemExit, match="staging"):
        cli.main()


def test_database_config_error_from_the_job_exits_cleanly(monkeypatch, project_root, capsys):
    """Base mal nommée pour l'env (ex. tunnel prod en dev) ⇒ exit 1, pas de traceback.

    L'erreur ne peut être levée qu'au premier accès DB, donc à l'intérieur du
    job : `main` doit quand même la transformer en message lisible, et la
    logger en WARNING (erreur attendue), après le `cli.start` en INFO.
    """
    from clients import DatabaseEnvMismatchError

    def fake_run(_args):
        raise DatabaseEnvMismatchError(
            "Base 'biowatch_prod' incohérente avec l'environnement 'dev'"
        )

    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(fake_run))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "fake_job"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert _exit_status(exc.value) == 1
    assert "biowatch_prod" in str(exc.value)
    events = _json_events(capsys.readouterr().out)
    assert [(e["event"], e["level"]) for e in events] == [
        ("cli.start", "INFO"),
        ("cli.config_error", "WARNING"),
    ]
    assert events[0]["context"] == {"env": "dev", "job": "fake_job"}


def test_invalid_log_level_from_env_file_exits_cleanly(monkeypatch, project_root):
    """`LOG_LEVEL=verbose` dans `.env.dev` ⇒ erreur de config lisible, pas de ValueError brut.

    Depuis que le dotenv est chargé avant `setup_logging`, cette valeur est
    réellement appliquée : une faute de frappe doit être traitée comme les
    autres erreurs de configuration.
    """
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    (project_root / ".env.dev").write_text("LOG_LEVEL=verbose\n")
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(lambda _args: None))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "fake_job"])

    with pytest.raises(SystemExit, match="LOG_LEVEL"):
        cli.main()


@pytest.mark.parametrize(
    "argv",
    [["init_db"], ["generate_h3_grid", "--aoi", "idf", "--resolution", "5"]],
    ids=["init_db", "generate_h3_grid"],
)
def test_forgotten_prod_tunnel_is_refused_by_a_real_job_before_any_connection(
    monkeypatch, project_root, capsys, argv
):
    """Tunnel prod oublié dans le shell + job RÉEL sans `--env` ⇒ refus avant toute connexion.

    Pas de faux job : on traverse la vraie chaîne CLI → job enregistré →
    `get_engine` → `_build_database_url`. `create_engine` est piégé pour prouver
    qu'aucune connexion n'est même tentée. Aucune base requise.
    """
    from clients.db import session as db_session

    monkeypatch.delenv(ENV_VAR, raising=False)
    for var in POSTGRES_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:55432/biowatch_prod")
    monkeypatch.setattr(db_session, "create_engine", _no_connection)
    db_session.get_engine.cache_clear()
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", *argv])

    try:
        with pytest.raises(SystemExit) as exc:
            cli.main()
    finally:
        db_session.get_engine.cache_clear()

    message = str(exc.value)
    assert _exit_status(exc.value) == 1
    assert "biowatch_prod" in message and "_dev" in message
    assert "u:p@" not in message  # jamais l'URL ni le mot de passe
    events = _json_events(capsys.readouterr().out)
    assert ("cli.config_error", "WARNING") in [(e["event"], e["level"]) for e in events]
    assert not [
        e for e in events if e["level"] == "ERROR"
    ]  # un refus attendu n'est pas une exception


def test_init_db_reaches_the_dev_database_through_the_guards(
    monkeypatch, project_root, capsys, postgis_url
):
    """Chemin nominal bout-en-bout : CLI → `init_db` → `get_engine` → garde-fous → vraie base.

    Le nom de la base de test finit par `_dev` : les deux garde-fous laissent
    passer, le schéma est créé, l'event de succès est émis. Complète les tests
    de refus : les garde-fous ne bloquent pas le cas légitime.
    """
    from sqlalchemy import text

    from clients.db import session as db_session

    monkeypatch.delenv(ENV_VAR, raising=False)
    for var in POSTGRES_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DATABASE_URL", postgis_url)
    db_session.get_engine.cache_clear()
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "init_db"])

    try:
        cli.main()
        engine = db_session.get_engine()
        assert (engine.url.database or "").endswith("_dev")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT to_regclass('public.zones_hex') IS NOT NULL"))
        engine.dispose()
    finally:
        db_session.get_engine.cache_clear()

    events = [e["event"] for e in _json_events(capsys.readouterr().out)]
    assert events[0] == "cli.start"
    assert "db.init_db.success" in events


def test_osm_compute_features_defaults_to_every_pending_import():
    args = build_parser().parse_args(["osm_compute_features"])
    assert (args.aoi, args.bucket) == (None, None)


def test_osm_compute_features_calls_its_pipeline_with_filters(monkeypatch):
    import jobs.definitions as definitions
    from jobs.pipelines.osm_features import ComputeReport

    calls: list[dict] = []

    def pending(**kw):
        calls.append(kw)
        return ComputeReport(computed=["idf/2016"])

    monkeypatch.setattr(definitions, "osm_compute_features_pending", pending)
    args = build_parser().parse_args(["osm_compute_features", "--aoi", "idf", "--bucket", "2016"])
    args._run(args)
    assert calls == [{"aoi_label": "idf", "bucket": "2016"}]


@pytest.mark.parametrize(
    "report_kw",
    [{"failed": ["idf/2016"]}, {"partial": ["idf/2017"]}],
)
def test_osm_compute_features_exits_non_zero_on_failed_or_partial(monkeypatch, report_kw):
    """Code != 0 : systemd marque l'unité en échec, visible et alertable."""
    import jobs.definitions as definitions
    from jobs.pipelines.osm_features import ComputeReport

    monkeypatch.setattr(
        definitions, "osm_compute_features_pending", lambda **kw: ComputeReport(**report_kw)
    )
    args = build_parser().parse_args(["osm_compute_features"])
    with pytest.raises(SystemExit, match="osm_compute_features"):
        args._run(args)


def test_osm_compute_features_missing_schema_is_not_an_exit_error(monkeypatch):
    """Un schéma disparu demande une réimport (action humaine), signalé en WARNING."""
    import jobs.definitions as definitions
    from jobs.pipelines.osm_features import ComputeReport

    monkeypatch.setattr(
        definitions,
        "osm_compute_features_pending",
        lambda **kw: ComputeReport(missing_schema=["idf/2016"]),
    )
    args = build_parser().parse_args(["osm_compute_features"])
    args._run(args)


def test_extract_sentinel_bucket_defaults_to_previous_month(monkeypatch):
    """Sans --bucket_id, le job traite le mois précédent."""
    import jobs.definitions as definitions

    seen = {}
    monkeypatch.setattr(definitions, "previous_month_bucket", lambda: "2026-09")
    monkeypatch.setattr(
        definitions,
        "extract_sentinel_data_by_aoi",
        lambda **kwargs: seen.update(kwargs) or "success",
    )
    args = build_parser().parse_args(["extract_sentinel", "--aoi", "idf"])
    args._run(args)
    assert seen["bucket"] == "2026-09"
    assert seen["io_threads"] == 16


def test_update_gbif_occurrences_dispatches_the_aoi(monkeypatch):
    """La sous-commande transmet `--aoi` à `update_gbif_occurrences`."""
    import jobs.definitions as definitions

    seen = {}
    monkeypatch.setattr(definitions, "update_gbif_occurrences", lambda **kw: seen.update(kw))
    args = build_parser().parse_args(["update_gbif_occurrences", "--aoi", "idf"])
    args._run(args)
    assert seen == {"aoi_label": "idf"}


def test_update_gbif_occurrences_annual_runs_without_argument_on_idf(monkeypatch):
    """Le run planifié est lancé sans argument : l'AOI idf est fixée dans le registre."""
    import jobs.definitions as definitions

    seen = {}
    monkeypatch.setattr(definitions, "update_gbif_occurrences", lambda **kw: seen.update(kw))
    args = build_parser().parse_args(["update_gbif_occurrences_annual"])
    args._run(args)
    assert seen == {"aoi_label": "idf"}


def _species_report(**lists):
    from species import ComputeReport

    return ComputeReport(**lists)


def test_compute_species_features_dispatches_its_options(monkeypatch):
    """Par défaut toutes les années et la dernière Red List ; `--period_year` en isole une."""
    import jobs.definitions as definitions

    calls = []
    monkeypatch.setattr(
        definitions,
        "compute_species_features_by_zone",
        lambda **kw: calls.append(kw) or _species_report(computed=[2020]),
    )
    parser = build_parser()
    for argv in (
        ["--aoi", "idf"],
        ["--aoi", "idf", "--period_year", "2020", "--iucn_version", "2026-1"],
    ):
        args = parser.parse_args(["compute_species_features_by_zone", *argv])
        args._run(args)
    assert calls == [
        {"aoi_label": "idf", "period_years": None, "iucn_version": None},
        {"aoi_label": "idf", "period_years": [2020], "iucn_version": "2026-1"},
    ]


def test_compute_species_features_exits_1_when_a_year_failed(monkeypatch):
    import jobs.definitions as definitions

    monkeypatch.setattr(
        definitions,
        "compute_species_features_by_zone",
        lambda **kw: _species_report(computed=[2019], failed=[2020, 2021], running=[2022]),
    )
    args = build_parser().parse_args(["compute_species_features_by_zone", "--aoi", "idf"])
    with pytest.raises(SystemExit, match="2020, 2021 ; en cours ailleurs : 2022"):
        args._run(args)


def test_compute_species_features_exits_75_when_years_only_run_elsewhere(monkeypatch):
    import jobs.definitions as definitions
    from jobs.exit_codes import EXIT_ALREADY_RUNNING

    monkeypatch.setattr(
        definitions,
        "compute_species_features_by_zone",
        lambda **kw: _species_report(computed=[2019], running=[2020]),
    )
    args = build_parser().parse_args(["compute_species_features_by_zone", "--aoi", "idf"])
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    assert exc.value.code == EXIT_ALREADY_RUNNING


def test_compute_species_features_exits_without_traceback_on_a_missing_input(monkeypatch):
    """Staging GBIF ou IUCN vide : message lisible, pas une exception non gérée."""
    import jobs.definitions as definitions
    from species import SpeciesFeaturesError

    def missing_input(**kw):
        raise SpeciesFeaturesError("staging.iucn_taxa is empty: run update_iucn_taxonomy first")

    monkeypatch.setattr(definitions, "compute_species_features_by_zone", missing_input)
    args = build_parser().parse_args(["compute_species_features_by_zone", "--aoi", "idf"])
    with pytest.raises(SystemExit, match="run update_iucn_taxonomy first"):
        args._run(args)


def test_extract_sentinel_explicit_bucket(monkeypatch):
    import jobs.definitions as definitions

    seen = {}
    monkeypatch.setattr(
        definitions,
        "extract_sentinel_data_by_aoi",
        lambda **kwargs: seen.update(kwargs) or "success",
    )
    args = build_parser().parse_args(
        ["extract_sentinel", "--aoi", "idf", "--bucket_id", "2025-05", "--io_threads", "4"]
    )
    args._run(args)
    assert seen["bucket"] == "2025-05"
    assert seen["io_threads"] == 4


def test_extract_sentinel_partial_month_exits_non_zero(monkeypatch):
    """Un mois incomplet doit se voir (systemd, shell), pas passer pour réussi."""
    import jobs.definitions as definitions

    monkeypatch.setattr(definitions, "extract_sentinel_data_by_aoi", lambda **kw: "partial")
    args = build_parser().parse_args(["extract_sentinel", "--aoi", "idf", "--bucket_id", "2025-05"])
    with pytest.raises(SystemExit, match="2025-05 incomplet"):
        args._run(args)


@pytest.mark.parametrize("status", ["success", "skipped"])
def test_extract_sentinel_success_or_skip_exits_zero(monkeypatch, status):
    import jobs.definitions as definitions

    monkeypatch.setattr(definitions, "extract_sentinel_data_by_aoi", lambda **kw: status)
    args = build_parser().parse_args(["extract_sentinel", "--aoi", "idf", "--bucket_id", "2025-05"])
    args._run(args)  # ne lève pas


def test_extract_sentinel_annual_runs_latest_may_on_idf(monkeypatch):
    """Job planifié : aucun argument, paramètres fixés comme `extract_sentinel` par défaut."""
    import jobs.definitions as definitions

    seen = {}
    monkeypatch.setattr(definitions, "latest_may_bucket", lambda: "2026-05")
    monkeypatch.setattr(
        definitions,
        "extract_sentinel_data_by_aoi",
        lambda **kwargs: seen.update(kwargs) or "success",
    )
    args = build_parser().parse_args(["extract_sentinel_annual"])
    args._run(args)
    assert seen == {
        "aoi_label": "idf",
        "bucket": "2026-05",
        "resolution": 8,
        "source_version": definitions.EXTRACTION_PIPELINE_VERSION,
        "io_threads": definitions.DEFAULT_IO_THREADS,
    }


def test_extract_sentinel_annual_follows_the_aoi_default_resolution(monkeypatch):
    """La résolution vient du registre des AOI : la changer là suffit, sans recopie."""
    from types import SimpleNamespace

    import jobs.definitions as definitions

    seen = {}
    monkeypatch.setattr(definitions, "load_aoi", lambda label: SimpleNamespace(default_res=9))
    monkeypatch.setattr(
        definitions,
        "extract_sentinel_data_by_aoi",
        lambda **kwargs: seen.update(kwargs) or "success",
    )
    args = build_parser().parse_args(["extract_sentinel_annual"])
    args._run(args)
    assert seen["resolution"] == 9


def test_extract_sentinel_annual_partial_month_exits_non_zero(monkeypatch):
    """Comme le run manuel : un mois incomplet marque l'unité systemd en échec."""
    import jobs.definitions as definitions

    monkeypatch.setattr(definitions, "latest_may_bucket", lambda: "2026-05")
    monkeypatch.setattr(definitions, "extract_sentinel_data_by_aoi", lambda **kw: "partial")
    args = build_parser().parse_args(["extract_sentinel_annual"])
    with pytest.raises(SystemExit, match="2026-05 incomplet"):
        args._run(args)


def _backfill_args(*extra):
    return build_parser().parse_args(["backfill_sentinel", "--aoi", "idf", *extra])


def _fake_backfill(monkeypatch, report):
    import jobs.definitions as definitions

    seen = {}

    def fake(aoi, months, resolution, **kwargs):
        seen.update(aoi=aoi, months=months, resolution=resolution, **kwargs)
        return report

    monkeypatch.setattr(definitions, "backfill_sentinel", fake)
    return seen


def test_backfill_sentinel_range(monkeypatch):
    from jobs.sentinel import BackfillReport

    seen = _fake_backfill(monkeypatch, BackfillReport())
    args = _backfill_args("--from", "2016-01", "--to", "2016-03", "--io_threads", "8")
    args._run(args)
    assert seen == {
        "aoi": "idf",
        "months": ["2016-01", "2016-02", "2016-03"],
        "resolution": 8,
        "source_version": "2.0.0",
        "io_threads": 8,
    }


def test_backfill_sentinel_year_bounds_mean_may_of_each_year(monkeypatch):
    from jobs.sentinel import BackfillReport

    seen = _fake_backfill(monkeypatch, BackfillReport())
    args = _backfill_args("--from", "2016", "--to", "2018")
    args._run(args)
    assert seen["months"] == ["2016-05", "2017-05", "2018-05"]


def test_backfill_sentinel_rejects_mixed_bounds(monkeypatch):
    from jobs.sentinel import BackfillReport

    _fake_backfill(monkeypatch, BackfillReport())
    args = _backfill_args("--from", "2016", "--to", "2018-05")
    with pytest.raises(SystemExit, match="même format"):
        args._run(args)


def test_backfill_sentinel_targeted_months(monkeypatch):
    from jobs.sentinel import BackfillReport

    seen = _fake_backfill(monkeypatch, BackfillReport())
    args = _backfill_args("--months", "2016-04, 2019-07")
    args._run(args)
    assert seen["months"] == ["2016-04", "2019-07"]


def test_backfill_sentinel_requires_a_range_or_months(monkeypatch):
    from jobs.sentinel import BackfillReport

    _fake_backfill(monkeypatch, BackfillReport())
    args = _backfill_args("--from", "2016-01")
    with pytest.raises(SystemExit, match="--months"):
        args._run(args)


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_backfill_sentinel_retry_command_targets_the_env_of_the_run(monkeypatch, env):
    """Régression (#119) : copiée après un backfill de prod, la commande visait dev."""
    from jobs.sentinel import BackfillReport

    monkeypatch.setenv("BIOWATCH_ENV", env)
    _fake_backfill(monkeypatch, BackfillReport(partial=["2016-05"]))
    args = _backfill_args("--from", "2016", "--to", "2017")
    with pytest.raises(SystemExit, match=f"biowatch-jobs --env {env} backfill_sentinel --aoi idf"):
        args._run(args)


def test_backfill_sentinel_exits_non_zero_with_retry_command(monkeypatch):
    """Les mois à relancer (échec ET incomplets) sont listés, avec la commande ciblée."""
    from jobs.sentinel import BackfillReport

    _fake_backfill(monkeypatch, BackfillReport(failed=["2019-07"], partial=["2016-02"]))
    args = _backfill_args("--from", "2016-01", "--to", "2019-12")
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    message = str(exc.value)
    assert "incomplets : 2016-02" in message and "échec : 2019-07" in message
    assert "--months 2016-02,2019-07" in message


def test_update_protected_areas_defaults_to_every_type_and_the_aoi_resolution():
    args = build_parser().parse_args(["update_protected_areas", "--aoi", "idf"])
    assert args.type is None
    assert args.h3_res is None
    assert args.max_closed_share == 0.2


def test_update_protected_areas_rejects_an_unknown_type():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["update_protected_areas", "--aoi", "idf", "--type", "pnr"])


def test_update_protected_areas_dispatches_its_options(monkeypatch):
    import jobs.definitions as definitions

    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"reserve": "success", "znieff_type1": "skipped"}

    monkeypatch.setattr(definitions, "update_protected_areas", fake)
    args = build_parser().parse_args(
        [
            "update_protected_areas",
            "--aoi",
            "idf",
            "--type",
            "reserve",
            "--type",
            "znieff_type1",
            "--h3_res",
            "7",
            "--max_closed_share",
            "1",
        ]
    )
    args._run(args)

    assert calls == [
        {
            "aoi_label": "idf",
            "area_types": ["reserve", "znieff_type1"],
            "resolution": 7,
            "max_closed_share": 1.0,
        }
    ]


def test_update_protected_areas_exits_non_zero_when_a_type_is_to_retry(monkeypatch):
    """Code de sortie != 0 : systemd marque le run mensuel en échec (visible, alertable)."""
    import jobs.definitions as definitions

    monkeypatch.setattr(
        definitions,
        "update_protected_areas",
        lambda **kw: {"natura2000": "success", "reserve": "failed", "znieff_type1": "partial"},
    )
    args = build_parser().parse_args(["update_protected_areas", "--aoi", "idf"])

    with pytest.raises(SystemExit, match=r"reserve \(failed\), znieff_type1 \(partial\)"):
        args._run(args)


def test_update_protected_areas_only_running_types_exits_75(monkeypatch):
    """Seuls des types traités par un autre run : pas un échec, même code que les autres jobs."""
    import jobs.definitions as definitions

    monkeypatch.setattr(
        definitions,
        "update_protected_areas",
        lambda **kw: {"natura2000": "skipped", "reserve": "running", "znieff_type1": "running"},
    )
    args = build_parser().parse_args(["update_protected_areas", "--aoi", "idf"])

    with pytest.raises(SystemExit) as exc:
        args._run(args)

    assert _exit_status(exc.value) == cli.EXIT_ALREADY_RUNNING == 75


def test_update_protected_areas_failure_plus_running_exits_1(monkeypatch):
    """Un vrai échec reste un échec : le type en cours ailleurs ne le masque pas en 75."""
    import jobs.definitions as definitions

    monkeypatch.setattr(
        definitions,
        "update_protected_areas",
        lambda **kw: {"natura2000": "running", "reserve": "failed", "znieff_type1": "success"},
    )
    args = build_parser().parse_args(["update_protected_areas", "--aoi", "idf"])

    with pytest.raises(SystemExit) as exc:
        args._run(args)

    assert _exit_status(exc.value) == 1


def test_update_protected_areas_monthly_runs_every_type_on_idf(monkeypatch):
    import jobs.definitions as definitions

    calls: list[dict] = []
    monkeypatch.setattr(definitions, "update_protected_areas", lambda **kw: calls.append(kw) or {})
    args = build_parser().parse_args(["update_protected_areas_monthly"])
    args._run(args)

    assert calls == [
        {"aoi_label": "idf", "area_types": None, "resolution": None, "max_closed_share": 0.2}
    ]


def test_backfill_sentinel_only_running_months_exits_75_not_1(monkeypatch):
    """Seuls des mois « en cours ailleurs » : pas un échec, même code que le job unique (75)."""
    from jobs.sentinel import BackfillReport

    _fake_backfill(monkeypatch, BackfillReport(running=["2016-02", "2016-03"]))
    args = _backfill_args("--from", "2016-01", "--to", "2016-03")
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    assert _exit_status(exc.value) == cli.EXIT_ALREADY_RUNNING == 75


def test_backfill_sentinel_failure_plus_running_exits_1_and_hint_excludes_running(monkeypatch):
    """Un vrai échec reste un échec (1) ; la commande suggérée ne rejoue pas le mois en cours."""
    from jobs.sentinel import BackfillReport

    _fake_backfill(monkeypatch, BackfillReport(failed=["2019-07"], running=["2020-01"]))
    args = _backfill_args("--from", "2016-01", "--to", "2020-12")
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    assert _exit_status(exc.value) == 1
    message = str(exc.value)
    assert "en cours ailleurs : 2020-01" in message
    assert "--months 2019-07" in message
    assert "--months 2019-07,2020-01" not in message


def test_osm_compute_features_only_running_imports_exits_75(monkeypatch):
    """Seuls des imports en cours ailleurs : pas un échec, même code que les autres jobs (75)."""
    import jobs.definitions as definitions
    from jobs.pipelines.osm_features import ComputeReport

    monkeypatch.setattr(
        definitions,
        "osm_compute_features_pending",
        lambda **kw: ComputeReport(running=["idf/2016"]),
    )
    args = build_parser().parse_args(["osm_compute_features"])
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    assert _exit_status(exc.value) == cli.EXIT_ALREADY_RUNNING == 75


def test_osm_compute_features_failure_plus_running_exits_1(monkeypatch):
    """Un vrai échec reste un échec (1), l'import en cours est listé à part."""
    import jobs.definitions as definitions
    from jobs.pipelines.osm_features import ComputeReport

    monkeypatch.setattr(
        definitions,
        "osm_compute_features_pending",
        lambda **kw: ComputeReport(failed=["idf/2017"], running=["idf/2016"]),
    )
    args = build_parser().parse_args(["osm_compute_features"])
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    assert _exit_status(exc.value) == 1
    assert "en cours ailleurs : idf/2016" in str(exc.value)


def test_osm_compute_features_nothing_to_report_exits_zero(monkeypatch):
    import jobs.definitions as definitions
    from jobs.pipelines.osm_features import ComputeReport

    monkeypatch.setattr(
        definitions,
        "osm_compute_features_pending",
        lambda **kw: ComputeReport(computed=["idf/2016"]),
    )
    args = build_parser().parse_args(["osm_compute_features"])
    args._run(args)  # ne lève pas


def test_already_running_exits_75_and_logs_a_warning(monkeypatch, project_root, capsys):
    """Un autre run tient la clé : sortie 75 (EX_TEMPFAIL) + WARNING, jamais un traceback."""

    def fake_run(_args):
        raise JobAlreadyRunning("k1")

    monkeypatch.delenv(ENV_VAR, raising=False)
    (project_root / ".env.dev").write_text("")
    monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(fake_run))
    monkeypatch.setattr("sys.argv", ["biowatch-jobs", "fake_job"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert _exit_status(exc.value) == cli.EXIT_ALREADY_RUNNING == 75
    events = [
        e for e in _json_events(capsys.readouterr().out) if e["event"] == "cli.already_running"
    ]
    assert [(e["level"], e["context"]["idempotency_key"]) for e in events] == [("WARNING", "k1")]


def _fake_stress_scores(monkeypatch, report):
    import jobs.definitions as definitions

    calls = []
    monkeypatch.setattr(
        definitions, "compute_stress_scores", lambda **kw: calls.append(kw) or report
    )
    return calls


def test_compute_stress_scores_dispatches_its_options(monkeypatch):
    from jobs.pipelines.stress_scores import StressScoresReport

    calls = _fake_stress_scores(monkeypatch, StressScoresReport(incomplete={2016: ["species"]}))
    for argv in (
        ["compute_stress_scores", "--aoi", "idf"],
        ["compute_stress_scores", "--aoi", "idf", "--year", "2025", "--method", "m2_weighted"],
        ["compute_stress_scores_monthly"],
    ):
        args = build_parser().parse_args(argv)
        args._run(args)  # une année incomplète n'est pas un échec
    assert calls == [
        {"aoi_label": "idf", "years": None, "method": "m1_weighted"},
        {"aoi_label": "idf", "years": [2025], "method": "m2_weighted"},
        {"aoi_label": "idf", "years": None, "method": "m1_weighted"},
    ]


def test_compute_stress_scores_exits_1_when_a_year_failed(monkeypatch):
    from jobs.pipelines.stress_scores import StressScoresReport

    _fake_stress_scores(monkeypatch, StressScoresReport(failed=[2019], running=[2020]))
    args = build_parser().parse_args(["compute_stress_scores", "--aoi", "idf"])
    with pytest.raises(SystemExit, match="2019 ; en cours ailleurs : 2020"):
        args._run(args)


def test_compute_stress_scores_exits_75_when_years_only_run_elsewhere(monkeypatch):
    from jobs.pipelines.stress_scores import StressScoresReport

    _fake_stress_scores(monkeypatch, StressScoresReport(running=[2020]))
    args = build_parser().parse_args(["compute_stress_scores", "--aoi", "idf"])
    with pytest.raises(SystemExit) as exc:
        args._run(args)
    assert exc.value.code == 75


def test_compute_stress_scores_exits_without_traceback_on_a_missing_input(monkeypatch):
    import jobs.definitions as definitions
    from jobs.pipelines.stress_scores import StressScoreError

    def missing(**kwargs):
        raise StressScoreError("2016 sans species")

    monkeypatch.setattr(definitions, "compute_stress_scores", missing)
    args = build_parser().parse_args(["compute_stress_scores", "--aoi", "idf", "--year", "2016"])
    with pytest.raises(SystemExit, match="2016 sans species"):
        args._run(args)
