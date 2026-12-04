# job_run advisory lock Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deux `job_run` simultanés de la même `idempotency_key` ne se marchent plus dessus : le second échoue tout de suite avec `JobAlreadyRunning` (issue #102).

**Architecture:** `job_run` prend un `pg_try_advisory_lock` par clé, sur une connexion dédiée en AUTOCOMMIT, avant `_start_run` et jusqu'à la fin du run (no-op hors PostgreSQL). Le CLI attrape `JobAlreadyRunning` à un seul endroit (log WARNING + exit 75) ; le backfill et `osm_import_scheduled` ont chacun un cas dédié.

**Tech Stack:** Python 3.12, SQLAlchemy 2 (psycopg), PostgreSQL/PostGIS, pytest, uv.

**Spec:** `docs/superpowers/specs/2026-11-23-job-run-advisory-lock-design.md`

## Global Constraints

- Aucune migration de schéma, aucune transaction ouverte pendant le run (connexion du verrou en `AUTOCOMMIT`).
- Sémantique d'idempotence inchangée : `success` → `JobAlreadySucceeded` ; `failed` / `partial` / `running` sans verrou → reprise.
- `JobAlreadyRunning` est une classe distincte de `JobAlreadySucceeded` (pas de classe mère commune), avec l'attribut `idempotency_key`.
- Clé du verrou : entier signé 64 bits tiré de `sha256("biowatch:job_run:" + idempotency_key)`.
- Code de sortie CLI : `EXIT_ALREADY_RUNNING = 75` (`EX_TEMPFAIL`), log WARNING d'event `cli.already_running`.
- Dépendances : `packages/clients` ne dépend que de `core` ; `apps/jobs` peut tout importer.
- Logs JSON via `extra={"event": ..., "context": {...}}`, jamais de `print()`.
- Commits `<type>: description`, terminés par `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus

- Run qui échoue (exception) ou saute (`JobAlreadySucceeded`) : le verrou doit être libéré, sinon la reprise suivante est bloquée (Task 1).
- Second run refusé alors que le premier a déjà des erreurs de zone : ni statut, ni `started_at`, ni erreurs touchés (Task 1).
- Backfill dont **tous** les mois tournent ailleurs : sortie 75, pas 1 ; `running` n'est pas dans `to_retry`, qui se réinjecte dans `months=` (Task 3, révisé après la revue).
- `generate_h3_grid` / `update_gbif_occurrences` ne doivent pas avaler `JobAlreadyRunning` : elle doit atteindre le CLI (Task 2).
- `osm_import_scheduled` : `JobAlreadyRunning` ne doit pas être loguée comme `region_failed` (Task 4).

---

### Task 1: Verrou advisory dans `job_run`

**Files:**
- Modify: `packages/clients/db/job_runs.py` (exception, `_advisory_key`, `_run_lock`, `job_run`)
- Modify: `packages/clients/db/__init__.py`, `packages/clients/__init__.py` (export `JobAlreadyRunning`)
- Modify: `docs/shared-functions.md` (lignes ~86-90 et ~123)
- Test: `tests/packages/clients/test_job_runs.py` (cas SQLite), `tests/packages/clients/test_job_runs_lock.py` (nouveau, PostGIS)

**Interfaces:**
- Produces: `class JobAlreadyRunning(Exception)` avec `.idempotency_key: str`, exportée par `clients.db` et `clients` ; `_advisory_key(idempotency_key: str) -> int` (privée, utilisée par les tests) ; `job_run` lève `JobAlreadyRunning` avant toute écriture.

- [ ] **Step 1: Write the failing tests**
  - Dans `test_job_runs.py` : `test_advisory_key_is_stable_distinct_and_int64` (même clé → même entier, clés différentes → entiers différents, `-2**63 <= k < 2**63`) et `test_no_lock_on_sqlite_running_run_is_still_resumed` (deux `job_run` imbriqués de même clé sur le moteur SQLite existant : aucun `JobAlreadyRunning`).
  - Nouveau `test_job_runs_lock.py`, fixture `pg_engine(postgis_url)` : `create_engine(postgis_url, future=True)` + `init_db(engine)` ; clé unique par test `f"lock-{uuid.uuid4().hex}"` ; helper `_lock_is_free(engine, key) -> bool` (sur une connexion neuve : `pg_try_advisory_lock(_advisory_key(key))`, puis `pg_advisory_unlock` si obtenu). Tests, avec deux `job_run` imbriqués (deux connexions du pool = deux sessions, pas besoin de threads) :
    - `test_second_run_same_key_raises_and_leaves_run_untouched` : dans le premier bloc, `record_zone_error(run.run_id, "z1", "boom", engine)` ; relever `status`, `started_at`, nb d'erreurs de zone ; le `job_run` imbriqué lève `JobAlreadyRunning` avec `exc.idempotency_key == key` ; les trois valeurs sont inchangées ensuite.
    - `test_running_run_without_lock_is_resumed` : insérer un `JobRun(status="running")` à la main, `job_run` le reprend, une seule ligne, statut final `success`.
    - `test_different_keys_do_not_block` : deux blocs imbriqués, clés différentes, aucun ne lève.
    - `test_lock_released_after_success_after_exception_and_after_skip` : après un run en succès, après une exception (`ValueError`), et après un `JobAlreadySucceeded`, `_lock_is_free(engine, key)` est vrai.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/packages/clients/test_job_runs.py tests/packages/clients/test_job_runs_lock.py -v`
