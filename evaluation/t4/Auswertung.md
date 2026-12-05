# T4 – Intermittierende Verbindung: Auswertung

Stand: 29.11.2026 · Messskript `t4_intermittent.py` (evalkit) · Szenario: Verbindung A ↔ B
wiederholt getrennt (Flapping, ca. 60 s an / 120 s aus, ±25 %), wahlweise zusätzlich
Krisenleitung per netem; Clients und Decision Service erreichen beide Zonen die ganze Zeit

**Ergebnisdateien** (jeweils mit `_journal.csv` und `.json`; Zyklen unter `cycles`, verbundene
Phasen unter `connected_phases`):

| Lauf | Datei | Wertung |
|---|---|---|
| Pilot LAN, 10 min | `results/T4_lan_60-120s_600s_20261128-164439.csv` | nicht gewertet (ohne Seed, ohne Phasenmessung) |
| Kontrolle LAN, 10 min | `results/T4_lan_60-120s_600s_20261128-203323.csv` | Kontrolle der Phasenmessung |
| **LAN, 3 h** | `results/T4_lan_60-120s_10800s_20261129-002359.csv` | **gewertet** |
| Kalibrierung krise, stabil, 30 min | `results/T4_krise_stabil_1800s_20261129-114753.csv` | gewertet (Kapazität) |
| **krise, 3 h** | `results/T4_krise_60-120s_10800s_20261129-125536.csv` | **gewertet** |

## 1. Kernaussagen

1. **Im LAN übersteht die Replikation drei Stunden Flapping ohne Verlust.** 61 Trennungen (zusammen
   knapp 2 h), 4 861 Objekte mit 6,8 GB: alle in beiden Zonen, alle Hashes korrekt, keine offenen
   Multipart-Uploads. Der Rückstand baut sich über die Zeit nicht auf; 26 s nach der letzten
   Trennung war alles abgeglichen.
2. **Der Sync läuft nach dem Wiederverbinden mit zufälliger Verzögerung von bis zu ca. 1 min an.**
   16 von 60 Phasen sofort, 39 nach 4–53 s, 5 Phasen (46–69 s lang) gar nicht. Kurze
   Verbindungsfenster können damit ungenutzt verstreichen.
3. **Über die Krisenleitung werden Objekte ab 1 MB praktisch nicht repliziert.** Alle 152 Objekte
   mit 0,1 MB kamen an, aber 37 von 44 Objekten mit 1 MB lagen auch nach 4 h *stabiler*
   Krisenleitung nicht in Zone B. RGW versuchte es immer wieder (192 Einträge in der
   Sync-Fehlerliste, überwiegend `Resource temporarily unavailable`).
4. **Es geht trotzdem nichts verloren.** Zone A hatte alle Objekte. Sobald die Leitung wieder normal
   war (netem entfernt), lagen alle 37 Objekte in Zone B, ohne Eingriff.
5. **Schreiben über den DS ist von der Störung nicht betroffen.** 0 % Fehler in allen Läufen,
   Median 0,07 s, auch unter der Krisenleitung (gestört ist nur die Strecke A ↔ B).

## 2. Versuchsaufbau

| Punkt | Umsetzung |
|---|---|
| Zonen | Zone A `192.168.178.166` (ceph1, Master), Zone B `192.168.178.170` (ceph2), RGW-Multisite |
| Flapping | `iptables` A ↔ B (wie T2), Phasen `--on-seconds 60` / `--off-seconds 120`, je ±25 % gestreut, `--seed 42` |
| Netzprofil | `lan` (ohne netem) bzw. `krise` = `delay 500ms loss 10% rate 512kbit` je Richtung, nur zur Gegenzone (gemessene RTT ca. 1 004 ms) |
| Last | dauerhaft Uploads über den DS nach Zone A, Größen der Reihe nach, jede 10. in `metadata_manifests` (nicht repliziert) |
| Ende | Last stoppen, keine Trennungen mehr; **das Netzprofil bleibt aktiv** (Leitung stabil, aber weiter schlecht); Abgleich abwarten (max. 4 h); danach netem entfernen, SHA-256, Multipart, Souveränität, Sync-Fehlerliste |
| Phasenmessung | in jeder verbundenen Phase: Rückstand in B zu Beginn und am Ende, Anlauf des Sync (erstes der 20 ältesten fehlenden Objekte in B), Abbau des Rückstands vom Phasenbeginn (Abfrage alle 2 s) |

Last je Lauf:

