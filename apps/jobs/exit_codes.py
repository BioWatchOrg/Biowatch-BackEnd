"""Codes de sortie du CLI `biowatch-jobs`, partagés entre `cli` et `definitions`."""

# Un autre run de la même clé tourne (`JobAlreadyRunning`) : EX_TEMPFAIL de sysexits.h.
# Distinct de 1 (échec) et de 0 (fait) : le travail n'est pas fait, quelqu'un d'autre s'en
# occupe. Les unités systemd le déclarent via `SuccessExitStatus=75` : un chevauchement
# de timers n'est pas une unité en échec.
EXIT_ALREADY_RUNNING = 75
