# T4 – Intermittierende Verbindung: Protokoll

Skript: `t4_intermittent.py` (evalkit). Python aus der venv mit installiertem evalkit (z. B. `../t1/.venv`).

## Aufbau

| Punkt | Umsetzung |
|---|---|
| Flapping | wiederholte Partition A ↔ B per `iptables` (`testbed.network.partition`), Phasen `--on-seconds` / `--off-seconds`, je ±`--jitter` gestreut (reproduzierbar über `--seed`) |
| Schlechte Leitung | `--profile` aus `../testbed.toml`, `[netem_profiles]`; für T4 `krise` = `delay 500ms loss 10% rate 512kbit` (je Richtung, nur Verkehr zur Gegenzone) |
| Last | dauerhaft `--rate` Uploads/s über den DS nach Zone A, Größen `--sizes` der Reihe nach (Standard 0,1 / 0,1 / 0,1 / 1 / 10 MB); jede 10. in `metadata_manifests` (nicht repliziert) |
| Ende | Last stoppen, keine Trennungen mehr – das Netzprofil bleibt aktiv (die Leitung ist weiter schlecht, nur stabil); Rückstand messen, Abgleich abwarten |
| Aufräumen | Partition und netem werden in jedem Fall entfernt (Context Manager), auch nach einem Absturz |

Messrechner und Decision Service erreichen beide Zonen die ganze Zeit; gestört wird nur die
Replikationsstrecke A ↔ B.

## Messgrößen

| Messgröße | Bedeutung |
|---|---|
| `zyklen`, `zyklen_wirksam`, `unterbrechung_gesamt` | Anzahl getrennter Phasen, davon per TCP-Probe nachgewiesen, Summe der Trennzeit |
| `uploads_bestaetigt`, `daten_mb` | bestätigte Uploads der replizierten Klasse und ihre Datenmenge |
| `fehlerrate_upload`, `upload_dauer_median/_p95` | Schreiben über den DS (sollte von der Störung A ↔ B unberührt sein) |
| `rueckstand_bei_ende_objekte/_mb` | bestätigt, aber bei Beginn der stabilen Phase noch nicht in Zone B |
| `phasen_verbunden` | verbundene Phasen (bei `--off-seconds 0`: Messabschnitte à ca. `--on-seconds`) |
| `rueckstand_max_objekte/_mb` | größter Rückstand in B am Ende einer verbundenen Phase |
| `sync_anlauf_median/_max` | Beginn der Phase → erstes bei Beginn fehlendes Objekt in B (Stichprobe 20, Abfrage alle `--phase-interval` s) |
| `phasen_abgebaut`, `abbau_dauer_median` | Phasen, in denen der Rückstand vom Beginn vor der nächsten Trennung vollständig in B ankam, und die Zeit dafür (nur bis 1 000 Objekte verfolgt) |
| `konvergenz_objekte`, `konvergenz_sync` | stabile Phase → alle Objekte in beiden Zonen bzw. Sync überall „caught up“ |
| `objekte_nicht_repliziert`, `objekte_verloren` | nach `--convergence-timeout` noch nicht in B bzw. in keiner Zone |
| `hash_fehler`, `hash_lesefehler` | falscher Inhalt bzw. auch nach Wiederholung nicht lesbar |
| `multipart_offen_a/_b` | begonnene, nie abgeschlossene Multipart-Uploads (`t4_*`) |
| `souveraenitaet_verstoesse` | Objekte der nicht replizierten Klasse außerhalb ihrer Zone |
| `sync_fehler_a/_b` | Einträge dieses Laufs in `radosgw-admin sync error list` |

Die Zyklen (Beginn, Ende, Dauer, Nachweis), die verbundenen Phasen (Rückstand zu Beginn/Ende,
Anlauf, Abbau) und das Netzprofil (RTT) stehen in der JSON unter `cycles`, `connected_phases` bzw.
`netem`. Aus `connected_phases` lässt sich der Verlauf des Rückstands über die Zeit zeichnen.

## Pilot (kurz)

```
cd t4
python -m venv .venv
source .venv/bin/activate.fish
python -m pip install -e ..
python t4_intermittent.py --duration-seconds 600 --on-seconds 60 --off-seconds 120 --runs 1
```

## Messungen

Reihenfolge: erst Kontrolle der neuen Phasenmessung, dann LAN, dann Kalibrierung „krise“, dann
„krise“ mit Flapping.

```
# 1. Kontrolllauf (10 min, LAN) – prüfen: connected_phases in der JSON plausibel?
../t1/.venv/bin/python t4_intermittent.py --profile lan --duration-seconds 600 --on-seconds 60 --off-seconds 120 --seed 42 --yes

# 2. Flapping im LAN (mehrere Stunden laut evaluation.md)
../t1/.venv/bin/python t4_intermittent.py --profile lan --duration-seconds 10800 --on-seconds 60 --off-seconds 120 --seed 42 --yes

# 3. Kalibrierung: Krisenleitung ohne Flapping, nur kleine Objekte (ca. 18 KB/s repliziert)
../t1/.venv/bin/python t4_intermittent.py --profile krise --duration-seconds 1800 --off-seconds 0 --rate 0.2 --sizes 0.1 --seed 42 --yes

# 4. Krisenleitung mit Flapping – --rate/--sizes nach Schritt 3 festlegen (siehe unten)
../t1/.venv/bin/python t4_intermittent.py --profile krise --duration-seconds 10800 --on-seconds 60 --off-seconds 120 --rate <R> --sizes <S> --seed 42 --yes
```