| Lauf | Rate | Größen (MB) | ca. Datenrate |
|---|---:|---|---:|
| LAN | 0,5/s | 0,1 / 0,1 / 0,1 / 1 / 10 | 1,1 MB/s |
| Kalibrierung krise | 0,2/s | 0,1 | 18 KB/s |
| krise | 0,02/s | 0,1 / 0,1 / 0,1 / 1 | 6 KB/s |

Die Last für „krise“ ist bewusst klein: In T3 erreichte schon das mildere Profil „schlecht“ nur ca.
0,6 Mbit/s. Mit Flapping ist die Leitung nur ein Drittel der Zeit verbunden, deshalb wurde die Last
auf ein Drittel der in der Kalibrierung gesicherten 18 KB/s gesetzt. 10-MB-Objekte wurden unter
„krise“ weggelassen.

## 3. Ergebnisse

### 3.1 Übersicht

| Messgröße | LAN 3 h | Kalibrierung krise | krise 3 h |
|---|---:|---:|---:|
| Trennungen (`zyklen`) | 61 | 0 | 60 |
| Trennzeit gesamt | 7 067 s | – | 6 958 s |
| bestätigte Objekte (repliziert) / Daten | 4 861 / 6 804 MB | 325 / 32,5 MB | 196 / 59,2 MB |
| `fehlerrate_upload` | 0 % | 0 % | 0 % |
| `upload_dauer_median` / `_p95` | 0,07 / 0,41 s | 0,07 / 0,07 s | 0,07 / 0,11 s |
| Rückstand am Ende einer Phase (max) | 102 Obj. / 139 MB | 7 Obj. / 0,7 MB | 50 Obj. / 43 MB |
| `phasen_abgebaut` | 24 von 60 | 27 von 30 | 0 von 59 |
| `sync_anlauf_median` (max) | 10,6 s (52,6 s) | 4,1 s (14,2 s) | nicht aussagekräftig (siehe 4.3) |
| `rueckstand_bei_ende_objekte` | 10 | 4 | 49 |
| `konvergenz_objekte` | **25,8 s** | 90,0 s | **Timeout (4 h)** |
| `konvergenz_sync` | 51,8 s | 165,4 s | Timeout |
| `objekte_nicht_repliziert` (nach Timeout) | 0 | 0 | **37** (alle 1 MB) |
| `objekte_verloren` | 0 | 0 | 0 |
| `hash_fehler` / `hash_lesefehler` | 0 / 0 | 0 / 0 | 0 / 11 (siehe 4.4) |
| `multipart_offen_a/_b` | 0 / 0 | 0 / 0 | 0 / 0 |
| `souveraenitaet_verstoesse` | 0 | 0 | 0 |
| `sync_fehler_a` / `_b` | 0 / 2 | 0 / 0 | 0 / **192** |

### 3.2 LAN: Anlauf des Sync nach dem Wiederverbinden

| Anlauf | Phasen (von 60 mit Rückstand) |
|---|---:|
| sofort (≈ 2 s, erste Abfrage) | 16 |
| 4–20 s | 21 |
| 20–53 s | 18 |
| gar nicht innerhalb der Phase (46–69 s) | 5 |

Nach den 5 Phasen ohne Anlauf startet der Sync in der folgenden Phase meist sofort und baut den
doppelten Rückstand schnell ab (z. B. Phase 53: 158 Objekte in 6,7 s).

### 3.3 krise: Rückstand über die Zeit

| Phase | 1 | 10 | 20 | 30 | 40 | 50 | 60 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Rückstand am Ende (Objekte) | 1 | 9 | 19 | 27 | 37 | 42 | 50 |

Der Rückstand wächst gleichmäßig um ca. 0,8 Objekte je Zyklus. Das entspricht den 1-MB-Objekten,
die nicht übertragen werden (ca. 0,7 je Zyklus geschrieben, 37 von 44 hängen), plus den gerade
geschriebenen kleinen Objekten.

## 4. Interpretation und Auffälligkeiten

### 4.1 LAN: kein wachsender Rückstand, aber verzögerter Anlauf

- Zu Beginn jeder verbundenen Phase fehlen im Median 74 Objekte, etwa das, was während einer
  Trennung geschrieben wurde. Am Ende der Phasen sind es im Median 13,5 (erste Hälfte) bzw. 21
  (zweite Hälfte), bei großer Streuung. Ein Aufbau über die Zeit ist nicht erkennbar; am Ende des
  Laufs fehlten nur 10 Objekte.
- Einige Objekte am Ende jeder Phase sind normal: frisch geschriebene Objekte, die noch unterwegs
  sind (auch die Phase vor der ersten Trennung endet mit 5).
