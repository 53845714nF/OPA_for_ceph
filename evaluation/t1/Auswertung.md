# T1 – Standortausfall und Wiederherstellungszeit: Auswertung (Stufe 1 und 2)

Stand: 30.11.2026 · Messskript `t1_site_outage.py` (evalkit) · Szenarien:
- **Stufe 1:** Zone B (sekundär) fällt hart aus (`qm stop`), drei Datenmengen, je 5 Läufe (Abschnitte 1–7)
- **Stufe 2:** Zone A (**Master**) fällt weich (`qm shutdown`) bzw. hart aus, 1 GB, je 5 Läufe (Abschnitt 8)

## 1. Kernaussagen

Stufe 1 (Ausfall der Sekundärzone B):


1. **Der Ausfall der Sekundärzone ist für Clients unsichtbar (A1 erfüllt).** In allen 15 gültigen
   Läufen schlugen 0 % der Schreib- und Lesezugriffe über den Decision Service fehl, es gab keinen
   Failover und das Anlegen von Buckets (Metadaten-Operation über den Master A) funktionierte
   durchgehend. Die Uploaddauer stieg während des Ausfalls nur durch den parallel laufenden
   Bulk-Upload (Median 0,10 s → 0,27 s, p95 ≤ 0,58 s).
2. **Nach der Rückkehr gleichen sich die Zonen ohne Eingriff an (A2 erfüllt).** Alle bestätigten
   Objekte lagen 11,7 s (0,16 GB), 14,6 s (1,09 GB) bzw. 46,0 s (5,44 GB) nach dem ersten
   Lebenszeichen des RGW in beiden Zonen.
3. **Die Wiederherstellungszeit wird vom Neustart bestimmt, nicht von der Datenmenge.** Vom
   VM-Start bis zum vollständigen Abgleich vergehen 87–112 s (Median); davon entfallen ca. 44 s auf
   den Boot. Bei 34-facher Datenmenge (0,16 → 5,44 GB) wächst die Gesamtzeit nur um den Faktor 1,3.
4. **Kleine Datenmengen: fester Sockel von ca. 11 s; große: ca. 115–140 MB/s.** Bis ca. 1 GB dominiert
   eine feste Wartezeit, die zum Sync-Sockel aus T3 (ca. 15 s) passt. Zwischen 1,09 und 5,44 GB
   wächst `rto_objekte` etwa linear mit rund 115–140 MB/s (je nachdem, ob der Wiederholungslauf
   mitgerechnet wird, siehe 4.2).
5. **Keine Datenverluste.** Kein bestätigtes Objekt ging verloren (`rpo_verloren` = 0), keine
   Sync-Fehler, keine Souveränitätsverstöße. Zwei Hash-Abweichungen in einem Lauf sind nicht
   aufklärbar (siehe 4.3).

Stufe 2 (Ausfall der Master-Zone A, Details in Abschnitt 8):

6. **Schreiben übersteht auch den Ausfall des Masters, aber deutlich langsamer.** 0 % Fehler in allen
   10 Läufen, 99 % der Uploads per DS-Failover nach B. Jeder Upload dauert aber ca. 6 s statt 0,06 s
   (p95 ca. 11 s), weil der DS jedes Mal zuerst die ausgefallene Zone versucht. Die offene Last
   (5/s) staut sich; ca. 10–14 % der Anfragen wurden bis zum Ende des Ausfalls nicht gesendet.
7. **Ohne Master keine Metadaten-Operationen.** Bucket anlegen scheiterte 10 von 10 Mal. Beim
   **harten** Ausfall hält Zone B den Auftrag aber fest und führt ihn nach der Rückkehr von A aus
   (5/5, bis 82 s später). Der Client hat einen Fehler erhalten, der Bucket existiert trotzdem.
