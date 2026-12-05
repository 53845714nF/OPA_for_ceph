# T5 – Integrität und Scrubbing (Fixity): Auswertung

Stand: 30.11.2026 · Messskript `t5_fixity.py` (evalkit) · Szenario: ein Byte eines replizierten
Testobjekts in Zone B direkt auf der Platte verfälschen (stille Korruption), dann prüfen, ob Ceph sie
erkennt und repariert und was ein Client beim Lesen bekommt

**Ergebnisdateien** (jeweils mit `_journal.csv` und `.json`; Details je Lauf unter `runs[].fixity`,
Logs unter `results/logs/`):

| Lauf | Datei | Wertung |
|---|---|---|
| Pilot, Lesen vor dem Scrub | `results/T5_zone-B_20261129-211619.csv` | nicht gewertet (Scrub/Repair liefen nicht, siehe 4.2) |
| Kontrolle `scrub-first` | `results/T5_zone-B_scrub-first_20261129-232601.csv` | Kontrolle nach Skriptänderung |
| **Serie `scrub-first`, 5 Läufe** | `results/T5_zone-B_scrub-first_20261130-010429.csv` | **gewertet** |
| **Wiederherstellung `--restore`** | `results/T5_zone-B_scrub-first_20261130-014038.csv` | **gewertet** (Wiederherstellung) |

## 1. Kernaussagen

1. **Der Deep Scrub erkennt die Verfälschung nicht.** In 5 von 5 Läufen (und in Kontrolle und
   Restore-Lauf) meldete der OSD `deep-scrub ok`, `rados list-inconsistent-obj` war leer, und
   `ceph health` zeigte keine Scrub-Fehler. Der Repair danach meldete `0 fixed`.
2. **Ceph liefert nie verfälschte Daten aus.** Beim Lesen prüft der OSD die Prüfsumme des ganzen
   Objekts (`full-object read crc != expected`) und gibt den Inhalt nicht heraus.
   Falsche Daten beim Client: **0 von 5** (insgesamt 0 von 10 Lesevorgängen über alle Läufe).
3. **Danach ist das Objekt verloren und blockiert.** Ohne zweite Kopie in der Zone (`size 1`)
   markiert der OSD das Objekt als *unfound*. Der S3-Zugriff liefert keinen Fehler, sondern hängt bis
   zum Timeout des Clients. Die PG wird `recovery_unfound`, der Cluster `HEALTH_ERR`
   (`OBJECT_UNFOUND`, `PG_DAMAGED`, `SLOW_OPS`). Auch Löschen hängt, bis das Objekt von Hand
   aufgegeben wird (`ceph pg <pg> mark_unfound_lost delete`).
4. **Die Gegenzone stellt das Objekt wieder her.** Der intakte Inhalt aus Zone A, per S3 als neue
   Version zurückgeschrieben, war danach in Zone B korrekt lesbar. Die Replikation ist hier die
   eigentliche Redundanz, nicht Ceph innerhalb der Zone.
5. **Folgerung:** Ceph-Scrubbing allein erfüllt die Fixity-Anforderung im Testbed nicht. Nötig ist
   ein anwendungsseitiger Fixity-Check (SHA-256 in beiden Zonen gegen den gespeicherten Wert,
   Wiederherstellung aus der Gegenzone), wie in `evaluation.md` als Ergänzung vorgesehen.

## 2. Versuchsaufbau

| Punkt | Umsetzung |
|---|---|
| Zonen | Zone A `192.168.178.166` (ceph1, Master), Zone B `192.168.178.170` (ceph2); je **1 OSD**, alle Pools `size 1` |
| Testobjekt | 1 MB über den DS, Klasse `raw_primary` (repliziert, versioniert, Object Lock); gewartet, bis es in beiden Zonen liegt (ca. 4 s) |
| Ort | RADOS-Datenobjekt `<marker>__:<version>_<key>` in `zone-b.rgw.buckets.data`, PG und OSD per `ceph osd map` (je Lauf eine andere PG: 7.2, 7.19, 7.18, 7.1a, 7.e) |
| Verfälschen | `noout` setzen, OSD stoppen, mit `ceph-objectstore-tool … set-bytes` Byte 524 288 (Mitte) per XOR 0xFF umkippen, OSD starten, warten bis PG `active`, `noout` entfernen |
| Reihenfolge `scrub-first` | Deep Scrub → `list_unfound` → Repair → `list_unfound` → Lesen über S3 → `list_unfound` |
| Lesen | direkt über S3 in Zone B (2 Versuche, boto3 `read_timeout` 30 s): 1 = korrekt, 0 = Lesefehler, -1 = falscher Inhalt |
| Fixity | SHA-256 in beiden Zonen gegen den Upload |
| Aufräumen | unfound-Testobjekte per `mark_unfound_lost delete` aufgeben (nur Objekte mit `_t5_` im Namen), Testobjekte löschen, PG neu scrubben, Health prüfen |

