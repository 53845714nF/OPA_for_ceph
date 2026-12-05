#!/usr/bin/env python3
"""
T5 – Integrität und Scrubbing / Fixity (evaluation.md, Abschnitt T5) – NUR IM TESTCLUSTER

Ein Lauf verfälscht gezielt ein Byte eines Testobjekts auf dem OSD einer Zone und beobachtet,
ob Ceph das erkennt und repariert und ob ein Client jemals verfälschte Daten erhält:

  1. Upload    ein Testobjekt (--size-mb, < 4 MB, damit es in einem RADOS-Objekt liegt) über
               den DS; warten, bis es in beiden Zonen liegt
  2. Ort       RADOS-Objekt (versionierter Bucket: <marker>__:<version>_<key>), Placement Group
               und OSD in der Zone --zone bestimmen
  3. Verfälschen  noout setzen, OSD stoppen, mit ceph-objectstore-tool ein Byte bei --offset
               umkippen (get-bytes / set-bytes), OSD wieder starten
  4. Lesen     Objekt in der Zone direkt über S3 lesen (vor dem Scrub)
  5. Erkennen  ceph pg deep-scrub; warten, bis der Scrub gelaufen ist; rados list-inconsistent-obj
               und ceph health detail auswerten; erneut lesen
  6. Reparieren  ceph pg repair; warten; erneut prüfen und lesen
  7. Fixity    SHA-256 in beiden Zonen gegen den Upload (anwendungsseitige Prüfung, sieht auch
               Unterschiede zwischen den Zonen, die Ceph-Scrubbing nicht sieht)
  8. optional  --restore: intakten Inhalt aus der Gegenzone per S3 in die Zone zurückschreiben
  9. Aufräumen ggf. unfound-Testobjekt aufgeben (mark_unfound_lost delete), Testobjekte löschen,
               PG erneut scrubben, damit die Scrub-Fehler verschwinden;
               OSD läuft und noout ist entfernt – auch nach einem Absturz

Im Testbed haben alle Pools size 1: Ceph kann die Verfälschung erkennen (Daten-Digest), aber nicht
aus einer zweiten Kopie reparieren. Die einzige intakte Kopie liegt in der anderen Zone.

Lese-Ergebnis (Messgrößen lesen_*): 1 = korrekter Inhalt, 0 = Lesefehler, -1 = FALSCHER Inhalt.

Messgrößen (Spalte messgroesse): verfaelschung_wirksam, lesen_vor_scrub, erkannt, erkennung_dauer,
health_meldung, lesen_nach_scrub, repariert, reparatur_dauer, lesen_nach_reparatur,
unfound_nach_lesen/_nach_scrub/_nach_reparatur, unfound_aufgeloest,
falsche_daten_ausgeliefert, hash_fehler, hash_lesefehler, wiederhergestellt,
lesen_nach_wiederherstellung, health_bereinigt

Beispiel:   ./t5_fixity.py --zone B --runs 5
Auswertung: ./t5_fixity.py --summarize results/T5_*.csv
"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from base64 import b64encode
from hashlib import md5
from contextlib import contextmanager
from json import loads as json_loads
from time import monotonic, sleep

# Own Module
from evalkit import ceph
from evalkit.cli import Context, TestDefinition, main
from evalkit.convergence import (hash_status,
                                 record_hash_check,
                                 wait_for_convergence)
from evalkit.load import Uploader
from evalkit.log import log
from evalkit.s3 import (MB,
                        S3_ERRORS,
                        sha256_of_object)
from evalkit.shell import wait_until

PREFIX = "t5_"
RGW_HEAD_LIMIT_MB = 4   # rgw_max_chunk_size: bis hierhin liegen die Daten im Kopfobjekt
READ_CODES = {"ok": 1, "read_error": 0, "mismatch": -1}
SCRUB_HEALTH_CHECKS = ("OSD_SCRUB_ERRORS", "PG_DAMAGED", "OBJECT_UNFOUND", "PG_DEGRADED")

# Läuft im Container des gestoppten OSD (cephadm shell --name osd.<id>); kippt ein Byte um.
CORRUPT_SCRIPT = r'''
import base64, hashlib, json, subprocess, sys
data_path, pgid, oid, offset = sys.argv[1], sys.argv[2], base64.b64decode(sys.argv[3]).decode(), int(sys.argv[4])

def tool(*arguments):
    result = subprocess.run(["ceph-objectstore-tool", "--data-path", data_path, "--pgid", pgid, *arguments],
                            capture_output=True, text=True)
    if result.returncode != 0:
        print(json.dumps({"ok": False, "step": " ".join(arguments[-2:]), "error": result.stderr[-400:]}))
        sys.exit(1)
    return result.stdout

listing = [line for line in tool("--op", "list", oid).splitlines() if line.strip()]
if len(listing) != 1:
    print(json.dumps({"ok": False, "step": "list", "error": f"{len(listing)} Treffer fuer {oid}"}))
    sys.exit(1)
spec = json.dumps(json.loads(listing[0])[1])
tool(spec, "get-bytes", "/tmp/t5_before")
before = open("/tmp/t5_before", "rb").read()
changed = bytearray(before)
offset = min(offset, len(changed) - 1)
changed[offset] ^= 0xFF
open("/tmp/t5_after", "wb").write(changed)
tool(spec, "set-bytes", "/tmp/t5_after")
tool(spec, "get-bytes", "/tmp/t5_check")
check = open("/tmp/t5_check", "rb").read()
print(json.dumps({"ok": check == bytes(changed) and check != before, "size": len(before), "offset": offset,
                  "sha_before": hashlib.sha256(before).hexdigest(), "sha_after": hashlib.sha256(check).hexdigest()}))
'''


# --------------------------------------------------------------------------- #
# Argumente
# --------------------------------------------------------------------------- #

def add_arguments(argument_parser: ArgumentParser) -> None:
    """Testspezifische Argumente von T5."""
    argument_group = argument_parser.add_argument_group("Szenario")
    argument_group.add_argument("--zone", choices=["A", "B"], default="B",
                                help="Zone, in der das Objekt verfälscht wird (Standard B, nicht der Master)")
    argument_group.add_argument("--size-mb", type=float, default=1,
                                help=f"Größe des Testobjekts (< {RGW_HEAD_LIMIT_MB} MB)")
    argument_group.add_argument("--offset", type=int, default=None, help="Byte, das umgekippt wird (Standard: Mitte)")
    argument_group.add_argument("--order", choices=["scrub-first", "read-first"], default="scrub-first",
                                help="scrub-first: verfälschen -> Scrub -> Repair -> Lesen; "
                                     "read-first: verfälschen -> Lesen -> Scrub -> Lesen -> Repair -> Lesen")
    argument_group.add_argument("--restore", action="store_true",
                                help="intakten Inhalt aus der Gegenzone per S3 zurückschreiben (neue Version)")
    argument_group.add_argument("--category", default="raw_primary", help="replizierte Klasse")
    argument_group.add_argument("--author", default="T5-Messskript")

    argument_group = argument_parser.add_argument_group("Zeiten")
    argument_group.add_argument("--osd-timeout", type=float, default=300, help="max. Wartezeit auf OSD down/up")
    argument_group.add_argument("--scrub-timeout", type=float, default=900, help="max. Wartezeit auf Deep Scrub")
    argument_group.add_argument("--repair-timeout", type=float, default=900, help="max. Wartezeit auf Repair")
    argument_group.add_argument("--convergence-timeout", type=float, default=600)


def label(arguments: Namespace) -> str:
    """Teil des Dateinamens, z. B. zone-B."""
    return f"zone-{arguments.zone}_{arguments.order}"


def confirm(arguments: Namespace, testbed) -> str:
    """Rückfrage vor dem Start – der Test verändert Daten auf dem OSD."""
    return (f"In Zone {arguments.zone} ({testbed.zones[arguments.zone].host}) wird {arguments.runs}x der OSD "
            f"kurz gestoppt und ein Byte eines Testobjekts auf der Platte verfälscht (nur Testobjekte {PREFIX}*).")


# --------------------------------------------------------------------------- #
# Ein Lauf
# --------------------------------------------------------------------------- #

class FixityTest:
    """Ein T5-Lauf; jede Phase aus dem Modul-Docstring ist eine Methode."""

    def __init__(self, context: Context):
        self.context = context
        self.zone = context.arguments.zone
        self.other_zone = context.testbed.other(self.zone)
        self.ceph = context.testbed.ceph[self.zone]
        self.pool = f"{context.testbed.zones[self.zone].name}.rgw.buckets.data"
        self.reads: list[int] = []
        self.details: dict = {}
        context.info["fixity"] = self.details

    # ---- Hilfen ---------------------------------------------------------- #

    @property
    def arguments(self) -> Namespace:
        """Argumente des Durchlaufs."""
        return self.context.arguments

    @property
    def testbed(self):
        """Testbed des Durchlaufs."""
        return self.context.testbed

    def add(self, metric: str, value, unit: str, note: str = "") -> None:
        """Eine Messzeile."""
        self.context.measurement.add(metric, value, unit, note)

    def on_host(self, command: str, timeout: float = 600) -> tuple[int, str]:
        """Befehl als root auf dem Host der Zone (nicht im Ceph-Container)."""
        return self.testbed.network.run_on(self.zone, command, timeout)

    def read_object(self, record: dict, phase: str) -> None:
        """Liest das Objekt direkt aus der Zone und schreibt das Ergebnis als lesen_<phase>."""
        status, error, _ = hash_status(self.testbed.s3[self.zone], record, attempts=2, retry_delay=2)
        code = READ_CODES[status]
        self.reads.append(code)
        meaning = {1: "korrekter Inhalt", 0: f"Lesefehler: {error[:120]}", -1: "FALSCHER Inhalt ausgeliefert"}[code]
        self.add(f"lesen_{phase}", code, "code", meaning)
        log(f"  Lesen ({phase}): {meaning}")

    def scrub_stamp(self, pgid: str) -> str:
        """Zeitstempel des letzten Deep Scrub der PG."""
        try:
            return self.ceph.command_json(f"ceph pg {pgid} query -f json")["info"]["stats"]["last_deep_scrub_stamp"]
        except (KeyError, TypeError):
            for stats in self.ceph.command_json("ceph pg ls -f json").get("pg_stats", []):
                if stats.get("pgid") == pgid:
                    return stats.get("last_deep_scrub_stamp", "")
            return ""

    def inconsistent_errors(self, pgid: str, oid: str) -> list[str] | None:
        """Fehler des Objekts laut rados list-inconsistent-obj; None, wenn nicht als inkonsistent gemeldet."""
        try:
            report = self.ceph.command_json(f"rados list-inconsistent-obj {pgid} --format=json")
        except ceph.QUERY_ERRORS:
            return None
        for entry in report.get("inconsistents", []):
            if entry.get("object", {}).get("name") == oid:
                shard_errors = [error for shard in entry.get("shards", []) for error in shard.get("errors", [])]
                return sorted(set(entry.get("errors", []) + entry.get("union_shard_errors", []) + shard_errors))
        return None

    def unfound_objects(self, pgid: str) -> list[str] | None:
        """RADOS-Namen der Objekte, die in der PG als unfound gelten; None bei Abfragefehler."""
        try:
            report = self.ceph.command_json(f"ceph pg {pgid} list_unfound -f json")
        except ceph.QUERY_ERRORS:
            return None
        return [entry.get("oid", {}).get("oid", "") for entry in report.get("objects", [])]

    def record_unfound(self, oid: str, pgid: str, phase: str) -> None:
        """
        unfound_<phase>: Hat Ceph das Objekt aufgegeben? Bei size 1 verwirft der OSD ein Objekt, dessen
        Prüfsumme beim Lesen nicht stimmt, und findet keine zweite Kopie -> unfound, Zugriffe blockieren.
        """
        unfound = self.unfound_objects(pgid)
        self.details.setdefault("unfound", {})[phase] = unfound
        flagged = oid in (unfound or [])
        self.add(f"unfound_{phase}", int(flagged) if unfound is not None else "", "bool",
                 f"PG {pgid}: Objekt unfound, Zugriffe blockieren" if flagged
                 else ("Abfrage fehlgeschlagen" if unfound is None else "nicht unfound"))

    def health_checks(self) -> list[str]:
        """Aktive Health-Checks der Zone, z. B. OSD_SCRUB_ERRORS, PG_DAMAGED."""
        try:
            return sorted(self.ceph.command_json("ceph health detail -f json").get("checks", {}))
        except ceph.QUERY_ERRORS:
            return ["Abfrage fehlgeschlagen"]

    def wait_for_scrub(self, pgid: str, before: str, timeout: float) -> float | None:
        """Wartet, bis sich der Deep-Scrub-Zeitstempel der PG ändert. Rückgabe: Zeitpunkt oder None."""
        return wait_until(lambda: self.scrub_stamp(pgid) not in ("", before), timeout, 5)

    # ---- Ablauf ---------------------------------------------------------- #

    def execute(self) -> None:
        """Führt alle Phasen aus; OSD, noout und die Scrub-Fehler werden immer aufgeräumt."""
        if self.arguments.size_mb >= RGW_HEAD_LIMIT_MB:
            raise ValueError(f"--size-mb muss kleiner als {RGW_HEAD_LIMIT_MB} sein (Daten im Kopfobjekt)")
        record = self.upload()
        oid, pgid, osd_id = self.locate(record)
        try:
            self.corrupt(oid, pgid, osd_id, record)
            if self.arguments.order == "read-first":
                self.read_object(record, "vor_scrub")
                self.record_unfound(oid, pgid, "nach_lesen")
            self.detect(oid, pgid)
            self.record_unfound(oid, pgid, "nach_scrub")
            if self.arguments.order == "scrub-first":
                # zuerst reparieren, dann lesen: zeigt, was Scrub/Repair ohne vorherigen Lesezugriff leisten
                self.repair(oid, pgid)
                self.record_unfound(oid, pgid, "nach_reparatur")
                self.read_object(record, "nach_reparatur")
                self.record_unfound(oid, pgid, "nach_lesen")
            else:
                self.read_object(record, "nach_scrub")
                self.repair(oid, pgid)
                self.record_unfound(oid, pgid, "nach_reparatur")
                self.read_object(record, "nach_reparatur")
            self.add("falsche_daten_ausgeliefert", self.reads.count(-1), "lesevorgaenge",
                     f"von {len(self.reads)} Lesevorgängen in Zone {self.zone}")
            record_hash_check(self.context.measurement, self.testbed, [record], attempts=2)
            if self.arguments.restore:
                self.restore(record)
        finally:
            self.clean_up(pgid)

    # 1.–2. Upload und Ort --------------------------------------------------- #

    def upload(self) -> dict:
        """Testobjekt über den DS hochladen und warten, bis es in beiden Zonen liegt."""
        arguments = self.arguments
        uploader = Uploader(self.testbed.decision_service, self.context.journal, category=arguments.category,
                            author=arguments.author, timeout=(120, 300), key_prefix=PREFIX)
        record = uploader.upload("fixity", 1, arguments.size_mb)
        if not record["ok"]:
            raise RuntimeError(f"Upload fehlgeschlagen: {record.get('error', '')[:200]}")
        convergence = wait_for_convergence(self.testbed, [record], arguments.convergence_timeout, 2)
        if not convergence.done:
            raise RuntimeError("Testobjekt ist nicht in beiden Zonen angekommen")
        self.details["key"], self.details["bucket"] = record["key"], record["bucket"]
        return record

    def locate(self, record: dict) -> tuple[str, str, int]:
        """RADOS-Objekt mit den Daten, Placement Group und OSD in der Zone bestimmen."""
        size_bytes = int(self.arguments.size_mb * MB)
        listing = self.ceph.command(f"rados -p {self.pool} ls")
        candidates = [name for name in listing.splitlines() if name.endswith(f"_{record['key']}")]
        with_data = []
        for name in candidates:
            stat = self.ceph.command(f"rados -p {self.pool} stat '{name}'")
            if stat.strip().endswith(f"size {size_bytes}"):
                with_data.append(name)
        if len(with_data) != 1:
            raise RuntimeError(f"RADOS-Objekt nicht eindeutig: {len(with_data)} von {len(candidates)} Kandidaten "
                               f"mit {size_bytes} Byte")
        oid = with_data[0]
        mapping = self.ceph.command_json(f"ceph osd map {self.pool} '{oid}' -f json")
        pgid, osd_id = mapping["pgid"], mapping["acting_primary"]
        self.details.update(oid=oid, pgid=pgid, osd=osd_id, pool=self.pool)
        log(f"Objekt {oid} liegt in PG {pgid} auf osd.{osd_id} (Zone {self.zone})")
        return oid, pgid, osd_id

    # 3. Verfälschen --------------------------------------------------------- #

    @contextmanager
    def stopped_osd(self, osd_id: int):
        """Stoppt den OSD (mit noout) und startet ihn garantiert wieder."""
        fsid = self.ceph.command("ceph fsid").strip()
        unit = f"ceph-{fsid}@osd.{osd_id}.service"
        self.ceph.command("ceph osd set noout")
        try:
            return_code, output = self.on_host(f"systemctl stop {unit}")
            if return_code != 0:
                raise RuntimeError(f"OSD ließ sich nicht stoppen: {output[-200:]}")
            yield
        finally:
            return_code, output = self.on_host(f"systemctl start {unit}")
            if return_code != 0:
                log(f"!!! osd.{osd_id} ließ sich nicht starten: {output[-200:]}")
            up = wait_until(lambda: self.osd_up(osd_id), self.arguments.osd_timeout, 3)
            self.ceph.command("ceph osd unset noout")
            if up is None:
                raise RuntimeError(f"osd.{osd_id} nach {self.arguments.osd_timeout:.0f} s nicht wieder up")

    def pg_active(self, pgid: str) -> bool:
        """True, wenn die PG wieder active ist (nach dem Neustart des OSD)."""
        try:
            return "active" in self.ceph.command_json(f"ceph pg {pgid} query -f json").get("state", "")
        except ceph.QUERY_ERRORS:
            return False

    def osd_up(self, osd_id: int) -> bool:
        """True, wenn der OSD laut osd dump up ist."""
        try:
            osds = self.ceph.command_json("ceph osd dump -f json")["osds"]
            return any(osd["osd"] == osd_id and osd["up"] == 1 for osd in osds)
        except ceph.QUERY_ERRORS:
            return False

    def corrupt(self, oid: str, pgid: str, osd_id: int, record: dict) -> None:
        """Kippt bei gestopptem OSD ein Byte des Objekts um (ceph-objectstore-tool)."""
        size_bytes = int(self.arguments.size_mb * MB)
        offset = self.arguments.offset if self.arguments.offset is not None else size_bytes // 2
        script = b64encode(CORRUPT_SCRIPT.encode()).decode()
        oid_encoded = b64encode(oid.encode()).decode()
        log(f"Verfälsche Byte {offset} auf osd.{osd_id} (OSD wird kurz gestoppt) ...")
        with self.stopped_osd(osd_id):
            _, output = self.on_host(
                f"cephadm shell --name osd.{osd_id} -- bash -c 'echo {script} | base64 -d > /tmp/t5_corrupt.py && "
                f"python3 /tmp/t5_corrupt.py /var/lib/ceph/osd/ceph-{osd_id} {pgid} {oid_encoded} {offset}'", 900)
        result = next((json_loads(line) for line in reversed(output.splitlines()) if line.startswith("{")),
                      {"ok": False, "error": output[-300:]})
        if wait_until(lambda: self.pg_active(pgid), self.arguments.osd_timeout, 3) is None:
            raise RuntimeError(f"PG {pgid} nach {self.arguments.osd_timeout:.0f} s nicht wieder active")
        self.details["corruption"] = result
        self.add("verfaelschung_wirksam", int(bool(result.get("ok"))), "bool",
                 f"Byte {result.get('offset', offset)}, SHA vorher {result.get('sha_before', '?')[:12]} = Upload: "
                 f"{result.get('sha_before') == record['sha256']}" if result.get("ok")
                 else f"{result.get('step', '')}: {result.get('error', '')[:200]}")
        if not result.get("ok"):
            raise RuntimeError(f"Verfälschung fehlgeschlagen: {result}")

    # 5.–6. Erkennen und Reparieren ------------------------------------------ #

    def detect(self, oid: str, pgid: str) -> None:
        """Deep Scrub anstoßen und auswerten, ob das Objekt als inkonsistent gemeldet wird."""
        before = self.scrub_stamp(pgid)
        started_at = monotonic()
        self.ceph.command(f"ceph pg deep-scrub {pgid}")
        log(f"Deep Scrub von PG {pgid} angestoßen ...")
        scrubbed_at = self.wait_for_scrub(pgid, before, self.arguments.scrub_timeout)
        errors = self.inconsistent_errors(pgid, oid) if scrubbed_at else None
        checks = self.health_checks()
        self.details["scrub"] = {"errors": errors, "health_checks": checks}
        self.add("erkannt", int(errors is not None), "bool",
                 ", ".join(errors) if errors else ("Scrub ohne Befund" if scrubbed_at else "Scrub lief nicht"))
        self.add("erkennung_dauer", round(scrubbed_at - started_at, 3) if scrubbed_at else "", "s",
                 "deep-scrub angestoßen -> Scrub abgeschlossen")
        scrub_checks = [check for check in checks if check in ("OSD_SCRUB_ERRORS", "PG_DAMAGED")]
        self.add("health_meldung", int(bool(scrub_checks)), "bool", ", ".join(checks))

    def repair(self, oid: str, pgid: str) -> None:
        """ceph pg repair; danach erneut prüfen, ob das Objekt noch als inkonsistent gilt."""
        before = self.scrub_stamp(pgid)
        started_at = monotonic()
        self.ceph.command(f"ceph pg repair {pgid}")
        log(f"Repair von PG {pgid} angestoßen ...")
        repaired_at = self.wait_for_scrub(pgid, before, self.arguments.repair_timeout)
        errors = self.inconsistent_errors(pgid, oid) if repaired_at else ["Repair lief nicht"]
        self.details["repair"] = {"errors": errors, "health_checks": self.health_checks()}
        self.add("repariert", int(repaired_at is not None and errors is None), "bool",
                 "nicht mehr inkonsistent" if errors is None else f"weiterhin: {', '.join(errors)}")
        self.add("reparatur_dauer", round(repaired_at - started_at, 3) if repaired_at else "", "s")

    # 8. Wiederherstellen ---------------------------------------------------- #

    def restore(self, record: dict) -> None:
        """Intakten Inhalt aus der Gegenzone lesen und per S3 als neue Version zurückschreiben."""
        source = self.testbed.s3[self.other_zone]
        try:
            body = source.get_object(Bucket=record["bucket"], Key=record["key"])["Body"].read()
            intact = sha256_of_object(source, record["bucket"], record["key"]) == record["sha256"]
            if intact:
                # Content-MD5 ist bei Buckets mit Object Lock Pflicht
                checksum = b64encode(md5(body).digest()).decode()  # nosec: Prüfsumme, keine Kryptografie
                self.testbed.s3[self.zone].put_object(Bucket=record["bucket"], Key=record["key"], Body=body,
                                                      ContentMD5=checksum)
        except S3_ERRORS as error:
            self.add("wiederhergestellt", 0, "bool", f"{type(error).__name__}: {error}"[:200])
            return
        self.add("wiederhergestellt", int(intact), "bool",
                 f"aus Zone {self.other_zone} (neue Version)" if intact else f"auch Zone {self.other_zone} fehlerhaft")
        if intact:
            sleep(2)
            self.read_object(record, "nach_wiederherstellung")

    # 9. Aufräumen ----------------------------------------------------------- #

    def clean_up(self, pgid: str) -> None:
        """Testobjekte löschen und die PG erneut scrubben, damit die Scrub-Fehler verschwinden."""
        log("Räume auf: Testobjekte löschen, PG erneut scrubben ...")
        self.resolve_unfound(pgid)
        return_code, output = ceph.cleanup(self.testbed, PREFIX)
        if return_code != 0:
            log(f"  Aufräumen meldet Fehler: {output[-300:]}")
        before = self.scrub_stamp(pgid)
        self.ceph.command(f"ceph pg deep-scrub {pgid}")
        self.wait_for_scrub(pgid, before, self.arguments.scrub_timeout)
        remaining = [check for check in self.health_checks() if check in SCRUB_HEALTH_CHECKS]
        self.add("health_bereinigt", int(not remaining), "bool", ", ".join(remaining) or "keine Scrub-Fehler mehr")
        if remaining:
            log(f"!!! Zone {self.zone} meldet weiterhin {remaining}; ggf. 'ceph pg repair {pgid}' von Hand")


    def resolve_unfound(self, pgid: str) -> None:
        """
        Gibt das verfälschte Testobjekt auf, falls Ceph es als unfound markiert hat
        (ceph pg <pgid> mark_unfound_lost delete). Sonst blockiert das Löschen des Objekts dauerhaft.
        Nur, wenn ausschließlich Testobjekte (PREFIX) der PG unfound sind.
        """
        unfound = self.unfound_objects(pgid)
        if not unfound:
            return
        if not all(f"_{PREFIX}" in name for name in unfound):
            log(f"!!! PG {pgid} hat unfound-Objekte, die keine Testobjekte sind: {unfound}; nicht angefasst")
            self.add("unfound_aufgeloest", 0, "bool", "fremde Objekte unfound, nicht angefasst")
            return
        self.ceph.command(f"ceph pg {pgid} mark_unfound_lost delete")
        cleared = wait_until(lambda: not self.unfound_objects(pgid), 120, 3)
        self.add("unfound_aufgeloest", int(cleared is not None), "bool",
                 f"mark_unfound_lost delete für {len(unfound)} Testobjekt(e)")
        log(f"  PG {pgid}: {len(unfound)} unfound-Testobjekt(e) aufgegeben ({'ok' if cleared else 'Timeout'})")


def run(context: Context) -> None:
    """Ein T5-Lauf (siehe Modul-Docstring)."""
    context.measurement.defaults.update(size_mb=context.arguments.size_mb)
    FixityTest(context).execute()


if __name__ == "__main__":
    raise SystemExit(main(TestDefinition("T5", run, prefix=PREFIX, add_arguments=add_arguments,
                                         label=label, row_id=lambda arguments: "T5", confirm=confirm)))