8. **RPO-Fenster ca. 70 Objekte (7 MB), aber kein Verlust.** Beim Ausfall lagen bestätigte Objekte
   der letzten ca. 13 s nur in A. Sie waren während des Ausfalls nicht lesbar (Lesefehler 18–28 %)
   und nach der Rückkehr wieder vorhanden (`rpo_verloren` = 0). Bei endgültigem Verlust von A
   wären sie verloren.
9. **Souveränitätsverstoß bestätigt.** In jedem Lauf schrieb der DS-Failover 51–62 Objekte der nicht
   replizierten Klasse `metadata_manifests` nach B, obwohl die Policy sie nur in A vorsieht.
10. **Die Wiederherstellung ist so schnell wie in Stufe 1.** `rto_objekte` 13 s (weich) bzw. 27 s
    (hart) für 1,07 GB gegenüber 14,6 s in Stufe 1; Hashes korrekt, keine Sync-Fehler.

## 2. Versuchsaufbau

| Punkt            | Umsetzung |
|------------------|-----------|
| Zonen            | Zone A `192.168.178.166` (ceph1, Master, VM 10008), Zone B `192.168.178.170` (ceph2, VM 10009), beide auf Proxmox-Host `pve2`; RGW-Multisite (`test-realm`), je 1 OSD, Pools `size 1` |
| Netz             | LAN, kein netem (beide VMs auf demselben Host – keine echte räumliche Trennung, siehe T3 für WAN) |
| Ausfall          | Zone B per `qm stop` (hart, entspricht Stromausfall), Neustart per `qm start` |
| Grundlast        | 5 Uploads/s à 0,1 MB über den Decision Service (offene Last), jede 10. in `metadata_manifests` (nicht repliziert); 1 Lesezugriff/s über den DS |
| Bulk             | `--volume-mb` (100 / 1024 / 5120) während des Ausfalls in Objekten à 128 MB über den DS |
| Ablauf je Lauf   | Aufräumen (`t1_*`, GC), Sync abwarten, Preflight → 60 s Grundlast → Ausfall → Bulk, mind. 120 s → Last stoppen, VM starten → Abgleich → SHA-256 aller Objekte in beiden Zonen |
| Decision Service | Stand nach den Korrekturen vom 27.11. (Threadpool, `read_timeout` 30 s, `max_concurrency` 2), siehe Abschnitt 6 |

**Messgrößen** (Zeiten auf dem Messrechner mit `time.monotonic()`):

| Messgröße          | Bedeutung                                                                                                      |
|--------------------|----------------------------------------------------------------------------------------------------------------|
| `boot_dauer`       | VM-Start → RGW der Zone antwortet wieder (`up_at`)                                                             |
| `rto_objekte`      | `up_at` → alle bestätigten Objekte der replizierten Klasse liegen in beiden Zonen (**Hauptgröße**)             |
| `rto_sync`         | `up_at` → `radosgw-admin sync status` meldet in beiden Zonen „caught up“ (Auflösung ca. 5 s + `cephadm shell`) |
| `rto_gesamt`       | VM-Start → beides erfüllt                                                                                      |
| `daten_ausfall_mb` | während des Ausfalls bestätigte Daten der replizierten Klasse (Bulk + Grundlast)                               |

**Ergebnisdateien:**
- `results/T1_B_hard_100MB_20261127-212349.csv`
- `results/T1_B_hard_1024MB_20261127-220900.csv`
- `results/T1_B_hard_5120MB_20261127-230703.csv` (Lauf 4 nicht gewertet)
- `results/T1_B_hard_5120MB_20261128-122056.csv` (Wiederholung von Lauf 4)

(jeweils mit `_journal.csv` aller Anfragen und `.json` mit Zeitachse und Cluster-Zustand)

## 3. Ergebnisse

Median (Min–Max). Bei 5 GB ist Lauf 4 durch die Wiederholung vom 28.11. ersetzt (siehe 4.2). p95
wird wegen n ≤ 5 nicht angegeben.

