# Evaluation – Testkatalog

Dieser Katalog beschreibt Tests, mit denen sich die Anforderungen A1–A4 (Tabelle `tab:anforderungen`) 
und die offenen TODOs aus Abschnitt 7.1 belegen lassen.
Jeder Test nennt Ziel, Aufbau, Durchführung, Messgrößen und ein Erfolgskriterium.

---

## 0. Testumgebung und Konventionen

**Aufbau (wie in 7.1):**
- Zwei Ceph-Cluster (Ceph 18.2.8 reef) als Multi-Site-Verbund: Zone A (primär/Master-Zone) und Zone B (sekundär), je ein RGW
- Decision Service (OPA for Ceph v1.0.0), OPA, authentik und Webclient
- Testdaten: synthetische Dateien fester Größe (1 MB, 10 MB, 100 MB)

**Werkzeuge:**
| Zweck | Werkzeug |
|---|---|
| Netzwerkstörung | `tc netem` (Latenz, Verlust, Bandbreite), `iptables`/`nftables` (Partition) |
| Ausfall | `virsh destroy` / Strom trennen (hart), `reboot` (weich), `systemctl stop` / `ceph orch daemon stop` |
| S3-Zugriff | `aws s3api` / `s3cmd` gegen Decision Service bzw. RGW |
| Last | `warp` (S3-Benchmark), `k6` oder `locust` (HTTP gegen Decision Service) |
| Sync-Status | `radosgw-admin sync status`, `radosgw-admin bucket sync status --bucket=<b>` |
| Policies | `opa test`, OPA Decision Logs |

**Konventionen:**
- Jeder Test wird **mindestens 5 mal** wiederholt. Angegeben werden Median, p95 und Min/Max.
- Uhren beider Standorte per NTP/chrony synchronisieren, sonst sind Zeitmessungen über Standorte hinweg wertlos. Den Offset vor jedem Lauf protokollieren (`chronyc tracking`).
- Jede Datei bekommt beim Upload eine SHA-256-Prüfsumme in den Metadaten (`x-amz-meta-sha256`), damit die Integrität unabhängig von Ceph geprüft werden kann.
- Pro Lauf werden die Ausgabe von `radosgw-admin sync status`, die Logs des Decision Service und die OPA Decision Logs gesichert.

---

## 1. Übersicht

| ID | Test | Anforderung | TODO aus 7.1 | Priorität |
|---|---|---|---|---|
| T1 | Standortausfall und Wiederherstellungszeit | A1, A2 | Wiederherstellungszeit | hoch |
| T2 | Netzwerkpartition mit Schreibzugriff auf beiden Seiten | A2 | Auf beide Seiten schreiben | hoch |
| T3 | Replikationslatenz | A2, A3 | Replikationslatenz | hoch |
| T4 | Intermittierende Verbindung (Flapping, schlechte Leitung) | A2 | – | mittel |
| T5 | Integrität und Scrubbing (Fixity) | A3 | – | mittel |
| T6 | Decision Service: Durchsatz und horizontale Skalierung | A1, A2 | – | mittel |

---

## 2. Testfälle

### T1 – Standortausfall und Wiederherstellungszeit

**Ziel:** Weiterbetrieb bei Ausfall eines Standorts (A1) und die Zeit bis zum vollständigen Abgleich nach dessen Rückkehr. Das erweitert das bestehende Experiment aus 7.1.

**Durchführung:**
1. Unter Grundlast (z. B. 5 Uploads/s über `k6`) Zone A ausfallen lassen, in zwei Varianten:
   - **weich:** geordneter Reboot (wie bisher in 7.1)
   - **hart:** `virsh destroy` bzw. Strom trennen. Das entspricht den Szenarien aus Kapitel 4 (Flut, Stromausfall) besser.
2. Während des Ausfalls Schreib- und Lesezugriffe auf Zone B protokollieren.
3. Zone A wieder starten und die Verbindung herstellen.
4. Messen, bis `radosgw-admin sync status` in beiden Zonen „data is caught up with source“ meldet und alle Hashes übereinstimmen.