**Last bei „krise“:** Die Standardlast (0,5/s, Mittel 2,26 MB, ca. 1,1 MB/s) ist für die
Krisenleitung viel zu hoch. Nach T3 erreichte schon das mildere Profil „schlecht“ (2 % Verlust,
600 ms RTT, 2 Mbit/s) nur ca. 0,6 Mbit/s, 10-MB-Objekte brauchten bis zu 30 min. Unter „krise“
(10 % Verlust, ≥ 1 s RTT, 512 kbit/s) sind nur wenige KB/s zu erwarten. Daher:
- **Keine 10-MB-Objekte** bei „krise“ (Abrufe scheitern nach T3 4.4 vermutlich an Timeouts).
- **Schritt 3 misst die Kapazität:** Bleibt `backlog_end_objects` in `connected_phases` nahe 0,
  schafft die Leitung mindestens die Last (ca. 18 KB/s). Wächst er, gilt
  Kapazität ≈ Last − Anstieg des Rückstands pro Sekunde.
- **Schritt 4:** Mit Flapping ist die Leitung nur ca. ein Drittel der Zeit verbunden. Die Last sollte
  deshalb höchstens ca. ein Viertel der in Schritt 3 gemessenen Kapazität betragen, sonst wächst der
  Rückstand über 3 h stetig an und der Abgleich überschreitet `--convergence-timeout` (4 h).

## Notfall: Regeln von Hand entfernen

```
ssh root@ceph1 "tc qdisc del dev ens18 root; iptables -S | grep evalkit-partition"
ssh root@ceph2 "tc qdisc del dev ens18 root; iptables -S | grep evalkit-partition"
```
Verbliebene iptables-Regeln wie in `../t2/Protokoll.md` beschrieben entfernen.

## Laufnotizen

| Datum/Zeit | Szenario | Datei | Bemerkung |
|---|---|---|---|
| 28.11. 16:44 | Pilot LAN, 600 s, 60/120 s, ohne Seed | `T4_lan_60-120s_600s_20261128-164439` | ok, 0 Verlust; Rückstand nur am Ende gemessen (73 Obj.), Nachholen nach letzter Trennung langsam (ca. 90 Obj. in 83 s). Danach Messung je verbundener Phase ergänzt |
| 28.11. 20:33 | Kontrolle LAN, 600 s, 60/120 s, Seed 42 | `T4_lan_60-120s_600s_20261128-203323` | Phasenmessung ok. Anlauf 6–23 s, Rückstand nur in 1 von 3 Phasen vor der nächsten Trennung abgebaut, wächst aber nicht. `sync_fehler_b` = 2 (`Input/output error`, Objekte 29 und 91, beide über eine Trennung liegen geblieben, Eintrag 5 s nach Wiederverbinden); beide am Ende korrekt in B |
| 29.11. 00:23 | LAN, 3 h, 60/120 s, Seed 42 | `T4_lan_60-120s_10800s_20261129-002359` | gewertet. 61 Zyklen, 6,8 GB, 0 Verlust, Hashes ok; Rückstand wächst nicht (Ende 10 Obj.). Sync-Anlauf: 16× sofort (≈2 s), sonst gleichmäßig bis 53 s, 5× gar nicht in der Phase. `sync_fehler_b` = 2 (wie Kontrolle); Fehlerliste insgesamt um 1 geschrumpft |
| 29.11. 11:47 | Kalibrierung krise, stabil, 1800 s, 0,2/s à 0,1 MB | `T4_krise_stabil_1800s_20261129-114753` | netem nachgewiesen (RTT 1004/1007 ms). Rückstand konstant 3–7 Obj. → Kapazität ≥ ca. 18 KB/s (nur Untergrenze), Latenz je Objekt ca. 30 s. 0 Sync-Fehler. Für Schritt 4: `--rate 0.02 --sizes 0.1,0.1,0.1,1` (ca. 6 KB/s) |
| 29.11. 12:55 | krise, 3 h, 60/120 s, 0,02/s à 0,1/0,1/0,1/1 MB | `T4_krise_60-120s_10800s_20261129-125536` | 0,1-MB-Objekte alle repliziert; **37 von 44 1-MB-Objekten** auch nach 4 h stabiler Krisenleitung nicht in B (Timeout `konvergenz_*`), 192 Sync-Fehler (überwiegend `Resource temporarily unavailable`). Nach Entfernen von netem alle 37 in B (geprüft 21:01, Sync caught up). `zyklen_wirksam` 31/60: TCP-Probe (3 s) scheitert unter krise schon *vor* der Sperre, Regeln waren gesetzt |
