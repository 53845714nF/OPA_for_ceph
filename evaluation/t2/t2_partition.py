#!/usr/bin/env python3
"""
T2 – Netzwerkpartition mit Schreibzugriff auf beiden Seiten (evaluation.md, Abschnitt T2)

Ablauf je Lauf (Aufräumen, Sync-Abgleich und Preflight erledigt evalkit vorher):
  1. Routing prüfen  je ein Upload über den DS ohne und mit --author-b; laut Policy landet der
                     erste in Zone A, der zweite (primary_zone) in Zone B
  2. Grundlast       auf BEIDEN Seiten --rate Uploads/s à --load-mb MB über den DS, jede
                     --negative-every-te in der nicht replizierten Klasse
  3. Partition       iptables auf beiden Hosts trennt nur A <-> B (Clients erreichen beide),
                     mindestens --partition-seconds lang. Dabei:
                       - Grundlast läuft auf beiden Seiten weiter
                       - --conflicts Schlüssel werden in BEIDEN Zonen mit unterschiedlichem Inhalt
                         geschrieben (abwechselnd A zuerst / B zuerst, Abstand --conflict-gap)
                       - Bucket anlegen in A (Master) und B (ohne Master erreichbar?)
  4. Heilung         Last stoppen, Regeln entfernen, messen bis alle Objekte in beiden Zonen
                     liegen und der Sync überall "caught up" meldet; parallel je Richtung, wann
                     das erste Partitions-Objekt drüben ankommt (sync_anlauf_*); danach prüfen,
                     ob der in B angefragte Bucket doch noch entstanden ist
  5. Konflikte       Versionen je Schlüssel in beiden Zonen: Sind beide Inhalte erhalten
                     (Versionierung)? Welche Version ist "latest"? Ist das in beiden Zonen gleich?
  6. Prüfung         SHA-256, Souveränität der nicht replizierten Klasse, Sync-Fehlerliste

Messgrößen (Spalte messgroesse): partition_wirksam, uploads_partition_a/_b,
fehlerrate_partition_a/_b, failover_anteil_partition, upload_dauer_median_partition_a/_b,
bucket_anlegen_partition_a/_b, bucket_nach_heilung_a/_b, sync_anlauf_a_b/_b_a,
konvergenz_objekte, konvergenz_sync, konvergenz_konflikte,
objekte_verloren, hash_fehler, hash_lesefehler, konflikte, konflikte_beide_erhalten, konflikte_konsistent,
konflikte_neuere_gewinnt, konflikte_verloren, souveraenitaet_verstoesse, sync_fehler_a/_b

Beispiel (Pilot):  ./t2_partition.py --partition-seconds 120 --conflicts 4
Auswertung:        ./t2_partition.py --summarize results/T2_*.csv
"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from threading import Event, Thread
from time import monotonic, sleep

# Own Module
from evalkit.cli import Context, TestDefinition, main
from evalkit.convergence import (expected_objects,
                                 record_hash_check,
                                 record_sync_errors,
                                 sync_errors_by_zone,
                                 wait_for_convergence)
from evalkit.load import (LoadGenerator,
                          LoadProfile,
                          Uploader)
from evalkit.log import log
from evalkit.results import (median_or_blank,
                             percent)
from evalkit.s3 import (bucket_exists,
                        create_bucket,
                        delete_bucket,
                        object_exists,
                        object_versions)

PREFIX = "t2_"
LOAD_KINDS = ("load", "negative")


# --------------------------------------------------------------------------- #
# Argumente
# --------------------------------------------------------------------------- #

def add_arguments(argument_parser: ArgumentParser) -> None:
    """Testspezifische Argumente von T2."""
    argument_group = argument_parser.add_argument_group("Szenario")
    argument_group.add_argument("--partition-seconds", type=float, default=300, help="Dauer der Partition")
    argument_group.add_argument("--baseline-seconds", type=float, default=30, help="Grundlast vor der Partition")
    argument_group.add_argument("--conflicts", type=int, default=6,
                                help="Schlüssel, die in beiden Zonen geschrieben werden")
    argument_group.add_argument("--conflict-gap", type=float, default=2.0,
                                help="Sekunden zwischen den beiden Schreibvorgängen")
    argument_group.add_argument("--conflict-mb", type=float, default=0.1)

    argument_group = argument_parser.add_argument_group("Last")
    argument_group.add_argument("--rate", type=float, default=2, help="Uploads/s je Seite")
    argument_group.add_argument("--load-mb", type=float, default=0.1)
    argument_group.add_argument("--load-workers", type=int, default=16, help="max. gleichzeitige Uploads je Seite")
    argument_group.add_argument("--negative-every", type=int, default=10,
                                help="jede n-te Anfrage in --negative-category (0 = nie)")
    argument_group.add_argument("--category", default="raw_primary")
    argument_group.add_argument("--negative-category", default="metadata_manifests")
    argument_group.add_argument("--author-a", default="T2-Messskript", help="Autor, den die Policy nach Zone A leitet")
    argument_group.add_argument("--author-b", default="Ali",
                                help="Autor, den die Policy nach Zone B leitet (primary_zone)")
    argument_group.add_argument("--upload-timeout", type=float, default=900)
    argument_group.add_argument("--connect-timeout", type=float, default=120)

    argument_group = argument_parser.add_argument_group("Zeiten")
    argument_group.add_argument("--convergence-timeout", type=float, default=3600)
    argument_group.add_argument("--convergence-interval", type=float, default=5)
    argument_group.add_argument("--conflict-timeout", type=float, default=900,
                                help="max. Wartezeit auf gleiche Versionen")
    argument_group.add_argument("--verify", choices=["all", "none"], default="all")


def label(arguments: Namespace) -> str:
    """Teil des Dateinamens."""
    return f"{arguments.partition_seconds:.0f}s"


def confirm(arguments: Namespace, testbed) -> str:
    """Rückfrage vor dem Start."""
    zone_a, zone_b = testbed.zones["A"], testbed.zones["B"]
    return (f"Zone A ({zone_a.host}) und Zone B ({zone_b.host}) werden {arguments.runs}x für "
            f"{arguments.partition_seconds:.0f} s per iptables voneinander getrennt.")


# --------------------------------------------------------------------------- #
# Hilfen
# --------------------------------------------------------------------------- #

def check_routing(testbed, uploaders: dict[str, Uploader]) -> None:
    """Bricht ab, wenn die Policy die beiden Autoren nicht in die erwarteten Zonen leitet."""
    for zone, uploader in uploaders.items():
        record = uploader.upload("routing", 1, 0.01)
        expected = testbed.zones[zone].name
        if not record["ok"] or record.get("uploaded_zone") != expected:
            raise RuntimeError(f"Routing-Prüfung Zone {zone}: erwartet {expected}, erhalten "
                               f"{record.get('uploaded_zone') or record.get('error', '')[:200]}")
        log(f"Routing ok: Autor '{uploader.author}' -> {expected}")


def write_conflicts(arguments: Namespace, conflict_uploader: Uploader, authors: dict[str, str],
                    deadline: float) -> list[dict]:
    """Schreibt jeden Konflikt-Schlüssel in beide Zonen, verteilt über die Partition."""
    conflicts = []
    spacing = max(0.0, (deadline - monotonic()) / (arguments.conflicts + 1))
    for number in range(1, arguments.conflicts + 1):
        sleep(spacing)
        order = ("A", "B") if number % 2 else ("B", "A")
        records = {}
        for position, zone in enumerate(order):
            if position:
                sleep(arguments.conflict_gap)
            records[zone] = conflict_uploader.upload("conflict", number, arguments.conflict_mb,
                                                     author=authors[zone])
        conflicts.append({"key": records[order[0]]["key"], "bucket": records[order[0]].get("bucket", ""),
                          "order": order, "records": records})
        log(f"  Konflikt {number}: zuerst {order[0]}, dann {order[1]} "
            f"(ok {records['A']['ok']}/{records['B']['ok']})")
    return conflicts


def conflict_versions(testbed, conflicts: list[dict]) -> dict[str, dict[str, list[dict] | None]]:
    """Versionen (mit SHA-256) je Konflikt-Schlüssel und Zone."""
    return {conflict["key"]: {zone: object_versions(testbed.s3[zone], conflict["bucket"], conflict["key"])
                              for zone in testbed.zones}
            for conflict in conflicts if conflict["bucket"]}


def conflicts_settled(versions: dict) -> bool:
    """True, wenn jede Zone je Schlüssel dieselben Versionen (Hashes) kennt."""
    for per_zone in versions.values():
        hash_sets = [frozenset(version["sha256"] for version in zone_versions or [])
                     for zone_versions in per_zone.values()]
        if any(zone_versions is None for zone_versions in per_zone.values()) or len(set(hash_sets)) != 1:
            return False
    return True


def wait_for_conflicts(testbed, conflicts: list[dict], timeout: float, interval: float) -> tuple[float | None, dict]:
    """Wartet, bis beide Zonen je Konflikt-Schlüssel dieselben Versionen haben."""
    deadline = monotonic() + timeout
    versions = conflict_versions(testbed, conflicts)
    while monotonic() < deadline:
        if conflicts_settled(versions):
            return monotonic(), versions
        sleep(interval)
        versions = conflict_versions(testbed, conflicts)
    return None, versions


def analyze_conflicts(conflicts: list[dict], versions: dict) -> tuple[dict, list[dict]]:
    """Zählt erhaltene, konsistente und 'neuere gewinnt'-Konflikte; Details für die JSON."""
    counts = {"both_kept": 0, "consistent": 0, "newer_wins": 0, "lost": 0}
    details = []
    for conflict in conflicts:
        written = {zone: record["sha256"] for zone, record in conflict["records"].items() if record["ok"]}
        later_zone = conflict["order"][1]
        per_zone = versions.get(conflict["key"], {})
        stored = {zone: {version["sha256"] for version in zone_versions or []}
                  for zone, zone_versions in per_zone.items()}
        latest = {zone: next((version["sha256"] for version in zone_versions or [] if version["is_latest"]), None)
                  for zone, zone_versions in per_zone.items()}
        both_kept = len(written) == 2 and all(set(written.values()) <= hashes for hashes in stored.values())
        consistent = len(set(latest.values())) == 1 and None not in latest.values()
        newer_wins = consistent and written.get(later_zone) in latest.values()
        lost = sum(1 for sha in written.values() if not any(sha in hashes for hashes in stored.values()))
        counts["both_kept"] += int(both_kept)
        counts["consistent"] += int(consistent)
        counts["newer_wins"] += int(newer_wins)
        counts["lost"] += lost
        winner = next((zone for zone, sha in written.items() if consistent and sha in latest.values()), None)
        details.append({"key": conflict["key"], "order": conflict["order"], "written": written,
                        "latest": latest, "winner": winner, "versions": per_zone})
    return counts, details


class SyncStartWatcher(Thread):
    """
    Misst nach der Heilung, wann der Sync je Richtung wieder anläuft: erster Zeitpunkt, zu dem
    eines der während der Partition geschriebenen Objekte in der jeweils anderen Zone sichtbar
    ist. Geprüft wird eine Stichprobe der zuletzt geschriebenen Objekte je Quellzone (diese fehlen
    der Gegenzone bei der Heilung sicher), Abfrage alle interval s.
    """

    def __init__(self, testbed, records: list[dict], sample: int = 20, interval: float = 1.0,
                 timeout: float = 900):
        super().__init__(daemon=True)
        self.testbed, self.interval, self.timeout = testbed, interval, timeout
        zone_by_name = {zone_config.name: zone for zone, zone_config in testbed.zones.items()}
        # Richtung "A>B": in A geschrieben, Ankunft in B
        self.pending: dict[str, list[dict]] = {}
        for source in testbed.zones:
            target = testbed.other(source)
            from_source = [record for record in records if zone_by_name.get(record.get("uploaded_zone")) == source]
            self.pending[f"{source}>{target}"] = from_source[-sample:]
        self.started_at: dict[str, float | None] = {direction: None for direction in self.pending}
        self._halt = Event()

    def run(self) -> None:
        deadline = monotonic() + self.timeout
        while monotonic() < deadline and not self._halt.is_set():
            for direction, sample in self.pending.items():
                if self.started_at[direction] is not None or not sample:
                    continue
                target_client = self.testbed.s3[direction.split(">")[1]]
                if any(object_exists(target_client, record["bucket"], record["key"]) for record in sample):
                    self.started_at[direction] = monotonic()
                    log(f"  Sync {direction} läuft wieder")
            if all(self.started_at[direction] is not None or not sample
                   for direction, sample in self.pending.items()):
                return
            self._halt.wait(self.interval)

    def stop(self) -> None:
        """Beendet die Messung (offene Richtungen bleiben None)."""
        self._halt.set()
        self.join(timeout=30)


def analyze_partition(records: list[dict], partitioned_at: float, healed_at: float, testbed) -> dict:
    """Fehlerrate, Anzahl und Dauer der Uploads je Seite während der Partition."""
    metrics = {}
    window = [record for record in records if record["kind"] in LOAD_KINDS
              and record["ended_at"] >= partitioned_at and record["started_at"] < healed_at]
    window_ok = [record for record in window if record["ok"]]
    for zone, zone_config in testbed.zones.items():
        side = [record for record in window if record["key"].startswith(f"{PREFIX}{zone}_")]
        side_ok = [record for record in side if record["ok"]]
        suffix = zone.lower()
        metrics[f"uploads_partition_{suffix}"] = (len(side), "anzahl", "")
        metrics[f"fehlerrate_partition_{suffix}"] = (percent(sum(not record["ok"] for record in side), len(side)),
                                                    "%", len(side))
        metrics[f"upload_dauer_median_partition_{suffix}"] = (
            median_or_blank([record["duration"] for record in side_ok]), "s", len(side_ok))
        # Failover: Upload landete nicht in der Zone, die die Policy für diese Seite vorsieht
        metrics.setdefault("_failover", 0)
        metrics["_failover"] += sum(record.get("uploaded_zone") != zone_config.name for record in side_ok)
    failover = metrics.pop("_failover")
    metrics["failover_anteil_partition"] = (percent(failover, len(window_ok)), "%", len(window_ok))
    return metrics


# --------------------------------------------------------------------------- #
# Ein Lauf
# --------------------------------------------------------------------------- #

# Ein Lauf ist eine zusammenhängende Ablaufbeschreibung; die Phasen sind im Code markiert.
def run(context: Context) -> None:  # pylint: disable=too-many-locals,too-many-statements,too-many-branches
    """Ein Lauf von T2 (siehe Modul-Docstring)."""
    arguments, testbed = context.arguments, context.testbed
    measurement, journal = context.measurement, context.journal
    measurement.defaults.update(size_mb=arguments.load_mb, parallelism=arguments.rate)
    timeout = (arguments.connect_timeout, arguments.upload_timeout)
    timeline: dict = {}
    context.info["timeline_seconds"] = timeline
    authors = {"A": arguments.author_a, "B": arguments.author_b}

    uploaders = {zone: Uploader(testbed.decision_service, journal, category=arguments.category,
                                author=authors[zone], timeout=timeout, key_prefix=f"{PREFIX}{zone}_")
                 for zone in ("A", "B")}
    conflict_uploader = Uploader(testbed.decision_service, journal, category=arguments.category,
                                 author=arguments.author_a, timeout=timeout, key_prefix=PREFIX)
    check_routing(testbed, uploaders)
    sync_errors_before = sync_errors_by_zone(testbed)

    profile = LoadProfile(rate=arguments.rate, size_mb=arguments.load_mb, workers=arguments.load_workers,
                          negative_category=arguments.negative_category, negative_every=arguments.negative_every)
    generators = [LoadGenerator(uploader, profile) for uploader in uploaders.values()]
    stopped = False

    def stop_load():
        nonlocal stopped
        if not stopped:
            stopped = True
            for generator in generators:
                generator.stop()

    bucket_results: dict[str, dict] = {}
    bucket_names = {zone: f"t2-meta-{context.tag.replace('_', '-')}-{zone.lower()}" for zone in testbed.zones}
    try:
        # 2. Grundlast ------------------------------------------------------- #
        log(f"Grundlast {arguments.rate}/s je Seite für {arguments.baseline_seconds:.0f} s ...")
        for generator in generators:
            generator.start()
        sleep(arguments.baseline_seconds)

        # 3. Partition ------------------------------------------------------- #
        journal.phase = "partition"
        log(f"PARTITION A | B für {arguments.partition_seconds:.0f} s ...")
        with testbed.network.partition("A", "B") as partition:
            timeline["partitioned_at"] = journal.relative(partition.started_at)
            measurement.add("partition_wirksam", int(partition.verified), "bool",
                            "Gegenzone vorher erreichbar, danach nicht" if partition.verified
                            else "Partition nicht nachweisbar")
            if not partition.verified:
                raise RuntimeError("Partition nicht wirksam (Gegenzone weiterhin erreichbar oder vorher nicht)")
            deadline = partition.started_at + arguments.partition_seconds
            bucket_threads = [Thread(target=lambda zone=zone: bucket_results.update(
                {zone: create_bucket(testbed.s3[zone], bucket_names[zone])}), daemon=True) for zone in testbed.zones]
            for thread in bucket_threads:
                thread.start()
            conflicts = write_conflicts(arguments, conflict_uploader, authors, deadline)
            for thread in bucket_threads:
                thread.join(timeout=120)
            remaining = deadline - monotonic()
            if remaining > 0:
                log(f"  warte noch {remaining:.0f} s (Dauer der Partition) ...")
                sleep(remaining)

            # 4. Heilung ----------------------------------------------------- #
            stop_load()
            journal.phase = "healed"
            partition.heal()
            healed_at = partition.healed_at
            timeline["healed_at"] = journal.relative(healed_at)
            log("Partition aufgehoben, warte auf Abgleich ...")
            in_partition = [record for record in journal.snapshot()
                            if record["kind"] in LOAD_KINDS and record["ok"]
                            and record["category"] == arguments.category
                            and record["started_at"] >= timeline["partitioned_at"]]
            sync_start = SyncStartWatcher(testbed, in_partition, timeout=arguments.convergence_timeout)
            sync_start.start()

        for zone in testbed.zones:
            result = bucket_results.get(zone, {})
            measurement.add(f"bucket_anlegen_partition_{zone.lower()}", int(bool(result.get("ok"))), "bool",
                            f"{result.get('duration', '?')} s {result.get('error', 'kein Ergebnis')}".strip())

        records = journal.snapshot()
        expected = [record for record in expected_objects(records, arguments.category) if record["kind"] in LOAD_KINDS]
        convergence = wait_for_convergence(testbed, expected, arguments.convergence_timeout,
                                           arguments.convergence_interval, reference_time=healed_at)
        timeline["objects_at"] = journal.relative(convergence.objects_at) if convergence.objects_at else None
        timeline["synced_at"] = journal.relative(convergence.synced_at) if convergence.synced_at else None
        for metric, (value, unit, count) in analyze_partition(records, timeline["partitioned_at"],
                                                              timeline["healed_at"], testbed).items():
            measurement.add(metric, value, unit, f"n={count}" if count != "" else "")
        sync_start.stop()
        for direction, started_at in sync_start.started_at.items():
            source, target = direction.split(">")
            measurement.add(f"sync_anlauf_{source.lower()}_{target.lower()}",
                            round(started_at - healed_at, 3) if started_at else "", "s",
                            f"Heilung -> erstes Objekt aus {source} in {target} sichtbar "
                            f"(Stichprobe {len(sync_start.pending[direction])}, Abfrage 1 s)"
                            if started_at else "nicht beobachtet")
        objects_seconds = round(convergence.objects_at - healed_at, 3) if convergence.objects_at else ""
        measurement.add("konvergenz_objekte", objects_seconds, "s", f"{convergence.count} Objekte")
        sync_seconds = round(convergence.synced_at - healed_at, 3) if convergence.synced_at else ""
        measurement.add("konvergenz_sync", sync_seconds, "s",
                        f"Abfrage alle {arguments.convergence_interval:.0f} s + cephadm shell")
        measurement.add("objekte_verloren", len(convergence.lost), "objekte",
                        "; ".join(key for _, key in sorted(convergence.lost))[:200])

        # 5. Konflikte ------------------------------------------------------- #
        settled_at, versions = wait_for_conflicts(testbed, conflicts, arguments.conflict_timeout,
                                                  arguments.convergence_interval)
        counts, details = analyze_conflicts(conflicts, versions)
        context.info["conflicts"] = details
        measurement.add("konflikte", len(conflicts), "anzahl", f"Abstand {arguments.conflict_gap:.1f} s")
        measurement.add("konvergenz_konflikte", round(settled_at - healed_at, 3) if settled_at else "", "s",
                        "beide Zonen kennen dieselben Versionen" if settled_at
                        else f"Timeout {arguments.conflict_timeout:.0f} s")
        for metric, count_key, unit, note in (
                ("konflikte_beide_erhalten", "both_kept", "anzahl", "beide Inhalte als Version in beiden Zonen"),
                ("konflikte_konsistent", "consistent", "anzahl", "gleiche latest-Version in beiden Zonen"),
                ("konflikte_neuere_gewinnt", "newer_wins", "anzahl", "latest = später geschriebener Inhalt"),
                ("konflikte_verloren", "lost", "versionen", "geschriebener Inhalt in keiner Zone mehr")):
            measurement.add(metric, counts[count_key], unit, note)
        for detail in details:
            log(f"  {detail['key']}: zuerst {detail['order'][0]}, Gewinner {detail['winner']}, "
                f"Versionen A/B {len(detail['versions'].get('A') or [])}/{len(detail['versions'].get('B') or [])}")

        # Bucket-Anlegen ohne Master: entsteht der Bucket nach der Heilung doch noch?
        for zone in testbed.zones:
            present = [other for other in testbed.zones if bucket_exists(testbed.s3[other], bucket_names[zone])]
            created = bool(bucket_results.get(zone, {}).get("ok"))
            measurement.add(f"bucket_nach_heilung_{zone.lower()}", int(bool(present)), "bool",
                            f"vorhanden in: {', '.join(present) or 'keiner Zone'}; "
                            f"während der Partition {'bestätigt' if created else 'fehlgeschlagen'}")

        # 6. Prüfung --------------------------------------------------------- #
        if arguments.verify != "none":
            record_hash_check(measurement, testbed, expected)

        negative_records = [record for record in records if record["kind"] == "negative" and record["ok"]]
        violations = sum(1 for record in negative_records for zone, zone_config in testbed.zones.items()
                         if zone_config.name != record.get("uploaded_zone")
                         and object_exists(testbed.s3[zone], record["bucket"], record["key"]))
        measurement.add("souveraenitaet_verstoesse", violations, "objekte",
                        f"von {len(negative_records)} ({arguments.negative_category}), außerhalb der Zielzone")

        record_sync_errors(measurement, testbed, sync_errors_before, context.tag)
    finally:
        stop_load()
        # auch Buckets löschen, deren Anlegen scheiterte, die aber später doch entstanden sind
        for zone in bucket_results:
            if bucket_exists(testbed.s3[zone], bucket_names[zone]):
                delete_bucket(testbed.s3[zone], bucket_names[zone])


if __name__ == "__main__":
    raise SystemExit(main(TestDefinition("T2", run, prefix=PREFIX, add_arguments=add_arguments,
                                         label=label, row_id=lambda arguments: "T2", confirm=confirm)))