**Messgrößen:**
- Fehlerrate der Client-Anfragen während des Ausfalls
- Zeit bis zur Wiederaufnahme von Schreibzugriffen in Zone B. Hinweis: Fällt die **Master-Zone** aus, sind Metadaten-Operationen wie das Anlegen von Buckets ohne Master-Wechsel (`radosgw-admin zone modify --master`) nicht möglich. Das sollte explizit getestet und dokumentiert werden.
- **Wiederherstellungszeit (RTO):** Zeit von der Rückkehr der Verbindung bis zum vollständigen Abgleich, abhängig von der Datenmenge, die während des Ausfalls geschrieben wurde (z. B. 100 MB, 1 GB, 10 GB)
- **Datenverlust (RPO):** Anzahl der bestätigten Uploads, die nach dem harten Ausfall nirgends mehr vorhanden sind

**Erfolgskriterium:** Zone B nimmt während des Ausfalls Schreibzugriffe an. Nach der Rückkehr gleichen sich beide Zonen ohne manuellen Eingriff an. Bei replizierten Klassen gehen keine bestätigten Uploads verloren, die vor dem Ausfall bereits synchronisiert waren.

---

### T2 – Netzwerkpartition mit Schreibzugriff auf beiden Seiten

**Ziel:** Verhalten bei einer echten Partition, in der beide Standorte weiterlaufen und unabhängig voneinander beschrieben werden (A2, CAP-Abwägung aus Kapitel 4).

**Durchführung:**
1. Partition erzeugen, ohne Knoten abzuschalten:
   `iptables -A INPUT -s <IP Zone B> -j DROP` und `iptables -A OUTPUT -d <IP Zone B> -j DROP` (auf beiden Seiten spiegelbildlich)
2. Während der Partition:
   - unterschiedliche neue Objekte in Zone A und Zone B schreiben
   - **dasselbe Objekt** (gleicher Key) in beiden Zonen mit unterschiedlichem Inhalt schreiben (Konfliktfall)
3. Partition aufheben und den Abgleich abwarten.

**Messgrößen:**
- Sind alle während der Partition geschriebenen Objekte danach in beiden Zonen vorhanden (sofern die Policy Replikation vorsieht)?
- Konfliktfall: Welche Version gewinnt? Bleiben bei aktivierter Versionierung beide Versionen erhalten? Ursprünglich angenommen war, dass Ceph Konflikte nach dem Zeitstempel der letzten Änderung auflöst. Für versionierte Buckets trifft das nach T2 nicht zu: Beide Versionen bleiben erhalten, latest wird in beiden Zonen die Version mit der kleineren Version-ID (34 von 34 Konflikten), unabhängig von `last_modified` (siehe `t2/Auswertung.md`, 4.1).
- Zeit bis zur Konvergenz

**Erfolgskriterium:** Beide Seiten bleiben schreibbar. Nach dem Abgleich sind die Zonen konsistent. Konflikte führen nicht zu stillem Datenverlust; mit Versionierung bleibt die überschriebene Version abrufbar. Geht eine Version verloren, gehört das als Ergebnis in die Limitationen.

**Variante:** Den Test mit absichtlich verstellter Uhr (Offset von einigen Sekunden) wiederholen, um zu zeigen, wie die Auflösung nach Zeitstempel von der Zeitsynchronisation abhängt. *Entfällt:* Alle Datenklassen haben Object Lock und sind damit versioniert. Dort entscheidet der Zeitstempel nicht über den Gewinner, eine verstellte Uhr kann das Ergebnis also nicht beeinflussen (siehe `t2/Auswertung.md`, 6).

---

### T3 – Replikationslatenz

**Ziel:** Bestimmen, wie lange ein Objekt braucht, bis es nach dem Upload in Zone A in Zone B lesbar ist. Diese Zeit ist das Verlustfenster bei asynchroner Replikation (vgl. Kapitel 4, „Vermeidung von Datenverlust“).

**Durchführung:**
1. Zeitstempel t0 nehmen und das Objekt über den Decision Service nach Zone A hochladen (Klasse „Roh-/Primärdaten“ oder „Master“, also mit Replikation).
2. Zone B in kurzen Abständen abfragen (`head-object`, z. B. alle 100 ms), bis das Objekt vorhanden ist und der Hash stimmt. Diesen Zeitpunkt als t1 nehmen.
3. Latenz = t1 − t0. Für alle Dateigrößen und für drei Netzprofile messen:
   - LAN (ohne Störung)
   - WAN: `tc qdisc add dev <if> root netem delay 100ms 20ms`
   - Schlechte Leitung: `tc qdisc add dev <if> root netem delay 300ms loss 2% rate 2mbit`

**Messgrößen:** Latenz (Median, p95) je Dateigröße und Netzprofil, zusätzlich die Zahl der Shards, die laut `sync status` hinterherhängen („behind shards“).