### 3.1 Wiederherstellung

| Datenmenge | n | `daten_ausfall_mb` | `boot_dauer`       | `rto_objekte`          | `rto_sync`          | `rto_gesamt`         |
|------------|--:|-------------------:|-------------------:|-----------------------:|--------------------:|---------------------:|
| 100 MB     | 5 | 155,6              | 44,5 s (39,6–44,9) | **11,7 s** (11,4–12,1) | 42,5 s (42,1–56,8)  | 87,0 s (82,1–101,3)  |
| 1 GB       | 5 | 1090,5             | 44,0 s (38,1–94,3) | **14,6 s** (14,1–14,7) | 62,0 s (46,8–110,7) | 112,4 s (84,8–156,2) |
| 5 GB       | 5 | 5436,7             | 44,5 s (38,6–48,7) | **46,0 s** (27,4–58,1) | 66,8 s (47,9–71,4)  | 111,4 s (92,9–116,0) |

### 3.2 Verfügbarkeit während des Ausfalls

| Datenmenge | Fehler Schreiben | Fehler Lesen | Failover | Upload Median (vorher → Ausfall) | Upload p95 (Ausfall) | größte Schreiblücke |
|---|---:|---:|---:|---:|---:|---:|
| 100 MB | 0 % | 0 % | 0 % | 0,10 → 0,11 s | 0,24 s | 0,51 s |
| 1 GB | 0 % | 0 % | 0 % | 0,10 → 0,27 s | 0,49 s | 0,60 s |
| 5 GB | 0 % | 0 % | 0 % | 0,10 → 0,27 s | 0,54 s | 1,78 s |

`bucket_anlegen_grundlast` und `bucket_anlegen_ausfall` = 1 in allen Läufen.

### 3.3 Integrität

| Datenmenge | `rpo_verloren` | `hash_fehler` | `sync_fehler_a/_b` | `souveraenitaet_verstoesse` |
|------------|---------------:|--------------:|-------------------:|----------------------------:|
| 100 MB     | 0              | 0             | 0 / 0              | 0 |
| 1 GB       | 0              | 0             | 0 / 0              | 0 |
| 5 GB       | 0              | 0 (Lauf 3: 2, siehe 4.3) | 0 / 0   | 0 |

`hash_lesefehler` (neu, siehe 7) gibt es nur im Wiederholungslauf: 0.

`rpo_fenster_*` = 0 in allen Läufen ist in diesem Szenario trivial: Bei einem Ausfall von Zone B
schreibt der DS ohnehin nach A, nichts liegt nur in der ausgefallenen Zone. Aussagekräftig wird das
RPO-Fenster erst beim Ausfall des Masters (Stufe 2).

## 4. Interpretation und Auffälligkeiten

### 4.1 Sockel und Aufholrate

| Datenmenge | `rto_objekte` | Daten / `rto_objekte` |
|------------|--------------:|----------------------:|
| 0,16 GB    | 11,7 s        | 13 MB/s |
| 1,09 GB    | 14,6 s        | 75 MB/s |
| 5,44 GB    | 46,0 s        | 118 MB/s |

- Bis ca. 1 GB bestimmt eine feste Wartezeit von ca. 11 s die Zeit bis zum Abgleich. Sie passt zum
  Sockel aus T3 (zeitversetztes Abarbeiten des Datenlogs, ca. 15 s im LAN).
- Zwischen 1,09 und 5,44 GB wächst `rto_objekte` um 31 s für 4,35 GB, also mit ca. 140 MB/s (ohne
  den Wiederholungslauf, n = 4: 37 s, ca. 115 MB/s). Beide VMs
  laufen auf demselben Proxmox-Host; der Wert ist deshalb eine Obergrenze für reale Standorte. Unter
  WAN-Bedingungen ist er nach T3 deutlich kleiner (dort 1 GB: +59 s gegenüber LAN).
