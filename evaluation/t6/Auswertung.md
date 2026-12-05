# T6 – Decision Service: Durchsatz und horizontale Skalierung: Auswertung

Stand: 01.12.2026 · Skripte `run_t6.sh`, `t6_load.js` (k6), `t6_reference.py`, `t6_check.py` ·
Szenario: dieselbe Last direkt gegen den RGW (R), über eine DS-Instanz (DS×1) und über zwei
Instanzen hinter HAProxy (DS×2); dazu Ausfall einer Instanz unter Last

**Ergebnisdateien** (`results/`, je Lauf `.csv` Messgrößen je Stufe, `_check.csv` Prüfung,
`_summary.json`, `_raw.csv.gz`, `_docker_stats.csv`, bei DS×2 `_haproxy.csv`, `_events.csv`):

| Variante | Läufe | Wertung |
|---|---|---|
| Pilot (alle Varianten) | `T6_*_r0_*` | nicht gewertet (kurze Stufen, Skriptfehler, siehe Protokoll) |
| **R** small/large | `T6_R_*_r{1,2,3}_*` | gewertet |
| **DS×1** validate/small/large | `T6_ds1_*_r{1,2,3}_*` | gewertet |
| Diagnose DS×1 validate | `T6_ds1_validate_r9_*`, `_probe/ds_validate_diag.log` | Ursache HTTP 500 |
| **DS×2** validate/small/large | `T6_ds2_*_r{1,2,3}_*` | gewertet |
| **DS×2** failover | `T6_ds2_failover_r{1,2,3}_*` (je 1 × stop, 1 × kill) | gewertet |

## 1. Kernaussagen

1. **Der Entscheidungspfad skaliert mit der Zahl der Instanzen.** An der Sättigungsgrenze (64
   parallele Anfragen) beantwortet DS×2 718 statt 364 Anfragen/s, Faktor **2,0**. HAProxy verteilt
   die Last gleichmäßig (50/50). Eine DS-Instanz ist durch einen Python-Worker begrenzt.
2. **Der DS ist im Datenpfad der Engpass, bei großen Dateien deutlich.** 100-MB-Uploads erreichen
   über den DS 10–40 MB/s, direkt am RGW 58–93 MB/s (**18–45 %** der Referenz). Eine zweite Instanz
   ändert daran nichts. Bei 1-MB-Uploads hält der DS bis 20/s mit (Median 0,07–0,13 s statt
   0,05 s); bei 40/s schafft DS×1 nur 32/s, DS×2 35/s, die Referenz 39,5/s.
3. **Mehrfaches Hosten liefert dieselben Ergebnisse.** In allen Läufen lagen alle bestätigten
   Objekte in beiden Zonen, die Hash-Stichproben stimmten, und das Policy-Log hatte genau einen
   Eintrag je Objekt, auch bei DS×2 ohne doppelte oder fehlende Einträge.
4. **Der Ausfall einer Instanz ist für Clients fast unsichtbar.** Bei `stop` scheiterte keine von
   3 × 1 201 Anfragen, bei `kill` eine von 3 × 1 200. HAProxy nahm die Instanz nach 5–8 s heraus und
   1,3–2,9 s nach dem Neustart wieder auf.
5. **Unter Last treten Fehler im DS auf.** Bei vielen parallelen Entscheidungen antwortet der DS mit
   HTTP 500 (DS×1 bis 16 %), weil er für jede OPA-Anfrage eine neue TCP-Verbindung öffnet und die
   lokalen Ports ausgehen. Außerdem verwirft OPA dann Decision-Logs, weil der DS sie nicht schnell
   genug annimmt.

## 2. Versuchsaufbau

