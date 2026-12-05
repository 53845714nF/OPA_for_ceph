# T2 – Netzwerkpartition: Auswertung

Stand: 28.11.2026 · Messskript `t2_partition.py` (evalkit) · Szenario: **Zone A und Zone B für
300 s voneinander getrennt**, Clients und Decision Service erreichen beide Zonen weiter · 5 Läufe
mit je 6 Konflikten

**Ergebnisdateien:**
- `results/T2_300s_20261128-140134.csv` – Serie (gewertet)
- `results/T2_120s_20261128-131349.csv` – Pilot (120 s, 4 Konflikte; nur für 4.1 herangezogen)

(jeweils mit `_journal.csv` und `.json`, dort Zeitachse und alle Versionen der Konflikt-Schlüssel)

## 1. Kernaussagen

1. **Beide Seiten bleiben während der Partition voll schreibbar.** Je ca. 600 Uploads pro Lauf und
   Seite über den DS, 0 % Fehler, kein Failover, Median 0,07 s auf beiden Seiten.
2. **Nach der Heilung geht nichts verloren.** In allen Läufen lagen alle 1 192 Objekte in beiden
   Zonen, mit korrektem SHA-256. Keine Sync-Fehler, keine Souveränitätsverstöße (0 von 132).
3. **Konflikte führen nicht zu Datenverlust.** In allen 30 Konflikten blieben beide Inhalte als
   Versionen erhalten, und beide Zonen nennen dieselbe latest-Version.
4. **Welche Version gewinnt, hängt nicht vom Zeitpunkt ab, sondern von der Version-ID.** latest war
   in allen 34 Konflikten (Serie und Pilot) die Version mit der alphabetisch kleineren
   `version_id`. Der später geschriebene Inhalt gewann nur in 16 von 30 Fällen, Zone A und Zone B je
   15-mal. Für Clients ist das Ergebnis damit praktisch zufällig. Die Annahme aus `evaluation.md`
   („Ceph löst Konflikte nach dem Zeitstempel der letzten Änderung auf“) trifft für versionierte
   Buckets nicht zu.
5. **Der Abgleich beginnt sofort und ist nach knapp einer Minute fertig.** Der Sync läuft 2–11 s
   nach der Heilung wieder an. Alle Objekte liegen nach 48 s (Median) in beiden Zonen, der
   Sync-Status meldet nach 58 s „caught up“.
6. **Bucket anlegen geht nur auf der Master-Seite, und ein „Fehler“ in B ist nicht endgültig.** In B
   scheitert es in allen Läufen erst nach 60 s Timeout. In der Serie (300 s Partition) entsteht der
   Bucket auch danach nicht. Im Pilot (120 s) hat RGW die Anfrage aber gehalten und den Bucket 24 s
   nach der Heilung doch angelegt, obwohl der Client einen Fehler erhalten hatte (siehe 4.3).

## 2. Versuchsaufbau

| Punkt | Umsetzung |
|---|---|
| Zonen | Zone A `192.168.178.166` (ceph1, Master), Zone B `192.168.178.170` (ceph2), RGW-Multisite, LAN ohne netem |
| Partition | `iptables` auf beiden Hosts verwirft nur den Verkehr A ↔ B; vorher/nachher per TCP geprüft (`partition_wirksam` = 1 in allen Läufen) |
| Schreiben | über den DS, Autor `T2-Messskript` → Zone A, Autor `Ali` → Zone B (Policy `primary_zone`); vor jedem Lauf per Routing-Upload geprüft |
| Grundlast | je Seite 2 Uploads/s à 0,1 MB, jede 10. in `metadata_manifests` (nicht repliziert); 30 s vor der Partition |
| Konflikte | 6 Schlüssel je Lauf in `raw_primary` (versioniert durch Object Lock), je einmal über A und über B, Abstand 2 s, abwechselnd A zuerst / B zuerst, über die Partition verteilt |
| Bucket | während der Partition je ein Bucket über den RGW von A und von B; nach dem Abgleich geprüft, ob er existiert |
| Ablauf je Lauf | Aufräumen, Sync abwarten, Preflight → Routing → 30 s Grundlast → 300 s Partition → Heilung → Abgleich → Versionen der Konflikte → SHA-256, Souveränität, Sync-Fehlerliste |