- Der Anlauf ist ungefähr gleichmäßig zwischen 0 und ca. 60 s verteilt. Vermutung: RGW versucht
  gescheiterte Anfragen in einem festen Takt von ungefähr 1 min erneut; je nachdem, wann im Takt die
  Verbindung zurückkommt, wartet der Sync 0 bis 60 s. „Sofort“ wären Anfragen, die während der
  Trennung noch offen hingen und nach dem Wiederverbinden durchkamen. Belegt ist das nicht.
- Vergleich: Nach einer einzelnen Trennung (T2) lief der Sync nach 2–11 s an. Beim Flapping ist die
  Verzögerung im Median ähnlich (10,6 s), hat aber einen langen Ausläufer bis über 1 min.
- Nur in 24 von 60 Phasen war der Rückstand vom Phasenbeginn vor der nächsten Trennung vollständig
  in B (Median 42 s). Mit ca. 60 s Verbindung reicht die Zeit knapp; trotzdem holt der Sync über
  mehrere Phasen alles nach.

### 4.2 krise: 1-MB-Objekte bleiben hängen

- Bei der Kalibrierung (nur 0,1 MB, 18 KB/s, ohne Flapping) kam die Leitung mit: Rückstand
  konstant 3–7 Objekte, also ca. 30 s je Objekt, 0 Sync-Fehler. Die Kapazität liegt damit bei
  mindestens 18 KB/s; einen Höchstwert liefert der Lauf nicht.
- Im 3-h-Lauf mit Flapping kamen alle 152 Objekte mit 0,1 MB an, von 44 Objekten mit 1 MB aber
  nur 7. Die übrigen 37 fehlten auch nach weiteren 4 h **stabiler** Krisenleitung ohne
  Trennungen.
- An der Bandbreite allein kann das nicht liegen: 1 MB bei 18 KB/s dauert ca. 1 min, und die Leitung
  war in der stabilen Phase sonst leer. Die Sync-Fehlerliste zeigt stattdessen 192 Einträge in B,
  überwiegend `failed to sync object(11) Resource temporarily unavailable`, dazu einige
  `Input/output error`. Deutung: Der Abruf eines 1-MB-Objekts über die Krisenleitung (1 s RTT,
  10 % Verlust je Richtung) überschreitet ein Zeitlimit von RGW, wird abgebrochen und später neu
  begonnen, wieder ohne Erfolg. Das passt zu T3 (Profil „schlecht“: 10-MB-Objekte teils erst nach
  25–30 min, vermutlich ebenfalls wegen abgebrochener Abrufe).
- Ob das Hängenbleiben schon an der Leitung allein liegt oder vom Flapping ausgelöst wird, ist nicht
  getrennt gemessen: Die Kalibrierung enthielt keine 1-MB-Objekte. Die 4 h stabile Phase am Ende
  sprechen dafür, dass es an der Leitung liegt.
- Nach dem Entfernen von netem waren alle 37 Objekte in B (geprüft 29.11., 21:01), der Sync meldete
  in beiden Zonen „caught up“. **Es geht also nichts verloren, aber solange die Leitung so schlecht
  bleibt, fehlt die Redundanz für alle Objekte ab ca. 1 MB.**

### 4.3 Messgrößen, die unter „krise“ nicht aussagekräftig sind

- **`sync_anlauf_*`, `phasen_abgebaut`:** Der Anlauf wird an den 20 ältesten fehlenden Objekten
  gemessen. Unter „krise“ sind das zunehmend die hängenden 1-MB-Objekte. „Kein Anlauf“ (39 von 59
  Phasen) und „nie abgebaut“ (0 von 59) beschreiben deshalb diese Objekte, nicht den Sync insgesamt.
- **`zyklen_wirksam` = 31 von 60:** Die Trennung gilt als nachgewiesen, wenn die Gegenzone vorher per
  TCP erreichbar war und danach nicht. Die Probe hat ein Zeitlimit von 3 s. Bei 1 s RTT, 10 %
  Verlust und einer mit Abrufen belegten Leitung scheitert sie schon *vor* der Sperre, zunehmend im
  Lauf (Zyklen 1–14 alle nachgewiesen, danach etwa die Hälfte). Die iptables-Regeln waren gesetzt;
  die Trennungen haben stattgefunden. Für künftige Läufe sollte die Probe vor der Sperre ein
  längeres Zeitlimit bekommen.
- **`konvergenz_sync`:** `radosgw-admin sync status` lief unter „krise“ in den 120-s-Timeout, weil
  es die Gegenzone über dieselbe Leitung abfragt.