- `rto_sync` liegt 15–50 s über `rto_objekte`: `sync status` meldet „caught up“ erst, nachdem auch
  die Log-Shards abgeglichen sind. Für die Frage „sind die Daten wieder doppelt vorhanden?“ ist
  `rto_objekte` die maßgebliche Größe; `rto_sync` ist eine konservative Obergrenze.

### 4.2 Gestörter Lauf (5 GB, Lauf 4) – nicht gewertet

- Von 01:01:35 bis 01:07 erreichte der Decision Service **Zone A** nicht (`Connect timeout`), obwohl
  Zone B die ausgefallene Zone war. Folge: 19 % Fehler beim Schreiben, 30 von 40 Bulk-Uploads
  fehlgeschlagen, Schreiblücke 352 s, nur 1,5 statt 5,4 GB geschrieben.
- Auf ceph1 lief der RGW weiter, erhielt in diesem Zeitraum aber praktisch keine Anfragen des DS. Um
  01:02 meldet ceph1 eine Änderung des IPv6-Präfixes (`dhcpcd`), typisch für die nächtliche
  Neueinwahl des Routers. Ein Zusammenhang ist plausibel, aber nicht belegt.
- Mit dem Testszenario hat das nichts zu tun. Der Lauf wird deshalb nicht gewertet und wurde am
  28.11. tagsüber wiederholt (siehe unten).
- Positiv: Auch dieser Lauf endete ohne Verlust (`rpo_verloren` = 0, `hash_fehler` = 0); Zone B
  holte die 1,5 GB in 22,5 s auf.

**Wiederholung (28.11., 12:20, gleiche Parameter):** ungestört, 0 % Fehler, kein Failover,
`bulk_fehler` = 0, `rpo_verloren` = 0, `hash_fehler` = `hash_lesefehler` = 0. Der Lauf ist aber
unter anderen Bedingungen entstanden als die Nachtläufe 1–3 und 5:

| | Nachtläufe (1–3, 5)   | Wiederholung                                             |
|-------------------------|-------------------------------:|------------------------:|
| Dauer Bulk (5 GB)       | 677–726 s (ca. 7 MB/s)         | 89 s (ca. 58 MB/s)      |
| Ausfalldauer (VM aus)   | 677–726 s                      | 120 s (Mindestdauer)    |
| Grundlast im Ausfall    | ca. 320 MB / ca. 3 200 Objekte | 55 MB / ca. 550 Objekte |
| Upload Median (Ausfall) | 0,26–0,29 s                    | 0,06 s                  |
| `rto_objekte`           | 44,3–58,1 s                    | **27,4 s**              |
| `rto_sync`              | 64,2–71,4 s                    | 47,9 s                  |

- Die Messparameter waren identisch, der Unterschied liegt also an der Umgebung (DS, Host `pve2`
  oder Netz in der Nacht langsamer). Die Ursache ist nicht geklärt.
- Weil der Ausfall kürzer war, hatte Zone B weniger kleine Objekte nachzuholen. Daher ist
  `rto_objekte` vermutlich kürzer. Das passt zu der Annahme, dass die Aufholzeit auch von der
  Objektanzahl abhängt, nicht nur von der Datenmenge.
- Der Median ändert sich durch den Lauf von 51,9 s (n = 4) auf 46,0 s (n = 5).

### 4.3 Zwei Hash-Abweichungen (5 GB, Lauf 3)

- Zwei Grundlast-Objekte (0,1 MB) konnten in **Zone A** nicht mit dem erwarteten SHA-256 gelesen werden.
- `verify_hashes` unterscheidet bisher nicht zwischen „Inhalt falsch“ und „Lesen fehlgeschlagen“
  (z. B. Timeout, während Zone B 5 GB von A nachlädt). Die Objekte wurden vor Lauf 4 aufgeräumt und
  sind nicht mehr prüfbar.