Zusätzlich zu den Messgrößen aus dem Pilot misst die Serie:

| Messgröße | Bedeutung |
|---|---|
| `sync_anlauf_a_b` / `_b_a` | Heilung → erstes während der Partition geschriebenes Objekt ist in der anderen Zone sichtbar (Stichprobe 20 Objekte, Abfrage 1 s) |
| `bucket_nach_heilung_a` / `_b` | der während der Partition angefragte Bucket existiert nach dem Abgleich |

## 3. Ergebnisse

Median (Min–Max) über 5 Läufe.

### 3.1 Verfügbarkeit während der Partition

| Seite | Uploads je Lauf | Fehler | Failover | Upload Median | Bucket anlegen | Bucket nach Heilung |
|---|---:|---:|---:|---:|---|---|
| A (Master) | 600 | 0 % | 0 % | 0,07 s | ok (0,09–0,12 s) | in A und B |
| B | 600 | 0 % | 0 % | 0,07 s | **fehlgeschlagen** (`ReadTimeout` nach 60 s, 5/5) | in keiner Zone (Pilot: nachträglich angelegt, 4.3) |

### 3.2 Abgleich nach der Heilung

| Messgröße | Median | Min–Max |
|---|---:|---:|
| `sync_anlauf_b_a` | 3,4 s | 1,9–4,6 s |
| `sync_anlauf_a_b` | 5,6 s | 5,2–10,6 s |
| `konvergenz_objekte` (1 192 Objekte, ca. 120 MB) | **48,1 s** | 41,2–49,3 s |
| `konvergenz_sync` | 58,4 s | 57,2–71,2 s |
| `konvergenz_konflikte` | 58,6 s | 57,4–71,5 s |

`objekte_verloren`, `hash_fehler`, `hash_lesefehler`, `sync_fehler_a/_b` und
`souveraenitaet_verstoesse` = 0 in allen Läufen.

### 3.3 Konflikte

| | Serie (30) | Pilot (4) |
|---|---:|---:|
| beide Inhalte als Version erhalten | 30 | 4 |
| gleiche latest-Version in beiden Zonen | 30 | 4 |
| verlorene Versionen | 0 | 0 |
| latest = später geschriebener Inhalt | 16 | 2 |
| latest = Inhalt aus Zone A / Zone B | 15 / 15 | 2 / 2 |
| **latest = Version mit kleinerer `version_id`** | **30** | **4** |

`konflikte_neuere_gewinnt` je Lauf: 3, 2, 3, 4, 4.

## 4. Interpretation und Auffälligkeiten

### 4.1 Konfliktauflösung: kleinere Version-ID gewinnt

- In allen 34 Konflikten ist latest in beiden Zonen die Version, deren `version_id` als Zeichenkette
  kleiner ist. Weder der Zeitpunkt (`last_modified`), noch die Zone, noch die Reihenfolge erklären
  das Ergebnis, denn diese stimmen jeweils nur in ca. der Hälfte der Fälle.
- Zufällig ist dieses Muster nicht: Bei 34 unabhängigen Fällen wäre die Wahrscheinlichkeit dafür
  2⁻³⁴.
- Deutung: Beide Zonen legen ihre Version während der Partition unabhängig an. Nach der Heilung
  bekommen beide Versionen offenbar denselben Rang (z. B. dieselbe Epoche im Bucket-Index), und RGW
  entscheidet dann über einen festen Vergleich der Version-ID. Das erklärt, warum beide Zonen sich
  einig sind. Den Mechanismus im Ceph-Quellcode (`cls_rgw`, OLH) habe ich nicht geprüft, er ist
  eine Vermutung.
