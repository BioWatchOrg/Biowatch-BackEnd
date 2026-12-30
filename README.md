# Biowatch-ESP
BioWatch aide à détecter et anticiper les tensions écologiques grâce à la fusion de données satellites, open data et IA.

---
## Environnements (dev / prod)

Deux environnements, deux bases, deux répertoires de données. **`dev` est le défaut** :
une commande qui ne précise rien ne peut pas écrire en production.

| | fichier de config | base | artefacts |
| --- | --- | --- | --- |
| dev | `.env.dev` (local) | `biowatch_dev` | `data/dev/` |
| prod | `.env.prod` (**VPS uniquement**, sauf backfill temporaire : voir « Backfill Sentinel-2 ») | `biowatch_prod` | `data/prod/` |

L'environnement est résolu dans cet ordre : `--env` > `BIOWATCH_ENV` > `dev`.
`.env.<env>` et `data/` sont cherchés **à la racine du dépôt**, quel que soit le
répertoire d'où la commande est lancée (jamais dans le cwd ni ses parents).

```bash
uv run biowatch-jobs generate_h3_grid --aoi idf   # dev (défaut)
uv run biowatch-jobs --env prod generate_h3_grid --aoi idf
```

`.env.prod` n'existe pas sur un poste de dev, et **prod exige ce fichier** : un
`--env prod` lancé par erreur s'arrête avec un message explicite, avant tout accès
DB — même si un `DATABASE_URL` ou des `POSTGRES_*` traînent dans le shell. Sur le
VPS, c'est un marqueur posé par le déploiement à côté du code (il peut être vide :
les secrets restent injectés par systemd, voir `infra/vps/README.md`). En dev, le
fichier est optionnel (la CI injecte ses variables directement).

Deuxième filet, valable dans les deux sens : **le nom de la base doit finir par
`_<env>`** (`biowatch_dev` en dev, `biowatch_prod` en prod). Une variable du shell
gagne sur `.env.dev` (`override=False`), donc un tunnel SSH qui exporte un
`DATABASE_URL` vers `biowatch_prod` ferait écrire en prod un job lancé sans `--env`.
Avec ce contrôle, la connexion est refusée avant d'être ouverte.

Ces deux garde-fous protègent contre **l'erreur**, pas contre une action délibérée :
créer soi-même `.env.prod` sur un laptop les contourne. La protection contre
l'intention est réseau et PostgreSQL (DB jamais exposée, comptes, droits). Raisonnement
complet dans `docs/architecture-decisions.md` (ADR-005).

Les secrets d'outillage (tokens Notion, compte GBIF) restent dans `.env`, commun aux deux envs.

**Migration** (si tu avais déjà un `.env` avec `POSTGRES_*` / `LOG_LEVEL`) : ces
variables ne sont plus lues depuis `.env`. Déplace-les dans `.env.dev` ; `.env`
ne garde que les tokens Notion et le compte GBIF.

### Setup (une fois)

```bash
cp .env.example .env            # tokens Notion + compte GBIF
cp .env.dev.example .env.dev    # config applicative dev
# ⚠️ change POSTGRES_PASSWORD dans .env.dev AVANT le premier `up` :
#    Postgres ne lit ces variables qu'à l'initialisation du volume.
uv sync
```

---
## PostGis 
### Locally 
La config de la base est lue depuis `.env.dev` (voir ci-dessus).