| Punkt | Umsetzung |
|---|---|
| Rechner | k6, Referenzskript, DS-Instanzen, HAProxy, OPA und Postgres auf **einem** Rechner (8 Kerne, 31 GB); Verbindung zu den RGWs über LAN (laut T1 ca. 60–115 MB/s) |
| DS | Commit „Stateless DS“ (Policy-Log in Postgres), aus `compose.yml` neu gebaut am 01.12.; uvicorn mit **einem** Worker je Instanz. T1–T5 liefen mit dem Stand vom 28.11. |
| R | `t6_reference.py`: boto3 direkt an RGW Zone A, gleiche Stufen und Schlüssel, Multipart wie der DS (`max_concurrency=2`) |
| DS×1 | `compose.yml`, Container `ceph-decision-service` |
| DS×2 | `compose_ha.yml` (aus `compose.yml` erzeugt): `ceph-decision-service-1/-2` hinter HAProxy (`leastconn`, Health-Check `/health/live` alle 2 s, `fall 2 rise 2`, Wiederholung nur bei Verbindungsfehlern) |
| Ziel | Bucket `raw-primary` (Klasse `raw_primary`, repliziert nach Zone B) |
| Aufwärmen | 15 s mit 1 VU vor jeder Phase, nicht gewertet (Kaltstart, erste Sync-Policy-Prüfung) |

**Phasen** (je 3 Läufe):

| Phase | Last | Stufen |
|---|---|---|
| validate | `POST /validate-data` (DS + OPA, ohne Ceph), konstante Parallelität | 1 / 4 / 16 / 64 VUs à 120 s |
| small | `POST /upload-data`, 1 MB, feste Ankunftsrate (offene Last, max. 10 × Rate gleichzeitig, sonst verworfen) | 5 / 10 / 20 / 40 pro s à 120 s |
| large | `POST /upload-data`, 100 MB, 16 Uploads je Stufe | 1 / 4 / 8 parallel |
| failover (nur DS×2) | small mit 5/s für 240 s; nach 60 s `podman stop` bzw. `podman kill` von Instanz 1, nach 60 s wieder starten | – |

**Prüfung nach jedem Lauf** (`t6_check.py`): alle Objekte in A und B (Replikation), Anzahl gegen
erfolgreiche Uploads, Größe, SHA-256-Stichprobe (20 je Zone, Hash im Schlüssel), Policy-Log
(`source = pep_enforcement`) genau ein Eintrag je Objekt. Danach Aufräumen aller `t6_*`-Objekte.

**Durchsatz:** Bei Raten- und VU-Stufen bezogen auf die eingestellte Dauer (120 s), bei `large`
auf die gemessene Dauer (erste Anfrage bis letzte Antwort).

## 3. Ergebnisse

Median über 3 Läufe (Min–Max). Latenz = Antwortzeit je Anfrage aus Sicht des Clients.

### 3.1 Entscheidungspfad (validate)

| VUs | DS×1 Anfr./s | DS×2 Anfr./s | Faktor | Latenz Median DS×1 / DS×2 | p95 DS×1 / DS×2 | HTTP 500 DS×1 / DS×2 |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 315 (300–342) | 373 (373–378) | 1,2 | 3 / 3 ms | 5 / 3 ms | 0 / 0 % |
| 4 | 236 (114–494) | 660 (549–676) | 2,8 | 11 / 5 ms | 44 / 8 ms | 0 (0–4,7) / 0 % |
| 16 | 248 (223–360) | 262 (262–395) | 1,1 | 29 / 59 ms | 192 / 86 ms | 4,7 / 0 % |
| 64 | 364 (100–404) | **718** (615–738) | **2,0** | 104 / 63 ms | 404 / 282 ms | 11,2 / 4,3 % |

CPU (Median p50/p95 über die Läufe, 100 % = ein Kern):

| Container | DS×1 | DS×2 (je Instanz) |
|---|---|---|
| Decision Service | 104 / 208 % | 95 / 170 % |
| OPA | 45 / 61 % | 82 / 107 % |
| Postgres | 10 / 25 % | 11 / 27 % |
| HAProxy | – | 8 / 10 % |

HAProxy verteilte die Anfragen in allen drei Läufen 50/50 auf die Instanzen.

### 3.2 Upload-Pfad, 1 MB (small)

