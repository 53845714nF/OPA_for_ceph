#!/usr/bin/env python3
"""
T4 – Intermittierende Verbindung: Flapping und schlechte Leitung (evaluation.md, Abschnitt T4)

Ablauf je Lauf (Aufräumen, Sync-Abgleich und Preflight erledigt evalkit vorher):
  1. Netzprofil  --profile (aus testbed.toml) auf beiden Hosts setzen, z. B. krise
                 (500 ms, 10 % Verlust, 512 kbit/s); lan = keine Störung
  2. Flapping    --duration-seconds lang abwechselnd --on-seconds verbunden und --off-seconds
                 getrennt (iptables A <-> B), jede Phase mit ±--jitter zufällig gestreut (Seed).
                 Dauerhaft Uploads gemischter Größe (--sizes, der Reihe nach) über den DS nach A.
                 Mit --off-seconds 0 entfällt das Flapping (nur schlechte Leitung).
                 In jeder verbundenen Phase: Rückstand in B zu Beginn und am Ende, Anlauf des
                 Sync, Zeit bis zum Abbau des Rückstands (JSON: connected_phases)
  3. Ende        Last stoppen, Verbindung bleibt stabil (das Netzprofil bleibt aktiv); Rückstand
                 zu diesem Zeitpunkt messen, dann warten, bis alle Objekte in beiden Zonen
                 liegen und der Sync überall "caught up" meldet
  4. Prüfung     SHA-256 in beiden Zonen, offene Multipart-Uploads, Souveränität der nicht
                 replizierten Klasse, Sync-Fehlerliste (nur Einträge dieses Laufs)

Messgrößen (Spalte messgroesse): zyklen, zyklen_wirksam, unterbrechung_gesamt, uploads_bestaetigt,
daten_mb, fehlerrate_upload, upload_dauer_median, upload_dauer_p95, rueckstand_bei_ende_objekte,
rueckstand_bei_ende_mb, phasen_verbunden, rueckstand_max_objekte/_mb, sync_anlauf_median/_max,
phasen_abgebaut, abbau_dauer_median, konvergenz_objekte, konvergenz_sync, objekte_nicht_repliziert,
objekte_verloren, hash_fehler, hash_lesefehler, multipart_offen_a/_b, souveraenitaet_verstoesse,
sync_fehler_a/_b

Beispiel (Pilot):  ./t4_intermittent.py --duration-seconds 600 --on-seconds 60 --off-seconds 120
Krisenleitung:     ./t4_intermittent.py --profile krise --duration-seconds 3600
Auswertung:        ./t4_intermittent.py --summarize results/T4_*.csv
"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace
from time import monotonic, sleep

# Own Module
from evalkit.cli import Context, TestDefinition, main
from evalkit.convergence import (Convergence,
                                 expected_objects,
                                 record_hash_check,
                                 record_sync_errors,
                                 sync_errors_by_zone,
                                 wait_for_convergence)
from evalkit.load import (LoadGenerator,
                          LoadProfile,
                          Uploader)
from evalkit.log import log
from evalkit.network import NetemProfile
from evalkit.results import (median_or_blank,
                             p95_or_blank,
                             percent)
from evalkit.s3 import (object_exists,
                        open_multipart_uploads,
                        remove_existing)

PREFIX = "t4_"
SOURCE_ZONE, TARGET_ZONE = "A", "B"
LOAD_KINDS = ("load", "negative")
MAX_TRACKED_BACKLOG = 1000   # größerer Rückstand: Abbau innerhalb einer Phase nicht verfolgen


# --------------------------------------------------------------------------- #
# Argumente
# --------------------------------------------------------------------------- #

def add_arguments(argument_parser: ArgumentParser) -> None:
    """Testspezifische Argumente von T4 (--profile ist das Netzprofil aus testbed.toml)."""
    argument_group = argument_parser.add_argument_group("Szenario")
    argument_group.add_argument("--duration-seconds", type=float, default=3600, help="Dauer der Flapping-Phase")
    argument_group.add_argument("--on-seconds", type=float, default=60, help="mittlere Dauer einer verbundenen Phase")
    argument_group.add_argument("--off-seconds", type=float, default=120,
                                help="mittlere Dauer einer getrennten Phase (0 = kein Flapping)")
    argument_group.add_argument("--jitter", type=float, default=0.25,
                                help="zufällige Streuung jeder Phase, Anteil (0.25 = ±25 %%)")

    argument_group = argument_parser.add_argument_group("Last")
    argument_group.add_argument("--rate", type=float, default=0.5, help="Uploads/s")
    argument_group.add_argument("--sizes", default="0.1,0.1,0.1,1,10",
                                help="Objektgrößen in MB, der Reihe nach (gemischte Last)")
    argument_group.add_argument("--load-workers", type=int, default=16)
    argument_group.add_argument("--negative-every", type=int, default=10,
                                help="jede n-te Anfrage in --negative-category (0 = nie)")
    argument_group.add_argument("--category", default="raw_primary")
    argument_group.add_argument("--negative-category", default="metadata_manifests")
    argument_group.add_argument("--author", default="T4-Messskript")
    argument_group.add_argument("--upload-timeout", type=float, default=900)
    argument_group.add_argument("--connect-timeout", type=float, default=120)

    argument_group = argument_parser.add_argument_group("Zeiten")
    argument_group.add_argument("--convergence-timeout", type=float, default=14400)
    argument_group.add_argument("--convergence-interval", type=float, default=10)
    argument_group.add_argument("--phase-interval", type=float, default=2,
                                help="Abfrage-Abstand in den verbundenen Phasen (Rückstand, Sync-Anlauf)")
    argument_group.add_argument("--verify", choices=["all", "none"], default="all")


def label(arguments: Namespace) -> str:
    """Teil des Dateinamens, z. B. krise_60-120s_3600s."""
    flapping = f"{arguments.on_seconds:.0f}-{arguments.off_seconds:.0f}s" if arguments.off_seconds else "stabil"
    return f"{arguments.profile}_{flapping}_{arguments.duration_seconds:.0f}s"


def confirm(arguments: Namespace, testbed) -> str:
    """Rückfrage vor dem Start."""
    hosts = f"{testbed.zones['A'].host} und {testbed.zones['B'].host}"
    parts = []
    if arguments.profile != "lan":
        parts.append(f"Netzprofil {arguments.profile!r} ({testbed.netem_profiles.get(arguments.profile, '?')})")
    if arguments.off_seconds:
        parts.append(f"{arguments.duration_seconds:.0f} s lang wiederholt per iptables getrennt "
                     f"(ca. {arguments.on_seconds:.0f} s an / {arguments.off_seconds:.0f} s aus)")
    return f"{hosts}: " + "; ".join(parts or ["keine Störung"]) + f" – {arguments.runs}x."


def parse_sizes(specification: str) -> tuple[float, ...]:
    """'0.1,1,10' -> (0.1, 1.0, 10.0)"""
    return tuple(float(size) for size in specification.split(","))


# --------------------------------------------------------------------------- #
# Ein Lauf
# --------------------------------------------------------------------------- #

class IntermittentConnection:
    """Ein T4-Lauf; jede Phase aus dem Modul-Docstring ist eine Methode."""

    def __init__(self, context: Context):
        self.context = context
        arguments = context.arguments
        self.timeline: dict = {}
        self.cycles: list[dict] = []
        self.connected_phases: list[dict] = []
        self.seen_in_target: set[tuple[str, str]] = set()   # bereits in Zone B nachgewiesen
        context.info["timeline_seconds"] = self.timeline
        context.info["cycles"] = self.cycles
        context.info["connected_phases"] = self.connected_phases
        uploader = Uploader(context.testbed.decision_service, context.journal, category=arguments.category,
                            author=arguments.author, timeout=(arguments.connect_timeout, arguments.upload_timeout),
                            key_prefix=PREFIX)
        sizes = parse_sizes(arguments.sizes)
        self.load_generator = LoadGenerator(uploader, LoadProfile(
            rate=arguments.rate, size_mb=sizes[0], size_cycle=sizes, workers=arguments.load_workers,
            negative_category=arguments.negative_category, negative_every=arguments.negative_every))
        self.load_stopped = False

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

    def scattered(self, seconds: float) -> float:
        """Dauer mit zufälliger Streuung ±jitter (reproduzierbar über --seed)."""
        jitter = self.arguments.jitter
        return max(0.0, seconds * self.context.random_generator.uniform(1 - jitter, 1 + jitter))

    def stop_load(self) -> None:
        """Stoppt die Last (idempotent)."""
        if not self.load_stopped:
            self.load_stopped = True
            self.load_generator.stop()

    # ---- Ablauf ---------------------------------------------------------- #

    def execute(self) -> None:
        """Führt alle Phasen aus; Last, Partition und Netzprofil werden immer aufgeräumt."""
        sync_errors_before = sync_errors_by_zone(self.testbed)
        try:
            with self.testbed.network.profile(self.arguments.profile) as profile:
                self.record_profile(profile)
                self.run_flapping()
                self.stop_load()
                stable_at = monotonic()
                self.context.journal.phase = "stable"
                self.timeline["stable_at"] = self.relative(stable_at)
                records = self.context.journal.snapshot()
                expected = expected_objects(records, self.arguments.category)
                self.record_backlog(expected)
                convergence = self.wait_for_recovery(expected, stable_at)
            self.record_load(records, expected)
            self.record_convergence(convergence, stable_at)
            self.verify(records, expected)
            record_sync_errors(self.context.measurement, self.testbed, sync_errors_before, self.context.tag)
        finally:
            self.stop_load()

    def record_profile(self, profile: NetemProfile) -> None:
        """Netzprofil in der JSON festhalten; abbrechen, wenn es sich nicht nachweisen lässt."""
        self.context.info["netem"] = {"name": profile.name, "arguments": profile.arguments,
                                      "verified": profile.verified, "round_trip_ms": profile.round_trip_ms}
        if not profile.verified:
            raise RuntimeError(f"Netzprofil {profile.name!r} ließ sich nicht nachweisen (tc qdisc show)")

    # 2. Flapping ------------------------------------------------------------ #

    def run_flapping(self) -> None:
        """Last starten und bis zum Ende der Dauer abwechselnd verbinden und trennen."""
        arguments = self.arguments
        self.context.journal.phase = "flapping"
        log(f"Last {arguments.rate}/s ({arguments.sizes} MB), {arguments.duration_seconds:.0f} s "
            + (f"Flapping ca. {arguments.on_seconds:.0f} s an / {arguments.off_seconds:.0f} s aus ..."
               if arguments.off_seconds else "ohne Flapping ..."))
        self.load_generator.start()
        started_at = monotonic()
        self.timeline["flapping_started_at"] = self.relative(started_at)
        deadline = started_at + arguments.duration_seconds
        while monotonic() < deadline:
            self.connected_phase(min(self.scattered(arguments.on_seconds), max(0.0, deadline - monotonic())))
            if not arguments.off_seconds or monotonic() >= deadline:
                continue
            self.disconnect(min(self.scattered(arguments.off_seconds), deadline - monotonic()))
        self.timeline["flapping_ended_at"] = self.relative()

    def disconnect(self, seconds: float) -> None:
        """Eine getrennte Phase; Beginn, Ende und Nachweis landen in der JSON."""
        with self.testbed.network.partition(SOURCE_ZONE, TARGET_ZONE) as partition:
            remaining = seconds - (monotonic() - partition.started_at)
            if remaining > 0:
                sleep(remaining)
            partition.heal()
            cycle = {"number": len(self.cycles) + 1, "verified": partition.verified,
                     "off_at": self.relative(partition.started_at), "on_at": self.relative(partition.healed_at),
                     "seconds": round(partition.healed_at - partition.started_at, 3)}
        self.cycles.append(cycle)
        log(f"  Zyklus {cycle['number']}: {cycle['seconds']:.0f} s getrennt"
            f"{'' if cycle['verified'] else ' (Trennung NICHT nachgewiesen)'}")

    def pending_in_target(self) -> dict[tuple[str, str], float]:
        """
        Bestätigte Objekte der replizierten Klasse, die in Zone B noch fehlen: {(bucket, key): MB}.
        Bereits nachgewiesene Objekte werden nicht erneut abgefragt.
        """
        candidates = {(record["bucket"], record["key"]): float(record["size_mb"])
                      for record in expected_objects(self.context.journal.snapshot(), self.arguments.category)
                      if (record["bucket"], record["key"]) not in self.seen_in_target}
        return self.still_pending(candidates)

    def still_pending(self, candidates: dict[tuple[str, str], float]) -> dict[tuple[str, str], float]:
        """Fragt candidates in Zone B ab und gibt die weiterhin fehlenden zurück."""
        pending = {TARGET_ZONE: set(candidates) - self.seen_in_target}
        checked = set(pending[TARGET_ZONE])
        remove_existing(self.testbed.s3, pending)
        self.seen_in_target |= checked - pending[TARGET_ZONE]
        return {item: size for item, size in candidates.items() if item in pending[TARGET_ZONE]}  # Reihenfolge bleibt

    def connected_phase(self, seconds: float) -> None:
        """
        Eine verbundene Phase. Gemessen werden der Rückstand zu Beginn und am Ende, wann der Sync
        wieder anläuft (erstes bei Beginn fehlendes Objekt in B, Stichprobe der ältesten 20) und ob
        bzw. wann der Rückstand vom Beginn vollständig abgebaut ist (Abfrage alle --phase-interval s).
        """
        interval = self.arguments.phase_interval
        started_at = monotonic()
        deadline = started_at + seconds
        backlog = self.pending_in_target()
        sample = dict(list(backlog.items())[:20])
        phase = {"number": len(self.connected_phases) + 1, "start_at": self.relative(started_at),
                 "after_disconnect": bool(self.cycles),
                 "backlog_start_objects": len(backlog), "backlog_start_mb": round(sum(backlog.values()), 1),
                 "sync_start_s": None, "cleared_s": None}
        remaining = dict(backlog)
        while monotonic() < deadline:
            if sample and phase["sync_start_s"] is None and len(self.still_pending(sample)) < len(sample):
                phase["sync_start_s"] = round(monotonic() - started_at, 3)
            # vollständiger Abbau nur prüfen, solange der Rückstand überschaubar ist
            if remaining and phase["cleared_s"] is None and len(remaining) <= MAX_TRACKED_BACKLOG:
                remaining = self.still_pending(remaining)
                if not remaining:
                    phase["cleared_s"] = round(monotonic() - started_at, 3)
            sleep(max(0.0, min(interval, deadline - monotonic())))
        end_backlog = self.pending_in_target()
        phase.update(seconds=round(monotonic() - started_at, 3),
                     backlog_end_objects=len(end_backlog), backlog_end_mb=round(sum(end_backlog.values()), 1))
        self.connected_phases.append(phase)
        log(f"  verbunden {phase['seconds']:.0f} s: Rückstand {phase['backlog_start_objects']} -> "
            f"{phase['backlog_end_objects']} Objekte, Anlauf {phase['sync_start_s']} s, "
            f"abgebaut nach {phase['cleared_s']} s")

    # 3. Ende und Abgleich --------------------------------------------------- #

    def record_backlog(self, expected: list[dict]) -> None:
        """Rückstand zu Beginn der stabilen Phase: bestätigt, aber noch nicht in Zone B."""
        pending = {TARGET_ZONE: {(record["bucket"], record["key"]) for record in expected}}
        remove_existing(self.testbed.s3, pending)
        missing = pending[TARGET_ZONE]
        backlog_megabytes = sum(float(record["size_mb"]) for record in expected
                                if (record["bucket"], record["key"]) in missing)
        self.add("rueckstand_bei_ende_objekte", len(missing), "objekte", f"von {len(expected)} bestätigten")
        self.add("rueckstand_bei_ende_mb", round(backlog_megabytes, 1), "MB")

    def wait_for_recovery(self, expected: list[dict], stable_at: float) -> Convergence:
        """Wartet, bis alle Objekte in beiden Zonen liegen und der Sync abgeglichen ist."""
        log(f"Verbindung stabil, warte auf Abgleich von {len(expected)} Objekten ...")
        convergence = wait_for_convergence(self.testbed, expected, self.arguments.convergence_timeout,
                                           self.arguments.convergence_interval, reference_time=stable_at)
        self.timeline["objects_at"] = self.relative(convergence.objects_at) if convergence.objects_at else None
        self.timeline["synced_at"] = self.relative(convergence.synced_at) if convergence.synced_at else None
        if self.context.log_directory:
            for zone, output in convergence.sync_output.items():
                path = self.context.log_directory / f"T4_{self.context.tag}_sync_{zone}_after.txt"
                path.write_text(output, encoding="utf-8")
        return convergence

    def record_load(self, records: list[dict], expected: list[dict]) -> None:
        """Zyklen und Last: Anzahl, Datenmenge, Fehlerrate und Dauer der Uploads."""
        verified = sum(cycle["verified"] for cycle in self.cycles)
        self.add("zyklen", len(self.cycles), "anzahl", f"getrennte Phasen à ca. {self.arguments.off_seconds:.0f} s")
        self.add("zyklen_wirksam", verified, "anzahl", "Trennung per TCP-Probe nachgewiesen")
        self.add("unterbrechung_gesamt", round(sum(cycle["seconds"] for cycle in self.cycles), 1), "s")
        self.record_phases()
        uploads = [record for record in records if record["kind"] in LOAD_KINDS]
        succeeded = [record for record in uploads if record["ok"]]
        self.add("uploads_bestaetigt", len(expected), "objekte", f"replizierte Klasse; gesamt {len(succeeded)}")
        self.add("daten_mb", round(sum(float(record["size_mb"]) for record in expected), 1), "MB")
        failures = sum(not record["ok"] for record in uploads)
        self.add("fehlerrate_upload", percent(failures, len(uploads)), "%", f"n={len(uploads)}")
        durations = [record["duration"] for record in succeeded]
        self.add("upload_dauer_median", median_or_blank(durations), "s", f"n={len(succeeded)}")
        self.add("upload_dauer_p95", p95_or_blank(durations), "s", f"n={len(succeeded)}")

    def record_phases(self) -> None:
        """Verlauf über die verbundenen Phasen (Einzelwerte in der JSON unter connected_phases)."""
        phases = self.connected_phases
        with_backlog = [phase for phase in phases if phase["backlog_start_objects"]]
        starts = [phase["sync_start_s"] for phase in with_backlog if phase["sync_start_s"] is not None]
        cleared = [phase["cleared_s"] for phase in with_backlog if phase["cleared_s"] is not None]
        self.add("phasen_verbunden", len(phases), "anzahl", f"davon mit Rückstand zu Beginn: {len(with_backlog)}")
        self.add("rueckstand_max_objekte", max((phase["backlog_end_objects"] for phase in phases), default=""),
                 "objekte", "größter Rückstand am Ende einer verbundenen Phase")
        self.add("rueckstand_max_mb", max((phase["backlog_end_mb"] for phase in phases), default=""), "MB")
        self.add("sync_anlauf_median", median_or_blank(starts), "s",
                 f"n={len(starts)} von {len(with_backlog)}; Abfrage alle {self.arguments.phase_interval:.0f} s")
        self.add("sync_anlauf_max", max(starts, default=""), "s", f"n={len(starts)}")
        self.add("phasen_abgebaut", len(cleared), "anzahl",
                 f"von {len(with_backlog)}: Rückstand vom Phasenbeginn vor der nächsten Trennung vollständig in B")
        self.add("abbau_dauer_median", median_or_blank(cleared), "s", f"n={len(cleared)}")

    def record_convergence(self, convergence: Convergence, stable_at: float) -> None:
        """Zeit bis zum Abgleich ab stabiler Verbindung; nicht replizierte und verlorene Objekte."""
        arguments = self.arguments
        self.add("konvergenz_objekte", round(convergence.objects_at - stable_at, 3) if convergence.objects_at else "",
                 "s", f"{convergence.count} Objekte" if convergence.objects_at
                 else f"Timeout {arguments.convergence_timeout:.0f} s")
        self.add("konvergenz_sync", round(convergence.synced_at - stable_at, 3) if convergence.synced_at else "",
                 "s", f"Abfrage alle {arguments.convergence_interval:.0f} s + cephadm shell")
        not_replicated = convergence.missing.get(TARGET_ZONE, set())
        self.add("objekte_nicht_repliziert", len(not_replicated), "objekte",
                 "; ".join(key for _, key in sorted(not_replicated))[:200])
        self.add("objekte_verloren", len(convergence.lost), "objekte",
                 "; ".join(key for _, key in sorted(convergence.lost))[:200])

    # 4. Prüfung ------------------------------------------------------------- #

    def verify(self, records: list[dict], expected: list[dict]) -> None:
        """SHA-256, offene Multipart-Uploads und Souveränität der nicht replizierten Klasse."""
        if self.arguments.verify != "none":
            record_hash_check(self.context.measurement, self.testbed, expected)

        buckets = sorted({record["bucket"] for record in records if record.get("bucket")})
        for zone in self.testbed.zones:
            counts = [open_multipart_uploads(self.testbed.s3[zone], bucket, PREFIX) for bucket in buckets]
            known = [count for count in counts if count is not None]
            self.add(f"multipart_offen_{zone.lower()}", sum(known) if len(known) == len(counts) else "", "uploads",
                     f"Buckets: {', '.join(buckets)}" if len(known) == len(counts) else "Abfrage fehlgeschlagen")

        negative_records = [record for record in records if record["kind"] == "negative" and record["ok"]]
        violations = sum(1 for record in negative_records for zone, zone_config in self.testbed.zones.items()
                         if zone_config.name != record.get("uploaded_zone")
                         and object_exists(self.testbed.s3[zone], record["bucket"], record["key"]))
        self.add("souveraenitaet_verstoesse", violations, "objekte",
                 f"von {len(negative_records)} ({self.arguments.negative_category}), außerhalb der Zielzone")


def run(context: Context) -> None:
    """Ein T4-Lauf (siehe Modul-Docstring)."""
    context.measurement.defaults.update(parallelism=context.arguments.rate)
    IntermittentConnection(context).execute()


if __name__ == "__main__":
    raise SystemExit(main(TestDefinition("T4", run, prefix=PREFIX, add_arguments=add_arguments,
                                         label=label, row_id=lambda arguments: "T4", confirm=confirm)))