- Da Zone A die Quelle ist und beide Objekte in Zone B korrekt vorlagen, ist ein Lesefehler
  wahrscheinlicher als Korruption. Belegt ist das nicht. Konsequenz: evalkit soll beide Fälle
  getrennt zählen und Lesefehler wiederholen (siehe 7, inzwischen umgesetzt).

### 4.4 Weitere Ausreißer

- 1 GB, Lauf 1: Boot 94 s statt ca. 44 s (VM-Start verzögert); `rto_objekte` davon unberührt (14,1 s).
- 1 GB, Lauf 2: `rto_sync` 111 s; die Objekte waren nach 14,7 s vollständig. Der Sync-Status brauchte
  hier länger, die Daten nicht.

## 5. Bewertung gegenüber den Anforderungen

| Anforderung                          | Bewertung                              | Begründung |
|--------------------------------------|----------------------------------------|------------|
| A1 Weiterbetrieb bei Standortausfall | **erfüllt** (Ausfall der Sekundärzone) | 0 % Fehler, kein Einfluss auf Schreiben/Lesen/Bucket-Anlegen |
| A2 Wiederherstellung ohne Eingriff   | **erfüllt**                            | Abgleich automatisch in 12–46 s nach Rückkehr, 87–112 s nach VM-Start (Median) |
| A3 kein Verlust bestätigter Daten    | **erfüllt** mit Einschränkung          | `rpo_verloren` = 0 in allen Läufen; 2 ungeklärte Hash-Abweichungen (4.3) |

Ausfall der **Master-Zone A** (Stufe 2, Abschnitt 8):

| Anforderung                          | Bewertung                          | Begründung |
|--------------------------------------|------------------------------------|------------|
| A1 Weiterbetrieb: Daten schreiben/lesen | **teilweise erfüllt**           | 0 % Schreibfehler, aber Upload ca. 100-mal langsamer und Rückstau der Last; Objekte im RPO-Fenster nicht lesbar |
| A1 Weiterbetrieb: Metadaten (Buckets) | **nicht erfüllt** (ohne Master-Wechsel) | Bucket anlegen 0/10; beim harten Ausfall zudem nachträglich ausgeführt (inkonsistente Rückmeldung) |
| A2 Wiederherstellung ohne Eingriff   | **erfüllt**                        | Abgleich in 13 s (weich) bzw. 27 s (hart) nach Rückkehr des RGW |
| A3 kein Verlust bestätigter Daten    | **erfüllt, solange A zurückkehrt** | `rpo_verloren` = 0; bei endgültigem Verlust von A gingen ca. 70 Objekte (7 MB, die letzten ca. 13 s) verloren |
| A4 Souveränität                      | **nicht erfüllt** (DS)             | 51–62 Objekte von `metadata_manifests` je Lauf per Failover in B |

## 6. Abweichungen vom Plan und Entstehung der Messung

- **5 GB statt 10 GB:** Bei 32 GiB je Zone wären 10 GB plus Grundlast nahe an die Preflight-Grenze
  (50 %) gekommen; drei Datenmengen über 1,5 Größenordnungen reichen für den Verlauf.
- **Grundlast mit 0,1 MB statt 1 MB:** Mit 1 MB machte die Grundlast während des Ausfalls ca. 600 MB
  aus und überdeckte die Bulk-Menge. Für die Verfügbarkeit ist die Objektgröße unerheblich.
- **RTO-Definition:** `evaluation.md` misst ab „Rückkehr der Verbindung“; das entspricht hier
  `up_at` (RGW antwortet). `rto_gesamt` ab VM-Start wird zusätzlich ausgewiesen.
- **Pilotläufe nicht gewertet:** Die Pilotläufe vom 27.11. dienten der Fehlersuche im Decision
  Service und laufen mit anderer Grundlast (1 MB). Sie zeigen die Entwicklung:

