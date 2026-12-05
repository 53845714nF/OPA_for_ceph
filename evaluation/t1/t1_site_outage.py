#!/usr/bin/env python3
"""
T1 – Standortausfall und Wiederherstellungszeit (evaluation.md, Abschnitt T1)

Ablauf je Lauf (Aufräumen, Sync-Abgleich und Preflight erledigt evalkit vorher):
  1. Grundlast   --rate Uploads/s à --load-mb MB über den DS (offene Last, jede
                 --negative-every-te Anfrage in der nicht replizierten Klasse), 1 Lesezugriff
                 je --read-interval; Kontrolle: Bucket in der verbleibenden Zone anlegen
  2. Ausfall     VM der Zone --fail-zone über Proxmox abschalten (hard: qm stop,
                 soft: qm shutdown) -> RPO-Fenster: bestätigte Objekte, die nur in der
                 ausgefallenen Zone liegen
  3. Ausfallphase  --volume-mb zusätzlich schreiben (Objekte à --bulk-object-mb), Bucket
                 anlegen (Metadaten-Operation), mindestens --outage-seconds
  4. Rückkehr    Last stoppen, VM starten, messen bis RGW antwortet (up_at), alle Objekte
                 in beiden Zonen liegen (objects_at) und der Sync überall "caught up" meldet (synced_at)
  5. Prüfung     SHA-256 in beiden Zonen, Souveränität der nicht replizierten Klasse,
                 Sync-Fehlerliste (nur Einträge dieses Laufs)

Messgrößen (Spalte messgroesse): fehlerrate_grundlast/_ausfall, lese_fehlerrate_ausfall,
failover_anteil, upload_dauer_*, erste_schreibung_nach_ausfall, schreib_unterbrechung,
upload_wartezeit_*_ausfall, uploads_nicht_gesendet, bucket_anlegen_*, bucket_nach_rueckkehr,
rpo_fenster_objekte/_mb, bulk_fehler, ausfall_dauer, daten_ausfall_mb,
boot_dauer, rto_objekte (Hauptgröße), rto_sync, rto_gesamt, rpo_verloren, hash_fehler, hash_lesefehler,
souveraenitaet_verstoesse, sync_fehler_a/_b

Fällt die Master-Zone A aus (Stufe 2), versucht der DS jeden Upload zuerst in A (Connect-Timeout)
und dauert entsprechend länger. Die offene Last staut sich dann im Pool: upload_wartezeit_* misst
die Wartezeit bis zum Senden, beim Stopp verworfene Uploads zählt uploads_nicht_gesendet.
Ein Bucket, der ohne Master nicht angelegt werden konnte, kann nach der Rückkehr trotzdem
entstehen (vgl. T2) -> bucket_nach_rueckkehr; er wird danach gelöscht.

Beispiel (Pilot):  ./t1_site_outage.py --fail-zone B --mode soft --volume-mb 100
Auswertung:        ./t1_site_outage.py --summarize results/T1_*.csv
"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from os import urandom
from threading import Thread
from time import monotonic, sleep

# Own Module
from evalkit.cli import Context, TestDefinition, main
from evalkit.convergence import (Convergence,
                                 expected_objects,
                                 record_hash_check,
                                 record_sync_errors,
                                 sync_errors_by_zone,
                                 wait_for_convergence)
from evalkit.load import (UPLOAD_KINDS,
                          LoadGenerator,
                          LoadProfile,
                          ReadProber,
                          Uploader)
from evalkit.log import log
from evalkit.proxmox import Outage
from evalkit.results import (median_or_blank,
                             p95_or_blank,
                             percent)
from evalkit.s3 import (MB,
                        bucket_exists,
                        create_bucket,
                        delete_bucket,
                        object_exists,
                        remove_existing,
                        rgw_reachable)
from evalkit.shell import wait_until

PREFIX = "t1_"
# Ein ohne Master gehaltenes Bucket-Anlegen kann bis ca. 80 s nach der Rückkehr noch ausgeführt werden
LATE_BUCKET_WAIT = 180


# --------------------------------------------------------------------------- #
# Argumente
# --------------------------------------------------------------------------- #

def add_arguments(argument_parser: ArgumentParser) -> None:
    """Testspezifische Argumente von T1."""
    argument_group = argument_parser.add_argument_group("Szenario")
    argument_group.add_argument("--fail-zone", choices=["A", "B"], required=True,
                                help="welche Zone ausfällt (A = Master)")
    argument_group.add_argument("--mode", choices=["hard", "soft"], required=True,
                                help="hard: qm stop, soft: qm shutdown")
    argument_group.add_argument("--volume-mb", type=int, required=True,
                                help="Datenmenge, die während des Ausfalls geschrieben wird")

    argument_group = argument_parser.add_argument_group("Last")
    argument_group.add_argument("--rate", type=float, default=5, help="Uploads/s Grundlast")
    argument_group.add_argument("--load-mb", type=float, default=1, help="Größe der Grundlast-Objekte")
    argument_group.add_argument("--load-workers", type=int, default=32, help="max. gleichzeitige Grundlast-Uploads")
    argument_group.add_argument("--negative-every", type=int, default=10,
                                help="jede n-te Grundlast-Anfrage in --negative-category (0 = nie)")
    argument_group.add_argument("--read-interval", type=float, default=1.0, help="Sekunden zwischen Lesezugriffen")
    argument_group.add_argument("--baseline-seconds", type=float, default=60,
                                help="Dauer der Grundlast vor dem Ausfall")
    argument_group.add_argument("--outage-seconds", type=float, default=120, help="Mindestdauer des Ausfalls")
    argument_group.add_argument("--bulk-object-mb", type=int, default=128)
    argument_group.add_argument("--bulk-parallel", type=int, default=2)
    argument_group.add_argument("--upload-timeout", type=float, default=900, help="Lese-Timeout je Upload in s")
    argument_group.add_argument("--connect-timeout", type=float, default=120,
                                help="Timeout zum DS in s (gilt in requests auch beim Senden des Bodys)")
    argument_group.add_argument("--category", default="raw_primary")
    argument_group.add_argument("--negative-category", default="metadata_manifests")
    argument_group.add_argument("--author", default="T1-Messskript")

    argument_group = argument_parser.add_argument_group("Zeiten")
    argument_group.add_argument("--shutdown-timeout", type=float, default=300)
    argument_group.add_argument("--boot-timeout", type=float, default=900)
    argument_group.add_argument("--convergence-timeout", type=float, default=7200)
    argument_group.add_argument("--convergence-interval", type=float, default=5)
    argument_group.add_argument("--verify", choices=["all", "load", "none"], default="all",
                                help="SHA-256-Prüfung: alle Objekte, nur Grundlast oder keine")


def label(arguments: Namespace) -> str:
    """Teil des Dateinamens, z. B. B_hard_1024MB."""
    return f"{arguments.fail_zone}_{arguments.mode}_{arguments.volume_mb}MB"


def row_id(arguments: Namespace) -> str:
    """test_id in den CSV-Zeilen, z. B. T1-B-hard."""
    return f"T1-{arguments.fail_zone}-{arguments.mode}"


def confirm(arguments: Namespace, testbed) -> str:
    """Rückfrage vor dem Start."""
    return (f"VM {testbed.zones[arguments.fail_zone].vmid} (Zone {arguments.fail_zone}) wird "
            f"{arguments.runs}x {arguments.mode} abgeschaltet.")


# --------------------------------------------------------------------------- #
# Auswertung der Ausfallphase aus dem Journal
# --------------------------------------------------------------------------- #

def error_rate(records: list[dict]) -> tuple:
    """(Fehlerrate in %, Einheit, n)."""
    return percent(sum(not record["ok"] for record in records), len(records)), "%", len(records)


def write_availability(records: list[dict], failed_at: float, restarted_at: float) -> tuple:
    """(schreib_unterbrechung, erste_schreibung_nach_ausfall) aus den bestätigten Uploads."""
    acknowledged = sorted(record["ended_at"] for record in records
                          if record["kind"] in UPLOAD_KINDS and record["ok"] and record["ended_at"] <= restarted_at)
    before = [moment for moment in acknowledged if moment < failed_at]
    sequence = ([before[-1]] if before else []) + [moment for moment in acknowledged if moment >= failed_at]
    gaps = [later - earlier for earlier, later in zip(sequence, sequence[1:])]
    first_after = [record["ended_at"] for record in records
                   if record["kind"] in UPLOAD_KINDS and record["ok"] and record["started_at"] >= failed_at]
    return (round(max(gaps), 3) if gaps else "",
            round(min(first_after) - failed_at, 3) if first_after else "")


def analyze_window(records: list[dict], failed_at: float, restarted_at: float, primary_zone: str) -> dict:
    """Verfügbarkeit vor und während des Ausfalls: Messgröße -> (Wert, Einheit, n)."""
    uploads = [record for record in records if record["kind"] in ("load", "negative")]
    baseline = [record for record in uploads if record["ended_at"] < failed_at]
    window = [record for record in uploads if record["ended_at"] >= failed_at and record["started_at"] < restarted_at]
    reads = [record for record in records
             if record["kind"] == "read" and record["ended_at"] >= failed_at and record["started_at"] < restarted_at]
    window_ok = [record for record in window if record["ok"]]
    failovers = sum(record.get("uploaded_zone") != primary_zone for record in window_ok)
    largest_gap, first_write = write_availability(records, failed_at, restarted_at)
    queue_delays = [float(record["queue_delay"]) for record in window if record.get("queue_delay") not in (None, "")]
    return {
        "fehlerrate_grundlast": error_rate(baseline),
        "fehlerrate_ausfall": error_rate(window),
        "lese_fehlerrate_ausfall": error_rate(reads),
        "failover_anteil": (percent(failovers, len(window_ok)), "%", len(window_ok)),
        "upload_dauer_median_grundlast": (median_or_blank([record["duration"] for record in baseline
                                                           if record["ok"]]), "s", len(baseline)),
        "upload_dauer_median_ausfall": (median_or_blank([record["duration"] for record in window_ok]),
                                        "s", len(window_ok)),
        "upload_dauer_p95_ausfall": (p95_or_blank([record["duration"] for record in window_ok]), "s", len(window_ok)),
        "upload_wartezeit_p95_ausfall": (p95_or_blank(queue_delays), "s", len(queue_delays)),
        "upload_wartezeit_max_ausfall": (round(max(queue_delays), 3) if queue_delays else "", "s", len(queue_delays)),
        "erste_schreibung_nach_ausfall": (first_write, "s", ""),
        "schreib_unterbrechung": (largest_gap, "s", ""),
    }


def bulk_sizes(volume_mb: int, object_mb: int) -> list[int]:
    """Teilt die Datenmenge in Objekte à object_mb auf (das letzte ggf. kleiner)."""
    count = ceil(volume_mb / object_mb) if volume_mb > 0 else 0
    sizes = [object_mb] * count
    if count and volume_mb % object_mb:
        sizes[-1] = volume_mb % object_mb
    return sizes


# --------------------------------------------------------------------------- #
# Ein Lauf
# --------------------------------------------------------------------------- #

class SiteOutage:
    """Ein T1-Lauf; jede Phase aus dem Modul-Docstring ist eine Methode."""

    def __init__(self, context: Context):
        self.context = context
        arguments = context.arguments
        self.failed_zone = arguments.fail_zone
        self.surviving_zone = context.testbed.other(arguments.fail_zone)
        self.timeline: dict = {}
        context.info["timeline_seconds"] = self.timeline
        self.uploader = Uploader(context.testbed.decision_service, context.journal, category=arguments.category,
                                 author=arguments.author, timeout=(arguments.connect_timeout, arguments.upload_timeout),
                                 key_prefix=PREFIX)
        self.load_generator = LoadGenerator(self.uploader, LoadProfile(
            rate=arguments.rate, size_mb=arguments.load_mb, workers=arguments.load_workers,
            negative_category=arguments.negative_category, negative_every=arguments.negative_every))
        self.read_prober = ReadProber(context.testbed.decision_service, context.journal,
                                      interval=arguments.read_interval, random_generator=context.random_generator)
        self.load_stopped = False
        self.outage_bucket = f"t1-meta-{context.tag.replace('_', '-')}-a"
        self.outage_bucket_result: dict = {}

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

    def relative(self, timestamp: float | None = None) -> float:
        """Zeitpunkt relativ zum Laufbeginn (Journal-Zeitachse)."""
        return self.context.journal.relative(timestamp)

    def stop_load(self) -> None:
        """Stoppt Grundlast und Lesezugriffe (idempotent)."""
        if not self.load_stopped:
            self.load_stopped = True
            self.load_generator.stop()
            self.read_prober.stop()
            self.add("uploads_nicht_gesendet", self.load_generator.not_sent, "anfragen",
                     "beim Stopp der Last noch in der Warteschlange (alle Worker belegt)")

    # ---- Ablauf ---------------------------------------------------------- #

    def execute(self) -> None:
        """Führt alle Phasen aus; Last und Test-Bucket werden immer aufgeräumt."""
        self.check_preconditions()
        sync_errors_before = sync_errors_by_zone(self.testbed)
        self.warm_up()
        try:
            self.run_baseline()
            restarted_at = self.run_outage()
            up_at = self.wait_for_rgw(restarted_at)
            records = self.context.journal.snapshot()
            expected = expected_objects(records, self.arguments.category)
            convergence = self.wait_for_recovery(expected, up_at)
            self.record_availability(records, expected)
            self.record_recovery(convergence, up_at, restarted_at)
            self.verify(records, expected)
            self.record_late_bucket(up_at)
            record_sync_errors(self.context.measurement, self.testbed, sync_errors_before,
                               f"{PREFIX}{self.context.tag}_")
        finally:
            self.stop_load()
            self.remove_outage_bucket()

    def check_preconditions(self) -> None:
        """Beide VMs müssen laufen."""
        for zone in self.testbed.zones:
            state = self.testbed.proxmox.status(zone)
            if state != "running":
                raise RuntimeError(f"VM der Zone {zone} läuft nicht (qm status: {state})")

    def warm_up(self) -> None:
        """Erster Upload je Bucket richtet die Sync-Gruppe per SSH ein und wird nicht gewertet."""
        for category in {self.arguments.category, self.arguments.negative_category} - {None, ""}:
            response = self.testbed.decision_service.upload_bytes(
                urandom(MB), f"{PREFIX}warmup_{self.context.tag}_{category}.bin", category, self.arguments.author,
                (self.arguments.connect_timeout, self.arguments.upload_timeout))
            log(f"Aufwärm-Upload {category}: HTTP {response.status_code}")

    # 1. Grundlast ----------------------------------------------------------- #

    def run_baseline(self) -> None:
        """Grundlast starten und laufen lassen; Kontrolle: Bucket anlegen klappt mit allen Zonen."""
        log(f"Grundlast {self.arguments.rate}/s für {self.arguments.baseline_seconds:.0f} s ...")
        self.load_generator.start()
        self.read_prober.start()
        sleep(self.arguments.baseline_seconds)
        control_bucket = f"t1-meta-{self.context.tag.replace('_', '-')}-v"
        control_result = create_bucket(self.testbed.s3[self.surviving_zone], control_bucket)
        if control_result["ok"]:
            delete_bucket(self.testbed.s3[self.surviving_zone], control_bucket)
        self.add("bucket_anlegen_grundlast", int(control_result["ok"]), "bool",
                 f"Zone {self.surviving_zone}, {control_result['duration']} s {control_result['error']}".strip())

    # 2.–4. Ausfall, Ausfallphase, Rückkehr ---------------------------------- #

    def run_outage(self) -> float:
        """Zone abschalten, während des Ausfalls schreiben, wieder starten. Rückgabe: Startzeitpunkt."""
        self.context.journal.phase = "outage"
        log(f"AUSFALL Zone {self.failed_zone} ({self.arguments.mode}) ...")
        with self.testbed.proxmox.outage(self.failed_zone, self.arguments.mode,
                                         self.arguments.shutdown_timeout) as outage:
            down_at = self.record_failure(outage)
            self.record_rpo_window()
            self.write_during_outage(down_at)
            self.stop_load()
            self.context.journal.phase = "recovery"
            log(f"Starte Zone {self.failed_zone} wieder ...")
            outage.restart()
            self.timeline["restarted_at"] = self.relative(outage.restarted_at)
            return outage.restarted_at

    def record_failure(self, outage: Outage) -> float:
        """Zeitpunkte des Ausfalls; wartet, bis der RGW der Zone nicht mehr antwortet."""
        self.timeline["failed_at"] = self.relative(outage.started_at)
        self.timeline["power_off_returned_at"] = self.relative(outage.off_at)
        if outage.fallback:
            log(f"  qm shutdown fehlgeschlagen, hart gestoppt ({outage.output[-200:]})")
            self.context.info["shutdown_fallback"] = outage.output[-300:]
        failed_rgw = self.testbed.zones[self.failed_zone].rgw
        down_at = wait_until(lambda: not rgw_reachable(failed_rgw), 120, 0.2) or monotonic()
        self.timeline["down_at"] = self.relative(down_at)
        log(f"  Zone {self.failed_zone} nicht mehr erreichbar nach {down_at - outage.started_at:.1f} s")
        return down_at

    def record_rpo_window(self) -> None:
        """RPO-Fenster: vor dem Ausfall bestätigt, in der ausgefallenen Zone, in der anderen noch nicht."""
        failed_zone_name = self.testbed.zones[self.failed_zone].name
        acknowledged = [record for record in expected_objects(self.context.journal.snapshot(), self.arguments.category)
                        if record["uploaded_zone"] == failed_zone_name
                        and record["ended_at"] <= self.timeline["failed_at"]]
        pending = {self.surviving_zone: {(record["bucket"], record["key"]) for record in acknowledged}}
        remove_existing(self.testbed.s3, pending)
        missing = pending[self.surviving_zone]
        rpo_megabytes = sum(float(record["size_mb"]) for record in acknowledged
                            if (record["bucket"], record["key"]) in missing)
        self.add("rpo_fenster_objekte", len(missing), "objekte",
                 f"von {len(acknowledged)} vor dem Ausfall bestätigten in Zone {self.failed_zone}")
        self.add("rpo_fenster_mb", round(rpo_megabytes, 1), "MB")
        self.context.info["rpo_window_keys"] = sorted(key for _, key in missing)

    def write_during_outage(self, down_at: float) -> None:
        """Bulk-Daten schreiben, Bucket anlegen (Metadaten-Operation), Mindestdauer abwarten."""
        arguments = self.arguments
        surviving_client = self.testbed.s3[self.surviving_zone]
        bucket_thread = Thread(target=lambda: self.outage_bucket_result.update(
            create_bucket(surviving_client, self.outage_bucket)), daemon=True)
        bucket_thread.start()

        sizes = bulk_sizes(arguments.volume_mb, arguments.bulk_object_mb)
        log(f"Schreibe {arguments.volume_mb} MB als {len(sizes)} Objekt(e) während des Ausfalls ...")
        self.timeline["bulk_started_at"] = self.relative()
        with ThreadPoolExecutor(arguments.bulk_parallel) as executor:
            bulk_records = list(executor.map(
                lambda index_and_size: self.uploader.upload("bulk", index_and_size[0] + 1, index_and_size[1]),
                enumerate(sizes)))
        self.timeline["bulk_ended_at"] = self.relative()
        failed_bulk = [record for record in bulk_records if not record["ok"]]
        self.add("bulk_fehler", len(failed_bulk), "objekte", f"von {len(bulk_records)}; "
                 + "; ".join(sorted({record.get('error', '')[:80] for record in failed_bulk}))[:200])
        if failed_bulk:
            log(f"  WARNUNG: {len(failed_bulk)} von {len(bulk_records)} Bulk-Uploads fehlgeschlagen")

        remaining = arguments.outage_seconds - (monotonic() - down_at)
        if remaining > 0:
            log(f"  warte noch {remaining:.0f} s (Mindestdauer des Ausfalls) ...")
            sleep(remaining)
        bucket_thread.join(timeout=120)
        result = self.outage_bucket_result
        self.add("bucket_anlegen_ausfall", int(bool(result.get("ok"))), "bool",
                 f"Zone {self.surviving_zone}, {result.get('duration', '?')} s "
                 f"{result.get('error', 'kein Ergebnis')}".strip())

    # 4. Wiederherstellung --------------------------------------------------- #

    def wait_for_rgw(self, restarted_at: float) -> float:
        """Wartet, bis der RGW der zurückgekehrten Zone wieder antwortet."""
        failed_rgw = self.testbed.zones[self.failed_zone].rgw
        up_at = wait_until(lambda: rgw_reachable(failed_rgw), self.arguments.boot_timeout, 0.5)
        if up_at is None:
            raise RuntimeError(f"RGW der Zone {self.failed_zone} nach {self.arguments.boot_timeout:.0f} s "
                               f"nicht erreichbar")
        self.timeline["up_at"] = self.relative(up_at)
        log(f"  RGW Zone {self.failed_zone} antwortet nach {up_at - restarted_at:.1f} s, warte auf Abgleich ...")
        return up_at

    def wait_for_recovery(self, expected: list[dict], up_at: float) -> Convergence:
        """Wartet, bis alle Objekte in beiden Zonen liegen und der Sync abgeglichen ist."""
        convergence = wait_for_convergence(self.testbed, expected, self.arguments.convergence_timeout,
                                           self.arguments.convergence_interval, reference_time=up_at)
        self.timeline["objects_at"] = self.relative(convergence.objects_at) if convergence.objects_at else None
        self.timeline["synced_at"] = self.relative(convergence.synced_at) if convergence.synced_at else None
        if self.context.log_directory:
            for zone, output in convergence.sync_output.items():
                path = self.context.log_directory / f"T1_{self.context.tag}_sync_{zone}_after.txt"
                path.write_text(output, encoding="utf-8")
        return convergence

    def record_availability(self, records: list[dict], expected: list[dict]) -> None:
        """Messgrößen zur Verfügbarkeit während des Ausfalls und zur geschriebenen Datenmenge."""
        window_metrics = analyze_window(records, self.timeline["failed_at"], self.timeline["restarted_at"],
                                        self.testbed.primary_zone.name)
        for metric, (value, unit, count) in window_metrics.items():
            self.add(metric, value, unit, f"n={count}" if count != "" else "")
        during_outage = [record for record in expected
                         if record["kind"] == "bulk" or record["started_at"] >= self.timeline["failed_at"]]
        self.add("ausfall_dauer", round(self.timeline["restarted_at"] - self.timeline["down_at"], 3), "s")
        self.add("daten_ausfall_mb", round(sum(float(record["size_mb"]) for record in during_outage), 1), "MB")

    def record_recovery(self, convergence: Convergence, up_at: float, restarted_at: float) -> None:
        """Messgrößen zur Wiederherstellung (Boot, RTO, Verluste)."""
        arguments = self.arguments
        self.add("boot_dauer", round(up_at - restarted_at, 3), "s")
        self.add("rto_objekte", round(convergence.objects_at - up_at, 3) if convergence.objects_at else "", "s",
                 f"{convergence.count} Objekte" if convergence.objects_at
                 else f"Timeout {arguments.convergence_timeout:.0f} s")
        self.add("rto_sync", round(convergence.synced_at - up_at, 3) if convergence.synced_at else "", "s",
                 f"Abfrage alle {arguments.convergence_interval:.0f} s + cephadm shell")
        self.add("rto_gesamt", round(max(convergence.objects_at, convergence.synced_at) - restarted_at, 3)
                 if convergence.done else "", "s", "VM-Start bis Abgleich")
        self.add("rpo_verloren", len(convergence.lost), "objekte",
                 "; ".join(key for _, key in sorted(convergence.lost))[:200])

    def remove_outage_bucket(self) -> None:
        """Löscht den Bucket aus der Ausfallphase, falls es ihn (inzwischen) gibt; über den Master."""
        if self.outage_bucket_result.get("ok") or any(
                bucket_exists(client, self.outage_bucket) for client in self.testbed.s3.values()):
            delete_bucket(self.testbed.s3[self.testbed.primary_zone.key], self.outage_bucket)

    def record_late_bucket(self, up_at: float) -> None:
        """
        Ist der im Ausfall abgelehnte Bucket nach der Rückkehr doch entstanden? (vgl. T2)
        Wartet bis LATE_BUCKET_WAIT s nach up_at darauf.
        """
        if self.outage_bucket_result.get("ok"):
            return
        appeared_at = wait_until(
            lambda: any(bucket_exists(client, self.outage_bucket) for client in self.testbed.s3.values()),
            max(0.0, up_at + LATE_BUCKET_WAIT - monotonic()), 2)
        zones = [zone for zone, client in self.testbed.s3.items() if bucket_exists(client, self.outage_bucket)]
        if zones:
            when = f"{appeared_at - up_at:.0f} s nach Rückkehr des RGW" if appeared_at else "Zeitpunkt unbekannt"
            note = f"vorhanden in Zone {', '.join(zones)}, {when}"
        else:
            note = f"bis {LATE_BUCKET_WAIT} s nach Rückkehr in keiner Zone vorhanden"
        self.add("bucket_nach_rueckkehr", int(bool(zones)), "bool", note)

    # 5. Prüfung ------------------------------------------------------------- #

    def verify(self, records: list[dict], expected: list[dict]) -> None:
        """SHA-256 in allen Zonen und Souveränität der nicht replizierten Klasse."""
        if self.arguments.verify != "none":
            to_check = [record for record in expected if self.arguments.verify == "all" or record["kind"] != "bulk"]
            record_hash_check(self.context.measurement, self.testbed, to_check)

        primary_zone = self.testbed.primary_zone.name
        negative_records = [record for record in records if record["kind"] == "negative" and record["ok"]]
        if not negative_records:
            return
        violations, via_failover = 0, 0
        for record in negative_records:
            outside_primary = [zone for zone, zone_config in self.testbed.zones.items()
                               if zone_config.name != primary_zone
                               and object_exists(self.testbed.s3[zone], record["bucket"], record["key"])]
            if outside_primary:
                violations += 1
                via_failover += int(record.get("uploaded_zone") != primary_zone)
        self.add("souveraenitaet_verstoesse", violations, "objekte",
                 f"von {len(negative_records)} ({self.arguments.negative_category}); "
                 f"davon per Failover geschrieben: {via_failover}")


def run(context: Context) -> None:
    """Ein T1-Lauf (siehe Modul-Docstring)."""
    # Spalten dateigroesse_mb/parallelitaet: Gruppierung in --summarize
    context.measurement.defaults.update(size_mb=context.arguments.volume_mb,
                                        parallelism=context.arguments.rate)
    SiteOutage(context).execute()


if __name__ == "__main__":
    raise SystemExit(main(TestDefinition("T1", run, prefix=PREFIX, add_arguments=add_arguments,
                                         label=label, row_id=row_id, confirm=confirm)))