**Erfolgskriterium:** Es gibt keinen festen Grenzwert. Ziel ist eine Charakterisierung, z. B. „Bei 2 Mbit/s liegt das Verlustfenster für 100-MB-Masterdaten bei ca. X min.“ Daraus lässt sich ableiten, wie groß das Risiko für A3 ist.

**Darstellung:** Liniendiagramm Latenz über Dateigröße, eine Linie je Netzprofil.

---

### T4 – Intermittierende Verbindung

**Ziel:** Realistische Bedingungen aus Kapitel 4 nachbilden. Gemeint sind wiederholte, kurze Unterbrechungen und schlechte Leitungen, nicht ein einzelner, sauberer Ausfall.

**Durchführung:**
1. **Flapping:** Ein Skript schaltet die Verbindung zwischen den Zonen über mehrere Stunden periodisch an und aus (z. B. 60 s an, 120 s aus, mit zufälliger Streuung).
2. Parallel laufen dauerhaft Uploads gemischter Größe.
3. Variante mit `netem loss 10%`, `delay 500ms` und `rate 512kbit` (vgl. Bandbreiten in Krisenregionen).
4. Am Ende die Verbindung stabil herstellen und die Konvergenz abwarten.

**Messgrößen:** Anzahl bestätigter Uploads im Vergleich zu den am Ende in beiden Zonen vorhandenen Objekten, abgebrochene Multipart-Uploads, Fehler im Sync-Log (`radosgw-admin sync error list`), Zeit bis zur Konvergenz.

**Erfolgskriterium:** Nach Ende der Störung sind alle replizierten Objekte in beiden Zonen vorhanden und die Hashes stimmen. Die Sync-Fehlerliste ist leer oder wird automatisch abgearbeitet.

---

### T5 – Integrität und Scrubbing (Fixity)

**Ziel:** Nachweisen, dass stille Datenkorruption erkannt und repariert wird (A3, Kapitel 6 „Integrität“).

**Durchführung (nur im Testcluster):**
1. Objekt hochladen und die zugehörige Placement Group bestimmen (`ceph osd map <pool> <rados-objekt>`).
2. Auf **einem** OSD-Replikat Bytes gezielt verfälschen, z. B. mit `ceph-objectstore-tool --data-path <osd> --pgid <pg> <obj> set-bytes` bei gestopptem OSD (bei cephadm über `cephadm shell --name osd.<id>`).
3. OSD starten und den Deep Scrub anstoßen: `ceph pg deep-scrub <pgid>`
4. `ceph health detail` prüfen (erwartet: `inconsistent`), dann `ceph pg repair <pgid>` ausführen.
5. Das Objekt über S3 lesen und mit dem SHA-256 aus den Metadaten vergleichen.

**Messgrößen:** Wird die Korruption erkannt? Wie lange dauert es bis zur Erkennung (Standard-Scrub-Intervall gegenüber manuellem Anstoß)? Gelingt die Reparatur? Liefert der Lesezugriff korrekte Daten?

**Erfolgskriterium:** Die Korruption wird erkannt und repariert, der Client erhält zu keinem Zeitpunkt verfälschte Daten.

**Ergänzung:** Einen anwendungsseitigen Fixity-Check als Skript bauen, das periodisch alle Objekte gegen den gespeicherten SHA-256 prüft, und zwar in beiden Zonen. Er deckt auch Fehler bei der Replikation ab, die Ceph-Scrubbing nicht sieht, da dieses nur innerhalb eines Clusters arbeitet.

---

### T6 – Decision Service: Durchsatz und horizontale Skalierung

**Ziel:** Zeigen, dass der Decision Service (DS) als Policy Enforcement Point im Datenpfad kein Engpass ist und mehrfach betrieben werden kann (zustandslos, Zustand nur in Postgres, JWT-Secret geteilt). Damit ist er kein Single Point of Failure (A1).

**Hintergrund:** Jeder Upload läuft durch den DS. Pro Anfrage kommen hinzu: OPA-Entscheidung, Eintrag ins Policy-Log (Postgres), gegebenenfalls die Prüfung der Bucket-Sync-Policy (RGW Admin API) und das Weiterleiten der Daten an den RGW. Uvicorn läuft pro Instanz mit einem Worker.