| Stand Decision Service                                | Schreiblücke | Upload p95 (Ausfall) | Bemerkung |
|-------------------------------------------------------|-------------:|---------------------:|-----------|
| ursprünglich (`async def` mit blockierenden Aufrufen) | 12,8 s       | 8,1 s                | Uploads werden serialisiert; ein 100-MB-Upload legt alle anderen lahm |
| Threadpool (`run_in_threadpool`)                      | 1,6 s        | 8,8 s                | parallel, aber `read_timeout` 5 s → unnötiger Failover, 2 % Fehler |
| zusätzlich `read_timeout` 30 s, `max_concurrency` 2   | 0,8 s        | 1,2 s                | Stand dieser Messung |

  Ein Pilot mit dem ursprünglichen DS dauerte 25 min statt 2 min, weil der 100-MB-Upload 23 min
  brauchte. Diese Befunde gehören in die Bewertung des Decision Service (Limitationen).

## 7. Offene Punkte

1. ~~5-GB-Lauf wiederholen (Ersatz für Lauf 4), tagsüber.~~ Erledigt (28.11.), siehe 4.2.
2. ~~`evalkit.convergence.verify_hashes`: Lesefehler und falsche Inhalte getrennt zählen, Lesefehler
   wiederholen.~~ Umgesetzt (28.11.): `hash_fehler` zählt nur noch falsche Inhalte, die neue
   Messgröße `hash_lesefehler` Objekte, die auch nach 3 Versuchen nicht lesbar waren. In den Daten
   von Stufe 1 enthält `hash_fehler` noch beides.
3. ~~Stufe 2: Ausfall der Master-Zone A (weich und hart, 1 GB) – Failover, Bucket-Anlegen ohne Master,
   RPO-Fenster, Souveränitätsverstöße der Klasse `metadata_manifests`.~~ Erledigt (30.11.), siehe 8.
4. Grafik `rto_objekte` über `daten_ausfall_mb` (analog `t3_plot.py`).
5. Decision Service (für die Limitationen bzw. als Verbesserung): ausgefallene Zone für eine Weile
   merken statt bei jedem Upload erneut zu versuchen (Circuit Breaker); Failover für nicht
   replizierte Klassen verbieten (Souveränität), stattdessen Fehler zurückgeben.
6. Optional: Master-Wechsel (`zone modify --master`, `period update --commit`) einmal von Hand
   durchspielen und dokumentieren (Dauer, Schritte, Rückweg), nicht als Serie.

## 8. Stufe 2 – Ausfall der Master-Zone A

### 8.1 Aufbau

Wie Stufe 1 (Abschnitt 2), aber es fällt **Zone A** (Master, Primärzone laut Policy für
`raw_primary` und `metadata_manifests`) aus, mit 1 GB je Lauf:

| Variante | Ausfall | Datei |
|---|---|---|
| Pilot | weich, 100 MB, 1 Lauf | `results/T1_A_soft_100MB_20261130-133546.csv` (nicht gewertet) |
| **weich** | `qm shutdown` (geordnet) | `results/T1_A_soft_1024MB_20261130-152120.csv` |
| **hart** | `qm stop` (Stromausfall) | `results/T1_A_hard_1024MB_20261130-161140.csv` |

Neu gegenüber Stufe 1 (Skriptänderungen vom 30.11.):

| Messgröße | Bedeutung |
|---|---|
| `upload_wartezeit_p95/_max_ausfall` | Wartezeit der offenen Last zwischen geplantem und tatsächlichem Senden (alle 32 Worker belegt); nicht in `upload_dauer_*` enthalten |
| `uploads_nicht_gesendet` | Anfragen, die beim Stopp der Last (vor dem Neustart von A) noch warteten und verworfen wurden |
| `bucket_nach_rueckkehr` | im Ausfall abgelehnter Bucket existiert nach der Rückkehr von A doch |

### 8.2 Ergebnisse

Median (Min–Max), je n = 5.