| Rate/s | R: Durchsatz / Median / p95 | DS×1: Durchsatz / Median / p95 / verworfen | DS×2: Durchsatz / Median / p95 / verworfen |
|---:|---|---|---|
| 5 | 5,0 / 0,049 / 0,08 s | 5,0 / 0,072 / 0,09 s / 0 | 5,0 / 0,073 / 0,28 s / 0 |
| 10 | 10,0 / 0,046 / 0,07 s | 9,9 / 0,073 / 0,73 s / 11 | 10,0 / 0,071 / 0,68 s / 7 |
| 20 | 20,0 / 0,047 / 4,7 s | 19,5 / 0,097 / 4,5 s / 60 | 19,4 / 0,13 / 5,3 s / 74 |
| 40 | 39,5 / 1,6 / 6,2 s / 54 verw. | **32,2** / 9,9 / 16,6 s / **935** | **35,2** / 5,6 / 12,7 s / **411** |

Fehlerrate in allen Stufen 0 %. Lastverteilung DS×2: 49–51 % je Instanz.

### 3.3 Upload-Pfad, 100 MB (large)

| parallel | R | DS×1 | DS×2 | DS×1 / R | DS×2 / R |
|---:|---:|---:|---:|---:|---:|
| 1 | 58 MB/s (57–65) | 10 MB/s (9–11) | 10 MB/s (8–10) | 18 % | 16 % |
| 4 | 93 MB/s (93–98) | 27 MB/s (26–29) | 23 MB/s (23–24) | 29 % | 24 % |
| 8 | 74 MB/s (65–79) | 40 MB/s (33–41) | 33 MB/s (32–35) | 53 % | 45 % |

Latenz je 100-MB-Upload bei 1 parallel: R 1,7 s, DS 8,5–9,1 s. CPU des DS dabei gering
(p50 ≈ 0 %, p95 10–37 %).

### 3.4 Ausfall einer Instanz (DS×2, failover)

| Lauf | Art | Fehler | HAProxy entfernt nach | wieder aufgenommen nach Start | p95 / max |
|---|---|---:|---:|---:|---|
| 1 | stop | 0 / 1 201 | 8,0 s | 1,3 s | 0,11 / 3,9 s |
| 1 | kill | 1 / 1 200 | 7,0 s | 2,9 s | 0,11 / 5,8 s |
| 2 | stop | 0 / 1 201 | – (Mitschnitt leer) | – | 0,12 / 3,8 s |
| 2 | kill | 0 / 1 200 | 8,1 s | 1,9 s | 0,35 / 13,5 s |
| 3 | stop | 0 / 1 201 | 5,0 s | 2,4 s | 0,14 / 2,1 s |
| 3 | kill | 0 / 1 200 | 8,0 s | 1,9 s | 0,13 / 3,8 s |

Alle Prüfungen ok (Objekte, Hashes, kein doppelter Policy-Log-Eintrag). Lastverteilung über den
ganzen Lauf ca. 36/64 %, da Instanz 1 60 s fehlte.

## 4. Interpretation und Auffälligkeiten

### 4.1 Entscheidungspfad: Grenze ist ein Python-Worker je Instanz

Eine Instanz bearbeitet Anfragen in einem uvicorn-Prozess. Die synchronen Endpunkte laufen in einem
Threadpool, wegen des GIL aber im Wesentlichen auf einem Kern; gemessen sind p50 ca. 100 %, p95 ca.
200 % (Spitzen durch I/O außerhalb des GIL). Eine zweite Instanz verdoppelt die verfügbare CPU, und
der Durchsatz bei 64 VUs steigt um den Faktor 2,0. Bei DS×2 nähert sich OPA mit p95 107 % der eigenen
Grenze; bei DS×3 wäre OPA vermutlich der nächste Engpass (nicht gemessen).

Die Werte schwanken bei 4 und 16 VUs stark zwischen den Läufen (DS×1 bei 4 VUs 114–494/s). Der
Einbruch bei 16 VUs, auch bei DS×2 (262/s statt erwarteter ca. 600/s), ist nicht geklärt. Weil
k6, beide DS-Instanzen, OPA und Postgres auf demselben Rechner um 8 Kerne konkurrieren, ist ein
Einfluss des Lastgenerators möglich.

### 4.2 HTTP 500: Port-Erschöpfung zwischen DS und OPA

