# evalkit

Mini-Framework für die Tests T1–T6 (`evaluation.md`). Die Testskripte in `t*/` enthalten nur
noch ihr Szenario. Den Rahmen übernimmt evalkit: Aufräumen, Sync-Abgleich, Preflight,
Wiederholungen, Ergebnisdateien, Zusammenfassung.

## Einrichten

```
cd evaluation
python3 -m venv .venv && .venv/bin/python -m pip install -e .
cp .env.example .env        # DS_PASSWORD, S3_ACCESS_KEY, S3_SECRET_KEY
```

Die Topologie (Zonen, IPs, VMIDs, Proxmox, SSH-Präfixe) steht in `testbed.toml`, Geheimnisse
stehen nur in `.env` oder in der Umgebung.

## Module

| Modul | Inhalt |
|---|---|
| `config` | `Testbed.load()`: `testbed.zones`, Clients `testbed.decision_service`, `testbed.s3[zone]`, `testbed.proxmox`, `testbed.ceph[zone]` |
| `decision_service` | Upload, Lesen, Token-Erneuerung (thread-sicher) |
| `s3` | `object_exists`, `sha256_of_object`, `object_versions`, `open_multipart_uploads`, `remove_existing`, `create_bucket`, `rgw_reachable` |
| `ceph` | `sync_status`, `sync_errors`, `state`, `command`/`command_json` (beliebige ceph-, rados-, radosgw-admin-Befehle), `preflight`, `cleanup(testbed, prefix)` |
| `proxmox` | `status/start/stop/shutdown`, **`with proxmox.outage(zone, mode) as outage:`** |
| `network` | **`with testbed.network.partition("A", "B") as partition:`** (iptables), **`with testbed.network.profile("wan_100ms") as profile:`** (netem, Profile aus `testbed.toml`); beide räumen garantiert auf |
| `load` | `Journal`, `Uploader`, `LoadGenerator` + `LoadProfile` (offene Last, `size_cycle` für gemischte Größen; Wartezeit bei belegten Workern in `queue_delay`, beim Stopp verworfene Uploads in `not_sent`), `ReadProber` |
| `convergence` | `wait_for_convergence`, `expected_objects`, `record_hash_check` (`hash_fehler` = falscher Inhalt, `hash_lesefehler` = nicht lesbar, mit Wiederholung), `record_sync_errors` |
| `results` | `Measurement.add(...)`, CSV/Journal/JSON, `percentile`, `summarize` |
| `cli` | `main(TestDefinition(test_id, run, prefix=..., add_arguments=..., ...))` |
| `plot` | Grafiken/Tabellen für `t*/t*_plot.py` (braucht `.[plot]`): Stil und feste Farben (`SERIES_COLORS`, `ZONE_STYLES`), Einlesen (`result_files`, `metrics_by_run`, `read_journal`, `read_metadata`), Bausteine (`time_axis`, `log_seconds_axis`, `shade_interval`, `mark_event`, `strip_plot`, `median_line`, `legend_above`, `add_note`), `save` (PDF + PNG), `write_latex_table(LatexTable(...))` mit Dezimalkomma |

## Einen neuen Test schreiben

```python
#!/usr/bin/env python3
"""T2 – Netzwerkpartition (Beschreibung erscheint in --help)"""
from evalkit.cli import Context, TestDefinition, main

PREFIX = "t2_"   # alle Objektschlüssel beginnen damit; wird vor jedem Lauf gelöscht!

def add_arguments(argument_parser):
    argument_parser.add_argument("--duration-seconds", type=float, default=300)

def run(context: Context) -> None:
    testbed, arguments = context.testbed, context.arguments
    ...                                                      # Szenario
    context.measurement.add("konvergenzzeit", 42.0, "s")    # eine Zeile in der Ergebnis-CSV

if __name__ == "__main__":
    raise SystemExit(main(TestDefinition("T2", run, prefix=PREFIX, add_arguments=add_arguments)))
```

Ergebnis: `t2/results/T2_<zeitstempel>.csv` (Format aus `evaluation.md` §4), dazu `_journal.csv`
und `.json`. Auswertung: `./t2_partition.py --summarize results/T2_*.csv`.

## Grafiken

Je Test ein Skript `t*/t*_plot.py`; es liest die gewerteten Dateien aus `results/` und schreibt
PDF (für LaTeX), PNG (zur Ansicht) und `.tex`-Tabellen nach `results/plots/`:

```
python -m pip install -e '..[plot]'
../t1/.venv/bin/python t1_plot.py          # T1: RTO über Datenmenge, Zeitachse, 2 Tabellen
../t1/.venv/bin/python t2_plot.py          # T2: Zeitachse, Konvergenz, Konflikte, Tabelle
../t1/.venv/bin/python t3_plot.py          # T3: Latenz über Größe, Verteilung, 2 Tabellen
../t1/.venv/bin/python t4_plot.py          # T4: Rückstand, Sync-Anlauf, Tabelle
```

Welche Dateien bzw. Läufe nicht gewertet werden (Piloten, gestörte Läufe), steht oben im
jeweiligen Skript (`EXCLUDED_*`); mit expliziten Dateien als Argument lässt sich das übergehen.

## Regeln

- **Code auf Englisch, ohne Abkürzungen** („keine Abkürzung ist die beste Abkürzung“): keine
  Ein-Buchstaben-Namen, `testbed` statt `tb`, `return_code` statt `rc`. Erlaubt sind etablierte
  Akronyme und Einheiten (S3, RGW, SSH, VMID, HTTP, JSON, CSV, SHA-256, RPO/RTO, GC, MB, p95).
- **Sprache:** Module, Klassen, Funktionen, Variablen, Konfigurationsschlüssel auf Englisch;
  Kommentare, Docstrings, Hilfetexte und Logausgaben auf Deutsch. Ausnahme: die Spalten der
  Ergebnis-CSV und die Namen der Messgrößen (Datenformat aus evaluation.md).

- **Eingriffe als Context Manager**, die sich selbst rückgängig machen (`proxmox.outage`,
  `network.partition`, `network.profile`). So bleibt das Testbed auch nach einem Absturz benutzbar.
- **Ins Framework kommt nur, was mindestens zwei Tests brauchen.** Alles andere bleibt im Testskript.
- Zeiten immer mit `time.monotonic()` auf dem Messrechner messen; im Journal stehen sie relativ
  zum Laufbeginn (`journal.relative()`).