| Messgröße | weich | hart | Stufe 1 (B hart, 1 GB) |
|---|---|---|---|
| Schreibfehler im Ausfall | **0 %** | **0 %** | 0 % |
| Failover-Anteil | 98,6 % | 99,1 % | 0 % |
| Upload-Dauer Median (vorher → Ausfall) | 0,06 → **6,26 s** | 0,06 → **6,29 s** | 0,10 → 0,27 s |
| Upload-Dauer p95 (Ausfall) | 10,8 s | 10,9 s | 0,49 s |
| Wartezeit p95 / max | 16,5 s / 18,5 s (max. 23,3) | 20,7 s / 21,8 s (max. 25,3) | – |
| nicht gesendet | 66 (13–95) | 86 (72–105) | – |
| erste Schreibung nach Ausfall | 0,14 s | 0,17 s | – |
| größte Schreiblücke | 5,3 s (5,2–10,5) | 10,9 s (10,7–11,2) | 0,6 s |
| Bucket anlegen im Ausfall | **0/5** (Fehler nach 34–53 s) | **0/5** (Timeout nach 60 s) | 5/5 |
| Bucket nach Rückkehr doch vorhanden | 0/5 | **5/5** (CSV: 4/5, siehe 8.3) | – |
| RPO-Fenster | 66 Obj. / 6,6 MB (11–76) | 70 Obj. / 7,0 MB (57–73) | 0 |
| Lesefehler im Ausfall | 18 % (0–44) | 28 % (11–33) | 0 % |
| `rpo_verloren` | **0** | **0** | 0 |
| Souveränitätsverstöße | 57 (54–62) von ca. 88 | 53 (51–54) von ca. 82 | 0 |
| `boot_dauer` | 42,6 s (37,4–86,0) | 43,5 s (38,9–44,1) | 44,0 s |
| `rto_objekte` | **13,1 s** (10,1–28,0) | **27,4 s** (10,2–74,1) | 14,6 s |
| `rto_sync` | 40,3 s (22,0–44,2) | 43,6 s (22,0–79,0) | 62,0 s |
| `rto_gesamt` | 86,7 s (59,6–108,0) | 82,5 s (64,6–122,9) | 112,4 s |
| `hash_fehler` / `hash_lesefehler` | 0 / 0 | 0 / 0 | 0 |
| Sync-Fehler A / B | 0 / 0 | 0 / 0 | 0 / 0 |

Datenmenge im Ausfall jeweils ca. 1,07 GB (8 × 128 MB Bulk + Grundlast), `bulk_fehler` = 0.

### 8.3 Interpretation

**Langsames Schreiben durch den Failover des DS.** Der DS probiert die Zonen bei jedem Upload der
Reihe nach (Primärzone A zuerst) und merkt sich nicht, dass A ausgefallen ist. Jeder Upload
wartet daher zuerst auf den Connect-Timeout zu A (5 s) und wird dann in B geschrieben. Das erklärt
den Median von ca. 6,3 s; die p95 von ca. 11 s entspricht zwei Timeouts (vermutlich zusätzlich die
Prüfung der Sync-Policy über den Master, die nicht abbricht). Mit 32 Workern schafft der Client so
nur ca. 4 statt 5 Uploads/s; die Last staut sich (Wartezeit bis 25 s) und im Median ca. 10 % (weich)
bzw. 14 % (hart) der Anfragen kamen bis zum Ende des Ausfalls nicht mehr dran. Fehler sieht der Client keine, aber deutlich
längere Antwortzeiten. Das ist eine Eigenschaft des DS, nicht von Ceph: Zone B selbst nimmt
Schreibzugriffe sofort an (`erste_schreibung_nach_ausfall` 0,1–0,2 s).

**Bucket anlegen: weich und hart verhalten sich verschieden.**
- **Weich:** A fährt geordnet herunter; die Weiterleitung von B an den Master wird abgewiesen. B
  meldet nach 34–53 s einen Fehler (`UnknownError`), der Bucket entsteht nicht.
