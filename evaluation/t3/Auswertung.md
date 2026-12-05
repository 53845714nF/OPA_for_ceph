# T3 – Replikationslatenz: Auswertung

Stand: 26.11.2026 · Messskript `t3_replikationslatenz.py` (Git-Commit `9da18c0`, inzwischen durch
`t3_replication_latency.py` auf Basis von evalkit ersetzt) · Grafiken und Tabelle: `t3_plot.py`

Hinweis: Diese Ergebnisse entstanden mit dem alten Decision Service (serialisierte Uploads,
siehe T1). Das betrifft die Uploaddauer, nicht die Replikationslatenz, die erst ab der
Bestätigung gemessen wird.

## 1. Kernaussagen

1. **Das Verlustfenster hat einen festen Sockel von ca. 15 s.** Selbst im LAN liegt ein bestätigtes
   Objekt im Median ca. 15 s nur in Zone A vor, unabhängig davon, ob es 1 MB oder 100 MB groß ist.
   Der Sockel stammt aus der asynchronen Arbeitsweise des RGW-Multisite-Sync und nicht aus dem Netz.
2. **WAN-Verzögerung (200 ms RTT) wirkt sich erst bei großen Objekten aus.** Bei 1 MB und 10 MB
   kostet sie ca. 1 s, bei 100 MB ca. 7 s und bei 1 GB ca. 59 s zusätzlich zum LAN-Wert.
3. **Paketverlust ist der kritische Faktor.** Unter dem Profil „schlecht“ (300 ms, 2 % Verlust,
   2 Mbit/s) braucht ein 10-MB-Objekt zwischen ca. 2,5 und 30 min. Die Latenz wächst stark
   überproportional zur Dateigröße, und 100 MB und mehr waren nicht in vertretbarer Zeit messbar.
4. **Die Policy-Steuerung der Replikation funktioniert.** In allen drei Profilen wurde keines der
   5 Objekte der nicht replizierten Klasse (Metadaten) nach 120 s in Zone B gefunden (15/15). Alle
   replizierten Objekte kamen mit korrektem SHA-256-Hash in Zone B an.
5. **Der Versuchsaufbau isoliert die Replikationsstrecke.** Die Uploaddauer ist in allen Profilen
   gleich, netem hat also nur den Verkehr zwischen den Zonen beeinflusst.

## 2. Versuchsaufbau

| Punkt | Umsetzung |
|---|---|
| Zonen | Zone A `192.168.178.166` (ceph1), Zone B `192.168.178.170` (ceph2), RGW-Multisite (`test-realm`) |
| Upload | über den Decision Service (`DS_USER=curator`) nach Zone A, Klasse `raw_primary` (repliziert) |
| Negativkontrolle | Klasse `metadata_manifests` (nicht repliziert), 5 × 1 MB je Profil, Wartezeit 120 s |
| Messung | Zone B wird alle 100 ms direkt am RGW abgefragt (`head-object`), danach Hash-Prüfung |
| Zeitbasis | alle Zeitstempel auf dem Messrechner (`time.monotonic()`), keine Uhrensynchronisation nötig |
| Reihenfolge | zufällig gemischt, **Seed 42** in allen Profilen (identische Reihenfolge) |
| Vor jedem Lauf | Warten, bis `radosgw-admin sync status` „caught up“ meldet |
| Vor jeder Serie | Testobjekte gelöscht (`t3_aufraeumen_ceph.sh`), GC abgearbeitet, Sync abgeglichen |
| Netzprofile | `netem.sh` auf beiden Zonen (`ens18`), nur Verkehr zur IP der Gegenzone wird gestört |

**Messgrößen:**
- `upload_dauer` = t_ack − t_start (Upload über den Decision Service bis HTTP 200)
- `replikationslatenz` = t_B − t_ack (Objekt bestätigt, aber nur in Zone A vorhanden = **Verlustfenster**)