## 3. Ergebnisse

### 3.1 Serie (5 Läufe, `scrub-first`)

| Messgröße | Ergebnis | Anmerkung |
|---|---|---|
| `verfaelschung_wirksam` | 5/5 | SHA vor der Verfälschung = Upload; Verfälschung im RADOS-Objekt nachgewiesen |
| `erkannt` (Deep Scrub) | **0/5** | `rados list-inconsistent-obj` leer, OSD-Log `deep-scrub ok` |
| `erkennung_dauer` | 8,1–8,5 s (Median 8,2 s) | Dauer des angestoßenen Deep Scrubs, **nicht** Zeit bis zur Erkennung |
| `health_meldung` nach Scrub | 0/5 | nur `POOL_NO_REDUNDANCY` |
| `unfound_nach_scrub` / `_nach_reparatur` | 0/5 / 0/5 | Scrub und Repair rühren das Objekt nicht an |
| `repariert` | 5/5 = 1 | **irreführend**: heißt nur „nicht als inkonsistent gelistet“; Repair meldete `0 fixed` |
| `reparatur_dauer` | 8,2–8,4 s | |
| `lesen_nach_reparatur` | **0** (5/5 Lesefehler) | `ReadTimeoutError`, ca. 2 min für 2 Versuche |
| `unfound_nach_lesen` | **5/5** | erst das Lesen macht das Objekt *unfound* |
| `falsche_daten_ausgeliefert` | **0/5** | |
| `hash_fehler` / `hash_lesefehler` | 0 / 1 je Lauf | Zone A korrekt, Zone B nicht lesbar (Timeout) |
| `unfound_aufgeloest` | 5/5 | automatisch im Aufräumen |
| `health_bereinigt` | 5/5 | danach keine Scrub-Fehler, kein `noout` |

Alle fünf Läufe verhalten sich identisch; ein Lauf dauerte ca. 7 min, davon ca. 4 min Timeouts beim
Lesen und bei der Hash-Prüfung.

### 3.2 Wiederherstellung (`--restore`, 1 Lauf)

Bis zum Lesen wie in der Serie (Scrub ohne Befund, Lesen → unfound). Danach:

| Messgröße | Ergebnis |
|---|---|
| `wiederhergestellt` | 1 (Inhalt aus Zone A als neue Version nach Zone B geschrieben) |
| `lesen_nach_wiederherstellung` | 1 (korrekter Inhalt) |

Die neue Version liegt in einem neuen RADOS-Objekt und ist damit unabhängig vom verfälschten.
Die alte, unfound gewordene Version bleibt bis zum `mark_unfound_lost` in der PG und hält den Cluster
im `HEALTH_ERR`.

### 3.3 Pilot (Lesen vor dem Scrub)

Das erste Lesen direkt nach der Verfälschung führte sofort zu *unfound*. Der danach angestoßene
Deep Scrub und der Repair liefen auf der beschädigten PG nicht mehr (`Scrub lief nicht`). Health:
`OBJECT_UNFOUND`, `PG_DAMAGED`, `PG_DEGRADED`, `SLOW_OPS`. Falsche Daten: 0 von 3 Lesevorgängen.
Das Aufräumen hing ca. 50 min am Löschen des Objekts, bis es von Hand aufgegeben wurde.

## 4. Interpretation und Auffälligkeiten

### 4.1 Warum der Scrub nichts findet (Vermutung, nicht geklärt)

