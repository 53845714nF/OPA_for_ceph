# T6 – Decision Service: Durchsatz und horizontale Skalierung: Protokoll

Skripte: `run_t6.sh` (Ablauf), `t6_load.js` (k6, Last über den DS), `t6_reference.py` (Referenz R
direkt am RGW), `t6_check.py` (Prüfung nach dem Lauf). Beschreibung des Tests: `evaluation.md`, T6.

## Was `run_t6.sh` pro Aufruf macht

1. Upload-Phasen: alle `t6_*`-Objekte in beiden Zonen löschen (`cleanup_ceph.sh`, inkl. GC)
2. Container-Statistik (`podman stats`) und bei ds2/ds3 die HAProxy-Statusseite im Sekundentakt mitschreiben
3. Last: k6 (`ds1`/`ds2`/`ds3`) bzw. `t6_reference.py` (`R`); bei `failover` nach `STOP_AT` s eine
   Instanz stoppen und nach `DOWN_FOR` s wieder starten
4. Upload-Phasen: `t6_check.py` – Replikation nach B, Anzahl gegen erfolgreiche Uploads, SHA-256
   (Stichprobe 20 je Zone, Hash steht im Schlüssel), Policy-Log genau ein Eintrag je Objekt (nicht bei R)
5. Upload-Phasen: wieder aufräumen

Ergebnisse in `results/T6_<variante>_<phase>_r<lauf>_<zeit>`:

| Datei | Inhalt |
|---|---|
| `.csv` | Messgrößen je Stufe (Latenz Median/p95/p99, Fehlerrate, verworfene Iterationen, Anfragen, Durchsatz) |
| `_check.csv` | Prüfung nach dem Lauf |
| `_summary.json` | k6-Zusammenfassung (bzw. Zähler bei R) |
| `_raw.csv.gz` | alle k6-Einzelwerte |
| `_docker_stats.csv`, `_haproxy.csv` | CPU/RAM der Container, Zustand der DS-Instanzen |
| `_events.csv`, `_cleanup.log` | Zeitpunkte (Start, Stopp der Instanz, Prüfung), Ausgabe des Aufräumens |

## Speicher

Je Zone 32 GiB, `raw_primary` wird nach B repliziert. Deshalb wird vor und nach jeder Phase aufgeräumt.

| Phase | Datenmenge je Lauf |
|---|---|
| small (5/10/20/40 pro s × 120 s × 1 MB) | ca. 9 GB |
| large (3 Stufen × `LARGE_UPLOADS`=16 × 100 MB) | ca. 4,8 GB |
| failover (5/s × 240 s × 1 MB) | ca. 1,2 GB |

`large` hat eine feste Anzahl Uploads je Stufe statt einer festen Dauer. Bei 120 s und 8 VUs wären
es bis zu ca. 12 GB je Stufe gewesen.

## Vorbereitung

1. **DS auf aktuellen Stand bringen** (Commit „Stateless DS“, mit Postgres). Der Container vom 28.11.
   ist älter, T1–T5 liefen mit diesem Stand.
   - DS×1: `podman-compose -f example_compose.yml up -d --build` (Container `ceph-decision-service`)
   - DS×2: `podman-compose -f example_compose_ha.yml up -d --build` (Container `ceph-decision-service-1/-2`,
     HAProxy auf `:8000`, Statusseite `:8404/stats`)
2. Prüfen: `curl -s localhost:8000/health/live`, Login funktioniert, `podman ps` zeigt `ceph-decision-postgresql`.

## Pilot (kurze Stufen)

```
STAGE_SECONDS=30 LARGE_UPLOADS=4 t6/run_t6.sh R small 0
STAGE_SECONDS=30 LARGE_UPLOADS=4 t6/run_t6.sh ds1 validate 0
STAGE_SECONDS=30 LARGE_UPLOADS=4 t6/run_t6.sh ds1 small 0
STAGE_SECONDS=30 LARGE_UPLOADS=4 t6/run_t6.sh ds1 large 0
```
Lauf `0` = Pilot. Danach `_check.csv` ansehen (Policy-Log-Abfrage ok?).

## Serie

Je Variante 3 Läufe. Reihenfolge R → DS×1 → (umstellen auf HA) → DS×2:
```
for run in 1 2 3; do t6/run_t6.sh R small $run; t6/run_t6.sh R large $run; done
for run in 1 2 3; do for phase in validate small large; do t6/run_t6.sh ds1 $phase $run; done; done
# DS×2 starten (example_compose_ha.yml)
for run in 1 2 3; do for phase in validate small large; do t6/run_t6.sh ds2 $phase $run; done; done
for run in 1 2 3; do t6/run_t6.sh ds2 failover $run; STOP_MODE=kill t6/run_t6.sh ds2 failover $run; done
```
Dauer je Lauf ca.: validate 9 min, small 9 min + Prüfung/Aufräumen, large 5–15 min, failover 4 min.

## Grenzen der Messung

- k6/Referenz und DS laufen auf demselben Rechner und teilen sich die CPU.
- Bandbreite zu den RGWs laut T1 ca. 60–115 MB/s; bei `large` begrenzt das bereits R.
- OPA und Postgres laufen je einmal (gemeinsame Abhängigkeiten aller DS-Instanzen).

## Laufnotizen