Abweichung von Evaluation.md: Dort ist die Latenz als t1 − t0 *inklusive* Upload definiert. Gemessen
wurde ab der Bestätigung (t_ack), weil erst ab diesem Zeitpunkt ein Datenverlust für den Nutzer
relevant ist. Die Uploaddauer wird getrennt ausgewiesen, deshalb lässt sich t1 − t0 jederzeit als
Summe beider Werte bilden.

**Netzprofile** (Werte pro Richtung, netem auf beiden Seiten):

| Profil | netem | Kontrolle |
|---|---|---|
| LAN | keine Regeln | RTT 0,3 ms (ping) |
| WAN | `delay 100ms 20ms distribution normal` | RTT 201 ms ± 20 ms (ping) |
| schlecht | `delay 300ms loss 2% rate 2mbit` | RTT ca. 600 ms erwartet |

**Gültige Ergebnisdateien:**
- `results/T3_lan_20261126-123018.csv`
- `results/T3_wan_100ms_20261126-105518.csv`
- `results/T3_schlecht_20261126-144759.csv`

Testläufe und abgebrochene Starts (leere WAN-CSVs von 10:45/10:49 Uhr) liegen in
`results/_probe/` und fließen nicht in die Auswertung ein.

**Zuordnung Netzprofil ↔ Messlauf** (aus `results/netem_ceph1.log` und `results/netem_ceph2.log`,
Laufzeiten aus den `.ceph.json`-Dateien, alle Zeiten MEZ, 26.11.2026):

| Profil gesetzt (ceph1 / ceph2) | Messlauf | Lauf von – bis |
|---|---|---|
| `wan` 10:41:43 / 10:42:23 | WAN (`-105518`) | 10:55 – 12:15 |
| `lan` 12:20:46 / 12:21:02 | LAN (`-123018`) | 12:30 – 13:11 |
| `schlecht` 13:21:01 / 13:21:18 | Probelauf (`_probe/…-132617`) | 13:26 – 14:33 |
| (unverändert `schlecht`) | schlecht (`-144759`) | 14:48 – 17:04 |

Jeder Lauf lag vollständig in einem Zeitraum, in dem auf **beiden** Hosts dasselbe Profil aktiv war.
Zwischen den Profilwechseln und dem Messstart lagen jeweils mindestens 5 min.

Zwischen dem Probelauf und dem Schlecht-Lauf wurde netem nicht auf `lan` zurückgesetzt. Das
Aufräumen der Probe-Objekte lief also unter dem Profil „schlecht“. Auf die Messung hat das keinen
Einfluss, weil das Skript vor jedem Lauf wartet, bis `sync status` „caught up“ meldet. Die
GC-Warteschlange war vor dem Start in beiden Zonen 0.

## 3. Ergebnisse

Replikationslatenz in Sekunden. p95 erst ab n ≥ 20 angegeben, darunter ist er praktisch das Maximum.

| Profil | MB | n | Median | p95 | Min | Max | Upload (Median) |
|---|---:|---:|---:|---:|---:|---:|---:|
| LAN | 1 | 30 | 15,2 | 16,4 | 4,8 | 16,7 | 0,1 |
| | 10 | 30 | 15,5 | 18,8 | 9,3 | 33,7 | 0,4 |
| | 100 | 10 | 14,1 | – | 10,4 | 17,7 | 2,0 |
| | 1024 | 5 | 22,6 | – | 20,0 | 24,5 | 16,9 |
| WAN | 1 | 30 | 16,2 | 19,4 | 7,5 | 35,0 | 0,1 |
| | 10 | 30 | 16,4 | 20,5 | 9,9 | 24,3 | 0,4 |
| | 100 | 10 | 21,2 | – | 18,7 | 46,0 | 2,1 |
| | 1024 | 5 | 81,3 | – | 81,1 | 105,8 | 16,9 |
| schlecht | 1 | 30 | 23,3 | 42,8 | 15,1 | 45,5 | 0,1 |
| | 10 | 4 | *(852)* | – | 148,4 | 1797,7 | 0,4 |