Ceph kennt zwei Prüfsummen:
- **BlueStore-Prüfsummen** je Datenblock (crc32c). `ceph-objectstore-tool set-bytes` schreibt über
  BlueStore und berechnet sie dabei neu; aus Sicht von BlueStore sind die Daten also gültig.
- **Daten-Digest im `object_info`** der RADOS-Ebene (über das ganze Objekt). Er stammt vom
  Schreiben durch RGW und passt nach der Verfälschung nicht mehr.

Der Lesepfad vergleicht beim Lesen des ganzen Objekts den Daten-Digest und erkennt den Fehler. Der
Deep Scrub tut das mit nur einer Kopie offenbar nicht oder meldet es nicht. Vermutlich vergleicht er
vor allem die Kopien untereinander, und bei einer einzigen Kopie gibt es nichts zu vergleichen. Das
ist nicht im Ceph-Quellcode nachgeprüft. Ebenso offen ist, ob der Scrub mit `size ≥ 2` die
Verfälschung erkennen und aus der zweiten Kopie reparieren würde. Das Testbed hat je Zone nur einen
OSD und kann das nicht messen.

Die Methode verfälscht also „hinter“ BlueStore, nicht auf Ebene der Platte. Echte Bitfehler der
Platte würden dagegen die BlueStore-Prüfsummen verletzen und vermutlich anders auffallen (Lesefehler
in BlueStore). Für die Arbeit bedeutet das: Der Test zeigt eine Korruption, die die Ebene unter
RADOS für gültig hält, etwa durch einen Software- oder Firmwarefehler.

### 4.2 Lesen: sicher, aber nicht verfügbar

Ceph verhält sich hier **sicher** (keine falschen Daten), aber **nicht verfügbar**:
- Der OSD erkennt `full-object read crc != expected`, hat aber keine zweite Kopie und markiert das
  Objekt als *missing*, dann *unfound*.
- Zugriffe auf ein *unfound*-Objekt werden in Ceph nicht abgelehnt, sondern warten, bis das Objekt
  wieder auftaucht. RGW hängt mit, der Client bekommt nur einen Timeout (`ReadTimeoutError`), keinen
  HTTP-Fehler.
- Der Zustand löst sich nicht von selbst. Ohne Eingriff bleiben die PG `recovery_unfound` und der
  Cluster `HEALTH_ERR`, und auch das Löschen des Objekts hängt (Pilot: ca. 50 min bis zum Eingriff).
- Andere Objekte derselben PG blieben im Test lesbar (Aufräumen und Neu-Scrub liefen durch).

Für einen Archivbetrieb heißt das: Eine still verfälschte Datei fällt erst auf, wenn jemand sie liest,
und dann als hängender Zugriff, der einen Eingriff durch Administratoren braucht.

### 4.3 Messgrößen mit eingeschränkter Aussage

- **`repariert`** misst „nicht in `list-inconsistent-obj`“. Da der Scrub nichts gefunden hat, ist der
  Wert immer 1 und sagt nichts über eine Reparatur aus. In der Arbeit nicht als Reparaturquote
  verwenden.
- **`erkennung_dauer`** ist die Dauer des Scrubs (ca. 8 s für die PG). Eine Zeit bis zur Erkennung gibt
  es nicht, weil nichts erkannt wurde. Im Restore-Lauf dauerte der Scrub einmal 14,4 s (ein
  Wartezyklus mehr, 5-s-Abfrage).
- **`health_meldung`** wurde direkt nach dem Scrub gemessen, also vor dem Lesen. Der
  `HEALTH_ERR`-Zustand nach dem Lesen steht nur im Pilot (3.3) und in `unfound_nach_lesen`.

### 4.4 Ablauf nach dem Pilot geändert

Im Pilot stand das Lesen vor dem Scrub. Das erste Lesen machte das Objekt unfound, danach liefen
Scrub und Repair nicht. Für die Serie wurde die Reihenfolge `--order scrub-first` eingeführt (erst
Scrub und Repair, dann Lesen). So ließ sich zeigen, dass der Scrub die Verfälschung auch auf einer
unbeschädigten PG nicht findet. Zusätzlich prüft das Skript nach jedem Schritt `list_unfound` und gibt
unfound-Testobjekte im Aufräumen automatisch auf.

## 5. Bewertung gegenüber den Anforderungen