1) run postgis
```bash
docker compose -f infra/docker/docker-compose.yml up -d postgis
# 2. créer extensions + tables (variables lues depuis .env.dev)
uv run biowatch-jobs init_db
# 3. enregistrer les h3 pour le MVP 
uv run biowatch-jobs generate_h3_grid --aoi idf --resolution 8
# 4. référentiel IUCN des espèces de France (IUCN_API_TOKEN dans .env.dev)
uv run biowatch-jobs update_iucn_taxonomy
```
Si le port 5432 est déjà pris localement (ex. un postgres natif) : ajoute
`POSTGRES_HOST_PORT=5433` et `POSTGRES_PORT=5433` dans ton `.env`, puis lance
avec `--env-file` explicite (la substitution `${POSTGRES_HOST_PORT}` du compose
lit le `.env` du dossier courant, pas celui à côté du yml) :
```bash
docker compose -f infra/docker/docker-compose.yml --env-file .env up -d postgis
```
2) see logs
```bash
docker compose -f infra/docker/docker-compose.yml logs -f postgis
```
3) connect to postgres
```bash
docker exec -it postgis psql -U <user_name> -d <db_name>
```
4) reset DB to apply migration
⚠️  all your local data will be deleted
```bash 
docker compose -f infra/docker/docker-compose.yml down -v && \
docker compose -f infra/docker/docker-compose.yml up -d postgis
# 2. créer extensions + tables (variables lues depuis .env.dev)
uv run biowatch-jobs init_db
# 3. enregistrer les h3 pour le MVP 
uv run biowatch-jobs generate_h3_grid --aoi idf --resolution 8
```
---
## Tests

```bash
uv run pytest                                   # unitaires : aucune base requise
uv run ruff check . && uv run mypy .            # ce que la CI fait tourner
```

