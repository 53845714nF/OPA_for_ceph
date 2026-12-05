# T1 – Standortausfall: Protokoll

## Umgebung

| Punkt | Wert |
|---|---|
| Zone A (Master) | ceph1 / `ceph-ms-01`, 192.168.178.166, Proxmox-VM **10008** |
| Zone B | ceph2 / `ceph-ms-02`, 192.168.178.170, Proxmox-VM **10009** |
| Proxmox | `ssh root@pve2` (`--mode hard` = `qm stop`, `--mode soft` = `qm shutdown`, danach `qm start`) |
| Speicher | je 32 GiB, alle Pools `size 1` → 5 GB belegen ca. 16 % |
| Primärzone laut Policy | zone-a (für `raw_primary` und `metadata_manifests`) |

## Was das Skript pro Lauf macht

1. (evalkit) Testobjekte `t1_*` löschen (`evalkit/scripts/cleanup_ceph.sh`), GC, Sync in **beiden** Zonen abwarten, Preflight
2. 60 s Grundlast: 5 × 1 MB/s über den DS (jede 10. Anfrage `metadata_manifests`), 1 Lesezugriff/s;
   Kontrolle: Bucket in der verbleibenden Zone anlegen (sollte klappen)
3. VM der Zone stoppen → RPO-Fenster (bestätigt, aber noch nicht in der anderen Zone)
4. Während des Ausfalls `--volume-mb` in 128-MB-Objekten schreiben, Bucket anlegen (Metadaten-Op), mind. 120 s
5. Last stoppen, VM starten → `boot_dauer`, `rto_objekte`, `rto_sync`, `rto_gesamt`
6. SHA-256 aller Objekte in beiden Zonen, Souveränität der Metadaten-Objekte, Sync-Fehlerliste

Bricht ein Lauf ab, startet `Proxmox.outage()` die VM sicherheitshalber wieder (`qm start`).

## Vorbereitung (einmalig)

```
python -m venv .venv
source .venv/bin/activate.fish
python -m pip install -e ..
```
DS etc. muss laufen. Topologie (IPs, VMIDs, Proxmox-Host) steht in `evaluation/testbed.toml`.

netem auf beiden Seiten auf `lan` (siehe T3), RTT < 1 ms prüfen.

## Stufe 0 – Pilot (Zone B, soft, 100 MB, 1 Lauf)

```
python t1_site_outage.py --fail-zone B --mode soft --volume-mb 100 --runs 1
```

Danach prüfen: `results/T1_B_soft_100MB_*.csv` plausibel? Journal (`*_journal.csv`) vollständig?
VM 10009 wieder `running`, beide Zonen „caught up“?

## Stufe 1 – RTO-Kurve (Zone B, hard)

In fish shell
```
for volume in 100 1024 5120
    python t1_site_outage.py --fail-zone B --mode hard --volume-mb $volume --load-mb 0.1 --runs 5 --yes
end
```

## Stufe 2 – Master-Ausfall (Zone A, 1 GB)

Gleiche Last wie Stufe 1 (`--load-mb 0.1`), damit 1 GB mit Stufe 1 vergleichbar ist.

**Pilot** (klein, weich, 1 Lauf):
```
../t1/.venv/bin/python t1_site_outage.py --fail-zone A --mode soft --volume-mb 100 --load-mb 0.1 --runs 1
```
Danach prüfen: VM 10008 `running`, beide Zonen „caught up“, kein Test-Bucket `t1-meta-*` übrig
(`radosgw-admin bucket list` auf ceph1), Spalten `upload_wartezeit_*`/`uploads_nicht_gesendet`
plausibel.

**Serie:**
```
../t1/.venv/bin/python t1_site_outage.py --fail-zone A --mode soft --volume-mb 1024 --load-mb 0.1 --runs 5 --yes
../t1/.venv/bin/python t1_site_outage.py --fail-zone A --mode hard --volume-mb 1024 --load-mb 0.1 --runs 5 --yes
```

