# job_run : verrou contre les exécutions simultanées (issue #102)

Taille : petit changement (un module de `packages/clients/db`, un handler CLI, un cas dans le backfill).

## Intention

`job_run` reprend aujourd'hui tout run non-`success`, y compris un run en `running` qui tourne
réellement. Deux exécutions simultanées de la même `idempotency_key` (timer systemd + lancement
manuel, deux backfills) se marchent dessus : schéma `osm_tmp_*` supprimé en cours d'import,
double calcul Sentinel, `started_at` et erreurs de zone écrasés. Le défaut est commun à tous les
jobs, donc corrigé dans `job_run`.

## Objectifs

- Le second `job_run` d'une même clé échoue tout de suite avec `JobAlreadyRunning`, sans modifier
  la ligne `job_runs` du run en cours (statut, `started_at`, erreurs de zone).
- Un run resté `running` après un crash (aucun verrou tenu) est repris comme aujourd'hui.
- Des clés différentes ne se bloquent pas.
- Les 5 appelants de `job_run` sont couverts : `generate_h3_grid`, `update_gbif_occurrences`,
  `extract_sentinel`, `backfill_sentinel`, `osm_import_*`. L'issue n'en cite que 3 ; les deux
  autres sortiraient sinon en traceback.

## Non-objectifs

- Heartbeat / détection de run « zombie » vivant mais bloqué.
- Choisir une autre région quand `osm_import_scheduled` tombe sur une région déjà en cours.
- Modifier les unités systemd (#27) : elles pourront déclarer `SuccessExitStatus=75` si elles
  veulent ignorer ce cas.
- Verrouiller les lectures (`get_run_status`, `get_failed_zones`).

## Anti-objectifs

- Aucune transaction ouverte pendant le run (pas d'« idle in transaction » de 15 min).
- Aucun changement de la sémantique d'idempotence existante (`success` → skip, `failed` /
  `partial` / `running` sans verrou → reprise).
- Aucune migration de schéma.

## Contraintes

- Les runs viennent de machines différentes (VPS, poste de backfill via tunnel SSH) : un verrou
  de fichier ne convient pas, le verrou vit dans PostgreSQL.
- Les tests existants tournent sur SQLite : le verrou y est un no-op.
- `packages/clients` ne dépend que de `core`. `apps/jobs` peut tout importer.

## Approches

1. **Verrou advisory dans `job_run`, connexion dédiée (retenue).** Pas de schéma, libéré par
   PostgreSQL si le process meurt.
2. `SELECT … FOR UPDATE NOWAIT` sur la ligne `job_runs` : écartée. La ligne n'existe pas au
   premier run, il faut une transaction ouverte pendant tout le run, et les écritures de statut
   (autre transaction) se bloqueraient sur leur propre verrou.
3. Heartbeat / bail (`heartbeat_at` + thread) : écartée. Migration, thread et seuils à régler
   pour un besoin que le verrou couvre sans rien persister.

Choix fait par l'assistant (délégué par l'utilisateur) : approche 1.

## Conception

**`packages/clients/db/job_runs.py`**

- `class JobAlreadyRunning(Exception)` avec `idempotency_key`. Classe distincte de
  `JobAlreadySucceeded` : l'un veut dire « fait », l'autre « pas fait, quelqu'un s'en occupe ».
  Exportée par `clients.db` et `clients`.
- `_run_lock(engine, idempotency_key)` : context manager privé.
  - Dialecte autre que `postgresql` : no-op.
  - Sinon : `engine.connect()` en `AUTOCOMMIT`, puis `SELECT pg_try_advisory_lock(:k)`.
    Faux → fermer la connexion et lever `JobAlreadyRunning`.
  - `k` = entier signé 64 bits tiré de `sha256("biowatch:job_run:" + idempotency_key)` : le préfixe
    évite les collisions avec d'autres usages de verrous advisory.
  - `finally` : `pg_advisory_unlock(:k)` explicite, puis fermeture. Obligatoire : fermer ne fait
    que rendre la connexion au pool, et un verrou de session survit au retour au pool. Si
    l'unlock échoue (connexion cassée), `connection.invalidate()`.
- `job_run` entre dans `_run_lock` **avant** `_start_run` et n'en sort qu'après la fin du run.
  Le verrou est donc tenu pendant toute la durée, y compris sur les chemins `JobAlreadySucceeded`
  (relâché à la sortie) et en cas d'exception.

**`apps/jobs/cli.py`**

- `main()` attrape `JobAlreadyRunning` : log WARNING `cli.already_running` (clé d'idempotence en
  champ), puis `SystemExit(EXIT_ALREADY_RUNNING)` avec `EXIT_ALREADY_RUNNING = 75`
  (`EX_TEMPFAIL`). Un seul endroit, les 5 jobs et les futurs sont couverts.

**`apps/jobs/sentinel/backfill.py`**

- `extract` peut lever `JobAlreadyRunning` : le mois est ajouté à `BackfillReport.running`
  (WARNING), le backfill continue. `to_retry` (échecs + incomplets) **n'inclut pas** ces mois :
  les rejouer de force entrerait en collision avec le run qui les traite. Sortie 1 s'il reste
  des échecs / incomplets (les mois `running` sont listés à part, hors commande suggérée) ;
  sortie 75 s'il ne reste que des mois `running`.
- Revue du 2026-12 : le verrou est **au mieux** (connexion perdue en cours de run = verrou perdu,
  détecté à la libération, ERROR `job.lock_lost` / `job.lock_release_error`) ; keepalives TCP
  sur l'engine de `get_engine()` uniquement (`KEEPALIVE_CONNECT_ARGS`). Ils ne couvrent pas un
  tunnel SSH dont le tronçon distant tombe (`ServerAliveInterval` / `ExitOnForwardFailure`).
- `EXIT_ALREADY_RUNNING` vit dans `apps/jobs/exit_codes.py` (importée par `cli` et `definitions`).

**`apps/jobs/pipelines/osm_import.py`**

- Dans `osm_import_scheduled`, `JobAlreadyRunning` est relancée sans le log `region_failed`
  (ce n'est pas un échec de la région).

**Limite documentée** : si la connexion dédiée tombe en cours de run (coupure du tunnel SSH),
PostgreSQL libère le verrou et la protection saute pour le reste du run, sans erreur. Le run
lui-même n'est pas affecté.

## Tests

- **PostGIS** (`postgis_url`) : second `job_run` de la même clé pendant que le premier est dans
  son bloc → `JobAlreadyRunning`, ligne `job_runs` inchangée (`status`, `started_at`, erreurs de
  zone) ; run `running` sans verrou → repris ; clés différentes → pas de blocage ; verrou libéré
  après succès, après exception et après `JobAlreadySucceeded` (une reprise suivante passe).
- **SQLite** (existants) : inchangés et verts, le verrou est un no-op.
- **CLI** : `JobAlreadyRunning` → code 75 + log WARNING.
- **Backfill** : un mois en `JobAlreadyRunning` est dans `report.running` (pas dans `to_retry`),
  les mois suivants sont traités ; exit 75 si seuls des mois `running` restent.
- **OSM scheduled** : pas de log `region_failed` pour `JobAlreadyRunning`.

## Documentation

`docs/shared-functions.md` (nouvelle exception, comportement de `job_run`) et
`docs/database-usage.md` (si présent sur la branche de merge), puis page Notion Documentation
Technique à la livraison.

## Laissé au développeur

Nom exact de `BackfillReport.running`, format des champs de log, choix `connection.invalidate()`
vs `close()` si l'unlock échoue.