| Datum/Zeit | Variante/Phase | Datei | Bemerkung |
|---|---|---|---|
| 01.12. 00:08 | R small, Rauchtest (`STAGE_SECONDS=2`) | `results/_probe/T6_R_small_r0_20261201-000824` | Kette ok: 150/150, Replikation nach B 40 s, Hashes ok, aufgeräumt. Latenz direkt ca. 0,05 s |
| 01.12. 00:15 | – | – | DS neu gebaut (Commit „Stateless DS“) aus `compose.yml` (echte Zugangsdaten; nicht `example_compose.yml`): `ceph-decision-postgresql` neu, `ceph-decision-service` neu; Frontend dabei mit neu gestartet. Login dauert 3–30 s (LDAP-Timeouts am Authentik-Outpost) |
| 01.12. 00:22–11:58 | Pilot `r0` (`STAGE_SECONDS=30`, `LARGE_UPLOADS=4`) | `results/T6_*_r0_*` | Kette über DS ok: 2 251/2 251 Objekte, Policy-Log genau 1 Eintrag je Objekt, Hashes ok. Danach korrigiert: Start unter zsh (Wortaufteilung), `large` mind. 1 Upload je VU, Aufwärmphase 15 s (Kaltstart DS), Durchsatz bei Raten-Stufen über eingestellte Dauer (ein 27-s-Ausreißer halbierte ihn sonst), `latenz_max`, Durchsatz bei `validate`, Login 120 s × 3, Container-Statistik fortlaufend (`--no-stream` = Durchschnitt seit Start, CPU-Werte der ersten Pilotläufe unbrauchbar), `cleanup_ceph.sh` parallel (2 250 Objekte: 10 → 2,5 min). **Befund large:** DS×1 7,5–21 MB/s, R 58–92 MB/s (beide tagsüber) |
| 01.12. 13:01–16:12 | Serie R + DS×1, Läufe 1–3 (`STAGE_SECONDS=120`, `LARGE_UPLOADS=16`) | `results/T6_{R,ds1}_*_r{1,2,3}_*`, Log `results/logs/serie_R_ds1.log` | gewertet. 15/15 Schritte Exit 0, alle Prüfungen ok. Median: small 40/s R 39,5/s vs DS×1 32,2/s (935 verworfen); large R 58/93/74 MB/s vs DS×1 10/27/40 MB/s; validate DS×1 236–364 Anfr./s, **HTTP 500 bei 16/64 VUs (Median 4,7 %/11,2 %)**, DS-CPU p95 > 200 % |
| 01.12. 18:13 | Diagnose ds1 validate (`r9`, 30-s-Stufen) | `results/T6_ds1_validate_r9_*`, `results/_probe/ds_validate_diag.log` | Ursache der HTTP 500: `[Errno 99] Cannot assign requested address` bei Verbindung DS → OPA. `clients/opa.py` nutzt `requests.post()` ohne `Session` → neue TCP-Verbindung je Entscheidung, lokale Ports erschöpft (TIME_WAIT). DS-Befund, nicht Messfehler |

| 01.12. 18:15 | – | – | auf DS×2 umgestellt (`compose_ha.yml`, siehe unten); beide Instanzen in HAProxy `UP`, Login über HAProxy 2,8 s |
| 01.12. 18:19–20:24 | Serie DS×2, Läufe 1–3 (validate/small/large) | `results/T6_ds2_*_r{1,2,3}_*`, Log `results/logs/serie_ds2.log` | gewertet. 9/9 Exit 0, alle Prüfungen ok. Median: validate 373/660/262/718 Anfr./s (DS×1: 315/236/248/364), HTTP 500 nur noch bei 64 VUs (4,3 %); small 40/s 35,2/s, 411 verworfen (DS×1: 32,2/s, 935); large 10/23/33 MB/s (DS×1: 10/27/40) |
| 01.12. 20:24–21:07 | DS×2 failover, je 3 × `stop`/`kill` von `ceph-decision-service-1` nach 60 s, 60 s aus | `results/T6_ds2_failover_r*` | gewertet. Fehler: stop 0/1 201 (3×), kill 1/1 200, 0, 0. HAProxy entfernt die Instanz nach 5,0–8,1 s, nimmt sie 1,3–2,9 s nach dem Start wieder auf. **Artefakte:** stop/kill-Läufe hatten dieselbe Laufnummer → `policy_log_ohne_objekt` ≈ 1 220 in den kill-Läufen = Einträge des stop-Laufs (seitdem Ausfallart in der Laufkennung, z. B. `r1kill`); HAProxy-Mitschnitt in Lauf 2 stop leer (Schleife brach an `pipefail` ab, seitdem `|| true`) |

## Umstellung auf DS×2

`compose_ha.yml` im DS-Repo ist aus `compose.yml` erzeugt (gleiche Zugangsdaten, per `.gitignore` vom
Commit ausgeschlossen): `decision-service-1/-2` (gleiches Image), `decision-haproxy` (`:8000`, `:8404`),
Frontend hängt an HAProxy. Umstellen (nur DS-Container, Authentik/OPA/Postgres bleiben):
```
cd ~/Projekte/Studium/OPA_for_ceph
podman stop ceph-decision-service && podman rm ceph-decision-service
podman-compose -f compose_ha.yml up -d --no-deps decision-service-1 decision-service-2 decision-haproxy
podman-compose -f compose_ha.yml up -d --no-deps --force-recreate frontend
curl -s localhost:8000/health/live; curl -s 'localhost:8404/stats;csv' | grep '^decision_services'
```
Zurück zu DS×1: HA-Container stoppen/entfernen, `podman-compose -f compose.yml up -d --no-deps decision_service frontend`.