Diagnoselauf mit mitgeschriebenem DS-Log: alle 1 007 Fehler sind
`urllib3 … NewConnectionError: [Errno 99] Cannot assign requested address` beim Aufruf von OPA.
`clients/opa.py` ruft OPA mit `requests.post()` ohne `Session` auf. Jede Entscheidung öffnet also eine
neue TCP-Verbindung; geschlossene Verbindungen bleiben ca. 60 s in TIME_WAIT. Bei mehreren hundert
Entscheidungen pro Sekunde sind die lokalen Ports erschöpft. Bei DS×2 verteilt sich das auf zwei
Container (eigene Netz-Namensräume), daher weniger Fehler (4,3 % statt 11,2 % bei 64 VUs).

Abhilfe: eine `requests.Session()` je Instanz (Verbindungen werden wiederverwendet). Bewusst nicht
vor DS×2 korrigiert, damit DS×1 und DS×2 mit demselben Code verglichen werden.

### 4.3 Große Dateien: Engpass liegt nicht an der CPU

Bei `large` ist die CPU des DS meist frei (p95 10–37 %), und eine zweite Instanz bringt keinen
Gewinn. Der Engpass liegt also im Ablauf je Upload, nicht in der Rechenleistung. Plausible Ursachen
(nicht einzeln gemessen):
- Der DS liest den ganzen Upload aus dem Multipart-Formular (`await file.read()`) in den Speicher,
  bevor er an Ceph sendet. Empfangen und Weitersenden laufen nacheinander statt überlappend.
- Das Weitersenden nutzt nur 2 parallele Multipart-Teile (`TransferConfig(max_concurrency=2)`,
  bewusst gewählt, siehe T1). R nutzt dieselbe Einstellung, erreicht aber 58 MB/s; das allein
  erklärt den Unterschied also nicht.
- Zusätzlich je Upload: Bucket-Prüfung und Sync-Policy-Prüfung über die RGW-Admin-API.

Ein Upload von 100 MB dauert über den DS ca. 9 s statt 1,7 s. Mit mehr parallelen Uploads steigt der
Durchsatz (bis 40 MB/s bei 8), bleibt aber unter der Referenz.

### 4.4 Kleine Dateien: zusätzliche Latenz und frühere Sättigung

Bis 10/s kostet der DS ca. 25 ms je Upload (0,07 statt 0,05 s im Median). Ab 20/s steigt p95 bei
allen Varianten auf 4–5 s, auch bei R; dort liegt also schon die Grenze des Testbeds (ein OSD je
Zone, gleichzeitige Replikation nach B). Bei 40/s kommen R noch 39,5/s durch, DS×1 32/s und DS×2 35/s;
die Wartezeit in k6 steigt auf 6–10 s, und es werden Anfragen verworfen (DS×1 935, DS×2 411 von 4 800).
Die zweite Instanz hilft hier nur wenig, weil Ceph selbst nahe der Grenze ist.

### 4.5 Ausfall einer Instanz

Wie in `evaluation.md` erwartet: Bei `stop` beendet uvicorn laufende Anfragen geordnet, keine Anfrage
scheitert. Bei `kill` kann eine gerade laufende Anfrage scheitern (1 Fehler in 3 Läufen). Neue
Anfragen landen in den 5–8 s, bis HAProxy die Instanz als `DOWN` markiert (laut Konfiguration
mindestens 2 × 2 s Health-Check; der Rest ist nicht aufgeschlüsselt, der Mitschnitt hat 1-s-Auflösung),
über `retry-on conn-failure` und `redispatch` auf der zweiten Instanz. Die Latenz
steigt dabei kurz (max. 2–13 s), Fehler entstehen nicht.

### 4.6 OPA verwirft Decision-Logs unter Last

OPA schickt seine nativen Decision-Logs an den DS (`/logs`). Unter Last meldet OPA
`log upload failed … timeout awaiting response headers`. Diese Einträge (`source = opa_native`) gehen
verloren. Die für die Prüfung maßgeblichen PEP-Einträge (`source = pep_enforcement`, je Upload ein
Eintrag direkt vom DS) waren vollständig. Für die Nachvollziehbarkeit (Audit) bedeutet das: Unter
Last ist nur das PEP-Log verlässlich.

## 5. Bewertung gegenüber den Anforderungen