- RGW erzeugt Version-IDs zufällig. Für Anwendungen ist der Gewinner damit **deterministisch, aber
  nicht vorhersagbar**, im Ergebnis ein Münzwurf (16/30 später geschrieben, 15/15 je Zone).
- Bewertung: Es geht kein Inhalt still verloren, die überschriebene Version bleibt abrufbar (das
  Erfolgskriterium ist erfüllt). Wer nach einer Partition den zuletzt geschriebenen Inhalt braucht,
  darf sich aber nicht auf latest verlassen, sondern muss die Versionen nach `last_modified`
  auswerten. Das gehört in die Limitationen.
- Geltungsbereich: versionierte Buckets. Das sind im System alle Datenklassen, weil alle Object
  Lock haben (siehe 6).

### 4.2 Abgleich: kein verzögerter Neustart des Sync

- Der Sync läuft 2–11 s nach der Heilung wieder an, in Richtung B → A etwas schneller als A → B.
  Die Vermutung aus dem Pilot, RGW warte nach vielen gescheiterten Versuchen immer länger bis zum
  nächsten Versuch, ist damit **widerlegt**.
- Von 300 s Partition mussten ca. 1 200 kleine Objekte in beide Richtungen nachgeholt werden. Das
  dauerte nach dem Anlaufen noch ca. 40 s, also rund 25–30 Objekte/s. Bei so kleinen Objekten (0,1 MB)
  hängt die Zeit vermutlich von der Objektanzahl ab, nicht von der Datenmenge (vgl. T1, 4.2).
- `konvergenz_sync` und `konvergenz_konflikte` liegen ca. 10 s über `konvergenz_objekte` und
  fallen fast zusammen: Die Konflikt-Versionen sind gleichzeitig mit dem Sync-Status abgeglichen.
- Der Pilot (120 s Partition, 544 Objekte) brauchte mit 89 s fast doppelt so lange wie die Serie mit
  mehr Objekten. Ein Anlauf-Wert fehlt dort. Die Ursache ist nicht geklärt; der Pilot wird nicht
  gewertet.

### 4.3 Metadaten-Operationen

- In Zone B ohne erreichbaren Master scheitert das Anlegen eines Buckets in allen Läufen. RGW
  meldet den Fehler aber nicht, sondern der Client wartet, bis sein eigener Timeout (60 s) greift.
  Metadaten-Operationen blockieren während einer Partition also, statt schnell zu scheitern.
- In der Serie entsteht der Bucket auch nach der Heilung nicht (`bucket_nach_heilung_b` = 0 in
  5/5 Läufen; er lag auch beim Aufräumen nicht vor).
- **Im Pilot dagegen doch:** Der Bucket `t2-meta-20261128-131349-01-b` existierte am 28.11. noch in
  beiden Zonen (der Pilot prüfte das noch nicht und räumte ihn nicht auf). Laut `CreationDate`
  entstand er um 12:17:34 UTC. Angefragt wurde er bei Beginn der Partition (ca. 12:15:10 UTC), die
  Heilung war um 12:17:10 UTC, der Client hatte nach 60 s einen `ReadTimeout` erhalten.
- Deutung: RGW in B leitet die Anfrage an den Master weiter und hält sie, auch nachdem der Client
  aufgegeben hat. Ist der Master innerhalb einer gewissen Zeit wieder erreichbar (im Pilot nach ca.
  120 s), wird die Operation nachträglich ausgeführt; bei 300 s Partition gibt RGW vorher auf. Die
  genaue Grenze ist nicht gemessen.
