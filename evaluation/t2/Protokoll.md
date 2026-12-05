# T2 – Netzwerkpartition: Protokoll

Skript: `t2_partition.py` (evalkit). Python aus der venv mit installiertem evalkit (z. B. `../t1/.venv`).

## Aufbau

| Punkt | Umsetzung |
|---|---|
| Partition | `iptables` auf **beiden** Ceph-Hosts (Debian 13, nf_tables): `INPUT -s <Gegenzone> DROP` und `OUTPUT -d <Gegenzone> DROP`, Kommentar `evalkit-partition` |
| Wer bleibt erreichbar | Messrechner und Decision Service erreichen beide Zonen weiterhin; nur A ↔ B ist getrennt |
| Nachweis | vor der Sperre muss der RGW der Gegenzone per TCP erreichbar sein, danach nicht mehr (`partition_wirksam`) |
| Schreiben in A | über den DS mit `--author-a` (Policy: `primary_zone` = zone-a) |
| Schreiben in B | über den DS mit `--author-b Ali` (Policy: `primary_zone := "zone-b" if input.author == "Ali"`) |
| Konflikt | derselbe Schlüssel einmal über A, einmal über B, Abstand `--conflict-gap`; abwechselnd A zuerst / B zuerst |
| Versionierung | `raw_primary` hat Object Lock → Bucket versioniert; beide Inhalte sollten als Versionen erhalten bleiben |
| Aufräumen | Regeln werden beim Verlassen des Blocks immer entfernt, auch nach einem Absturz (`Network.partition()`) |

Das Skript prüft vor jedem Lauf, ob die Policy beide Autoren wirklich in die erwarteten Zonen leitet
(Routing-Upload), und bricht sonst ab.

## Notfall: Regeln von Hand entfernen

Falls ein Lauf hart abgebrochen wurde (z. B. `kill -9`):
```
ssh root@ceph1 "iptables -S | grep evalkit-partition"   # sollte leer sein
ssh root@ceph1 "iptables -S | grep -- '--comment evalkit-partition' | sed 's/^-A /-D /' | while read -r rule; do iptables \$rule; done"
# dasselbe für ceph2
```

## Pilot

```
cd t2
python -m venv .venv
source .venv/bin/activate.fish
python -m pip install -e ..
python t2_partition.py --partition-seconds 120 --conflicts 4 --runs 1
```
Prüfen: `partition_wirksam = 1`, Routing ok, beide Seiten schreibbar, nach der Heilung `objekte_verloren = 0`.

## Serie

```
python t2_partition.py --partition-seconds 300 --conflicts 6 --runs 5 --yes
```

## Variante (noch nicht umgesetzt): verstellte Uhr

`evaluation.md` sieht eine Wiederholung mit verstellter Uhr in einer Zone vor, um die Auflösung
nach Zeitstempel zu zeigen. Das braucht einen Eingriff in die Zeit eines Ceph-Hosts (chrony
anhalten, Uhr verstellen) und ist bewusst noch nicht eingebaut.

## Erwartungen / offene Fragen für die Auswertung

- Bucket anlegen: in A (Master) erwartet erfolgreich, in B ohne erreichbaren Master erwartet Fehler.
- Konflikte: Bleiben beide Inhalte als Versionen erhalten (`konflikte_beide_erhalten`)?
  Gewinnt der später geschriebene Inhalt (`konflikte_neuere_gewinnt`)? Ist die latest-Version in
  beiden Zonen gleich (`konflikte_konsistent`)?
- Geht eine Version verloren (`konflikte_verloren` > 0), gehört das in die Limitationen.

## Laufnotizen

| Datum/Zeit | Szenario | Datei | Bemerkung |
|---|---|---|---|
| 28.11. 13:13 | Pilot, 120 s, 4 Konflikte | `T2_120s_20261128-131349` | ok; 2/4 Konflikte: latest = früher geschriebener Inhalt; Bucket B: 60 s Timeout. Danach `sync_anlauf_*`, `bucket_nach_heilung_*` ergänzt |
| 28.11. 14:01 | Serie, 300 s, 6 Konflikte, 5 Läufe | `T2_300s_20261128-140134` | gewertet; latest = kleinere `version_id` (30/30); Bucket B entsteht nicht nach Heilung |