| Kriterium (`evaluation.md`, T6) | Ergebnis |
|---|---|
| DS kein Engpass: bei großen Dateien ≥ 90 % des Referenzdurchsatzes | **nicht erfüllt** (16–53 %) |
| An der Sättigungsgrenze liegt der Engpass bei RGW/OSD | **teilweise**: bei 1 MB ab 20/s liegt die Grenze im Testbed (auch R), bei 100 MB und beim Entscheidungspfad beim DS |
| DS×2 liefert gleiche Ergebnisse (Hashes, Bucket, Policy-Log) | **erfüllt** |
| Durchsatz Entscheidungspfad DS×2/DS×1 ≥ 1,6 | **erfüllt** (2,0 bei 64 VUs) |
| Ausfall einer Instanz: nur laufende Anfragen scheitern, neue gehen ohne Unterbrechung an die zweite | **erfüllt** (stop 0, kill 1 von 3 600) |

| Anforderung | Bewertung |
|---|---|
| A1 kein Single Point of Failure im DS | **erfüllt** mit mehreren Instanzen hinter HAProxy; OPA und Postgres bleiben einfach vorhanden |
| A2 (Datenpfad) | Der DS begrenzt den Durchsatz großer Dateien auf ca. ein Fünftel bis die Hälfte der Ceph-Leistung |

Für die Limitationen:
- Der DS ist zustandslos und horizontal skalierbar, aber im Datenpfad langsamer als Ceph. Für große
  Datenmengen (Kapitel 4: z. B. Bilddaten) ist der Upload über den DS der begrenzende Faktor.
- Unter hoher Last entstehen Fehler (Port-Erschöpfung zu OPA) und Lücken im OPA-Decision-Log.
- OPA und Postgres sind gemeinsame Abhängigkeiten aller Instanzen (bei DS×2 OPA schon nahe 100 %).

Für die zukünftige Arbeit:
- `requests.Session()` für OPA (behebt HTTP 500), mehrere uvicorn-Worker je Instanz.
- Uploads streamen statt vollständig einzulesen, oder Uploads direkt an Ceph per Presigned URL
  nach der Entscheidung des DS (DS nur im Entscheidungspfad).
- Mehrere OPA-Instanzen (OPA ist zustandslos) bei mehr als zwei DS-Instanzen.

## 6. Abweichungen vom Plan

- **Parallelität bei `large`:** feste Anzahl von 16 Uploads je Stufe statt fester Dauer; sonst wären es
  bis zu 12 GB je Stufe gewesen (32 GiB je Zone).
- **Referenz R** mit eigenem Skript (boto3) statt `warp`, damit Schlüssel, Bucket und
  Multipart-Einstellungen gleich sind.
- **DS×3** nicht gemessen.
- **DS-Stand:** neuer als in T1–T5 (Commit „Stateless DS“, Policy-Log in Postgres).
- **Lastgenerator auf demselben Rechner** wie DS, OPA und Postgres (8 Kerne); die Werte sind
  deshalb eher Untergrenzen für den DS.
- **Mess-Artefakte** (im Protokoll):
  - CPU-Werte der ersten Pilotläufe unbrauchbar (`podman stats --no-stream` = Durchschnitt seit Start), behoben.
  - HAProxy-Mitschnitt in failover Lauf 2 (stop) leer, behoben.
  - stop/kill-Läufe hatten dieselbe Laufnummer: `policy_log_ohne_objekt` ≈ 1 220 in den kill-Läufen
    sind Einträge des vorherigen stop-Laufs, kein Befund; behoben (Ausfallart in der Laufkennung).

## 7. Offene Punkte

1. Optional: `requests.Session()` in `clients/opa.py` einbauen und `validate` mit DS×1 und DS×2 je
   einmal wiederholen (Nachweis, dass die HTTP 500 verschwinden und wie viel Durchsatz das bringt).
2. Optional: Ursache für `large` eingrenzen (Zeit für das Einlesen des Formulars gegenüber dem
   Weitersenden an Ceph im DS-Log messen).
3. Einbruch bei 16 VUs (validate) ungeklärt; ggf. Lastgenerator auf einem zweiten Rechner.
4. Stack zurück auf DS×1 (`compose.yml`) stellen, siehe Protokoll „Umstellung auf DS×2“.