- Für Anwendungen heißt das: Eine Metadaten-Operation, die während einer Partition mit Timeout
  scheitert, ist **nicht sicher fehlgeschlagen**. Sie kann nach der Heilung noch wirksam werden. Ein
  Client, der den Fehler meldet oder anders weiterarbeitet, hat dann einen falschen Stand. Das gehört
  in die Limitationen. Wiederholte Anfragen sollten idempotent sein (Bucket anlegen ist das bei
  RGW: ein zweites Anlegen desselben Namens durch denselben Besitzer schadet nicht).
- Der in A angelegte Bucket ist nach der Heilung auch in B vorhanden (Metadaten-Sync).
- In Zone A meldet RGW `500 Internal Server Error`, legt den Bucket aber an. Das ist ein bekanntes
  Verhalten bei System-Usern (`evalkit/s3.py`, `_check_bucket_after_error`) und trat auch in T1
  ohne Partition auf.

## 5. Bewertung gegenüber den Anforderungen

| Kriterium (`evaluation.md`) | Bewertung | Begründung |
|---|---|---|
| Beide Seiten bleiben schreibbar | **erfüllt** (Datenpfad) | 0 % Fehler auf beiden Seiten; Metadaten-Operationen nur auf der Master-Seite |
| Metadaten-Operationen ohne Master | **Limitation** | blockieren 60 s statt schnell zu scheitern; können nach der Heilung trotz Fehlermeldung noch wirksam werden (Pilot, 4.3) |
| Zonen nach dem Abgleich konsistent | **erfüllt** | alle Objekte und Konflikt-Versionen in beiden Zonen gleich, nach ca. 1 min |
| Kein stiller Datenverlust bei Konflikten | **erfüllt** | 30/30 beide Versionen erhalten, 0 verloren |
| Welche Version gewinnt | **dokumentiert, Limitation** | kleinere Version-ID, nicht der neuere Zeitstempel; für Clients nicht vorhersagbar |
| A2 Abgleich ohne Eingriff | **erfüllt** | Sync läuft nach 2–11 s selbst an |

## 6. Abweichungen vom Plan

- **Zeitstempel-Annahme:** `evaluation.md` geht davon aus, dass Ceph Konflikte nach dem Zeitstempel
  der letzten Änderung auflöst. Für versionierte Buckets ist das widerlegt (4.1). Die Aussage in
  `evaluation.md` ist angepasst (28.11.).
- **Nur versionierte Buckets getestet, mit Absicht:** Im System haben alle Datenklassen Object Lock
  und damit Versionierung. Am 28.11. geprüft (`get_bucket_versioning`,
  `get_object_lock_configuration`, beide Zonen): `raw-primary`, `curated-master`,
  `metadata-manifests` und `sensitive-restricted` sind alle `Enabled`/`Enabled` (ohne
  Default-Retention). Ein nicht versionierter Bucket, in dem ein Konflikt eine Version still
  überschreiben könnte, kommt im System nicht vor und wird deshalb nicht getestet. Kommt später eine
  Klasse ohne Object Lock hinzu, gilt die Aussage aus 4.1 für sie nicht.
- **Variante mit verstellter Uhr:** nicht durchgeführt. Sie soll zeigen, wie die Auflösung nach
  Zeitstempel von der Uhr abhängt. Bei versionierten Buckets entscheidet `last_modified` aber nicht
  über den Gewinner (4.1), eine verstellte Uhr kann das Ergebnis also nicht beeinflussen. Da es im
  System nur versionierte Buckets gibt, entfällt die Variante.

## 7. Offene Punkte

1. Optional: Grenze messen, bis zu der RGW eine gehaltene Metadaten-Operation nach der Heilung noch
   ausführt (4.3), z. B. Läufe mit 60/120/180 s Partition und `bucket_nach_heilung_b`.
2. Optional: Mechanismus der Version-ID-Regel im Ceph-Quellcode (`cls_rgw`, OLH-Epoche) belegen.
3. ~~`evaluation.md`, T2: Satz zur Konfliktauflösung nach Zeitstempel korrigieren.~~ Erledigt (28.11.).