| Kriterium (`evaluation.md`, A3) | Ergebnis |
|---|---|
| Korruption wird erkannt | **nicht erfüllt** durch den Deep Scrub (0/5); erkannt erst beim Lesen, dann aber zuverlässig (5/5) |
| Korruption wird repariert | **nicht erfüllt** durch Ceph (`size 1`, keine zweite Kopie); **erfüllt** über die Gegenzone (Restore-Lauf) |
| Client erhält zu keinem Zeitpunkt verfälschte Daten | **erfüllt** (0 falsche Inhalte über alle Läufe) |
| Objekt bleibt lesbar | **nicht erfüllt**: Zugriffe hängen bis zum Timeout, Eingriff von Hand nötig |
| Anwendungsseitiger Fixity-Check (Ergänzung) | Ansatz bestätigt: SHA-256 erkennt den Fehler in Zone B, Zone A ist intakt und dient als Quelle der Wiederherstellung. Ein periodisches Prüfskript ist **noch nicht gebaut** |

Gesamt: **A3 teilweise erfüllt.** Die Integrität der ausgelieferten Daten ist gesichert, die Erkennung
und Reparatur im Hintergrund leistet Ceph im Testbed aber nicht.

Für die Limitationen:
- Mit `size 1` je Zone ist Ceph-Scrubbing als Fixity-Mechanismus wirkungslos. Erst ein Lesezugriff
  deckt die Verfälschung auf, und dann ist das Objekt in der Zone verloren.
- Die Wiederherstellung aus der Gegenzone funktioniert, setzt aber voraus, dass jemand den Fehler
  bemerkt und das Objekt von Hand (oder per Skript) zurückschreibt und das unfound-Objekt aufgibt.
- Die Ergebnisse gelten für Korruption unterhalb von RADOS, aber oberhalb der BlueStore-Prüfsummen
  (siehe 4.1). Bitfehler der Platte wurden nicht nachgestellt.

Für die zukünftige Arbeit:
- Anwendungsseitiger Fixity-Check, der regelmäßig alle Objekte in beiden Zonen gegen den gespeicherten
  SHA-256 prüft, Abweichungen meldet und aus der intakten Zone wiederherstellt.
- Leselast für den Check bedenken: Gerade das Lesen macht ein verfälschtes Objekt *unfound*. Der
  Check muss mit hängenden Zugriffen rechnen (Timeout als Befund werten) und das Aufgeben des Objekts
  (`mark_unfound_lost`) mit einplanen.
- Produktiv mehrere OSDs je Zone und `size ≥ 2`, damit Ceph innerhalb der Zone reparieren kann.

## 6. Abweichungen vom Plan

- **Replikat:** `evaluation.md` sieht vor, „auf einem OSD-Replikat“ zu verfälschen. Im Testbed gibt
  es je Zone nur eine Kopie, verfälscht wurde also die einzige.
- **Erwartung:** Vorab wurde angenommen, dass der Deep Scrub den Daten-Digest prüft und die
  Verfälschung meldet (`t5/Protokoll.md`, „Erwartung bei size 1“). Das trat nicht ein.
- **Scrub-Intervall:** Nur der manuell angestoßene Deep Scrub wurde gemessen. Der Vergleich mit dem
  Standard-Intervall (`osd_deep_scrub_interval`, 7 Tage) entfällt, da schon der manuelle Scrub nichts
  findet.
- **Reihenfolge:** nach dem Pilot `scrub-first` (siehe 4.4).
- **Zone:** nur Zone B. Zone A (Master) wurde nicht verfälscht, da während des OSD-Stopps alle
  Metadaten-Operationen beider Zonen ausfallen würden.

## 7. Offene Punkte

1. Optional: Im Ceph-Quellcode (Scrub-Backend, Vergleich des `data_digest`) nachsehen, warum der Deep
   Scrub mit einer Kopie den Digest nicht meldet, damit 4.1 keine Vermutung mehr ist.
2. Optional: anwendungsseitigen Fixity-Check als Skript bauen (Ergänzung aus `evaluation.md`), gegen
   das hier verfälschte Szenario testen und die Laufzeit für den Gesamtbestand abschätzen.
3. Nicht messbar im Testbed: Verhalten mit `size ≥ 2` (zweiter OSD je Zone nötig).
