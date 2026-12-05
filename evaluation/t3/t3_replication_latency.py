#!/usr/bin/env python3
"""
T3 – Replikationslatenz (evaluation.md, Abschnitt T3)

Ein Durchlauf misst für ein Netzprofil (--profile) alle Dateigrößen aus --sizes in zufälliger,
per --seed reproduzierbarer Reihenfolge. evalkit räumt vorher auf (Präfix t3_), arbeitet die GC
ab, wartet auf den Sync-Abgleich und prüft den Cluster-Zustand.

Je Messung:
  1. warten, bis Zone B "caught up" meldet (Unabhängigkeit der Messungen)
  2. Upload über den Decision Service nach Zone A (Klasse --category, repliziert)
       upload_dauer        = t_ack - t_start   (bis HTTP 200)
  3. Zone B alle --poll-interval s direkt am RGW abfragen (head), bis das Objekt da ist
       replikationslatenz  = t_B - t_ack       (Verlustfenster: bestätigt, aber nur in Zone A)
  4. SHA-256 in Zone B gegen den lokalen Hash (hash_ok) und das Maximum von
     "behind on N shards" während der Messung (behind_shards_max)

Negativkontrolle (--negative-runs, 1 MB, Klasse --negative-category, test_id T3-neg): Das Objekt
darf innerhalb von --negative-timeout nicht in der Gegenzone auftauchen (nicht_repliziert).

Das Netzprofil setzt das Skript selbst auf beiden Hosts (testbed.network.profile, Profile aus
testbed.toml) und entfernt es am Ende wieder; mit --no-netem wird es nur in die CSV eingetragen.

Beispiel:   ./t3_replication_latency.py --profile wan_100ms --sizes 1=30,10=30,100=10,1024=5 --seed 42
Auswertung: ./t3_replication_latency.py --summarize results/T3_*.csv   bzw.   ./t3_plot.py
"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from threading import Event, Thread
from time import monotonic, sleep

# Own Module
from evalkit.ceph import Ceph, wait_for_sync
from evalkit.cli import Context, TestDefinition, main
from evalkit.load import Uploader
from evalkit.log import log
from evalkit.network import NO_PROFILE
from evalkit.s3 import (S3_ERRORS,
                        object_exists,
                        sha256_of_object)

PREFIX = "t3_"
SOURCE_ZONE, TARGET_ZONE = "A", "B"


# --------------------------------------------------------------------------- #
# Argumente
# --------------------------------------------------------------------------- #

def add_arguments(argument_parser: ArgumentParser) -> None:
    """Testspezifische Argumente von T3 (--profile ist das Netzprofil aus testbed.toml)."""
    argument_group = argument_parser.add_argument_group("Szenario")
    argument_group.add_argument("--sizes", default="1=30,10=30,100=10,1024=5",
                                help="Dateigröße_MB=Anzahl, kommagetrennt")
    argument_group.add_argument("--negative-runs", type=int, default=5,
                                help="Messungen der Negativkontrolle (1 MB, nicht replizierte Klasse)")
    argument_group.add_argument("--negative-timeout", type=float, default=120,
                                help="Wartezeit der Negativkontrolle; ca. 2x p95 der replizierten Klasse")
    argument_group.add_argument("--category", default="raw_primary", help="replizierte Klasse")
    argument_group.add_argument("--negative-category", default="metadata_manifests",
                                help="nicht replizierte Klasse ('' = keine Negativkontrolle)")
    argument_group.add_argument("--author", default="T3-Messskript")
    argument_group.add_argument("--no-netem", action="store_true",
                                help="Netzprofil nicht setzen (z. B. wenn es von Hand gesetzt wurde)")
    argument_group.add_argument("--no-warmup", action="store_true")

    argument_group = argument_parser.add_argument_group("Messung")
    argument_group.add_argument("--poll-interval", type=float, default=0.1, help="Sekunden zwischen zwei head-Abfragen")
    argument_group.add_argument("--timeout", type=float, default=7200, help="max. Wartezeit auf Zone B in s")
    argument_group.add_argument("--sync-sample-interval", type=float, default=10,
                                help="Abstand der sync-status-Abfragen während einer Messung")
    argument_group.add_argument("--no-verify", action="store_true", help="Hash in Zone B nicht prüfen")
    argument_group.add_argument("--upload-timeout", type=float, default=7200)
    argument_group.add_argument("--connect-timeout", type=float, default=120)


def label(arguments: Namespace) -> str:
    """Dateiname wie bisher: T3_<profil>_<zeitstempel>.csv."""
    return arguments.profile


def confirm(arguments: Namespace, testbed) -> str | None:
    """Rückfrage nur, wenn tatsächlich netem gesetzt wird."""
    if arguments.no_netem or arguments.profile == NO_PROFILE:
        return None
    return (f"Netzprofil {arguments.profile!r} ({testbed.netem_profiles.get(arguments.profile, '?')}) "
            f"wird auf {testbed.zones['A'].host} und {testbed.zones['B'].host} gesetzt.")


def parse_sizes(specification: str) -> dict[int, int]:
    """'1=30,10=30' -> {1: 30, 10: 30}"""
    sizes = {}
    for part in specification.split(","):
        size, count = part.split("=")
        sizes[int(size)] = int(count)
    return sizes


# --------------------------------------------------------------------------- #
# Sync-Rückstand während einer Messung
# --------------------------------------------------------------------------- #

class BehindSampler(Thread):
    """Fragt während einer Messung periodisch den Sync-Status ab und merkt sich das Maximum."""

    def __init__(self, ceph: Ceph, interval: float):
        super().__init__(daemon=True)
        self.ceph, self.interval = ceph, interval
        self.max_behind = 0
        self._halt = Event()

    def run(self) -> None:
        """Fragt ab, bis stop() aufgerufen wird."""
        while not self._halt.is_set():
            _, behind_shards, _ = self.ceph.sync_status()
            self.max_behind = max(self.max_behind, behind_shards)
            self._halt.wait(self.interval)

    def stop(self) -> int:
        """Beendet die Abfrage und gibt das Maximum zurück."""
        self._halt.set()
        self.join(timeout=150)
        return self.max_behind


# --------------------------------------------------------------------------- #
# Eine Messung
# --------------------------------------------------------------------------- #

def wait_for_object(client, bucket: str, key: str, deadline: float, interval: float) -> float | None:
    """Fragt per head ab, bis das Objekt da ist. Rückgabe: monotoner Zeitpunkt oder None."""
    while monotonic() < deadline:
        if object_exists(client, bucket, key):
            return monotonic()
        sleep(interval)
    return None


@dataclass(frozen=True)
class Task:
    """Eine geplante Messung."""
    size_mb: int
    number: int              # laufende Nummer je Größe (Spalte lauf)
    negative: bool           # Negativkontrolle (nicht replizierte Klasse)

    @property
    def test_id(self) -> str:
        """test_id der Zeilen: T3 bzw. T3-neg."""
        return "T3-neg" if self.negative else "T3"


@dataclass(frozen=True)
class TaskRows:
    """Schreibt Zeilen einer Messung mit test_id, lauf und Größe aus der Aufgabe."""
    context: Context
    task: Task

    def add(self, metric: str, value, unit: str, note: str = "", ok: bool | None = None) -> None:
        """Eine Zeile (siehe evalkit.results.Measurement.add)."""
        self.context.measurement.add(metric, value, unit, note, ok=ok, test_id=self.task.test_id,
                                     run=self.task.number, size_mb=self.task.size_mb)


def upload_for_task(context: Context, uploader: Uploader, task: Task) -> dict | None:
    """Upload über den DS und Zeile upload_dauer. Rückgabe: Journal-Eintrag oder None bei Fehler."""
    arguments, testbed = context.arguments, context.testbed
    category = arguments.negative_category if task.negative else arguments.category
    record = uploader.upload("negative" if task.negative else f"{task.size_mb}mb", task.number, task.size_mb, category)
    if not record["ok"]:
        TaskRows(context, task).add("upload_dauer", record["duration"], "s",
                f"HTTP {record.get('http_status', '')}: {record.get('error', '')[:200]}", ok=False)
        return None
    uploaded_zone = record.get("uploaded_zone", "")
    notes = [] if uploaded_zone == testbed.zones[SOURCE_ZONE].name else [f"uploaded_zone={uploaded_zone}"]
    if "401" in record.get("error", ""):
        notes.append("nach 401 neu angemeldet")
    TaskRows(context, task).add("upload_dauer", record["duration"], "s", "; ".join(notes))
    return record


def check_negative(context: Context, task: Task, record: dict, acknowledged_at: float) -> None:
    """Negativkontrolle: darf NIE in der Gegenzone erscheinen, muss aber in der Zielzone liegen."""
    arguments, testbed = context.arguments, context.testbed
    home = testbed.zone_by_name(record.get("uploaded_zone", ""))
    home_zone = home.key if home else SOURCE_ZONE
    other_zone = testbed.other(home_zone)
    seen_at = wait_for_object(testbed.s3[other_zone], record["bucket"], record["key"],
                              acknowledged_at + arguments.negative_timeout, arguments.poll_interval)
    in_home = object_exists(testbed.s3[home_zone], record["bucket"], record["key"])
    not_replicated = seen_at is None and in_home
    note = (f"in Zone {other_zone} nach {seen_at - acknowledged_at:.1f} s gefunden (VERSTOSS)" if seen_at
            else f"nicht in Zone {other_zone} nach {arguments.negative_timeout:.0f} s; in Zone {home_zone}: {in_home}")
    TaskRows(context, task).add("nicht_repliziert", int(not_replicated), "bool", note, ok=not_replicated)


def check_replicated(context: Context, task: Task, record: dict, acknowledged_at: float,
                     sampler: BehindSampler) -> None:
    """Replikationslatenz bis Zone B, danach Hash in Zone B und maximaler Sync-Rückstand."""
    arguments, testbed = context.arguments, context.testbed
    seen_at = wait_for_object(testbed.s3[TARGET_ZONE], record["bucket"], record["key"],
                              acknowledged_at + arguments.timeout, arguments.poll_interval)
    max_behind = sampler.stop()
    if seen_at is None:
        TaskRows(context, task).add("replikationslatenz", "", "s", f"Timeout nach {arguments.timeout:.0f} s")
        return
    TaskRows(context, task).add("replikationslatenz", round(seen_at - acknowledged_at, 3), "s",
            f"Poll-Intervall {arguments.poll_interval * 1000:.0f} ms")
    if not arguments.no_verify:
        try:
            remote_hash = sha256_of_object(testbed.s3[TARGET_ZONE], record["bucket"], record["key"])
        except S3_ERRORS as error:
            remote_hash = f"Fehler: {error}"
        hash_ok = remote_hash == record["sha256"]
        TaskRows(context, task).add("hash_ok", int(hash_ok), "bool",
                "" if hash_ok else f"lokal {record['sha256'][:12]} != B {remote_hash[:12]}", ok=hash_ok)
    TaskRows(context, task).add("behind_shards_max", max_behind, "shards")


def save_sync_status(context: Context, task: Task, phase: str) -> None:
    """Rohausgabe von sync status der Zielzone für das Log (vorher/nachher)."""
    if context.log_directory:
        name = f"{context.arguments.profile}_{task.size_mb}MB_{task.number:03d}{'_neg' if task.negative else ''}"
        output = context.testbed.ceph[TARGET_ZONE].sync_status()[2]
        (context.log_directory / f"{name}_sync_{phase}.txt").write_text(output, encoding="utf-8")


def measure_once(context: Context, uploader: Uploader, task: Task) -> None:
    """Eine Messung; schreibt ihre Zeilen nach context.measurement."""
    target_ceph = context.testbed.ceph[TARGET_ZONE]
    if not wait_for_sync({TARGET_ZONE: target_ceph}, context.arguments.sync_idle_timeout):
        log("  WARNUNG: Sync nicht abgeglichen, Messung läuft trotzdem")
    save_sync_status(context, task, "vorher")
    sampler = None if task.negative else BehindSampler(target_ceph, context.arguments.sync_sample_interval)
    if sampler:
        sampler.start()
    try:
        record = upload_for_task(context, uploader, task)
        if record is None:
            return
        acknowledged_at = context.journal.start_time + record["ended_at"]
        if task.negative:
            check_negative(context, task, record, acknowledged_at)
        else:
            check_replicated(context, task, record, acknowledged_at, sampler)
    finally:
        if sampler:
            sampler.stop()
        save_sync_status(context, task, "nachher")


# --------------------------------------------------------------------------- #
# Ein Durchlauf (ein Netzprofil, alle Größen)
# --------------------------------------------------------------------------- #

def planned_tasks(arguments: Namespace, random_generator) -> list[Task]:
    """Alle Messungen in zufälliger Reihenfolge (wie das frühere Skript: gleiche Reihenfolge je Seed)."""
    negative_runs = arguments.negative_runs if arguments.negative_category else 0
    tasks = [Task(size, index + 1, False) for size, count in parse_sizes(arguments.sizes).items()
             for index in range(count)]
    tasks += [Task(1, index + 1, True) for index in range(negative_runs)]
    random_generator.shuffle(tasks)
    return tasks


def warm_up(arguments: Namespace, uploader: Uploader) -> None:
    """Erster Upload je Bucket richtet die Sync-Gruppe per SSH ein und wird nicht gewertet."""
    for category in {arguments.category, arguments.negative_category} - {None, ""}:
        record = uploader.upload("warmup", 1, 1, category)
        log(f"Aufwärm-Upload ({category}): HTTP {record.get('http_status')}")


def run(context: Context) -> None:
    """Alle Messungen eines Netzprofils in zufälliger Reihenfolge."""
    arguments, testbed = context.arguments, context.testbed
    uploader = Uploader(testbed.decision_service, context.journal, category=arguments.category,
                        author=arguments.author, timeout=(arguments.connect_timeout, arguments.upload_timeout),
                        key_prefix=PREFIX)
    tasks = planned_tasks(arguments, context.random_generator)
    context.info["task_order"] = [asdict(task) for task in tasks]

    with nullcontext() if arguments.no_netem else testbed.network.profile(arguments.profile) as profile:
        if profile is not None:
            context.info["netem"] = {"name": profile.name, "arguments": profile.arguments,
                                     "verified": profile.verified, "round_trip_ms": profile.round_trip_ms}
            if not profile.verified:
                raise RuntimeError(f"Netzprofil {profile.name!r} ließ sich nicht nachweisen (tc qdisc show)")
        if not arguments.no_warmup:
            warm_up(arguments, uploader)
        for index, task in enumerate(tasks, 1):
            log(f"[{index}/{len(tasks)}] {task.size_mb} MB, Messung {task.number}"
                f"{' (Negativkontrolle)' if task.negative else ''}")
            rows_before = len(context.measurement.rows)
            measure_once(context, uploader, task)
            for row in context.measurement.rows[rows_before:]:
                log(f"  {row['messgroesse']}: {row['wert']} {row['einheit']} ({row['erfolg']}) {row['bemerkung']}")


if __name__ == "__main__":
    raise SystemExit(main(TestDefinition("T3", run, prefix=PREFIX, add_arguments=add_arguments,
                                         label=label, row_id=lambda arguments: "T3", confirm=confirm)))