### 4.4 Hash-Lesefehler unter „krise“

`hash_lesefehler` = 11, `hash_fehler` = 0. Die Hash-Prüfung lief direkt nach dem Entfernen von
netem. Zu diesem Zeitpunkt waren einige der 37 Objekte in B noch nicht angekommen (`NoSuchKey`);
5 weitere wurden erst bei einer Wiederholung gelesen. Ein falscher Inhalt trat nicht auf, und bei
der Nachprüfung um 21:01 lagen alle Objekte in B.

### 4.5 Sync-Fehlerliste

- LAN 3 h: 2 Einträge (`Input/output error`), genauso viele wie im 10-min-Kontrolllauf. Die Zahl
  wächst also nicht mit den Zyklen. Die betroffenen Objekte kamen trotzdem an.
- krise: 192 Einträge, alle zu den hängenden 1-MB-Objekten bzw. ihren Wiederholungen.
- Die Einträge bleiben in der Liste stehen, auch wenn das Objekt später ankommt. RGW kürzt die Liste
  aber selbst: Im LAN-Lauf war sie danach insgesamt um einen Eintrag kürzer als vorher.

## 5. Bewertung gegenüber den Anforderungen

| Kriterium (`evaluation.md`) | LAN | krise |
|---|---|---|
| Nach Ende der Störung alle replizierten Objekte in beiden Zonen | **erfüllt** (26 s nach der letzten Trennung) | **nur nach Besserung der Leitung**: bei stabiler, aber schlechter Leitung fehlten 37 von 196 Objekten auch nach 4 h; nach Entfernen von netem alle vorhanden |
| Hashes stimmen | **erfüllt** | **erfüllt** (0 falsche Inhalte) |
| Sync-Fehlerliste leer oder automatisch abgearbeitet | **erfüllt** (2 Einträge, Objekte angekommen) | **nicht erfüllt**, solange die Leitung schlecht ist; danach automatisch abgearbeitet |
| keine abgebrochenen Multipart-Uploads | **erfüllt** | **erfüllt** |
| A2 Abgleich ohne Eingriff | **erfüllt** | **eingeschränkt**: ohne Eingriff, aber erst nach Besserung der Leitung |

Für die Limitationen:
- Bei instabiler Leitung kann der Sync nach dem Wiederverbinden bis zu ca. 1 min brauchen, bis er
  wieder anläuft.
- Über eine Krisenleitung (512 kbit/s, 10 % Verlust, 1 s RTT) repliziert RGW Objekte ab ca. 1 MB
  nicht zuverlässig. Daten gehen nicht verloren, aber die zweite Kopie entsteht erst, wenn die
  Leitung besser wird. Für Szenarien aus Kapitel 4 mit dauerhaft schlechter Anbindung bedeutet das:
  Die Redundanz ist für größere Objekte nicht gegeben.

## 6. Abweichungen vom Plan

- **Dauer:** `evaluation.md` nennt „mehrere Stunden“; gemessen wurden je 3 h (LAN und krise).
- **Last unter „krise“:** stark reduziert (6 KB/s statt 1,1 MB/s, ohne 10-MB-Objekte), siehe 2.
  Mit der Standardlast wäre der Rückstand in 3 h auf ca. 4 GB gewachsen.
- **Ende der Störung:** Am Ende bleibt das Netzprofil aktiv, nur die Trennungen hören auf. So ist
  „Konvergenz bei stabiler, aber schlechter Leitung“ messbar. Die Konvergenz nach Rückkehr zur
  normalen Leitung wurde für „krise“ nur einmal von Hand nachgeprüft (4.2), nicht als Zeit gemessen.
- **Phasenmessung:** nach dem Pilot ergänzt (Rückstand, Anlauf und Abbau je verbundener Phase).

## 7. Offene Punkte

1. Optional: „krise“ ohne Flapping mit 1-MB-Objekten (z. B. `--off-seconds 0 --rate 0.01 --sizes 1`,
   1 h), um zu klären, ob 1 MB schon an der Leitung allein scheitert.
2. Optional: RGW-Log von Zone B während eines 1-MB-Abrufs unter „krise“ ansehen (welches Zeitlimit
   greift?).
3. `evalkit/network.py`: Zeitlimit der TCP-Probe vor der Sperre erhöhen (z. B. 15 s), damit
   `zyklen_wirksam` unter schlechten Profilen aussagekräftig ist.
4. Optional: Grafik des Rückstands über die Zeit aus `connected_phases` (LAN und krise).