Bei „schlecht“ mit 10 MB ist der Median nicht aussagekräftig, siehe Abschnitt 4.4.
Alle Läufe waren erfolgreich (0 Fehlversuche, 0 Hash-Fehler). Negativkontrolle: LAN 5/5,
WAN 5/5, schlecht 5/5 nicht repliziert.

Grafiken (PDF für LaTeX, PNG zur Ansicht):
- `results/plots/t3_latenz_groesse.pdf`: Latenz über Dateigröße, eine Linie je Profil (Darstellung laut Evaluation.md)
- `results/plots/t3_verteilung.pdf`: Einzelläufe je Dateigröße und Profil
- `results/plots/t3_tabelle.tex`: obige Tabelle als `booktabs`-Tabelle
- `results/plots/t3_durchsatz.tex`: effektiver Durchsatz in Mbit/s (Abschnitt 4.5)

## 4. Interpretation

### 4.1 Sockel durch den RGW-Sync

| MB | LAN | WAN | Differenz |
|---:|---:|---:|---:|
| 1 | 15,2 s | 16,2 s | +1,0 s |
| 10 | 15,5 s | 16,4 s | +0,9 s |
| 100 | 14,1 s | 21,2 s | +7,1 s |
| 1024 | 22,6 s | 81,3 s | +58,7 s |

- Bei kleinen Objekten ist die Latenz in LAN und WAN praktisch gleich. Die reine Übertragung dauert
  dort Bruchteile einer Sekunde, die ca. 15 s entstehen also durch das zeitversetzte Abarbeiten des
  Datenlogs durch Zone B.
- Die Verteilung bei 1 MB (LAN) hat eine **recht harte Obergrenze bei ca. 16–17 s** (p95 16,4 s,
  Max 16,7 s) und streut nach unten bis 4,8 s. So sieht es aus, wenn ein Objekt zu einem zufälligen
  Zeitpunkt in einem periodischen Abarbeitungszyklus ankommt.
- Einzelne Ausreißer bei etwa dem Doppelten (LAN 10 MB: 33,7 s; WAN 1 MB: 35,0 s) passen dazu: Das
  Objekt hat einen Zyklus verpasst.
- **Noch offen:** Welcher RGW-Parameter das Intervall bestimmt, ist nicht geprüft. Ansatzpunkt:
  `ceph config dump | grep -i sync` und die Ceph-Dokumentation zu Multisite.

### 4.2 Einfluss der Verzögerung (WAN)

- Bei 100 MB und 1 GB übersteigt die Übertragungszeit den Sockel. Für 1 GB kostet das WAN gegenüber
  dem LAN ca. 59 s zusätzlich.
- Grob gerechnet: 1 GB in ca. 81 s abzüglich ca. 15 s Sockel ergibt **ca. 15 MB/s (ca. 125 Mbit/s)**
  effektiv für die Replikation. Der Upload zu Zone A schafft im selben Zeitraum ca. 60 MB/s.
- Ursache ist der einzelne TCP-Strom bei 200 ms RTT. Verstärkt wird das vermutlich durch
  Paket-Reordering, das netem bei Jitter erzeugt (jedes Paket bekommt eine eigene Verzögerung).
- Die Subtraktion des Sockels ist nur eine Näherung, weil der Sockel eine zufällige Wartezeit ist.
  Belastbarer ist der direkte Vergleich WAN − LAN.

### 4.3 Kontrolle des Messaufbaus

- **Uploaddauer unabhängig vom Profil** (1 GB: LAN 16,9 s, WAN 16,9 s; 10 MB: 0,4 s in allen
  Profilen). Der Weg Client → Decision Service → Zone A war also nicht gestört. Der netem-Filter
  wirkte wie beabsichtigt nur auf die Replikationsstrecke.
