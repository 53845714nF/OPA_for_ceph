# T3 – Replikationslatenz: Protokoll

Skript: `t3_replication_latency.py` (evalkit). Grafiken und Tabellen: `t3_plot.py`.
Python aus der venv mit installiertem evalkit (z. B. `../t1/.venv`); für `t3_plot.py`
zusätzlich matplotlib (`python -m pip install -e '..[plot]'`).

Die Ergebnisse vom 26.11.2026 (siehe `Auswertung.md`) stammen noch vom früheren Skript
`t3_replikationslatenz.py` mit `netem.sh` und `t3_aufraeumen_ceph.sh` (Git-Commit `9da18c0`).
Das neue Skript misst gleich (gleiche Messgrößen, gleiches CSV-Format, gleiche Reihenfolge je
Seed), ersetzt aber die Handarbeit:

| früher von Hand | jetzt im Skript |
|---|---|
| `./t3_aufraeumen_ceph.sh --yes` | evalkit räumt vor dem Durchlauf alle `t3_*` auf (inkl. Multipart, GC) |
| auf „caught up“ warten | evalkit wartet vor dem Durchlauf und vor jeder Messung |
| `./netem.sh apply <profil> ens18 <peer>` auf beiden Hosts | `--profile` setzt das Profil auf beiden Hosts (`testbed.network.profile`), am Ende wird es entfernt |
| `./netem.sh show` (RTT prüfen) | qdisc und RTT (ping) werden geprüft und in der JSON abgelegt (`netem`) |

Die Profile stehen in `../testbed.toml` unter `[netem_profiles]`: `lan` (keine Störung),
`wan_100ms`, `schlecht`. Die Namen landen in der Spalte `netzprofil` wie bisher.

## Messungen

```
cd t3
../t1/.venv/bin/python t3_replication_latency.py --profile lan       --sizes 1=30,10=30,100=10,1024=5 --seed 42
../t1/.venv/bin/python t3_replication_latency.py --profile wan_100ms --sizes 1=30,10=30,100=10,1024=5 --seed 42
../t1/.venv/bin/python t3_replication_latency.py --profile schlecht  --sizes 1=30,10=4 --seed 42 \
    --timeout 7200 --sync-idle-timeout 7200
```

Zum Profil „schlecht“: 100 MB und 1 GB sind darunter nicht in vertretbarer Zeit replizierbar
(10 MB brauchen bereits bis zu ca. 30 min). Mit n = 4 bei 10 MB Median sowie Min und Max angeben,
keinen p95.

Probelauf (wenige Messungen, eigener Ordner):
```
../t1/.venv/bin/python t3_replication_latency.py --profile schlecht --sizes 1=3,10=2 --negative-runs 0 \
    --output-directory results/_probe --log-directory results/_probe/logs
```

## Auswertung

```
../t1/.venv/bin/python t3_plot.py                     # neueste CSV je Profil aus results/
../t1/.venv/bin/python t3_replication_latency.py --summarize results/T3_lan_*.csv
```

## Notfall: netem von Hand entfernen

Falls ein Durchlauf hart abgebrochen wurde (z. B. `kill -9`):
```
ssh root@ceph1 "tc qdisc del dev ens18 root"; ssh root@ceph2 "tc qdisc del dev ens18 root"
```

## Laufnotizen

| Datum/Zeit | Profil | Datei | Bemerkung |
|---|---|---|---|
| 26.11.2026 | lan, wan_100ms, schlecht | `results/T3_*_20261126-*.csv` | früheres Skript, Ergebnisse in `Auswertung.md` |