Les tests bout-en-bout sur PostGIS (idempotence réelle des jobs, séparation dev / prod
dans `job_runs`, `init_db` à travers les garde-fous) sont skippés en local tant que
`TEST_DATABASE_URL` n'est pas défini. **La CI les exécute toujours** (service PostGIS dans
`.github/workflows/test.yml`) : si la variable y manquait, ils échoueraient au lieu de
skipper. En local, sur une base jetable pour ne pas polluer `biowatch_dev` (ils oublient
leurs propres runs précédents dans `job_runs`, jamais rien d'autre) :

```bash
docker exec postgis psql -U biowatch -d biowatch_dev -c "CREATE DATABASE biowatch_test_dev"
TEST_DATABASE_URL=postgresql+psycopg://biowatch:<mot de passe de .env.dev>@127.0.0.1:5432/biowatch_test_dev \
  uv run pytest tests/packages/geo/test_generate_h3_grid.py
```

---
## CLI 
### Lancer
````bash
    uv run biowatch-jobs --help # Pour voir les jobs disponibles 
    uv run biowatch-jobs <job> --help # Pour voir les arguments à mettre 
    uv run biowatch-jobs generate_h3_grid --aoi idf --resolution 5
    uv run biowatch-jobs update_gbif_occurrences --aoi idf
    uv run biowatch-jobs compute_species_features_by_zone --aoi idf # toutes les années du staging
    uv run biowatch-jobs compute_species_features_by_zone --aoi idf --period_year 2020
````

**Note sur `update_gbif_occurrences`** : Nécessite un compte GBIF (https://www.gbif.org) : ajoute `GBIF_USERNAME`
et `GBIF_PASSWORD` dans `.env` avant de lancer ce job (voir
`.env.example`). Ce job appelle l'API Download de GBIF (asynchrone) : il
peut prendre plusieurs minutes selon le volume de l'AOI. Si la DB existante
n'a pas encore le schéma `staging`, relancer `uv run biowatch-jobs init_db`
avant.

Volumétrie observée pour `idf` : ~4.34M lignes stockées, ~32 min au total
(~18 min de préparation côté GBIF, hors contrôle de ce job, puis ~14 min
d'insertion en base). Le flag `--debug` se place avant le nom du job :
`uv run biowatch-jobs --debug update_gbif_occurrences --aoi idf`.

**Note sur `compute_species_features_by_zone`** : à lancer après `update_gbif_occurrences` et
`update_iucn_taxonomy` (il lit leurs tables de staging, sans appel réseau). Un run par année :
relancer la même commande ne refait que les années en échec. Les comptes par statut IUCN vont
dans `species_features_by_zone` ; le taux de rapprochement GBIF ↔ IUCN (`match_rate`) est dans
le log `species_features.done` et dans `job_runs.output_ref`. Pour lire la table : une seule
`source_version` par (AOI, année), celle au `computed_at` le plus récent, jamais la plus
récente par zone. Détails : ADR-014.

### Extraction Sentinel-2
Indices NDVI / NDWI / NDBI / SWIR par cellule H3, calculés localement depuis les
images Sentinel-2 L2A de Planetary Computer (gratuit, sans compte ni clé — voir ADR-004 dans
`docs/architecture-decisions.md`). Résultat dans `satellite_features_by_zone`, une ligne par
cellule et par mois extrait (`bucket_id` = `YYYY-MM`). Le score est annuel et utilise le mois de
mai : la donnée satellite de l'année 2025 est `2025-05`.

La grille H3 de l'AOI doit exister (`satellite_features_by_zone.zone_id` référence
`zones_hex` — lancer `generate_h3_grid` d'abord, **même résolution**).
```bash
uv run biowatch-jobs generate_h3_grid --aoi idf --resolution 8
uv run biowatch-jobs extract_sentinel --aoi idf --bucket_id 2025-05   # un mois
uv run biowatch-jobs extract_sentinel --aoi idf                       # le mois précédent
```
Ordre de grandeur (IDF, résolution 8, ~18 300 cellules) : 12 à 18 min et ~1,8 Go de RAM par
mois. Relancer un mois déjà réussi ne fait rien (idempotence) ; une tuile illisible est
enregistrée dans `job_run_zone_errors` pour ses cellules.

### Aires protégées (Natura 2000, réserves naturelles, ZNIEFF I)
Part de chaque cellule H3 couverte par chaque type d'aire protégée, depuis les archives de
l'INPN (voir ADR-011 dans `docs/architecture-decisions.md`). Résultat dans
`protected_areas_by_zone`. La grille H3 de l'AOI doit exister, à la même résolution.
```bash
uv run biowatch-jobs update_protected_areas --aoi idf                   # les trois types
uv run biowatch-jobs update_protected_areas --aoi idf --type reserve    # un seul
```
Ordre de grandeur (IDF, résolution 8) : moins d'une minute et ~300 Mo de RAM pour les trois
types (~590 Mo téléchargés puis supprimés). Une archive inchangée est sautée après un simple
`HEAD`. Planifié le 12 de chaque mois (`update_protected_areas_monthly`).

Pour lire l'état d'un type sur une AOI, prendre la `source_version` **la plus récente parmi les
zones de cette AOI** (elle porte les lignes ouvertes et les lignes fermées), puis filtrer sur
`valid_from` / `valid_to`. La table n'a pas de colonne AOI : deux AOI pas à jour en même temps
n'ont pas la même « plus récente ».

Si une nouvelle édition ferait disparaître plus de 20 % des zones d'un type, le run échoue
sans rien écrire (archive tronquée ?). Si la baisse est réelle : `--max_closed_share 1`.

### Scores de stress écologique
Lit les features OSM, satellite et espèces, applique `packages/scoring`, puis écrit
`stress_score_by_zone` : une ligne par zone, année (`bucket_id` = `YYYY`) et méthode, avec le
score global et les sous-indices, dans [0, 1]. Détails : ADR-015.
```bash
uv run biowatch-jobs compute_stress_scores --aoi idf               # toutes les années complètes
uv run biowatch-jobs compute_stress_scores --aoi idf --year 2025   # une seule
```
Une année est complète quand elle a OSM, le satellite de mai, celui de mai de l'année
précédente et les espèces, et qu'OSM et le satellite couvrent au moins 95 % des zones. Relancer la commande ne refait que les années dont une source ou une
formule a changé. Les sources lues et les bornes de normalisation sont dans
`job_runs.output_ref`. Ordre de grandeur (IDF, données simulées, Mac) : 8 s par année.
En prod, `compute_stress_scores_monthly` tourne le 20 de chaque mois.

### Backfill Sentinel-2 (historique)
Une année = son mois de mai : `--from 2016 --to 2026` extrait 11 mois de mai. Une année dont le
mois de mai n'est pas terminé est refusée. Pour tous les mois d'une plage, donner des bornes
`YYYY-MM` (`--from 2025-10 --to 2026-09`). Relancer la même commande reprend là où elle s'est arrêtée
(les mois déjà réussis sont sautés). Compter environ 35 min pour 10 ans sur l'IDF
(mesuré le 2026-12-29 ; 12 à 18 min par mois dans les mesures d'origine) : à lancer
**hors VPS** (Mac branché, `caffeinate -i`), en écrivant dans la base du VPS via un tunnel SSH.

C'est la **seule exception** à « les secrets de prod n'existent que sur le VPS » (ADR-005) :
un `.env.prod` est créé **temporairement** sur le poste, le temps du backfill.

```bash
# terminal 1 : tunnel SSH (port local 15432 -> PostgreSQL du VPS, jamais exposé à Internet)
ssh -4 -p 50022 -i ~/.ssh/biowatch_ed25519 -N \
    -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    -L 15432:127.0.0.1:5432 <user>@<IP_DU_VPS>

# terminal 2, à la racine du dépôt.
# 1. .env.prod temporaire, lisible par toi seul. Identifiants du rôle biowatch_jobs :
#    sur le VPS, `sudo cat /etc/biowatch/db-jobs.env` ; ne changer que host et port.
install -m 600 /dev/null .env.prod
cat > .env.prod <<'ENV'
POSTGRES_USER=biowatch_jobs
POSTGRES_PASSWORD=<copié de db-jobs.env>
POSTGRES_DB=biowatch_prod
POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=15432
ENV

# 2. --env prod est obligatoire : sans lui, le défaut dev refuse une base *_prod.
#    Le trap supprime .env.prod à la fin, même en cas d'échec ou de Ctrl-C.
( trap 'rm -f .env.prod' EXIT
  caffeinate -i uv run biowatch-jobs --env prod backfill_sentinel --aoi idf --from 2016 --to 2026 )

# 3. Vérifier : le fichier ne doit plus exister.
test ! -e .env.prod && echo ".env.prod supprimé"
```
`.env.prod` est gitignoré, mais ne doit **jamais** rester sur un poste : tant qu'il existe, un
`--env prod` lancé par erreur avec le tunnel ouvert écrirait en prod.
En fin de backfill, les mois **à relancer** sont listés : ceux en échec (exception) et ceux
**incomplets** (une tuile illisible : ses cellules sont dans `job_run_zone_errors`, sans ligne).
Le code de sortie est alors != 0 et le message donne la commande pour ne relancer qu'eux :
```bash
# même préparation (tunnel + .env.prod temporaire), puis :
( trap 'rm -f .env.prod' EXIT
  uv run biowatch-jobs --env prod backfill_sentinel --aoi idf --h3_res 8 --months 2016-05,2019-05 )
```
Relancer un mois refait tout le mois (8 à 15 min pour l'IDF) ; les mois déjà réussis sont
sautés. Même règle pour `extract_sentinel` : un mois incomplet sort avec un code != 0
(visible par systemd). En prod, le run annuel est `extract_sentinel_annual`, planifié par
le registre chaque nuit du 5 au 10 juin, pour le mois de mai : un mois incomplet est retenté la nuit suivante.

### Enregistrer un nouveau job
Il faut enregistrer le nouveau job dans : apps/jobs/definitions.py

Pour qu'il tourne automatiquement en prod, renseigner sa fréquence (`schedule`, format
`OnCalendar` systemd, ex. `"*-*-* 02:30:00 Europe/Paris"`), et son plafond mémoire mesuré
si besoin (`memory_max`, ex. `"2200M"`). Le déploiement sur `main` crée son timer, sans
autre modification. Voir `infra/vps/README.md`, « Déploiement des jobs ».

---