- **Hart:** A ist schlagartig weg, Verbindungen laufen ins Leere. Der Client bekommt nach 60 s
  einen Timeout, B hält den Auftrag aber fest und führt ihn nach der Rückkehr von A aus. Der Bucket
  existierte danach in beiden Zonen, in Lauf 3 erst 82 s nach Rückkehr des RGW
  (`creation_time` 16:40:56, Prüfung des Skripts 16:40:32). Die CSV zeigt für diesen Lauf deshalb
  0; tatsächlich trat es in **5 von 5** harten Läufen auf. Das Skript wartet seitdem bis 180 s.
- Derselbe Effekt wie bei der Partition in T2: Ein Client, der nach dem Fehler erneut versucht oder
  einen anderen Namen wählt, erzeugt verwaiste Buckets.

**RPO-Fenster ≈ Replikationsverzögerung × Schreibrate.** Ca. 70 Objekte bei 5 Uploads/s entsprechen
den letzten ca. 13–14 s vor dem Ausfall, passend zum Sync-Sockel aus T3 und Stufe 1 (11–15 s). Diese
Objekte waren bestätigt, lagen aber nur in A. Lesezugriffe darauf schlugen während des Ausfalls fehl;
der Anteil der Lesefehler (18–28 %) passt zum Anteil dieser Objekte an den lesbaren Grundlast-Objekten
(ca. 70 von 272 ≈ 26 %). Nach der Rückkehr von A waren alle Objekte vorhanden und korrekt. Im
Weich-Lauf 1 war das Fenster mit 11 Objekten kleiner (Sync war beim Herunterfahren zufällig fast
aktuell), dort gab es auch keine Lesefehler.

**Souveränität.** Von den ca. 85 Objekten der Klasse `metadata_manifests` je Lauf wurden alle, die
während des Ausfalls geschrieben wurden (ca. 51–62), per Failover in B abgelegt; der DS schreibt sie
auch dort, wo die Policy sie verbietet. Die Ursache steht im DS (`routers/artifacts.py`: Kandidaten
sind Primärzone, Zielzonen und danach **alle** übrigen Zonen).

**Wiederherstellung.** Für den Rückweg B → A gilt dasselbe wie in Stufe 1: 1,07 GB in 10–28 s nach
Rückkehr des RGW. Ausreißer: hart, Lauf 5 mit 74 s (Ursache nicht untersucht) und weich, Lauf 4
mit Boot 86 s. `rto_gesamt` ist kürzer als in Stufe 1, weil `rto_sync` kürzer ist (ca. 40 s
gegenüber 62 s); die Ursache dafür ist nicht untersucht.

**Weich gegen hart.** Bis auf das Bucket-Anlegen kaum Unterschiede. Die größte Schreiblücke ist
beim harten Ausfall doppelt so lang (ca. 11 s gegenüber 5 s): Beim Herunterfahren lehnt A
Verbindungen anfangs noch aktiv ab, beim harten Stopp läuft jeder Versuch in den Timeout.

### 8.4 Abweichungen

- **Kein Master-Wechsel:** `evaluation.md` nennt `radosgw-admin zone modify --master`. Er ändert
  Realm und Period dauerhaft und müsste danach zurückgedreht werden; er wurde nicht gemessen
  (siehe 7, Punkt 6). Die Messung zeigt den Zustand **ohne** Eingriff.
- **`bucket_nach_rueckkehr`, hart, Lauf 3:** in der CSV 0, tatsächlich 1 (siehe 8.3). Den
  übrig gebliebene leere Test-Bucket wurde von Hand gelöscht.
- **Offene Last:** Da Uploads verworfen wurden, ist `fehlerrate_ausfall` = 0 % nur für die
  tatsächlich gesendeten Anfragen aussagekräftig; `uploads_nicht_gesendet` ergänzt das.