- **netem war beim WAN-Lauf aktiv**, belegt durch den deutlichen Unterschied bei 1 GB (81 s gegenüber
  23 s im LAN).
- `behind_shards_max` war in allen Läufen 1. Da die Läufe nacheinander stattfinden, liegt jeweils
  genau das neue Objekt im Rückstand, und es hat sich kein Stau aufgebaut.

### 4.4 Profil „schlecht“

- **1 MB:** Median 23,3 s, also ca. 8 s mehr als im LAN. Die Streuung ist deutlich breiter (p95
  42,8 s, Max 45,5 s). Selbst bei 2 Mbit/s nominal würde die reine Übertragung von 1 MB nur ca. 4 s
  dauern. Der Rest geht auf Verluste und Wiederholungen bei 600 ms RTT zurück.
- **10 MB zerfällt in zwei Gruppen:**

  | Lauf | Latenz |
  |---:|---:|
  | 3 | 148 s (2,5 min) |
  | 1 | 156 s (2,6 min) |
  | 2 | 1549 s (25,8 min) |
  | 4 | 1798 s (30,0 min) |

  Im Probelauf (`results/_probe/`) lagen beide 10-MB-Läufe ebenfalls in der langsamen Gruppe
  (1754 s, 1881 s). Von 6 Läufen insgesamt waren also 2 schnell und 4 langsam.
  - Die schnelle Gruppe entspricht ca. 0,6 Mbit/s effektiv (ca. ein Drittel der nominalen 2 Mbit/s).
    Das ist für TCP mit 2 % Verlust in beiden Richtungen bei 600 ms RTT plausibel.
  - In der langsamen Gruppe liegt die effektive Rate bei ca. 0,05 Mbit/s. Das ist kaum mit einer
    durchgehenden, nur langsameren Übertragung erklärbar. **Hypothese:** Der Abruf des Objekts durch
    Zone B bricht ab (Timeout) und wird erst später erneut versucht. Die auffällige Häufung um
    25–30 min spricht für einen festen Wiederholungs- oder Timeout-Mechanismus.
  - **Noch offen:** Prüfen mit `radosgw-admin sync error list` (Zone B) und im RGW-Log von Zone B
    während eines 10-MB-Laufs unter „schlecht“. Die Sync-Status-Dateien in `results/logs/` zeigen nach
    den Läufen jeweils „caught up“ und helfen hier nicht weiter.
  - Wegen der zwei Gruppen ist der Median (852 s) **nicht repräsentativ**. Anzugeben sind beide
    Gruppen bzw. Min und Max.
- **100 MB und 1 GB** wurden unter „schlecht“ nicht gemessen. Im Probelauf hatte 10 MB bereits ca.
  30 min gedauert, die Latenz wächst überproportional (10× Datenmenge → bis zu ca. 70× Latenz), und
  eine Hochrechnung ist deshalb nicht möglich. Die volle Serie hätte mehrere Tage gedauert.

### 4.5 Effektiver Durchsatz (Mbit/s)

Größe geteilt durch Latenz ergibt nur dort einen sinnvollen Durchsatz, wo die Übertragung die Zeit
bestimmt. Bei kleinen Dateien steckt fast die gesamte Latenz im Sync-Sockel. Ein 1-MB-Objekt mit
15 s Latenz ergäbe sonst ca. 0,6 Mbit/s, obwohl die Leitung praktisch nichts zu tun hatte.

Berechnung (`t3_plot.py`, Tabelle `results/plots/t3_durchsatz.tex`):
- **Upload** = Größe / Uploaddauer, ab 10 MB.
- **Replikation** = Größe / (Latenz − Sockel) je Lauf. Als Sockel dient der Median der LAN-Latenz bei
  1 MB (15,2 s). Angegeben wird der Wert nur, wenn die Median-Latenz mindestens das 3-Fache des
  Sockels beträgt. Bei kleineren Latenzen schwankt der Sockel stärker als die Übertragungszeit selbst.
