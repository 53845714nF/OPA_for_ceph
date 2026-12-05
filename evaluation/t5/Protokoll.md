# T5 – Integrität und Scrubbing (Fixity): Protokoll

Skript: `t5_fixity.py` (evalkit). **Nur im Testcluster ausführen** – der Test stoppt kurz den OSD
einer Zone und verfälscht ein Byte eines Testobjekts direkt auf der Platte.

## Aufbau

| Schritt | Umsetzung |
|---|---|
| Testobjekt | 1 MB über den DS, Klasse `raw_primary` (repliziert, versioniert); warten, bis es in beiden Zonen liegt |
| Ort | RADOS-Objekt mit den Daten im Pool `<zone>.rgw.buckets.data`: im versionierten Bucket `<marker>__:<version>_<key>` (das Objekt `<marker>_<key>` ist nur der Kopf ohne Daten); PG und OSD per `ceph osd map` |
| Verfälschen | `ceph osd set noout`, `systemctl stop ceph-<fsid>@osd.<id>`, in `cephadm shell --name osd.<id>` mit `ceph-objectstore-tool … get-bytes` / `set-bytes` ein Byte (Standard: Mitte) per XOR 0xFF umkippen, OSD starten, warten bis die PG `active` ist, `noout` entfernen |
| Lesen | direkt über S3 in der verfälschten Zone, nach jedem Schritt: 1 = korrekt, 0 = Lesefehler, **-1 = falscher Inhalt** |
| Erkennen | `ceph pg deep-scrub <pg>`, warten bis sich `last_deep_scrub_stamp` ändert, dann `rados list-inconsistent-obj` und `ceph health detail` |
| Reparieren | `ceph pg repair <pg>`, erneut warten und prüfen |
| Fixity | SHA-256 in **beiden** Zonen gegen den Upload (`hash_fehler`, `hash_lesefehler`) |
| optional `--restore` | intakten Inhalt aus der Gegenzone per S3 als neue Version zurückschreiben |
| Aufräumen | Testobjekte `t5_*` löschen (inkl. des verfälschten), PG erneut scrubben, prüfen, ob `OSD_SCRUB_ERRORS`/`PG_DAMAGED` verschwunden sind (`health_bereinigt`) |

OSD, `noout` und das Aufräumen werden auch nach einem Absturz ausgeführt.

## Erwartung bei `size 1`

> **Nachtrag 30.11.:** Die Erwartung zum Erkennen trat nicht ein. Der Deep Scrub fand die
> Verfälschung in keinem Lauf, erst das Lesen (siehe `Auswertung.md`, 4.1).

Alle Pools im Testbed haben `size 1`, jede Zone hat genau einen OSD. Daraus folgt:

- **Erkennen:** sollte klappen – der Deep Scrub vergleicht die Daten mit dem gespeicherten
  Daten-Digest (`data_digest_mismatch_info`).
- **Lesen:** Der OSD prüft beim Lesen ganzer Objekte den Digest (`osd_skip_data_digest = false`)
  und sollte einen **Lesefehler** statt falscher Daten liefern.
- **Reparieren durch Ceph:** sollte **nicht** klappen – es gibt keine zweite, intakte Kopie in der
  Zone. Falls `repariert = 1` und danach `lesen_nach_reparatur = -1` erscheint, hat Ceph den
  verfälschten Inhalt als gültig übernommen – das wäre ein wichtiger Befund.
- **Wiederherstellen:** nur über die Gegenzone (Multisite) – das ist der anwendungsseitige
  Fixity-Check aus `evaluation.md`, den Ceph-Scrubbing allein nicht leisten kann.

## Probelauf (zuerst!)

```
cd t5
python -m venv .venv
source .venv/bin/activate.fish
python -m pip install -e ..
python t5_fixity.py --zone B --runs 1
```
Danach von Hand kontrollieren:
```
ssh root@ceph2 cephadm shell -- ceph health detail     # keine OSD_SCRUB_ERRORS / PG_DAMAGED
ssh root@ceph2 cephadm shell -- ceph osd dump | grep -E "^osd|flags"   # osd.0 up, kein noout
```

## Messungen

```
../t1/.venv/bin/python t5_fixity.py --zone B --order scrub-first --runs 5 --yes
../t1/.venv/bin/python t5_fixity.py --zone B --runs 1 --restore     # Wiederherstellung aus Zone A
```
Zone A (Master) nur bewusst verwenden: Während der OSD gestoppt ist, sind Master-Operationen
(Buckets anlegen, Metadaten-Sync) für beide Zonen unterbrochen.

## Notfall: Zustand von Hand wiederherstellen

```
ssh root@ceph2 'systemctl start ceph-$(cephadm shell -- ceph fsid 2>/dev/null | tail -1)@osd.0.service'
ssh root@ceph2 cephadm shell -- ceph osd unset noout
ssh root@ceph2 cephadm shell -- ceph health detail      # betroffene PG ablesen
# hängt das Aufräumen und meldet health OBJECT_UNFOUND / recovery_unfound (size 1, siehe Laufnotizen):
ssh root@ceph2 cephadm shell -- ceph pg <pg> list_unfound              # nur t5_-Objekte?
ssh root@ceph2 cephadm shell -- ceph pg <pg> mark_unfound_lost delete  # Testobjekt aufgeben (macht das Skript inzwischen selbst)
# verfälschtes Testobjekt löschen (PREFIX=t5_), dann die PG neu scrubben:
PREFIX=t5_ ../evalkit/scripts/cleanup_ceph.sh --yes
ssh root@ceph2 cephadm shell -- ceph pg deep-scrub <pg>
```

## Laufnotizen

| Datum/Zeit | Zone | Datei | Bemerkung |
|---|---|---|---|
| 29.11. 21:16 | B, Probelauf (Lesen vor Scrub) | `T5_zone-B_20261129-211619` | Verfälschung ok. Erstes Lesen: OSD erkennt `full-object read crc` → Objekt **unfound** (size 1, keine 2. Kopie), Lesen hängt bis Timeout (kein Fehler, keine falschen Daten), PG `recovery_unfound`, HEALTH_ERR; Scrub/Repair laufen deshalb nicht. Aufräumen hing ca. 50 min am Löschen; per `mark_unfound_lost delete` gelöst. Danach `--order` und unfound-Behandlung ergänzt |
| 29.11. 23:26 | B, Kontrolle `--order scrub-first` | `T5_zone-B_scrub-first_20261129-232601` | sauber aufgeräumt (unfound automatisch aufgegeben). **Deep Scrub erkennt die Verfälschung nicht** (OSD-Log `deep-scrub ok`, `repair ok, 0 fixed`); erst Lesen → `full-object read crc` → unfound, Lesen hängt |
| 30.11. 01:04 | B, Serie `scrub-first`, 5 Läufe | `T5_zone-B_scrub-first_20261130-010429` | gewertet. 5/5: Deep Scrub ohne Befund, Repair „0 fixed“, Lesen → unfound, Lesen hängt (Timeout); nie falsche Daten; Aufräumen automatisch, health bereinigt |
| 30.11. 01:40 | B, `scrub-first --restore` | `T5_zone-B_scrub-first_20261130-014038` | wie Serie; Wiederherstellung aus Zone A per S3 (neue Version) ok, danach korrekt lesbar |
