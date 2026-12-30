# Décisions d'architecture

Historique des choix d'architecture non triviaux, avec leur raisonnement. Objectif : éviter
de rouvrir un débat déjà tranché sans repartir des mêmes arguments. Une décision reste valable
tant que son contexte ne change pas — voir la section "Remise en cause" de chaque entrée.

---

## ADR-001 — Frontend → Firestore en direct pour les données utilisateur non sensibles

**Statut** : actif

**Contexte**

Une partie des besoins produit ne concerne pas la donnée géospatiale calculée (PostGIS) mais
des données propres à chaque utilisateur : préférences d'affichage, layout de dashboard, feed
d'activité, quotas d'abonnement. `apps/api` est dédiée à la lecture de PostGIS
(`packages/clients/db`) — la question était de savoir si ces données utilisateur devaient
transiter par `apps/api` (frontend → back → Firestore) ou si le frontend pouvait écrire/lire
Firestore directement via le SDK client (frontend → Firestore).

**Décision**

Le frontend accède à Firestore directement pour toute donnée dont la falsification par
l'utilisateur n'a aucune conséquence (préférences, layout). Le contrôle d'accès est fait par
`firestore.rules`, pas par du code FastAPI. `apps/api` ne sert jamais de proxy vers Firestore.

Les opérations qui nécessitent une garantie de confiance (attribution de rôle, décompte de
quota) ne passent ni par le frontend en direct, ni par `apps/api` : elles sont isolées dans des
Cloud Functions dédiées (Admin SDK, qui contourne `firestore.rules`). Voir la doc Notion
[Accès Firebase direct (frontend) & rôles via Firestore Rules](https://app.notion.com/p/3e450bea018d80d38d1bf719d5d2c0ac)
et la page WBS [🌐 cloud function (gcp)](https://app.notion.com/p/3e450bea018d80369f1fd889a2b3038c)
pour le détail des tickets.

**Pourquoi**

- `firestore.rules` fait déjà, de façon déclarative, exactement ce qu'un endpoint FastAPI
  ferait pour ce type de contrôle (vérifier l'identité/le rôle avant lecture/écriture). Ajouter
  `apps/api` entre les deux ne rajoute aucune sécurité, juste une deuxième source de vérité à
  maintenir en synchronisation avec les rules.
- Firestore apporte du temps réel natif (listeners `onSnapshot`) gratuitement — recoder cette
  synchronisation dans `apps/api` (polling ou SSE fait main) serait une réimplémentation pure
  perte de temps pour un projet à capacité d'équipe limitée.
- Cohérent avec la séparation déjà actée dans `CLAUDE.md` : PostGIS pour la donnée
  géospatiale calculée par les jobs, Firebase pour la donnée client.

**Limite de la règle**

`firestore.rules` ne sait exprimer que des contrôles déclaratifs (identité, rôle, égalité de
champ). Dès qu'une opération a un état ou un effet de bord non trivial — décrément atomique
d'un compteur, vérification de signature d'un webhook externe — elle sort du domaine des rules
et doit passer par une Cloud Function avec l'Admin SDK, jamais par une écriture client directe.

**Remise en cause**

À revoir si un jour une donnée utilisateur a besoin d'être croisée avec une donnée PostGIS dans
une même réponse (aujourd'hui, aucun cas identifié) — dans ce cas, une agrégation côté
`apps/api` redeviendrait justifiée pour cette donnée précise.

---

## ADR-002 — Auth et données utilisateur : Firebase managé plutôt qu'auto-hébergé

**Statut** : actif

**Contexte**

L'authentification (login, register, reset de mot de passe, refresh de token) et le stockage
des données propres à chaque utilisateur pouvaient soit être auto-hébergés (table `users` dans
le PostgreSQL existant, JWT fait maison), soit délégués à un service managé (Firebase
Auth + Firestore).

**Décision**

Auth et données custom utilisateur sont déléguées à Firebase. `apps/api` ne gère aucune
logique d'authentification — elle consomme une identité déjà validée par Firebase quand c'est
nécessaire (cf. `CLAUDE.md`, section Architecture : "Auth : déléguée").

**Pourquoi**

- Rolling your own auth (hash de mot de passe, gestion de session, reset de mot de passe,
  protection brute-force, refresh de token) est une des zones à plus haut risque de sécurité
  qui existent (OWASP Top 10). Une équipe étudiante à capacité limitée qui code ça elle-même
  prend un risque réel pour une fonctionnalité qui n'est pas le cœur du produit (le score
  écologique, pas l'auth).
- Coût quasi nul au stade POC/MVP (palier gratuit Firebase), contre un coût de développement
  et de maintenance certain en auto-hébergé.
- Cohérent avec le principe d'organisation horizontale du projet (pas de dépendance à un
  expert unique) : Firebase Auth est standard et documenté, un système maison devient vite la
  spécialité d'une seule personne de l'équipe.

**Limites assumées**

- **Vendor lock-in** : migrer hors de Firebase plus tard impliquerait une vraie migration de
  données utilisateur, pas un simple changement de configuration.
- **Résidence des données / RGPD** : à vérifier explicitement avant toute mise en production
  réelle — Firestore permet de choisir une région de stockage européenne, mais certaines
  métadonnées Firebase Auth sont stockées par défaut aux États-Unis. Point de conformité
  pertinent si BioWatch vise des collectivités publiques.
- Complexité de fait à gérer deux bases de données dans le projet (PostGIS + Firestore),
  chacune avec son propre modèle mental pour l'équipe.

**Remise en cause**

À réévaluer si le projet dépasse le stade POC/MVP pour viser une mise en production
commerciale avec des exigences de conformité RGPD strictes — pas avant.

---

## ADR-003 — Extraction Sentinel-2 : Statistical API synchrone (par zone) plutôt que Batch

**Statut** : remplacé par ADR-004 (2026-10-23) — conservé comme historique du raisonnement

**Contexte**

Le job `extract_sentinel_2` (#36) a besoin, pour chaque cellule H3 d'une AOI et chaque bucket
mensuel, des indices agrégés (NDVI, NDWI, NDBI, SWIR) et de métriques qualité (nuages, pixels
valides). Copernicus Data Space Ecosystem propose deux façons d'obtenir ces statistiques sans
télécharger d'imagerie brute :

- la **Statistical API** synchrone : une requête HTTP = une géométrie = une réponse JSON
  immédiate avec les stats agrégées ;
- la **Batch Statistical API** : on soumet plusieurs géométries en un seul envoi, le calcul est
  fait de façon asynchrone côté Copernicus, le résultat est déposé dans du stockage objet
  (S3-compatible) à récupérer ensuite.

Pour une AOI comme `idf` en résolution H3 8 (`packages/core/aoi/aoi_registry.json`), interroger
cellule par cellule représente environ 16 000 requêtes synchrones par run mensuel (Île-de-France
≈ 12 000 km², une cellule H3 res-8 ≈ 0,74 km²).

**Décision**

On utilise la Statistical API synchrone, une requête HTTP par cellule H3 par bucket
(`packages/clients/sentinel_hub/statistics.py`), malgré le volume de requêtes que ça représente.
On écarte explicitement deux alternatives : récupérer l'imagerie brute de toute l'AOI en une
fois et calculer les statistiques zonales nous-mêmes (Process API), et la Batch Statistical API.

**Pourquoi**

- La Batch Statistical API est réservée aux comptes **"Copernicus Service account"** — un type de
  compte à part, avec des critères d'éligibilité, pas accessible par défaut sur un compte
  gratuit/étudiant (confirmé sur la doc officielle, au-delà du simple statut beta évoqué
  initialement).
- Elle livre son résultat de façon **asynchrone vers du stockage objet (S3)**, ce qui
  réintroduit une dépendance S3 que le projet a explicitement choisi de ne pas ajouter sans
  besoin documenté (`CLAUDE.md` : stockage raster local VPS par défaut, migration S3 uniquement
  sur besoin documenté — aucun n'existe ici).
- Elle ajoute de la complexité opérationnelle (soumettre un batch, attendre/poller la fin du
  calcul, télécharger et parser un fichier de résultats) là où une requête synchrone par zone
  s'intègre naturellement dans le mécanisme d'idempotence et de reprise par zone déjà prévu
  (`job_run` + `job_run_zone_errors`).
- L'alternative "tout télécharger et trier nous-mêmes" (Process API + calcul raster maison)
  réintroduirait une stack de traitement raster lourde (`rasterio`/GDAL/`rasterstats`) que le
  choix initial de la Statistical API visait précisément à éviter (pipeline direct API →
  PostGIS, sans parquet ni raster intermédiaire), et transférerait beaucoup plus d'octets sur le
  réseau (pixels bruts vs. petit JSON de stats agrégées par requête).
- Le volume de requêtes (~16 000/run pour `idf` en résolution 8) est réel mais acceptable parce
  que c'est un **job batch mensuel** exécuté via systemd timer, sans contrainte de latence
  utilisateur — l'idempotence par zone rend une interruption ou une relance sans risque.

**Limites assumées**

- Durée d'exécution initialement estimée à 1-2h par run mensuel pour une AOI comme `idf` avec
  `max_workers=5` — **revue à la baisse après test réel** (voir update 2026-10-06 ci-dessous) :
  le vrai débit autorisé par le compte CDSE gratuit est beaucoup plus restrictif que prévu.
- Cette approche ne scale pas indéfiniment : ajouter beaucoup d'AOI supplémentaires, monter en
  résolution H3 (9, 10...), ou passer à une cadence plus fréquente que mensuelle
  multiplierait le nombre de requêtes et pourrait devenir un vrai goulot d'étranglement.
- Le job reste dépendant du rate-limit synchrone de Sentinel Hub, géré par retry + backoff sur
  429 (`packages/clients/sentinel_hub/statistics.py`), pas par une stratégie de récupération des
  données fondamentalement différente.

**Update 2026-10-06 — le goulot d'étranglement s'est matérialisé en test réel**

Premier run complet sur `idf` en résolution 8 (18 307 cellules, `--max_workers 1`) : environ
24 requêtes passent en ~6s, puis un `429` avec un `Retry-After` de 133s. Extrapolé sur 18 307
cellules, ça donne de l'ordre de **24 à 28h** pour un run complet — bien au-delà de l'estimation
initiale de 1-2h. Ce n'est pas un bug côté client (le retry + backoff sur 429 fonctionne
correctement, voir `packages/clients/sentinel_hub/statistics.py`), c'est le vrai débit autorisé
par le compte CDSE gratuit.

Recherche faite sur les options disponibles :
- Les limites de débit sont **ajustables par compte sur demande au support Copernicus**, pas par
  changement de plan automatique (`documentation.dataspace.copernicus.eu/APIs/SentinelHub/Overview/RateLimiting.html`)
  — une demande a été envoyée au support en expliquant l'usage (projet étudiant, calcul mensuel
  sur l'Île-de-France).
- La Batch Statistical API résoudrait structurellement le problème (pas de rate-limit par
  minute, facturé en processing units, jusqu'à 700 000 géométries par envoi) mais reste
  verrouillée aux comptes "Copernicus Service account" — éligibilité à vérifier, pas acquise par
  défaut sur un compte gratuit/étudiant.
- Aucune autre API Sentinel Hub n'évite le problème (Process API a une famille de rate-limiting
  similaire, en pire puisqu'il faudrait en plus télécharger et traiter du raster).

En attendant une réponse du support, le job n'est pas bloqué — juste lent. C'est compatible avec
l'exécution en job de fond/nocturne déjà prévue par l'architecture (`CLAUDE.md`), et l'idempotence
par zone permet d'interrompre et reprendre un run sans perte ni doublon.

**Update 2026-10-09 — réponse du support Copernicus : refus, pistes restantes évaluées**

Le support Copernicus a répondu : **refus explicite** de la demande de quota. Citation : *"every
registered CDSE account is subject to the same quota limitations [...] we can't simply increase
it per nature of the project."* Les paliers de rate-limit sont fixes par compte, pas négociables
au cas par cas — ce n'est pas un refus ponctuel, c'est une politique. Cette piste est **fermée**.

Deux options alternatives ont été évaluées et écartées avant de se résoudre à accepter le run
long :

- **Changer d'API Sentinel Hub (Process API, Catalog API...) sur le même compte** : écarté.
  Confirmé par le support *et* par la doc technique (`docs.sentinel-hub.com/api/latest/api/overview/rate-limiting/`)
  que le rate-limit est attaché au **compte**, pas à l'API appelée — toutes les API d'un même
  compte partagent le même palier. Pire : la Statistical API déclenche en interne une
  sous-requête par date d'observation dans la période demandée, ce qui la rend **structurellement
  plus coûteuse en quota** que Process/Catalog pour un volume de travail équivalent. Changer d'API
  reviendrait à retomber sur le même mur, probablement plus vite, en plus de perdre le travail
  déjà stabilisé sur `packages/clients/sentinel_hub/`.
- **Une seule requête globale sur toute l'AOI au lieu d'une requête par cellule H3** : écarté, et
  pas qu'une question de performance — c'est une rupture fonctionnelle. Le coût en PU dépend de
  la surface totale et de la résolution, pas du nombre de requêtes : regrouper ne réduit pas le
  volume total de PU, ça le concentre en un seul appel (risque de dépassement de PU/minute d'un
  coup, ou de timeout). Plus fondamentalement, la Statistical API synchrone ne renvoie qu'**un
  seul résultat agrégé par requête, quelle que soit la taille de la géométrie envoyée** — une
  requête sur toute l'AOI donnerait un NDVI unique pour toute l'Île-de-France, pas une valeur par
  zone. Ventiler les stats par sous-géométrie en un seul envoi est exactement ce que fait la Batch
  Statistical API (verrouillée, voir plus haut) ; l'API synchrone ne le permet pas.

**Décision retenue** : accepter la durée de run actuelle (~24-28h pour `idf` en résolution 8) en
attendant l'issue des deux candidatures en cours (Credits for Value Creators, Copernicus Services
user — voir ci-dessous). Pas de changement d'architecture ni de dégradation de la résolution H3
pour contourner le problème dans l'immédiat.

**Update 2026-10-09 (suite) — "Copernicus Services user" confirmé fermé, CREODIAS retenu**

Vérification plus poussée de l'éligibilité "Copernicus Services user" (FAQ officielle
`documentation.dataspace.copernicus.eu/FAQ.html` + guide quotas) : réservé aux *"institutions and
organisations developing or operating Copernicus Services"* et aux *"European institutions and
Bodies set up under the EU Treaties"* — le dossier demande même une référence de contrat
Copernicus Services et un contact côté Commission Européenne. **Pas un statut ouvert à la
recherche académique en général** (correction par rapport à la première lecture du 2026-10-06,
qui s'appuyait sur une liste de secteurs marketing trop large) — un projet étudiant comme BioWatch
n'y est pas éligible. Cette piste est **fermée**, confirmé par deux sources officielles distinctes.

La doc officielle sur les quotas (`documentation.dataspace.copernicus.eu` — guide "Quotas and
Limitations") confirme par ailleurs que pour un dépassement de quota **Sentinel Hub** spécifiquement,
les seules options listées sont : attendre le renouvellement mensuel (ne s'applique pas à notre
cas : rate-limit par minute, pas quota mensuel épuisé), réduire l'usage via les apps Sentinel Hub
en navigation déconnectée (ne s'applique pas à un usage API direct), **Credits for Value
Creators**, ou accès commercial direct via CREODIAS. Aucun autre levier gratuit n'existe dans
l'écosystème Copernicus pour ce type de blocage — confirmé par la documentation officielle elle-même,
pas seulement par la suggestion du support.

**Décision** : candidature déposée sur `creodias.eu/pricing/credits-for-value-creators/`
(Sentinel Hub sélectionné), malgré la dépendance à une plateforme commerciale que cela introduit.
Accepté comme compromis pragmatique : c'est la seule option gratuite reconnue par Copernicus
lui-même pour ce problème précis — l'alternative stricte (aucun levier, `CLAUDE.md` à la lettre)
laisserait le job à 24-28h indéfiniment sans aucune perspective d'amélioration.
**Hypothèse à vérifier** dans la réponse du comité (sous 30 jours) : rien ne garantit que ces
crédits lèvent spécifiquement le rate-limit par minute plutôt que juste le quota mensuel de PU.

**Alternative identifiée mais non retenue pour l'instant : Google Earth Engine**

Seule alternative extérieure à l'écosystème Copernicus qui aurait un sens technique :
`reduceRegions()` de GEE calcule des stats pour des milliers de polygones en un seul appel
serveur — équivalent fonctionnel à ce que la Batch Statistical API offrirait. Accès gratuit
généreux pour la recherche non-commerciale. Non retenue dans l'immédiat : nouvelle auth (compte
de service Google), nouveau modèle de requête à apprendre, clause non-commerciale des conditions
d'utilisation à vérifier sérieusement avant tout usage au-delà d'un POC (BioWatch vise
potentiellement des collectivités publiques), et perte du travail déjà stabilisé sur le client
Sentinel Hub. À reconsidérer seulement si les deux pistes ci-dessus échouent également.

**Update 2026-10-09 (suite) — passage à une cadence annuelle**

Décision complémentaire, indépendante de l'issue CREODIAS : la cadence d'extraction passe de
**mensuelle à annuelle**, sur une fenêtre temporelle courte et fixe répétée chaque année (pas une
moyenne lissée sur 12 mois). Deux justifications :

- **Cohérence avec le reste du pipeline** : toutes les autres sources de données sont déjà
  annuelles (`update_gbif_occurrences` : 1x/an, `update_iucn_taxonomy` : annuel max,
  `compute_species_features_by_zone` : `period_year` annuel, import OSM : `bucket_id` annuel).
  Le satellite était la seule source pensée en mensuel — ce changement aligne enfin tout le
  pipeline sur une cadence commune, plutôt que de maintenir une incohérence.
- **Compatible avec le rate-limit actuel sans attendre de quota supplémentaire** : à ~635
  requêtes/heure, un run national (~840 000 cellules pour la France métropolitaine) prend ~55
  jours — ça ne rentre pas dans un mois, mais rentre très confortablement dans une année. Le
  choix d'une fenêtre **courte** plutôt qu'une agrégation `aggregationInterval=P1Y` sur l'année
  entière est délibéré : la Statistical API déclenche une sous-requête interne par date
  d'observation dans la période demandée (voir update 2026-10-09 ci-dessus) — une fenêtre
  courte reste donc moins coûteuse en quota qu'une agrégation annuelle complète, en plus de
  garder une vraie comparabilité saisonnière (même période chaque année) plutôt qu'une moyenne
  qui lisserait les écarts entre saisons.

Tickets Notion mis à jour en conséquence : `Job extract_sentinel_2` (bucket_id annuel, CLI
example, workflow) et `6. Industrialisation du calcul des scores` (DoD "tous les deux mois" →
"annuel", le texte supposant le satellite comme "source la plus fréquente" n'étant plus
applicable puisque toutes les sources sont désormais alignées).

**Fenêtre de référence tranchée (2026-10-09)** : **1er au 31 mai, chaque année** (mois complet,
pas une sous-période). Raisonnement : couvert nuageux moyen de 45% en Île-de-France en mai —
point médian correct, nettement mieux que novembre-janvier (58-60%) — et végétation déjà active
sans stress hydrique d'été. Le mois complet est préféré à une fenêtre plus courte pour maximiser
le nombre de scènes agrégées par cellule (signal plus robuste), au prix d'un coût en quota
légèrement supérieur à une sous-période.

Implémentation : `bucket_id` reste au format annuel (`"YYYY"`, cohérent avec les autres sources),
mais le `time_range` envoyé à la Statistical API est construit directement sur mai de cette
année-là (`{year}-05-01T00:00:00Z` → `{year}-06-01T00:00:00Z`, borne de fin exclusive — même
piège que le bug du 2026-10-04 sur `aggregationInterval=P1M`) plutôt que via `get_bucket_range`
sur le bucket annuel complet (qui donnerait tout le calendrier, pas seulement mai).

**Impact sur le backfill historique** : ce changement de cadence ne réduit pas le volume total
du backfill (N années × ~840 000 cellules reste le même calcul, qu'on interroge une fenêtre
courte ou longue par année) — seul le run **récurrent** devient praticable sans quota
supplémentaire. Le backfill reste l'usage principal justifiant la demande CREODIAS en cours.

**Update 2026-10-09 (suite) — backfill fixé à 10 ans, objectif de la demande CREODIAS élargi**

Profondeur du backfill tranchée : **10 ans**, alignée sur la fenêtre glissante déjà actée pour
les espèces (`update_gbif_occurrences` : *"pour l'année N, on recharge N-9 → N"*) — cohérence de
profondeur historique entre sources plutôt qu'un chiffre arbitraire. Volume total du backfill :
10 × ~840 000 ≈ **8,4 millions de requêtes**, en une fois.

Décision complémentaire : la demande CREODIAS ne vise plus seulement "rendre le backfill
faisable", mais aussi **rendre chaque run — backfill et récurrent annuel — rapide** (quelques
jours, pas des semaines ni des mois), plutôt que de dimensionner au strict minimum qui fait
tenir les chiffres dans le calendrier. Un run annuel de ~55 jours reste opérationnellement risqué
(VPS à maintenir en continu, fenêtre d'exposition aux pannes/interruptions longue) même s'il
rentre mathématiquement dans l'année. Pas de chiffre précis de PU/minute demandé au comité — on
fournit les volumes réels (8,4M one-shot, 840k/an récurrent) et l'objectif (quelques jours), et
on laisse le comité dimensionner les crédits en conséquence.

**Update 2026-10-09 (suite) — ratio PU/requête mesuré, risque critique quantifié**

Export réel des statistiques d'usage Sentinel Hub (dashboard CDSE, 2 jours de tests) :
802 requêtes pour 30 PU consommées, ratio **~0,0374 PU/requête** (stable à ±1% entre les deux
jours) — plus élevé que le minimum générique ~0,01 PU évoqué plus haut, cohérent avec notre
evalscript à 4 sorties (NDVI/NDWI/NDBI/SWIR) par requête plutôt qu'une seule bande.

Avec ce ratio : backfill 10 ans ≈ 8,4M requêtes × 0,0374 ≈ **314 000 PU** (one-shot), run
récurrent annuel ≈ 840k × 0,0374 ≈ **31 400 PU/an**. Demande dimensionnée à **~400 000 PU**
(backfill + 1 an de récurrent + marge ~15-20% pour les retries de zones en échec).

**Risque critique identifié en creusant ce calcul** : le mur de rate-limit déjà observé (429
après ~24 requêtes, `Retry-After` ≈130s) n'a consommé que ~0,9 PU au moment où il s'est déclenché
— on était loin d'épuiser un quota mensuel de PU. Ça confirme que le vrai plafond tapé est un
**débit par minute** (requêtes ou PU/minute), un mécanisme **indépendant** du solde total de PU.
Or les crédits CREODIAS sont un solde à consommer (comme un forfait prépayé), pas un abonnement
récurrent qui relève nécessairement ce plafond de débit.

**Conséquence** : si l'octroi de crédits n'augmente *pas* explicitement le débit par minute
autorisé, un plus gros solde de PU ne change rien à la vitesse — au débit actuel (~635
requêtes/heure estimé), consommer 8,4M requêtes prendrait **~551 jours**, qu'on ait 400 000 ou
4 000 000 PU de solde. Le solde plus gros évite seulement de tomber à zéro avant la fin, il
n'accélère rien. C'est la concrétisation chiffrée du risque déjà noté le 2026-10-09 (*"rien ne
garantit que ces crédits lèvent spécifiquement le rate-limit par minute"*) — **à clarifier
explicitement avec CREODIAS avant de considérer cette demande comme une solution**, pas juste à
noter comme hypothèse en suspens.

**Remise en cause**

Ce seuil est désormais **atteint en pratique**, pas seulement hypothétique (voir update
2026-10-06). La demande de quota direct est définitivement fermée (update 2026-10-09) — à
réévaluer uniquement si l'une des deux candidatures en cours aboutit. Si l'éligibilité à la
Batch Statistical API est obtenue, réévaluer complètement cette décision — le stockage S3
deviendrait alors un besoin documenté et justifié, contrairement à aujourd'hui. **Si CREODIAS
confirme que les crédits n'augmentent pas le débit par minute, cette piste doit être réévaluée
immédiatement** — elle ne résoudrait alors ni le run récurrent ni le backfill dans un délai
raisonnable, malgré le volume de PU accordé.

---

## ADR-004 — Extraction Sentinel-2 : calcul local depuis les COG Planetary Computer

**Statut** : actif — remplace ADR-003

**Contexte**

ADR-003 reposait sur la Statistical API Sentinel Hub. Le rate-limit par compte (~24 requêtes
puis `429` de ~130 s) rend un run `idf` mensuel long de 24 à 28 h, le quota gratuit
(10 000 requêtes/mois) est structurellement trop bas pour la France (~840 000 cellules par
période), le support a refusé toute hausse et la réponse CREODIAS est incertaine. ADR-003 avait
écarté le "calcul raster maison" pour éviter une stack raster ; le contexte a changé : la
limite vient de l'**API**, pas des données, et les mêmes images Sentinel-2 L2A sont publiques
en COG (lecture partielle par HTTP range) sur des catalogues STAC sans quota par requête.

Un spike (2026-10-23, script jetable non versionné) a mesuré la faisabilité sur `idf`, H3 res 8.

**Décision**

- **Calcul local** des indices depuis les COG Sentinel-2 L2A, tuile MGRS par tuile, en blocs de
  pixels, sans écrire de raster sur disque. Stack ajoutée : `pystac-client`, `odc-stac`,
  `rasterio`, `xarray`, `dask`.
- **Source unique : Planetary Computer, collection `sentinel-2-l2a`**. Jamais de mélange de
  sources dans une même série.
- **Cadence mensuelle** (`bucket_id` `"YYYY-MM"`), qui remplace la cadence annuelle de mai
  d'ADR-003 : elle n'était justifiée que par le quota.
- **Historique depuis janvier 2016** (première donnée disponible en IDF).
- Méthode par pixel : réflectance = DN × 0,0001 + offset (−0,1 si baseline ≥ 04.00, 0 sinon),
  masque SCL ne gardant que {4 végétation, 5 sol nu, 6 eau}, réflectances hors ]0 ; 1,5]
  exclues, indices calculés par date puis **médiane mensuelle** par pixel. Agrégation par
  cellule H3 (pixel affecté par son centre), une **tuile propriétaire** par cellule pour ne
  pas compter deux fois les recouvrements, moyenne cumulée bloc par bloc.
- Tables et outils existants conservés : `zones_hex`, `satellite_features_by_zone`
  (`source_version` incrémentée), `job_run` / `job_run_zone_errors`, CLI `biowatch-jobs`.
- Backfill exécuté hors VPS (Mac ou machine temporaire) via le même job, écriture en base par
  tunnel SSH. Mensuel sur le VPS.

**Pourquoi (mesures du spike)**

- **Débit** depuis la France sur la même tuile et le même mois : Planetary Computer (Azure,
  Europe de l'Ouest) 20 s, Earth Search (AWS us-west-2) 679 s. Earth Search est ~35× plus lent
  (~0,8 Mo/s par flux, contre ~20 Mo/s).
- **Historique** en IDF : Earth Search `sentinel-2-c1-l2a` (retraitement ESA homogène) n'est
  complet qu'à partir d'avril 2019. Planetary Computer est complet depuis janvier 2016.
- **Performance** IDF complète, mai 2025, Mac : 12 min avec 4 blocs en parallèle (RAM pic
  2,1 Go) ; 18 min avec 1 bloc à la fois + 16 lectures parallèles (RAM pic 1,8 Go). Les
  18 307 cellules sont produites, aucune vide. Objectif "< 1 h par mois" atteignable.
- **Plausibilité** : NDVI médian ~0,73 en zone rurale en mai, ~0,24 dans Paris ; NDBI ≈ 0 à
  Paris ; ~4,3 dates claires par pixel sur le mois.
- **Masque SCL** : la classe 7 (non classifié), exclue en plus par rapport à l'evalscript
  Sentinel Hub, ne représente que 0,3 % des pixels à Paris. L'exclure ne vide pas la ville.

**Limites assumées**

- **Série non homogène** : Planetary Computer sert les acquisitions jusqu'en 2021 en baseline
  02.12 / 03.00, puis 04.00 / 05.xx. Sur une même tuile et un même mois (mai 2021), l'écart avec
  la version homogène ESA (Earth Search C1) est d'environ −0,01 en NDVI (écart absolu médian
  0,013, corrélation 0,97 ; une date de plus côté Planetary Computer contribue aussi à
  l'écart). Ça peut créer une **petite marche artificielle début 2022**, faible face aux
  signaux recherchés (> 0,1 de NDVI pour une urbanisation), mais à garder en tête dans toute
  analyse de tendance.
- Certaines acquisitions 2022-2023 existent en double (deux baselines) : il faut dédoublonner en
  gardant la baseline la plus récente.
- Dépendance à un service gratuit sans SLA (Planetary Computer), avec jeton SAS anonyme.
- Backfill ~125 mois × 12 à 18 min ≈ 25 à 35 h : hors VPS.
- La stack raster (GDAL via `rasterio`) alourdit l'environnement, et la RAM pic (~1,8 Go)
  laisse peu de marge sur le VPS (4 Go partagés avec PostgreSQL et l'API).
- Méthode différente de Sentinel Hub (masque plus strict, médiane au lieu de moyenne) : les
  valeurs ne sont pas directement comparables à l'ancienne série, d'où une nouvelle
  `source_version`.

**Implémentation (2026-10-23)**

- Code : `packages/clients/planetary_computer_client/` (recherche, dédoublonnage, lecture
  par blocs), `packages/geo/raster_h3.py` (pixel -> cellule, tuile propriétaire,
  agrégation par blocs), `packages/sentinel/` (calcul pur : pixels, indices, moyennes par
  cellule), `apps/jobs/sentinel/` (orchestration : job mensuel et backfill). Le client
  Sentinel Hub est supprimé (historique git : `e5115b3`).
- **Placement du code (ajouté au `CLAUDE.md`, retour de review #99)** : `packages/sentinel`
  est un package de **calcul pur**, au même niveau que `scoring` (dépend de `core` et `geo`
  seulement, ni DB ni réseau : la lecture des blocs lui est passée en paramètre). Le job qui
  orchestre lecture -> calcul -> écriture vit dans `apps/jobs/sentinel/`, comme le prévoit la
  règle « c'est `apps/jobs` qui orchestre ». Pourquoi un package dédié plutôt que `scoring` :
  ce calcul produit des **features** d'une source (comme `osm_features_by_zone` en aura),
  pas un score ; le mélanger à `scoring` brouillerait les deux rôles. Le sens des
  dépendances du `CLAUDE.md` est inchangé : le graphe gagne un nœud, sans nouvelle flèche.
  Modèle pour les prochaines sources raster : un package de calcul pur par source, son job
  dans `apps/jobs/<source>/`. **À valider en équipe** (modifie une règle forte du `CLAUDE.md`).
- `source_version` = `2.0.0` : les lignes 1.0.0 (Sentinel Hub) ne sont pas écrasées.
- **Toutes les cellules de l'AOI ont une ligne chaque mois.** Une cellule sans aucune image
  exploitable (aucune scène, ou toujours masquée) est écrite avec indices NULL,
  `valid_pixel_ratio = 0`, `is_valid_data = false` : trou explicite, pas une erreur.
- `is_valid_data` = `valid_pixel_ratio >= 0,1` : la valeur est gardée même sous le seuil,
  marquée peu fiable (le scoring choisit de l'ignorer ou non).
- `obs_count` = nombre moyen de dates exploitables par pixel sur le mois (arrondi) ;
  `cloud_score` = part moyenne des dates masquées (nuages, ombres, neige) parmi les dates où
  le pixel a été photographié.
- Scènes à plus de 70 % de nuages écartées dès la recherche ; offset de réflectance
  appliqué **date par date** (un même mois peut mélanger deux baselines).
- Une tuile illisible -> `job_run_zone_errors` pour ses cellules (run `partial`). La
  recherche STAC en échec fait échouer le run (`failed`).
- Backfill (`backfill_sentinel`) : boucle sur les mois, reprise par l'idempotence de
  `job_run`, exécuté hors VPS avec écriture dans la base du VPS par tunnel SSH (la base
  n'écoute que sur `127.0.0.1`).

**Remise en cause**

- Si Planetary Computer devient payant, limité ou indisponible : Earth Search C1 depuis une
  machine AWS us-west-2 (historique réduit à 2019), ou le S3 CDSE.
- Si l'ESA publie le retraitement homogène complet sur un catalogue rapide depuis l'Europe :
  rebasculer toute la série (jamais un mélange).
- Si CREODIAS accorde un débit suffisant, le client Sentinel Hub (`packages/clients/sentinel_hub/`)
  peut redevenir une option, mais sur une série entière, pas mélangée à celle-ci.

**Update 2026-12-30 — retour à une cadence annuelle, sur le mois de mai**

Le score est annuel et utilise le satellite de mai. L'extraction suit la même cadence, ce qui
remplace la « cadence mensuelle » de la décision ci-dessus :

- Job planifié : `extract_sentinel_annual`, nuits du 5 au 10 juin, pour le dernier mois de mai
  terminé. Il remplace `extract_sentinel_monthly`.
- Backfill : `--from 2016 --to 2026` prend le mois de mai de chaque année. Les bornes `YYYY-MM`
  restent possibles.
- `bucket_id` reste `"YYYY-MM"` (`"2025-05"`) : la ligne dit quel mois a été mesuré, et les
  données déjà en base restent valables. `source_version` ne change pas, le calcul est le même.

Pourquoi : une seule période par an, plus simple à rejouer et comparable d'une année à l'autre.
Mai est gardé pour les raisons d'ADR-003 (moins de nuages qu'en hiver, végétation active sans
stress hydrique d'été). Le quota n'entre plus en compte.

Limites assumées : les autres mois ne sont plus collectés automatiquement (ils restent
récupérables par backfill), et un score mensuel ou une alerte en cours d'année demanderait de
revenir à la cadence mensuelle.

---

## ADR-005 — Garde-fous dev / prod : marqueur `.env.prod` et suffixe `_<env>` du nom de base

**Statut** : actif

**Contexte**

Un seul VPS de prod et des postes de dev qui, pour inspecter la prod, ouvrent un tunnel SSH
vers sa base (issue #18). Le risque à couvrir est l'**erreur** : un job lancé depuis un laptop
qui atteint `biowatch_prod` parce qu'un `DATABASE_URL` traîne dans le shell, ou parce qu'on a
tapé `--env prod` sur la mauvaise machine. Le risque à ne pas couvrir ici est l'action
délibérée d'un membre de l'équipe : contre ça, seuls les droits réseau et les comptes
PostgreSQL comptent, pas du code Python.

**Décision**

1. **`dev` est le défaut**, résolu à un seul endroit (`core.config.resolve_env` :
   `--env` > `BIOWATCH_ENV` > `dev`).
2. **Prod exige la présence de `<racine du dépôt>/.env.prod`** (`ENV_FILE_REQUIRED`). Sur le
   VPS, c'est un **marqueur** posé par le déploiement à côté du code, sans secret : les secrets
   prod restent dans `/etc/biowatch/` (`jobs.env`, `db-jobs.env`), lus par systemd, jamais dans un fichier lisible
   par le code. Sur un poste de dev, le fichier n'existe pas, donc `--env prod` s'arrête avant
   toute lecture de variable de connexion.
3. **Le nom de la base doit finir par `_<env>`** (`biowatch_dev` / `biowatch_prod`), vérifié par
   `clients.db` avant d'ouvrir la connexion, quelle que soit l'origine de la variable (fichier,
   shell, systemd). C'est le filet qui couvre le cas « dev par défaut + tunnel vers la prod ».
4. **`load_env_file(env)` est l'unique point d'activation d'un environnement** : il fige
   `BIOWATCH_ENV` puis charge `<racine>/.env.<env>` (jamais le cwd ni ses parents). C'est un
   effet de bord sur `os.environ`, assumé et localisé : tout entrypoint (CLI aujourd'hui, API
   demain) l'appelle au démarrage, et `clients.db` le rappelle en filet (idempotent) pour les
   usages en librairie. Partout ailleurs, l'env est lu via `resolve_env()`, jamais passé en
   paramètre : c'est un état de process, pas un argument métier.
5. **`env` entre dans la clé d'idempotence** : la ligne `job_runs` dit dans quel environnement
   le travail a été fait, et un `success` de dev ne vaut jamais pour prod (copie de prod en
   dev, restauration). Conséquence assumée au merge : les runs déjà en `success` se relancent
   une fois.

**Pourquoi**

- Deux filets indépendants plutôt qu'un seul : le marqueur bloque `--env prod` hors VPS, le
  suffixe bloque une base prod atteinte *sans* `--env prod`. Aucun des deux ne dépend de ce
  qui traîne dans le shell.
- Pas de mécanisme de confirmation (`--yes`, prompt) : une case à cocher s'automatise et se
  copie-colle ; l'absence d'un fichier et une convention de nommage, non.
- Les secrets prod ne descendent jamais dans un `.env.prod` lisible par `biowatch-jobs` :
  cohérent avec le modèle du VPS (`EnvironmentFile=` lu par systemd en root, cf.
  `infra/vps/README.md`).

**Limites assumées**

- Un `.env.prod` créé volontairement sur un laptop, ou une base prod renommée `*_dev`,
  contourne ces garde-fous : ils protègent contre l'erreur, pas contre l'intention. La
  protection contre l'intention est réseau (DB jamais exposée, tunnel nominatif) et
  PostgreSQL (comptes, droits).
- Le suffixe est contrôlé sur le nom de base que reçoit le driver (chemin de l'URL, ou
  `?dbname=` qui prime). Une URL sans nom de base est refusée : les replis de libpq
  (`PGDATABASE`, `service=` d'un `pg_service.conf`) ne s'appliquent que dans ce cas, et ne
  peuvent donc pas choisir la base à la place du contrôle.
- `load_env_file` mute `os.environ` : acceptable tant que chaque entrypoint est explicite sur
  son env. L'API devra appeler `load_env_file(resolve_env())` à son démarrage, et ne jamais
  pouvoir tomber sur `prod` par défaut.

**Exception : backfill depuis un poste vers la base de prod**

Les backfills longs (ex. Sentinel-2, 25 à 35 h) sont trop lourds pour le VPS, qui sert aussi la
base et l'API. Par exception assumée, ils tournent depuis un poste, vers la base de prod, à
travers un tunnel SSH :

1. Ouvrir le tunnel : `ssh -4 -p 50022 -N -L 15432:127.0.0.1:5432 <user>@<IP_DU_VPS>`.
2. Créer **temporairement** `.env.prod` à la racine du dépôt (mode 600), avec les identifiants
   de `biowatch_jobs` (sur le VPS : `sudo cat /etc/biowatch/db-jobs.env`) et
   `POSTGRES_HOST=127.0.0.1`, `POSTGRES_PORT=15432`.
3. Lancer avec `--env prod` (le défaut `dev` refuse une base `*_prod`) :
   `caffeinate -i uv run biowatch-jobs --env prod backfill_sentinel --aoi idf --from 2016 --to <année>`.
4. **Supprimer `.env.prod` dès la fin**, même en cas d'échec — la procédure du README le fait
   avec un `trap`.

Aucun code ne change : les deux filets restent actifs. Le marqueur est créé volontairement, et
le contrôle du suffixe porte sur le nom de la base, pas sur l'hôte : `biowatch_prod` via
`127.0.0.1:15432` passe en `prod` et reste refusé en `dev`. Exception limitée aux backfills,
et temporaire. `.env.prod` est gitignoré, mais ne doit jamais rester sur un poste : tant qu'il
existe, un `--env prod` lancé par erreur avec le tunnel ouvert écrirait en prod.

**Remise en cause**

À revoir si un troisième environnement apparaît (préprod, staging), ou si la prod quitte le
modèle « un VPS, secrets via systemd » (conteneurs, secret manager) : le marqueur `.env.prod`
n'aurait alors plus de sens et devrait être remplacé par un signal propre à cette plateforme.

---

## ADR-006 — Package `species` : ingestion GBIF écrite en DB via `clients`

**Statut** : actif

**Contexte**

L'ingestion des occurrences GBIF (téléchargement, filtre qualité, conversion H3, écriture dans
`staging.species_occurrences_raw`) devait vivre quelque part. Deux options : tout orchestrer
dans `apps/jobs` en ne laissant dans un package que du calcul pur (`quality_filter`,
normalisation CSV), ou créer `packages/species` qui écrit lui-même en DB.

**Décision**

`packages/species` porte la logique métier biodiversité, y compris l'écriture via
`packages/clients/db` (`job_run` + `upsert`). Il dépend de `core`, `geo` et `clients`, et se
place au même niveau que `scoring` dans le graphe de dépendances. Contrairement à `scoring`
(calcul pur), `species` est de l'ingestion : il a besoin de `clients`. `apps/api` ne l'importe
jamais. Le graphe est mis à jour dans `CLAUDE.md`.

**Pourquoi**

- Éclater l'orchestration dans `apps/jobs` disperserait un seul pipeline (fetch → filtre →
  H3 → upsert) sur deux modules, pour un gain d'isolation faible.
- La logique pure reste testable séparément (`species.quality` n'a ni I/O ni DB).
- Les futurs jobs biodiversité (agrégation `species_features_by_zone`) auront un point
  d'entrée naturel.

**Choix associés**

- `staging.species_occurrences_raw` est une table de staging brute, hors liste des tables
  métier : elle alimente `species_features_by_zone` et n'est pas exposée par l'API. PK composite
  `(gbif_occurrence_id, aoi_id)` : un même enregistrement GBIF peut tomber dans deux AOI qui se
  chevauchent.
- Un seul download GBIF couvre toute la fenêtre glissante `[N-9, N]`. À chaque run, les lignes
  de l'AOI dans la fenêtre sont supprimées puis réinsérées dans la même transaction
  (all-or-nothing) : les corrections GBIF sont prises en compte. Les lignes antérieures à la
  fenêtre ne sont **pas** purgées, l'historique est conservé.
- `eventDate` au format intervalle ISO 8601 (`start/end`) : la date de début est retenue.

**Limites assumées**

- `download_key` n'est pas persistée : un retry après échec recrée un download GBIF (plusieurs
  dizaines de minutes pour un gros AOI).
- Écriture de plusieurs millions de lignes (≈ 4 M pour l'IDF) dans une seule transaction :
  risque de volume de WAL et de durée de transaction.

**Écart avec le modèle de l'ADR-004**

L'ADR-004 pose comme modèle « un package de calcul pur par source, son job dans
`apps/jobs/<source>/` ». `species` s'en écarte : l'orchestration (`job_run`, téléchargement,
écriture en DB) vit dans le package, pas dans `apps/jobs`. Les deux placements sont viables.
L'alternative alignée sur l'ADR-004 : ne garder dans `packages/species` que le calcul pur
(`quality_filter`, `rolling_window`, normalisation CSV) et déplacer l'orchestration dans
`apps/jobs/species/`. **À trancher en équipe avant merge** (modifie une règle forte du
`CLAUDE.md`).

**Remise en cause**

À revoir si les retries deviennent fréquents (persister la clé dans `job_runs` et la réutiliser
si le download est déjà `SUCCEEDED`), ou si la transaction unique pose problème en prod
(découper par année).

---

## ADR-007 — Référentiel IUCN : API v4 par pays plutôt qu'export complet sur S3

**Statut** : actif

**Contexte**

`update_iucn_taxonomy` (#34) alimente `staging.iucn_taxa` (statut de menace par espèce),
utilisé ensuite par `compute_species_features_by_zone`. Le ticket initial prévoyait
d'ingérer un fichier d'export versionné déposé sur S3
(`s3://.../raw/iucn/{source_version}/`).

**Décision**

Le job lit l'API IUCN Red List v4, route `/countries/FR?latest=true&scope_code=1`
(évaluations globales des espèces présentes en France, environ 5000 espèces, 51 pages,
environ 30 s). La réponse est gardée telle quelle en copie brute sur le disque du VPS
(`BIOWATCH_DATA_ROOT/<env>/raw/iucn/<version>/FR.json`). `source_version` est la version
de la Red List renvoyée par l'API (ex. `2026-1`).

**Pourquoi**

- L'API v4 n'expose aucune route d'export complet. L'export complet n'existe que via le
  site, manuellement, avec un compte utilisateur : impossible à automatiser proprement
  dans un job.
- Le périmètre MVP est la France : la route par pays ne ramène que les espèces utiles,
  sans filtrer 175 000 espèces mondiales.
- Stockage local sur le VPS par défaut (CLAUDE.md) : S3 n'est justifié par aucun besoin
  documenté. La copie brute suffit à la reproductibilité (recalcul sans rappeler l'API).
- La version de la Red List lue sur l'API donne une `source_version` fiable et une clé
  d'idempotence qui relance le job à chaque nouvelle édition.

**Limites assumées**

- Dépendance à un jeton API (`IUCN_API_TOKEN`, compte gratuit).
- La route par pays ne fournit pas la tendance de population (`trend`).
- France uniquement : `staging.iucn_taxa` n'a pas de colonne pays.

**Remise en cause**

À réévaluer si BioWatch couvre d'autres pays (ajouter une colonne pays, ou repasser par
un export mondial), si le score a besoin de `trend`, ou si l'IUCN publie une route
d'export complet.

---

## ADR-008 — Déploiement des jobs : compte CI à commande forcée, timers générés depuis le registre

**Statut** : actif

**Contexte**

Les jobs doivent être déployés sur le VPS 1 par **une seule CI** et planifiés par des timers
systemd (#27), sans qu'un nouveau job demande de toucher au workflow ni au serveur. La CI
doit se connecter avec des droits limités et ne jamais voir les secrets de prod. #25 a créé
`deploy`, seul compte autorisé à écrire le code, et prouve à chaque passage qu'il n'a ni
shell, ni clé SSH, ni sudo.

**Décision**

1. **Un compte dédié à la CI, `biowatch-ci`**, distinct de `deploy`. Sa clé n'exécute qu'une
   commande forcée (`restrict,command=…biowatch-ci-deploy`) qui accepte trois verbes :
   `deploy <sha>`, `rollback [<sha>]`, `status`. Il a deux règles sudo, et seulement deux :
   `biowatch-release` en tant que `deploy`, et `biowatch-install-timers` en root sans argument.
2. **Le code arrive par `git archive` sur stdin** ; le VPS construit la release
   (`uv sync --frozen`) dans `/opt/biowatch/releases/<sha>` et bascule le lien `app` de façon
   atomique. Les 5 dernières releases restent disponibles pour un retour arrière immédiat.
3. **Le registre est la source des timers** : chaque `Job` déclare `schedule` (expression
   `OnCalendar`, ou `None`) et, s'il le faut, `memory_max` (plafond mémoire mesuré). La
   release active émet un manifeste `<job>\t<OnCalendar>\t<MemoryMax>`
   (`python -m jobs.systemd`) que `biowatch-install-timers` (root) revalide entièrement avant
   d'écrire les `biowatch-job@<job>.timer` et les surcharges de plafond mémoire.
4. **Une seule unité de service, `biowatch-job@.service`**, installée par un membre via
   `60-jobs-deploy.sh`, jamais par la CI. Elle fixe l'identité (`biowatch-jobs`), les secrets
   (`EnvironmentFile=` : `jobs.env` pour les réglages, puis `db-jobs.env` posé par #23 pour
   les identifiants du rôle `biowatch_jobs`), l'attente de `biowatch-postgres.service` et le
   bac à sable.
5. **`deploy` rejoint le groupe `biowatch`** : le setgid de `/opt/biowatch` (#25) est effacé
   par le noyau au premier `chmod` d'un propriétaire hors du groupe (tar, uv en font), et le
   code construit deviendrait illisible pour les jobs. Aucun droit gagné : seul
   `/opt/biowatch`, qui appartient déjà à `deploy`, utilise ce groupe.

**Pourquoi**

- Rendre `deploy` joignable par SSH aurait demandé un vrai shell, une clé et du sudo : trois
  exceptions aux garanties de #25, et un `40-service-users.sh` plein de cas particuliers.
  Un compte de plus coûte moins cher que des invariants affaiblis.
- Le manifeste ne transporte que des **données** (nom, fréquence), validées par root contre
  une liste blanche de caractères et `systemd-analyze`. Une release compromise peut au pire
  planifier un job existant à une autre heure ; elle ne peut pas créer de service, ni
  changer l'utilisateur d'exécution, ni lancer quoi que ce soit en root.
- Pousser l'archive plutôt que faire `git pull` sur le VPS : pas de jeton GitHub stocké sur le
  serveur, et le VPS déploie exactement le commit validé par la CI.
- Pas d'outil de déploiement (Ansible, Docker) : trois scripts bash relisibles suffisent pour
  un VPS et une poignée de jobs, sans dépendance à apprendre.

**Limites assumées**

- La clé de la CI n'a pas de passphrase : qui la vole peut redéployer **un commit de son
  choix**, donc exécuter du code en tant que `biowatch-jobs`. La protection est la commande
  forcée et l'environnement GitHub `production` (approbation possible), pas la clé elle-même.
- Le port SSH est ouvert au monde : les runners GitHub n'ont pas d'IP fixe.
- Un job planifié se lance sans argument : un job paramétré expose une variante `*_scheduled`.
- Modifier `biowatch-job@.service` (timeout, bac à sable) demande de rejouer `60-jobs-deploy.sh`
  à la main : c'est voulu, ce fichier fixe les privilèges des jobs.
- Tout code mergé sur `main` s'exécute sur le VPS. Le seul verrou humain avant la prod est
  l'approbation obligatoire de l'environnement GitHub `production` (la protection de branche
  n'est pas active sur le plan Free).
- Seules 5 releases sont gardées : 5 déploiements pendant un même run (6 h max) purgeraient
  sa release. Accepté tant que `main` ne reçoit qu'après la QA hebdomadaire.

**Remise en cause**

À revoir si les jobs quittent systemd (conteneurs, orchestrateur), si le nombre de VPS
dépasse un, ou si un job a besoin d'un timeout ou d'une identité propre : ajouter alors le
champ au `Job` et au manifeste, validé de la même façon (comme `memory_max`, ajouté pour
l'extraction Sentinel-2), plutôt qu'une unité par job écrite à la main.

---

## ADR-009 — `job_run` : verrou advisory PostgreSQL contre les exécutions simultanées d'une même clé (#102)

**Statut** : actif

**Contexte**

`job_run` reprenait tout run non-`success`, y compris un run `running` qui tourne réellement.
Deux exécutions simultanées de la même `idempotency_key` (timer systemd + lancement manuel,
deux backfills) se marchaient dessus : schéma `osm_tmp_*` supprimé en cours d'import, double
calcul Sentinel, `started_at` et erreurs de zone écrasés. Les runs viennent de machines
différentes (VPS, poste de backfill via tunnel SSH) : un verrou de fichier ne convient pas.

**Décision**

`job_run` prend un `pg_try_advisory_lock` par clé, sur une connexion dédiée en `AUTOCOMMIT`,
**avant** d'écrire quoi que ce soit, et le tient jusqu'à la fin du run. Un second run de la même
clé lève `JobAlreadyRunning` sans toucher à la ligne `job_runs` du premier. Le CLI traduit
l'exception à un seul endroit : WARNING `cli.already_running` + code de sortie **75**
(`EX_TEMPFAIL`), que les unités systemd déclarent en `SuccessExitStatus=75` (un chevauchement
n'est pas une unité en échec). La clé du verrou est un entier 64 bits tiré de
`sha256("biowatch:job_run:" + idempotency_key)`. Hors PostgreSQL (tests SQLite), le verrou est un
no-op.

**Pourquoi**

- Aucune migration de schéma, aucune transaction ouverte pendant le run, et PostgreSQL libère le
  verrou si le process meurt : un run `running` sans verrou est un run mort, repris comme avant.
- `SELECT … FOR UPDATE NOWAIT` sur la ligne `job_runs` écarté : la ligne n'existe pas au premier
  run, il faudrait une transaction ouverte pendant tout le run, et les écritures de statut (autre
  transaction) se bloqueraient sur leur propre verrou.
- Heartbeat / bail (`heartbeat_at` + thread) écarté : migration, thread et seuils à régler pour
  un besoin que le verrou couvre sans rien persister.
- Le défaut est commun à tous les jobs, donc corrigé dans `job_run` : tous les sites d'appel
  sont couverts (6 au moment de l'ADR : grille H3, GBIF, extraction Sentinel, import OSM,
  calcul des features OSM, IUCN, plus les orchestrateurs backfill et `osm_import_scheduled`),
  pas les 3 cités par le ticket. **Tout nouveau site d'appel de `job_run` doit laisser
  `JobAlreadyRunning` remonter jusqu'au CLI**, ou la traiter explicitement (comme un
  orchestrateur qui boucle sur plusieurs runs) : un `except Exception` autour d'un `job_run` la
  compterait comme un échec.

**Choix associés**

- `JobAlreadyRunning` est distincte de `JobAlreadySucceeded` : « fait » et « pas fait, quelqu'un
  s'en occupe » ne se traitent pas pareil. Les jobs la laissent remonter au CLI.
- Backfill Sentinel : un mois « en cours ailleurs » va dans `BackfillReport.running`, **hors**
  `to_retry` (le rejouer de force entrerait en collision avec le run qui le traite). Sortie 1 s'il
  reste des échecs / incomplets, 75 s'il ne reste que des mois `running`.
- `osm_import_scheduled` relance l'exception sans le log `region_failed` : une région en cours
  n'est pas un échec.
- Keepalives TCP sur l'engine de `get_engine()` (`KEEPALIVE_CONNECT_ARGS`).

**Limites assumées**

- **Exclusion « au mieux ».** Si la connexion du verrou tombe en plein run, PostgreSQL libère le
  verrou, le run continue et finit `success` ; un second run peut démarrer entre-temps. C'est
  seulement détecté à la libération (ERROR `job.lock_lost` / `job.lock_release_error`). Les
  keepalives couvrent NAT et pare-feu sur l'engine de `get_engine()` uniquement, **pas** un
  tunnel `ssh -L` dont le tronçon distant tombe (ajouter `-o ServerAliveInterval=30 -o
  ExitOnForwardFailure=yes`).
- Suppose une connexion directe à PostgreSQL : un pooler en mode transaction (PgBouncer) ne
  tiendrait pas un verrou de session.
- Un run bloqué qui garde son verrou fait sortir tous les déclenchements suivants en 75, et
  `SuccessExitStatus=75` garde l'unité verte : un job coincé devient invisible tant qu'aucune
  alerte ne surveille des `cli.already_running` répétés. `TimeoutStartSec=6h` finit par tuer le
  process, ce qui libère le verrou.
- `osm_import_scheduled` abandonne le mois si la région choisie est déjà en cours, au lieu
  d'essayer la suivante.

**Remise en cause**

À revoir si la perte du verrou en cours de run se produit en pratique (re-vérifier le verrou
avant le commit et marquer le run `partial` / `failed`), si un pooler en mode transaction est
introduit, ou si l'absence d'alerte sur les runs bloqués masque un mois manquant.

---

## ADR-010 — Calcul OSM : un run `partial` est final et supprime le schéma brut

**Statut** : actif (dérogation à la règle « `partial` → retry » de `CLAUDE.md`, à valider en
review de #107)

**Contexte**

Le calcul des features OSM (#38) lit un schéma `osm_tmp_*` importé par #35 (plusieurs Go
pour une région), écrit `osm_features_by_zone` puis doit supprimer le schéma (« cleanup
obligatoire »). La règle d'idempotence du projet dit qu'un run `partial` peut être relancé ;
relancer suppose de garder les données brutes.

**Décision**

1. Seules les erreurs **dues aux données d'une zone** sont des erreurs de zone : SQLSTATE
   `XX000` (erreurs GEOS de PostGIS : `TopologyException`, géométrie invalide — vérifié sur
   PostGIS 3.4) et classe `22` (`data_exception`). Elles vont dans `job_run_zone_errors` et
   le run finit `partial`.
2. Toute autre erreur (timeout `57014`, disque/mémoire `53xxx`, deadlock `40P01`, connexion
   perdue…) fait échouer le run (`failed`) : rollback, schéma **conservé**, retry au prochain
   timer.
3. Un run `partial` est **final** côté scheduler : ses lignes sont gardées et le schéma est
   supprimé, comme après un `success`.

**Pourquoi**

- Une erreur GEOS sur une zone est déterministe : même donnée, même requête, même échec.
  Relancer chaque nuit ne corrigerait rien et garderait indéfiniment des Go de données brutes.
- Le point 1 garantit qu'un incident d'infrastructure ne peut pas finir en `partial` : les
  données brutes ne sont jamais supprimées après une erreur transitoire.

**Limites assumées**

- Les zones en échec d'un `partial` restent sans ligne jusqu'au réimport suivant (nouveau
  `STYLE_VERSION`, ou bucket suivant). Elles sont listées dans `job_run_zone_errors`.
- `XX000` est le code générique `internal_error` de PostgreSQL : une erreur interne non
  géométrique serait aussi comptée comme erreur de zone. Elles sont rares, et une proportion
  anormale de zones en échec reste visible (statut `partial`, code de sortie != 0).

**Remise en cause**

Si les zones `partial` deviennent fréquentes, ou si le calcul doit pouvoir être rejoué sans
réimport (ex. itérations rapides sur `COMPUTE_VERSION`), conserver le schéma sur `partial`
avec un nombre de retries borné.

---

## ADR-011 — Aires protégées : archives INPN, une ligne par zone et par type, `valid_to` déduit d'une édition à l'autre

**Statut** : actif

**Contexte**

`update_protected_areas` (#37) alimente `protected_areas_by_zone` (Natura 2000, réserves
naturelles, ZNIEFF de type I) pour le sous-indice de protection. Le ticket était bloqué
depuis la cyberattaque de l'INPN (juillet 2025). Depuis la reconstruction du site, les
référentiels ne sont plus que des archives à nom fixe, écrasées à chaque mise à jour
(https://inpn.mnhn.fr/referentiels-donnees) : ni API, ni historique des éditions, ni date de
fin de protection. Les anciennes URL de téléchargement et le WMS ne répondent plus.

**Décision**

- **Source** : les trois archives `assets.patrinat.fr/files/donnees/{natura2000,ep,znieff}/…zip`
  (Licence Ouverte pour Natura 2000 et ZNIEFF). Les réserves sont lues dans la base des
  espaces protégés au format CNIG (`AbreviationENP` ∈ `rnn`, `rnr`, `rnc`).
- **`source_version`** = `inpn_<type>_<Last-Modified de l'archive>_v<PIPELINE_VERSION>`. Le
  job fait un `HEAD` par archive : inchangée, même clé, run sauté sans téléchargement.
- **Une ligne par zone et par type** : les sites du même type qui touchent la zone sont
  fusionnés ; `coverage_ratio` = part de la zone couverte (calcul en Lambert-93),
  `valid_from` = date du plus ancien de ces sites. Pas de ligne quand la couverture est nulle.
- **`valid_from`** : `DateCreaENP` (réserves) ; première désignation pour Natura 2000
  (`spa_date_init` pour une ZPS, `sac_date_init` → `date_first_con` → `date_prop` pour une
  SIC — jamais `spa_date` / `sac_date`, qui portent le dernier arrêté) ; `DATE_CREA` pour les
  ZNIEFF, `1982-01-01` à défaut.
- **`valid_to`** : une zone couverte dans l'édition précédente et absente de la nouvelle est
  fermée à la date de la nouvelle édition. Chaque `source_version` porte un **état complet**
  (lignes ouvertes + lignes fermées reportées) : le lecteur ne lit que la plus récente **par
  (type, AOI)**, puis filtre sur `valid_from` / `valid_to` à la date du bucket. La table n'a
  pas de colonne AOI : la `source_version` est commune à toutes les AOI d'un même type, et
  deux AOI mises à jour à des dates différentes n'ont pas la même « plus récente ». Il faut
  donc la chercher parmi les zones de l'AOI (jointure sur `zones_hex`), sans quoi une AOI
  pas encore à jour paraîtrait non protégée. « Plus récente » = date de l'archive dans la
  `source_version`, pas `computed_at` (un recalcul tardif d'une ancienne édition ne la rend
  pas plus récente).
  Deux exceptions à la fermeture : une **zone en erreur** dans le run (`partial`) garde sa
  ligne ouverte précédente telle quelle (sa couverture est inconnue, pas nulle) ; avec la
  **même archive** (seule la version de calcul a changé), rien n'est fermé et une ligne
  ouverte qui disparaît est abandonnée : elle venait de l'ancien calcul, pas d'un
  déclassement. Autre cas qui perd de l'historique : si une zone reste couverte mais que son
  plus ancien site disparaît, `valid_from` devient plus récent (la date la plus ancienne vaut
  pour toute la couverture fusionnée) ; l'ancienne date de début n'est ni reportée ni fermée.
- **Garde-fou** : si une nouvelle édition ferait fermer plus de 20 % des zones ouvertes d'un
  type (à partir de 10 fermetures), le run échoue sans rien écrire (`--max_closed_share 1`
  pour forcer une baisse réelle).
- **Pas de `bucket_id`** : une protection est un intervalle, pas une mesure par période.
- **Un `job_run` par type et par AOI**, scope `<aoi>:<type>` : une source en échec ne bloque
  pas les deux autres. Timer mensuel, le 12 à 03:00 (`update_protected_areas_monthly`).
- **Code** : lecture dans `clients.inpn` (pyogrio, ajouté pour lire shapefile et GeoPackage
  sans geopandas), calcul pur dans `packages/protected_areas` (même règle que `sentinel`),
  orchestration dans `apps/jobs/pipelines/protected_areas.py`.

**Pourquoi**

- L'INPN est l'organisme de référence pour ces trois périmètres ; les archives sont gratuites,
  stables en format et lisibles sans compte.
- `Last-Modified` est le seul repère d'édition commun aux trois archives (l'édition affichée
  sur la page, 12/2024, 10/2026, 06/2025, n'est lisible ni de la même façon ni de façon fiable
  dans les fichiers).
- Une ligne par site et par zone multiplierait les lignes sans servir le score, qui a besoin
  de savoir si une zone est protégée, à quel point et depuis quand.
- Sans historique publié, constater la disparition d'une zone entre deux éditions est la
  seule façon d'obtenir une date de fin. Un passage mensuel garde cette date proche de la
  publication réelle, pour le coût d'un `HEAD` les mois sans nouveauté.

**Limites assumées**

- **Les fins ne sont connues qu'à partir du premier import.** Une zone déclassée avant reste
  invisible. Seul Natura 2000 aurait un historique rattrapable (versions annuelles de l'Agence
  européenne pour l'environnement, fin 2009 → fin 2024) : non fait, les déclassements sont rares.
- `valid_to` peut être en retard de l'écart entre deux éditions.
- La date la plus ancienne vaut pour toute la couverture fusionnée : une zone touchée par un
  site de 1990 et un de 2020 est déclarée couverte à 100 % de sa part depuis 1990. L'écart ne
  joue que pour les sites créés après 2016 (216 désignations Natura 2000 sur 1 750).
- `DATE_CREA` (ZNIEFF) est une date d'enregistrement en base, pas une date scientifique :
  43 % des zones de type I valent `1982-01-01`.
- Hors périmètre : ZNIEFF de type II et marines, parcs nationaux, PNR, réserves biologiques,
  périmètres de protection. Les parcs et PNR sont dans le même fichier que les réserves.

**Remise en cause**

À revoir si l'INPN republie une API ou un historique des éditions, si le score a besoin d'un
autre type de protection (étendre `PROTECTED_AREA_TYPES` et le filtre du lecteur), ou si les
dates fusionnées faussent le sous-indice (passer alors à une ligne par période de couverture).

---

## ADR-012 — Sous-indices : normalisation par lot, valeurs manquantes, référence N−1 (#41)

**Statut** : actif

**Contexte**

La tâche Notion « 1. Calcul des sous-indices » fixe les indicateurs, les poids et la
normalisation min-max, mais pas la gestion des valeurs manquantes (case de la DoR non
cochée), la population du min/max, ni la période de référence de la perte de NDVI et de la
dynamique (`w1`, `w2` non chiffrés). Il faut les trancher avant de figer les fonctions de
`packages/scoring`.

**Décision**

1. **Min/max calculés sur le lot** de zones scorées ensemble (une AOI × un bucket), passé en
   argument. Si toutes les zones ont la même valeur (`max == min`), chacune vaut 0. Exception :
   l'état de végétation, inversé (`1 − ndvi_norm`), vaut `None` sur un lot homogène (étendue
   du NDVI inférieure à `MIN_DELTA`), sinon une forêt saine homogène sortirait en dégradation
   maximale à cause d'un écart de bruit. Les bornes utilisées sont renvoyées
   avec les scores (`SubIndicesBatch.bounds`).
2. **Valeur manquante ≠ 0.** Un indicateur `None` (ou NaN) est retiré et les poids restants
   sont renormalisés. Si tous les indicateurs d'un sous-indice manquent, le sous-indice vaut
   `None`. Les lignes satellites `is_valid_data = false` sont traitées comme manquantes (pas
   de seuil `cloud_score` supplémentaire : `is_valid_data` en est déjà le garde-fou).
3. **Référence temporelle = même période un an plus tôt** (`core.previous_year_bucket_id`),
   pour neutraliser le cycle saisonnier du NDVI. Pour la perte de NDVI, NDVI actuel et de
   référence partagent les mêmes bornes, sinon leur différence n'a pas de sens. Dynamique :
   `w1 = w2 = 0.5`. Garde-fous contre le bruit et les petits lots :
   - une variation inférieure à `MIN_DELTA = 0.05` (NDVI ou NDBI) est du bruit et compte 0,
     sinon une baisse de 0,01 dans un lot stable prendrait le rang maximum. Cela vaut pour la
     dynamique comme pour la perte de NDVI de la végétation ;
   - si moins de `MIN_BATCH_SIZE = 10` zones ont une variation calculable, la variation vaut
     `None` pour tout le lot : une zone seule vaudrait toujours 0, même après une forte chute.
4. **Tous les sous-indices dans [0, 1]**, biodiversité comprise (Notion disait 0-100), pour
   que les pondérations du score global restent homogènes.
5. **Biodiversité et protection restent séparées** : `score_biodiversity` ne mélange pas la
   protection. La combinaison `0.7 × espèces + 0.3 × protection` relève du score global
   (tâche 2), qui doit accepter `score_protection = None` (renormalisation, point 2).
6. Le score brut espèces `1·NT + 2·VU + 3·EN + 4·CR` est recalculé depuis les comptes, dans
   `scoring` : la formule vit à un seul endroit. Un compte manquant rend le score brut `None`.

**Pourquoi**

- Le lot est la seule population connue au moment du calcul, sans référentiel figé à
  maintenir ; les bornes renvoyées rendent chaque score explicable et reproductible.
- Remplacer un manque par 0 ferait passer une zone sans données pour une zone sans pression.

**Limites assumées**

- Un score est relatif au lot : comparer deux AOI ou deux buckets compare des rangs, pas des
  valeurs absolues. La contextualisation par type de territoire (`CLAUDE.md`) n'est pas
  traitée ici.
- Une valeur extrême du lot écrase les autres zones vers 0 (sensibilité du min-max aux
  extrêmes).
- Dynamique : si toutes les zones du lot se dégradent de la même façon, le lot est constant et
  chacune vaut 0. Le score classe les zones entre elles, il ne mesure pas une dégradation
  absolue. Une seule zone avec une variation juste au-dessus de `MIN_DELTA` (0,06, les
  autres à 0) prend le rang maximum : au-dessus du seuil, la variation est un signal, pas du
  bruit. `MIN_DELTA` et `MIN_BATCH_SIZE` sont des valeurs initiales, à recaler avec la
  validation des méthodes (tâche 4).
- `MIN_DELTA` ne s'applique qu'aux variations (dynamique, perte de NDVI) et à
  l'homogénéité de l'état de végétation. Les niveaux (NDBI de la pression humaine,
  biodiversité, OSM) passent par le min-max simple : un lot quasi constant (écart de 0,01)
  s'étale quand même sur [0, 1].
- `species_features_by_zone.vulnerability_weighted_score` (#39) fait doublon avec le point 6 :
  à aligner avec #39.

**Remise en cause**

Si les scores doivent être comparables entre AOI ou dans le temps (bornes fixes ou
percentiles de référence), ou si la validation des méthodes (tâche 4) montre que les
extrêmes faussent le classement (passer à une normalisation par percentiles).

---

## ADR-013 — Indice global : trois méthodes pures, méthode 1 retenue pour le MVP (#43)

**Statut** : actif

**Contexte**

La tâche demande plusieurs méthodes de combinaison des sous-indices, comparables (#45) et
appelables par le job de scoring (#46). La « Tendance » de la méthode 3 et la méthode retenue
ne sont pas définies.

**Décision**

1. Trois fonctions pures dans `packages/scoring/global_score.py`, même signature
   `SubIndices -> float | None`, registre `METHODS` (clé = `score_method`).
2. Méthode 1 `0.4/0.3/0.3`, méthode 2 `0.5/0.3/0.2` (pression / végétation / sensibilité),
   méthode 3 `0.7 × m1 + 0.3 × score_dynamic` : la tendance est le sous-indice dynamique.
3. Sensibilité = `0.7 biodiversité + 0.3 protection` (ADR-012), protection absente ignorée.
4. Valeur manquante : poids renormalisés (`weighted_mean`), `None` si rien d'exploitable.
5. **MVP = méthode 1** (la plus simple, énoncée en premier par la tâche), provisoire.

**Limites assumées**

- Poids non calibrés.
- Protection traitée comme augmentant la sensibilité : sens à confirmer avec l'équipe.

**Remise en cause**

Si la validation (#45) désigne une autre méthode : changer `MVP_METHOD`.

---

## ADR-014 — Features espèces : comptes seuls, `source_version` = fetch GBIF + Red List + calcul (#39)

**Statut** : actif

**Contexte**

`compute_species_features_by_zone` (#39) joint `staging.species_occurrences_raw` (GBIF) et
`staging.iucn_taxa` (Red List) pour remplir `species_features_by_zone`. Trois points n'étaient
pas fixés par le ticket : qui calcule le score pondéré par statut de menace, ce que contient
`source_version`, et comment joindre deux sources qui n'écrivent pas les noms pareil.

**Décision**

1. **Le job n'écrit que les comptes** (`species_total_count`, `species_cr/en/vu/nt_count`).
   `vulnerability_weighted_score` reste `NULL` : la pondération des statuts vit dans
   `packages/scoring` uniquement (`scoring.species_vulnerability`, ADR-012).
2. **`source_version` = `gbif-<date du fetch>_iucn-<version Red List>_compute-v<N>`**, ex.
   `gbif-2026-12-03_iucn-2026-1_compute-v1`. La date du fetch GBIF est le `max(ingested_at)`
   des lignes de staging de l'AOI (UTC). La version de la Red List est la plus récente de
   `staging.iucn_taxa`, sauf `--iucn_version`.
3. **Jointure sur le binôme en minuscules** (`species.names.normalize_scientific_name`) :
   `Bombus (Bombus) terrestris (Linnaeus, 1758)` et `Bombus terrestris` donnent
   `bombus terrestris`. Une sous-espèce compte pour son espèce ; un nom au-dessus de l'espèce
   (genre, famille, `Parus sp.`) n'est pas compté.
4. **Un run par (AOI, année)**, une ligne seulement pour les zones ayant au moins une espèce
   identifiée dans l'année. Pas de statut `partial` : l'année est agrégée en mémoire et écrite
   dans une seule transaction, aucune étape ne peut échouer pour une zone seulement.
5. **Règle de lecture : une seule `source_version` par (AOI, année).** Le lecteur (job de
   scoring, API) cherche d'abord, parmi les lignes des zones de l'AOI pour l'année, la
   `source_version` dont le `computed_at` est le plus récent, puis lit **toutes** les lignes
   de cette version et aucune autre. Il ne prend jamais « la version la plus récente par
   zone ». La table n'a pas de colonne AOI : l'AOI se retrouve par jointure sur `zones_hex`.

   ```sql
   WITH latest AS (
       SELECT s.source_version
       FROM species_features_by_zone s
       JOIN zones_hex z ON z.zone_id = s.zone_id
       WHERE z.aoi_id = :aoi AND s.period_year = :year
       ORDER BY s.computed_at DESC
       LIMIT 1
   )
   SELECT s.*
   FROM species_features_by_zone s
   JOIN zones_hex z ON z.zone_id = s.zone_id
   WHERE z.aoi_id = :aoi AND s.period_year = :year
     AND s.source_version = (SELECT source_version FROM latest);
   ```

**Pourquoi**

- Point 1 : deux formules existaient déjà (Notion `5·CR + 4·EN + 3·VU + 2·NT + 1·LC`, scoring
  `4·CR + 3·EN + 2·VU + 1·NT`). Stockée en base, la valeur aurait pu diverger de celle du
  score sans que personne ne le voie. La pondération est un choix de méthode de score : elle
  doit pouvoir changer sans relancer l'agrégation.
- Point 2 : le staging GBIF est réécrit à chaque fetch annuel (fenêtre de 10 ans, ADR-006).
  Sans le fetch dans la version, une année déjà en `success` serait sautée après un refetch
  si la Red List n'a pas changé : données périmées, sans alerte. La date est lue sur les
  données elles-mêmes plutôt que dans `job_runs` : pas de contrat à maintenir avec le job
  GBIF, et un rechargement manuel du staging est vu aussi.
- Point 3 : GBIF stocke `scientificName` avec l'auteur, l'IUCN sans. L'épithète est reconnue à
  sa casse (toujours en minuscules, un nom d'auteur commence par une majuscule), ce qui évite
  de compter `Parus Linnaeus, 1758` (un genre) comme une espèce.
- Point 4 : pas de ligne signifie « non observé », ce qui n'est pas « zéro espèce ». Écrire
  des zéros pour les autres zones de la grille les ferait passer pour pauvres en biodiversité.
- Point 5 : une zone qui n'a plus d'espèce dans le nouveau fetch n'a pas de ligne dans la
  nouvelle version (point 4), mais garde celle de l'ancienne. Prendre la plus récente par zone
  mélangerait donc deux fetchs et afficherait des espèces que GBIF ne rapporte plus (même
  piège que l'ADR-011). `computed_at` plutôt que l'ordre alphabétique de `source_version` :
  `compute-v10` se classe avant `compute-v9`. Toutes les lignes d'un run portent le même
  `computed_at` et une année est écrite en une transaction : la version retenue est complète.

**Limites assumées**

- La jointure par nom ignore la synonymie : une espèce nommée différemment par GBIF et par
  l'IUCN n'est pas rapprochée. Le `match_rate` et un échantillon des espèces non rapprochées
  sont journalisés à chaque run (`species_features.done`). Une espèce absente de la Red List
  (non évaluée) compte dans le total, dans aucun statut.
- Deux fetchs GBIF réussis le même jour UTC pour une même AOI donneraient la même version :
  impossible en pratique (la clé du job GBIF contient l'année).
- Les comptes dépendent de l'effort d'observation : une zone très prospectée a plus d'espèces.
  À traiter dans le scoring (normalisation), pas ici.
- Chaque fetch GBIF ou nouvelle Red List ajoute un jeu de lignes complet (les anciennes sont
  gardées) : sans la règle de lecture du point 5, les versions se mélangent.
- « Le plus récent » est le dernier calcul, pas forcément les données les plus récentes :
  recalculer une année avec `--iucn_version` sur une Red List plus ancienne fait de ce
  recalcul la version lue. Pour revenir à la précédente, supprimer les lignes de la version
  recalculée (relancer la commande ne suffit pas, l'autre version est déjà en `success`).
- Une année sortie de la fenêtre GBIF de 10 ans n'est plus recalculée : sa dernière version
  reste celle qui est lue.

**Remise en cause**

Si le `match_rate` est trop bas pour que les comptes soient utiles, joindre sur la clé de
taxon (`gbif_taxon_key` ↔ identifiant IUCN, via une table de correspondance) plutôt que sur
le nom. Si personne ne lit `vulnerability_weighted_score`, supprimer la colonne.

---

## ADR-015 — Job de scoring : score annuel, années complètes seulement, recalcul quand une source change (#46)

**Statut** : actif

**Contexte**

Le job qui remplit `stress_score_by_zone` doit choisir quelles lignes de features lire pour une
période, quoi faire quand une source manque, et quand se relancer. Le ticket prévoyait un
recalcul tous les deux mois avec la dernière version disponible de chaque source.

**Décision**

1. **Score annuel**, `bucket_id = "YYYY"`. OSM et espèces : année `YYYY`. Satellite : mai de
   l'année (`YYYY-05`), référence = mai de l'année précédente (ADR-004, update 2026-12-30).
2. **Années complètes seulement** : OSM, satellite, référence satellite et espèces. Sinon
   l'année n'est pas calculée, et elle est signalée. OSM et le satellite doivent couvrir au
   moins 95 % des zones de l'AOI (`MIN_COVERAGE`). Sans `--year`, n'avoir aucune année complète
   donne un WARNING, pas un échec : le run planifié attend ses données. Avec `--year`, une
   année incomplète est refusée. Une zone sans donnée dans une année
   complète garde la règle d'ADR-012 (sous-indice `NULL`, poids renormalisés).
3. **Une seule `source_version` par source et par période** : celle au `computed_at` le plus
   récent parmi les zones de l'AOI (règle d'ADR-014, étendue à OSM et au satellite). La
   référence satellite doit avoir la même version que le mois courant.
4. **Clé d'idempotence = données lues + versions de calcul** : version et dernier `computed_at`
   de chaque source, méthode, `SUB_INDICES_VERSION`, `GLOBAL_SCORE_VERSION`, `COMPUTE_VERSION`,
   version de l'AOI. Rien n'a changé : l'année est sautée.
5. **Planification le 20 de chaque mois**, au lieu de tous les deux mois.
6. **Un run par année, sans erreur par zone** : le calcul est relatif au lot (ADR-012), une
   zone ne se reprend pas seule. `job_run_zone_errors` n'est donc pas utilisé ici.
7. Méthode écrite par défaut : `MVP_METHOD` (ADR-013). `--method` en ajoute une autre à côté.

**Pourquoi**

- Point 2 : si les espèces manquent pour toute une année, la biodiversité disparaît du score et
  les poids se reportent sur les autres sous-indices. L'année ne serait plus comparable aux
  autres, sans que rien ne le montre.
- Point 2, seuil : un mois satellite dont une tuile est illisible est enregistré sans les zones
  de cette tuile. Pas 100 %, car quelques zones OSM peuvent échouer définitivement (ADR-010).
  Pas de seuil pour les espèces : une zone sans observation n'a pas de ligne, et leur run écrit
  tout ou rien.
- Point 4 : un mois satellite incomplet puis relancé garde la même `source_version`. Sans
  `computed_at` dans la clé, le score resterait celui des données incomplètes.
- Point 5 : les sources arrivent à des dates différentes (OSM en janvier, satellite en juin,
  espèces en décembre). Un passage mensuel qui saute ce qui n'a pas changé évite de caler le
  timer sur chacune.

**Limites assumées**

- Le score d'une année n'existe qu'une fois ses espèces calculées, donc en décembre au plus tôt.
- `compute_species_features_by_zone` se lance à la main : tant qu'il n'a pas de timer, l'année
  suivante ne devient pas complète toute seule.
- Un nouveau fetch GBIF ou une nouvelle Red List recalcule les années passées : un ancien score
  peut changer. Il est mis à jour en place, sans historique.
- Les scores restent relatifs au lot (ADR-012) : comparer deux années compare des rangs.
- `score_protection` reste `NULL` (V1).
- Entre 95 et 100 % de couverture, l'année est calculée ; les zones manquantes sont
  notées sans cette source (règle d'ADR-012). Relancer le mois satellite la fait recalculer.

**Remise en cause**

Si les alertes (#88) demandent une évolution en cours d'année : il faudrait un score mensuel,
donc revenir à l'extraction satellite mensuelle.
