# Jobs planifiés (systemd)

| Fichier | Rôle |
|---|---|
| `biowatch-job@.service` | Unité commune à tous les jobs (`biowatch-job@<job>`), sous `biowatch-jobs`. Installée par `infra/vps/60-jobs-deploy.sh`. |
| `jobs.env.example` | Modèle de `/etc/biowatch/jobs.env` (réglages des jobs, hors dépôt). Pose `BIOWATCH_ENV=prod` : c'est lui qui choisit l'environnement (#18). |

Aucun timer n'est écrit à la main ici : un job est planifié en renseignant `schedule` dans
`apps/jobs/definitions.py`, et le déploiement CI génère `biowatch-job@<job>.timer` (#27).
Mise en place, exploitation et jobs planifiés : voir `infra/vps/README.md`, section
« Déploiement des jobs ».

## Code de sortie 75 : « déjà en cours » (#102)

Deux exécutions simultanées de la même clé d'idempotence (timer + lancement manuel du même job,
deux backfills...) sont refusées par un verrou advisory PostgreSQL : la seconde sort en **75**
après un WARNING `cli.already_running` (clé dans le champ `idempotency_key`), sans toucher au run
en cours. `biowatch-job@.service` déclare `SuccessExitStatus=75` : l'unité n'est pas marquée
« failed », ce n'est pas une erreur.

- Si le timer d'`osm_import_scheduled` tombe pendant un import manuel de la **région qu'il avait
  choisie**, rien n'est importé ce mois-là (les autres régions ne sont pas essayées avant le
  mois suivant).
- Un run bloqué qui garde son verrou fait sortir les déclenchements suivants en 75 : l'unité
  reste verte. `TimeoutStartSec=6h` finit par tuer le process (PostgreSQL libère alors le
  verrou), mais d'ici là, si un mois semble manquer, chercher les `cli.already_running` répétés :
  `journalctl -u biowatch-job@<job>.service | grep cli.already_running`, puis le run bloqué
  (`SELECT * FROM job_runs WHERE status = 'running'`).