- Einheiten: 1 MB = 2²⁰ Byte, 1 Mbit = 10⁶ Bit.

| Profil | MB | Upload [Mbit/s] | Replikation [Mbit/s] |
|---|---:|---:|---:|
| LAN | 10 / 100 / 1024 | 196 / 419 / 509 | nicht bestimmbar (Sockel dominiert), bei 1 GB ≥ 380* |
| WAN | 10 / 100 / 1024 | 190 / 405 / 508 | 1024 MB: **130** (Min–Max 95–130) |
| schlecht | 10 | 185 | schnelle Gruppe **0,60–0,63**, langsame Gruppe **0,05** |

\* Untergrenze ohne Abzug des Sockels: 1024 MB / 22,6 s. Der wahre Wert liegt höher. Mit Abzug
ergäben sich über 1 Gbit/s, was wegen der Unsicherheit des Sockels nicht belastbar ist.

Was sich daraus ablesen lässt:
- **Der Upload ist in allen Profilen gleich schnell** (bei 1 GB ca. 510 Mbit/s). Das ist ein weiterer
  Beleg dafür, dass netem nur die Replikationsstrecke gestört hat.
- **Im WAN repliziert Zone B mit ca. 130 Mbit/s**, also mit ca. einem Viertel der Uploadrate. Die
  Grenze setzt der einzelne TCP-Strom bei 200 ms RTT, nicht die Leitung, denn netem begrenzt im
  WAN-Profil keine Bandbreite.
- **Unter „schlecht“ erreicht die Replikation höchstens ca. 30 % der nominalen 2 Mbit/s** (schnelle
  Gruppe). In der langsamen Gruppe sind es ca. 2–3 %. Den Median über alle 4 Läufe (0,33 Mbit/s)
  sollte man nicht angeben, er fällt genau zwischen die beiden Gruppen.

**Einordnung:** Die ca. 130 Mbit/s im WAN-Profil sind die Grenze, die Linux mit seinen
Standardeinstellungen einem einzelnen TCP-Strom setzt. Auf beiden Ceph-Hosts beträgt
`tcp_rmem` maximal 6 MiB, und bei `tcp_adv_win_scale = 1` ist davon die Hälfte als Fenster
nutzbar. Pro RTT gehen also höchstens 3 MiB über die Leitung: 3 MiB / 0,2 s ≈ 126 Mbit/s.
Mit größeren TCP-Puffern (z. B. 32 MiB) wären rechnerisch ca. 650 Mbit/s möglich. Belegt ist
das noch nicht, eine optionale Zusatzmessung mit größeren Puffern steht aus. Die Uploadrate von
ca. 510 Mbit/s hängt dagegen nicht am Netz, denn alle VMs liegen auf demselben Rechner. Sie
wird durch die kleinen VMs (je 2 GB RAM, 4 Kerne) und die gemeinsame Platte begrenzt.

## 5. Bedeutung für A3 (Vermeidung von Datenverlust)

- Bei asynchroner Multisite-Replikation gibt es **immer ein Verlustfenster**. Es beträgt selbst unter
  Idealbedingungen ca. 15 s (Median) und im Einzelfall über 30 s. Fällt Zone A in diesem Zeitraum
  aus, ist ein bereits bestätigter Upload nicht in Zone B vorhanden.
- Auf typischen WAN-Strecken bleibt das Fenster für Dateien bis 100 MB im Bereich von 15–45 s. Für
  1-GB-Masterdaten wächst es auf ca. 1,5 min.
- Auf schlechten Leitungen mit Paketverlust wächst es auf **Minuten bis eine halbe Stunde schon bei
  10 MB**. Für große Masterdaten ist dort kein verlässliches Fenster mehr angebbar.