**Aufbau:** Varianten im selben Testbed, gleiche Last:
- **R (Referenz):** direkt gegen den RGW von Zone A (boto3 bzw. `warp`), ohne DS. Das ist die Obergrenze des Testbeds.
- **DS×1:** `example_compose.yml`, eine Instanz
- **DS×2:** `example_compose_ha.yml`, zwei Instanzen hinter HAProxy (`leastconn`)
- optional **DS×3**: dritte Instanz in Compose und `haproxy.cfg` ergänzen

**Durchführung:**
1. **Entscheidungspfad ohne Daten:** `POST /validate-data` mit steigender Parallelität (1, 4, 16, 64). Das misst nur DS + OPA, unabhängig von Ceph.
2. **Upload-Pfad, kleine Dateien (1 MB):** Rate stufenweise erhöhen (z. B. 5, 10, 20, 40 Uploads/s), je Stufe 2 min. Hier dominiert der Overhead pro Anfrage.
3. **Upload-Pfad, große Dateien (100 MB):** Parallelität 1, 4, 8. Hier dominiert die Bandbreite (Daten fließen durch den DS).
4. **Ausfall einer Instanz (nur DS×2):** Unter Grundlast (5 Uploads/s) `docker stop ceph-decision-service-1` (bzw. `kill -9`), nach 60 s wieder starten.
5. Während aller Läufe CPU und RAM der Container protokollieren (`docker stats --no-stream` im Sekundentakt), ebenso OPA und Postgres.

**Messgrößen:**
- Durchsatz (Uploads/s, MB/s) und Latenz (Median, p95, p99) je Variante und Laststufe
- **Overhead des DS:** Latenz und Durchsatz DS×n im Vergleich zur Referenz R
- **Skalierungsfaktor:** Durchsatz DS×2 / DS×1 an der Sättigungsgrenze
- Sättigungspunkt: die Laststufe, ab der p95 stark steigt oder Fehler auftreten, und welche Komponente dort an der Grenze ist (DS-CPU, OPA, Postgres, RGW/OSD)
- Ausfall: fehlgeschlagene Anfragen, Dauer bis HAProxy die Instanz entfernt (`inter 2s fall 2`) und wieder aufnimmt, Verteilung der Last laut HAProxy-Statusseite (`:8404/stats`)

**Erfolgskriterium:**
- Der DS ist kein Engpass: Bei großen Dateien erreicht DS×1 mindestens 90 % des Referenzdurchsatzes. An der Sättigungsgrenze liegt der Engpass beim RGW/OSD, nicht beim DS.
- Mehrfaches Hosten funktioniert: DS×2 liefert gleiche Ergebnisse (Hashes, Bucket-Zuordnung, Policy-Log ohne Doppel- oder Fehleinträge) und mehr Durchsatz beim Entscheidungspfad (Faktor ≥ 1,6).
- Ausfall einer Instanz: Nur Anfragen, die gerade auf dieser Instanz liefen, schlagen fehl (HAProxy wiederholt nur Verbindungsfehler). Neue Anfragen gehen ohne Unterbrechung an die zweite Instanz.

**Grenzen:** OPA und Postgres laufen jeweils einmal und bleiben gemeinsame Abhängigkeiten. Wenn sie den Durchsatz begrenzen, gehört das in die Limitationen (7.3). Weil das Testbed nur einen OSD pro Zone hat, liegt die Obergrenze früh. Deshalb ist die Referenz R nötig, um den Overhead des DS vom Engpass des Testbeds zu trennen.

---

## 3. Empfohlene Reihenfolge


1. **T3, T1, T2:** schließen die TODOs in 7.1 (Wiederherstellungszeit, beidseitiges Schreiben, Replikationslatenz)
2. **T4, T5:** vertiefend, je nach verfügbarer Zeit
3. **T6** Skalierung des Decision Service

## 4. Vorlage für die Ergebnisdokumentation

Pro Test eine Zeile pro Lauf in einer CSV-Datei (`results/<test-id>.csv`):

```
test_id,lauf,datum,netzprofil,dateigroesse_mb,parallelitaet,messgroesse,wert,einheit,erfolg,bemerkung
T3,1,2026-11-20,wan_100ms,100,1,replikationslatenz,12.4,s,ja,
```

In der Arbeit dann je Test:
- **Aufbau** (1–2 Sätze, Verweis auf Abschnitt 0)
- **Ergebnis** (Tabelle oder Diagramm mit Median und p95)
- **Bewertung** gegenüber der Anforderung (A1–A4): erfüllt, teilweise erfüllt oder nicht erfüllt
- **Konsequenz** für die Limitationen (7.3) bzw. für die zukünftige Arbeit (8.3)