Erwartet:
- Uploads gehen per DS-Failover nach B (`failover_anteil` ≈ 100 %). Jeder Upload versucht es zuerst in
  A (Connect-Timeout 5 s) und dann die Sync-Policy über Admin-API/SSH auf dem Master (je 5 s,
  nicht fatal) → **Upload-Dauer im Ausfall ca. 10–15 s** statt 0,07 s.
- Damit schaffen 32 Worker nur ca. 2–3 Uploads/s; der Rest der offenen Last (5/s) staut sich →
  `upload_wartezeit_*_ausfall` wächst, `uploads_nicht_gesendet` > 0. Das ist ein Befund über den DS
  (sequentieller Failover ohne Merken der ausgefallenen Zone), kein Messfehler.
- `bucket_anlegen_ausfall = 0` (kein Master), ggf. `bucket_nach_rueckkehr = 1` (verzögert ausgeführt, vgl. T2).
- `souveraenitaet_verstoesse > 0`: `metadata_manifests` landen per Failover in B, obwohl die Policy
  sie exklusiv in zone-a vorsieht.
- `rpo_fenster_objekte`: in A bestätigt, beim Ausfall noch nicht in B → während des Ausfalls nicht lesbar
  (`lese_fehlerrate_ausfall`), nach der Rückkehr wieder da (`rpo_verloren = 0` erwartet).
- Der Rückweg B → A (im Ausfall geschriebene Daten) bestimmt `rto_objekte`.

Nicht Teil der Serie: Master-Wechsel (`radosgw-admin zone modify --master` + `period update --commit`
auf B). Er verändert Realm/Period dauerhaft und müsste danach zurückgedreht werden; in der Arbeit als
manueller Schritt dokumentieren, nicht messen.

## Auswertung

```
python t1_site_outage.py --summarize results/T1_*.csv
```

## Laufnotizen

| Datum/Zeit | Szenario | Datei | Bemerkung |
|---|---|---|---|
| 30.11. 13:35 | Stufe 2 Pilot: A soft, 100 MB, 1 Lauf | `T1_A_soft_100MB_20261130-133546` | sauber (VM läuft, kein `t1-meta-*`-Bucket übrig). 0 % Schreibfehler, Failover 98 %, Upload-Median 6,3 s (p95 10,7 s) statt 0,05 s, Wartezeit bis 12,9 s, 38 Uploads nicht gesendet; Bucket anlegen ohne Master 0 (33 s, `UnknownError`), auch nicht nachträglich; RPO-Fenster 61 Obj./6,1 MB, Lesefehler 8 % (2/25), nichts verloren; 61 von 92 `metadata_manifests` in B (Souveränität); RTO-Objekte 45,9 s, Hashes ok |
| 30.11. 15:21 | Stufe 2: A soft, 1 GB, 5 Läufe | `T1_A_soft_1024MB_20261130-152120` | gewertet. 0 % Schreibfehler, Upload-Median 6,3 s, Bucket ohne Master 0/5 (Fehler nach 34–53 s), **nicht** nachträglich angelegt (5/5); RPO-Fenster Median 66 Obj., nichts verloren; Souveränität 54–62 Obj./Lauf; rto_objekte Median 13,1 s; Hashes ok |
| 30.11. 16:11 | Stufe 2: A hard, 1 GB, 5 Läufe | `T1_A_hard_1024MB_20261130-161140` | gewertet. Wie soft, aber Bucket anlegen läuft nach 60 s in Timeout und wird **nach der Rückkehr von A doch angelegt** (in A und B). CSV zeigt 4/5: Lauf 3 entstand der Bucket erst 82 s nach Rückkehr des RGW (`creation_time` 15:40:56Z), 24 s nach der Prüfung → tatsächlich **5/5**. Übrig gebliebenen leeren Bucket `t1-meta-20261130-161140-03-a` von Hand gelöscht; Skript wartet seitdem bis 180 s (`LATE_BUCKET_WAIT`). Lauf 5: rto_objekte 74 s (Ausreißer) |