- Mögliche Konsequenzen für das Design (Diskussion): Für kritische Klassen erst nach bestätigter
  Replikation als „gesichert“ melden (der Decision Service könnte Zone B abfragen), oder Standorte mit
  schlechter Anbindung für replizierte Klassen ausschließen bzw. die Anbindung absichern.
- Die Negativkontrolle zeigt, dass die Klassensteuerung greift: Nicht replizierte Daten verlassen
  Zone A auch nicht.

## 6. Einschränkungen

- **Kleine Stichproben bei großen Dateien:** n = 10 (100 MB), n = 5 (1 GB), n = 4 (schlecht 10 MB).
  Hier sind Min, Max und Median anzugeben, kein p95.
- **Testumgebung:** Beide Cluster melden `HEALTH_WARN` (`POOL_NO_REDUNDANCY`, `TOO_MANY_PGS`). Die
  Pools haben also keine interne Redundanz, und jede Zone hat nur 32 GiB Rohkapazität. Die Belegung
  lag zwischen 1,1 % und 21,5 %, GC-Warteschlange vor jeder Serie 0. Für die Replikation zwischen den
  Zonen ist das voraussichtlich unerheblich, die absoluten Durchsätze sind aber nicht auf
  Produktionshardware übertragbar.
- **Emuliertes Netz:** netem bildet Verzögerung, Jitter und Verlust statistisch nach. Jitter erzeugt
  zusätzlich Paket-Reordering, und Verlust ist unabhängig pro Paket (keine Burst-Verluste).
- **Ein Objekt zur Zeit:** Gemessen wurde ohne parallele Last. Unter Last (vgl. T4) kann sich der
  Sync-Rückstand aufstauen und das Fenster vergrößern.
- **Profil „schlecht“ reduziert:** 1 MB (30 Läufe) und 10 MB (4 Läufe) statt aller Größen.
- **Auflösung:** Das Poll-Intervall von 100 ms begrenzt die Genauigkeit der Latenz auf ca. ±0,1 s
  (bei Werten ≥ 5 s vernachlässigbar).

## 7. Offene Punkte

- [ ] RGW-Parameter für den ca. 15-s-Sockel identifizieren und in der Arbeit benennen
- [ ] Langsame 10-MB-Läufe unter „schlecht“: `radosgw-admin sync error list` / RGW-Log prüfen (Timeout und Wiederholung?)
- [ ] Optional: Profil ohne Verlust (`delay 300ms rate 2mbit`) für alle Größen, um Bandbreite und Verlust getrennt zu zeigen
- [x] Leere WAN-CSVs (`-104538`, `-104917`) und `-104502.ceph.json` nach `results/_probe/` verschoben
- [x] `netem.log` von beiden Hosts nach `results/` kopiert (`netem_ceph1.log`, `netem_ceph2.log`), Zuordnung in Abschnitt 2

## 8. Reproduktion

```bash
# Pro Profil: netem aus → aufräumen → Sync abwarten → Profil setzen → messen
./netem.sh apply lan ens18 <peer-ip>                 # auf beiden Hosts
./t3_aufraeumen_ceph.sh --yes && ./t3_aufraeumen_ceph.sh
ssh root@192.168.178.170 cephadm shell -- radosgw-admin sync status   # "caught up"
./netem.sh apply <wan|schlecht> ens18 <peer-ip>      # auf beiden Hosts
./t3_replikationslatenz.py --profile <profil> --seed 42 --runs ... \
    --category raw_primary --negative-category metadata_manifests --negative-runs 5 \
    --gc-before --sync-cmd "ssh root@192.168.178.170 cephadm shell -- radosgw-admin sync status" \
    --log-dir results/logs --out-dir results

# Auswertung
./t3_replikationslatenz.py --summarize results/T3_<profil>_<zeitstempel>.csv
.venv/bin/python t3_plot.py
```

`--runs`: LAN/WAN `1=30,10=30,100=10,1024=5`; schlecht `1=30,10=4` mit `--timeout 7200 --sync-idle-timeout 7200`.