Expected: FAIL (`ImportError: cannot import name 'JobAlreadyRunning'` / `_advisory_key`). Sans `TEST_DATABASE_URL`, les tests PostGIS sont skippés en local : démarrer la base de test (voir `.github/workflows/test.yml`) pour les voir échouer puis passer.

- [ ] **Step 3: Implement in `packages/clients/db/job_runs.py`**
  - `class JobAlreadyRunning(Exception)` : `__init__(self, idempotency_key: str)`, message `f"Job already running for idempotency_key={idempotency_key}"`.
  - `_advisory_key(idempotency_key: str) -> int` : 8 premiers octets du sha256 du préfixe + clé, lus en `int.from_bytes(..., "big", signed=True)`.
  - `_run_lock(engine: Engine | None, idempotency_key: str)` (context manager) : `eng = engine or get_engine()` ; si `eng.dialect.name != "postgresql"`, `yield` simple. Sinon `conn = eng.connect().execution_options(isolation_level="AUTOCOMMIT")`, `SELECT pg_try_advisory_lock(:k)` ; faux → `conn.close()` puis `raise JobAlreadyRunning(key)`. `finally` : `SELECT pg_advisory_unlock(:k)` puis `conn.close()` ; si l'unlock lève, `conn.invalidate()` (le pool jette la connexion et PostgreSQL libère le verrou) et logger un WARNING `job.lock_release_error`.
  - `job_run` : envelopper **tout** le corps actuel (de `_start_run` au `finally`) dans `with _run_lock(engine, idempotency_key):`. Mettre à jour les docstrings (module et `job_run`) : le verrou, `JobAlreadyRunning`, la limite « connexion coupée = verrou perdu pour la fin du run ».
  - Exporter `JobAlreadyRunning` dans les deux `__init__.py` (import + `__all__`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/packages/clients -v` puis `uv run ruff check packages/clients tests/packages/clients` et `uv run mypy packages/clients`
Expected: PASS, zéro erreur de lint ni de typage.

- [ ] **Step 5: Update `docs/shared-functions.md`**
  Dans l'entrée `job_run` : lève aussi `JobAlreadyRunning` si un run de la même clé tourne réellement (verrou advisory PostgreSQL, libéré si le process meurt ; no-op hors PostgreSQL) ; ajouter `JobAlreadyRunning` à la liste ligne ~123 avec `JobAlreadySucceeded`.

- [ ] **Step 6: Commit**

```bash
git add packages/clients tests/packages/clients docs/shared-functions.md
git commit -m "feat: advisory lock in job_run against concurrent runs of the same key"
```

---

### Task 2: Le CLI traduit `JobAlreadyRunning` en exit 75

**Files:**
- Modify: `apps/jobs/cli.py` (`main`)
- Test: `tests/apps/jobs/test_cli.py`, `tests/packages/geo/test_generate_h3_grid.py`, `tests/packages/species/test_gbif_occurrences.py`

**Interfaces:**
- Consumes: `clients.JobAlreadyRunning` (Task 1).
- Produces: `EXIT_ALREADY_RUNNING: int = 75`. Après la revue, la constante vit dans `jobs/exit_codes.py` (importée par `cli` et `definitions`, pour éviter un import circulaire) ; `jobs.cli.EXIT_ALREADY_RUNNING` reste accessible.

- [ ] **Step 1: Write the failing tests**
  - `test_cli.py`, `test_already_running_exits_75_and_logs_a_warning` : même montage que les tests `main` existants (`monkeypatch.setattr(cli, "get_jobs", lambda: _fake_job(run))`, `project_root`, `capsys`) avec un `run` qui lève `JobAlreadyRunning("k1")`. `pytest.raises(SystemExit)` ; `_exit_status(exc.value) == 75` ; parmi `_json_events(capsys.readouterr().out)`, un event `cli.already_running` de niveau `WARNING` portant `idempotency_key == "k1"`.
  - `test_generate_h3_grid.py`, `test_generate_h3_grid_lets_already_running_propagate` : sur le modèle de `test_generate_h3_grid_skips_when_already_succeeded`, avec un faux `job_run` qui lève `JobAlreadyRunning(idempotency_key)` ; `pytest.raises(JobAlreadyRunning)`.
  - `test_gbif_occurrences.py`, `test_update_gbif_occurrences_lets_already_running_propagate` : même chose, sur le modèle de `test_update_gbif_occurrences_skips_when_already_succeeded`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/apps/jobs/test_cli.py -k already_running -v`
Expected: FAIL (`JobAlreadyRunning` sort en traceback, pas en `SystemExit(75)`). Les deux tests de propagation passent déjà dès la Task 1 : ils verrouillent le comportement.

- [ ] **Step 3: Implement in `apps/jobs/cli.py`**
  Constante `EXIT_ALREADY_RUNNING = 75` (commentaire : `EX_TEMPFAIL`, une unité systemd peut la déclarer en `SuccessExitStatus`). Dans `main`, à côté de `except DatabaseConfigError`, `except JobAlreadyRunning as e:` → `logger.warning("job already running, skipping", extra={"event": "cli.already_running", "idempotency_key": e.idempotency_key, "context": {"env": env, "job": args.job}})` puis `raise SystemExit(EXIT_ALREADY_RUNNING)`. Importer `JobAlreadyRunning` depuis `clients`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/apps/jobs/test_cli.py tests/packages/geo/test_generate_h3_grid.py tests/packages/species/test_gbif_occurrences.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/jobs/cli.py tests/apps/jobs/test_cli.py tests/packages/geo tests/packages/species
git commit -m "feat: exit 75 with a WARNING when a job is already running"
```

---

### Task 3: Le backfill signale à part les mois « en cours ailleurs » (`running`)

> Révisé après la revue de code : la version initiale de cette tâche rangeait `running` dans `to_retry` et sortait en 1. Rejouer un mois qu'un autre run traite entre de nouveau en collision, donc `to_retry` = `sorted(failed + partial)`, `running` est signalé à part, et le backfill sort en 75 s'il ne reste que des mois `running` (1 s'il reste des échecs / incomplets).

**Files:**
- Modify: `apps/jobs/sentinel/backfill.py`, `apps/jobs/definitions.py` (`_run_backfill_sentinel`)
- Test: `tests/apps/jobs/test_sentinel_backfill.py`

**Interfaces:**
- Consumes: `clients.JobAlreadyRunning`.
- Produces: `BackfillReport.running: list[BucketId]` ; `to_retry` = `sorted(failed + partial)` (sans `running`).

- [ ] **Step 1: Write the failing tests**
  - `test_backfill_reports_months_running_elsewhere_and_continues` : `extract` lève `JobAlreadyRunning("k")` pour `"2016-02"` ; plage `2016-01..2016-03` ; `report.running == ["2016-02"]`, `report.failed == []`, les deux autres mois sont traités.
  - `test_backfill_all_months_running_elsewhere_is_not_a_retry` : tous les mois lèvent ; `report.running` les contient tous, `report.to_retry == []`.
  - `test_to_retry_merges_failed_and_partial_in_order_and_leaves_running_out` : avec `running=["2018-03"]`, `to_retry` reste trié et ne contient pas ce mois.
  - `test_cli.py` : seuls des mois `running` → sortie 75 ; échec + `running` → sortie 1, commande suggérée sans le mois `running`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/apps/jobs/test_sentinel_backfill.py -v`
Expected: FAIL (`running` n'existe pas ; `JobAlreadyRunning` est comptée comme `failed`).

- [ ] **Step 3: Implement**
  Dans `backfill.py` : champ `running` sur `BackfillReport` (commentaire : un autre run tient la clé, mois non confirmé), **exclu** de `to_retry` ; dans la boucle, `except JobAlreadyRunning:` **avant** `except Exception`, qui ajoute le mois à `report.running` et loggue un WARNING `sentinel.backfill_month_running` ; ajouter `running` au contexte du log de fin. Dans `definitions.py`, le message de `SystemExit` du backfill ajoute « en cours ailleurs : ... ».

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/apps/jobs -v` puis `uv run ruff check apps tests && uv run mypy apps`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/jobs tests/apps/jobs
git commit -m "feat: sentinel backfill reports months running elsewhere as to retry"
```

---

### Task 4: `osm_import_scheduled` ne log pas `region_failed` pour `JobAlreadyRunning`

**Files:**
- Modify: `apps/jobs/pipelines/osm_import.py` (`osm_import_scheduled`)
- Test: `tests/apps/jobs/test_osm_import.py`

**Interfaces:**
- Consumes: `clients.JobAlreadyRunning`.

- [ ] **Step 1: Write the failing test**
  `test_scheduler_already_running_region_is_not_logged_as_failed(engine, fakes, monkeypatch, caplog)` : `monkeypatch.setattr(osm_import, "osm_import_snapshot", ...)` levant `JobAlreadyRunning("k")` ; `pytest.raises(JobAlreadyRunning)` autour de `osm_import_scheduled(bucket="2016", engine=engine)` ; aucun record `osm_import.region_failed` dans `caplog` (niveau ERROR, logger `osm_import.__name__`).

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/apps/jobs/test_osm_import.py -k already_running -v`
Expected: FAIL (un event `region_failed` est émis).

- [ ] **Step 3: Implement**
  Dans `osm_import_scheduled`, `except JobAlreadyRunning: raise` placé **avant** `except Exception as e:` ; importer `JobAlreadyRunning` avec `JobAlreadySucceeded` (import `clients` existant).

- [ ] **Step 4: Full verification**

Run: `uv run pytest -q`, `uv run ruff check .`, `uv run mypy .`
Expected: tout vert ; avec `TEST_DATABASE_URL` posé, les tests PostGIS de la Task 1 passent (pas seulement skippés).

- [ ] **Step 5: Commit**

```bash
git add apps/jobs/pipelines/osm_import.py tests/apps/jobs/test_osm_import.py
git commit -m "fix: osm scheduler does not log a running region as failed"
```
