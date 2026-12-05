"""
Gemeinsamer Ablauf aller Testskripte:

  Argumente → Testbed laden → Rückfrage → pro Lauf: aufräumen, Sync abwarten, Preflight,
  run(context), Cluster-Zustand nachher → CSV/Journal/JSON → Zusammenfassung

Ein Testskript beschreibt sich mit einer TestDefinition und ruft main() auf:

  from evalkit.cli import Context, TestDefinition, main

  def add_arguments(parser): parser.add_argument("--fail-zone", choices=["A", "B"], required=True)
  def run(context): context.measurement.add("rto_objekte", 12.3, "s")

  if __name__ == "__main__":
      raise SystemExit(main(TestDefinition("T1", run, prefix="t1_", add_arguments=add_arguments)))
"""

from __future__ import annotations

from argparse import (ArgumentParser, BooleanOptionalAction, Namespace,
                      RawDescriptionHelpFormatter)
from dataclasses import dataclass, field
from pathlib import Path
from random import Random, randrange
from time import monotonic
from typing import Callable

import __main__

# Own Module
from . import ceph
from .config import Testbed
from .load import Journal
from .log import log
from .results import Measurement, ResultFiles, summarize
from .s3 import rgw_reachable


@dataclass(frozen=True)
class TestDefinition:
    """
    test_id:       z. B. "T1" (Dateiname, Standard für test_id in den Zeilen)
    run:           führt einen Lauf aus und schreibt Messgrößen nach context.measurement
    prefix:        Präfix aller Objektschlüssel dieses Tests (wird vor jedem Lauf gelöscht!)
    add_arguments: ergänzt den Parser um testspezifische Argumente
    label:         Teil des Dateinamens, z. B. "B_hard_1024MB"
    row_id:        test_id in den CSV-Zeilen, z. B. "T1-B-hard"
    confirm:       Text für eine Rückfrage vor dem Start (None = keine), entfällt mit --yes
    description:   Hilfetext (Standard: Docstring des Testskripts)
    """
    __test__ = False  # kein pytest-Test, auch wenn der Name mit Test beginnt

    test_id: str
    run: Callable[[Context], None]
    prefix: str
    add_arguments: Callable[[ArgumentParser], None] | None = None
    label: Callable[[Namespace], str] | None = None
    row_id: Callable[[Namespace], str] | None = None
    confirm: Callable[[Namespace, Testbed], str | None] | None = None
    description: str | None = None


@dataclass
class Context:
    """Alles, was run(context) braucht."""
    testbed: Testbed
    arguments: Namespace
    run: int                     # Nummer des Laufs (1 …)
    tag: str                     # eindeutig je Lauf, steckt in allen Objektnamen
    prefix: str                  # z. B. "t1_" – Objektschlüssel beginnen damit
    measurement: Measurement
    journal: Journal
    random_generator: Random
    log_directory: Path | None
    info: dict = field(default_factory=dict)   # landet in der JSON (Zeitachse usw.)


def base_parser(description: str | None) -> ArgumentParser:
    """Parser mit den Argumenten, die alle Tests gemeinsam haben."""
    script_directory = Path(getattr(__main__, "__file__", ".")).resolve().parent
    parser = ArgumentParser(description=description, formatter_class=RawDescriptionHelpFormatter)
    parser.add_argument("--summarize", nargs="+", metavar="CSV", help="nur Auswertung vorhandener CSVs")

    group = parser.add_argument_group("Durchlauf")
    group.add_argument("--runs", type=int, default=1, help="Wiederholungen (je mit Aufräumen)")
    group.add_argument("--profile", default="lan", help="Netzprofil für die CSV")
    group.add_argument("--seed", type=int, default=None)
    group.add_argument("--yes", action="store_true", help="ohne Rückfrage starten")
    group.add_argument("--testbed", default=None, help="Pfad zu testbed.toml (Standard: evaluation/)")
    group.add_argument("--output-directory", default=str(script_directory / "results"))
    group.add_argument("--log-directory", default=str(script_directory / "results" / "logs"))

    group = parser.add_argument_group("Vorbereitung je Lauf")
    group.add_argument("--no-cleanup", action="store_true", help="Testobjekte vorher nicht löschen")
    group.add_argument("--sync-idle-timeout", type=float, default=1800)
    group.add_argument("--max-raw-used-percent", type=float, default=50, help="Start nur bis zu dieser Belegung")
    group.add_argument("--max-gc-entries", type=int, default=0)
    group.add_argument("--gc-before", action=BooleanOptionalAction, default=True)
    group.add_argument("--ignore-ceph-check", action="store_true", help="trotz Preflight-Problemen messen")
    group.add_argument("--no-ceph-check", action="store_true", help="Cluster-Zustand nicht prüfen")
    return parser


def prepare(context: Context) -> None:
    """Vor jedem Lauf: RGWs erreichbar, Testobjekte weg, Sync abgeglichen, Cluster leer genug."""
    testbed, arguments = context.testbed, context.arguments
    for zone in testbed.zones.values():
        if not rgw_reachable(zone.rgw):
            raise RuntimeError(f"RGW der Zone {zone.key} ({zone.rgw}) antwortet nicht")
    if not arguments.no_cleanup:
        log(f"Räume Testobjekte auf (Präfix {context.prefix}) ...")
        return_code, output = ceph.cleanup(testbed, context.prefix)
        for line in output.splitlines()[-12:]:
            log(f"  | {line}")
        if return_code != 0:
            raise RuntimeError(f"Aufräumen fehlgeschlagen (return_code={return_code})")
    log("Warte, bis der Sync in allen Zonen abgeglichen ist ...")
    if not ceph.wait_for_sync(testbed.ceph, arguments.sync_idle_timeout):
        raise RuntimeError("Sync nicht abgeglichen innerhalb --sync-idle-timeout")
    if arguments.no_ceph_check:
        return
    ok, states = ceph.preflight(testbed.ceph, arguments.max_raw_used_percent,
                                arguments.max_gc_entries, arguments.gc_before)
    context.info["ceph_before"] = states
    if not ok and not arguments.ignore_ceph_check:
        raise RuntimeError("Cluster nicht im Ausgangszustand (siehe Log)")


def _parse_arguments(definition: TestDefinition) -> tuple[ArgumentParser, Namespace]:
    parser = base_parser(definition.description or getattr(__main__, "__doc__", None))
    if definition.add_arguments:
        definition.add_arguments(parser)
    return parser, parser.parse_args()


def _confirmed(definition: TestDefinition, arguments: Namespace, testbed: Testbed) -> bool:
    question = definition.confirm(arguments, testbed) if definition.confirm else None
    if not question or arguments.yes:
        return True
    return input(f"{question} Fortfahren? [j/N] ").strip().lower() in ("j", "ja", "y", "yes")


def _run_once(definition: TestDefinition, context: Context) -> bool:
    """Ein Lauf inklusive Vorbereitung. Rückgabe: True, wenn er ohne Fehler durchlief."""
    succeeded = True
    try:
        prepare(context)
        context.journal.start_time = monotonic()  # Zeitachse beginnt nach der Vorbereitung
        definition.run(context)
    # Absichtlich breit: jeder Fehler in einem Lauf wird protokolliert und beendet die Serie,
    # statt das Skript ohne Ergebnisdateien abstürzen zu lassen.
    except Exception as error:  # pylint: disable=broad-exception-caught
        log(f"FEHLER in Lauf {context.run}: {type(error).__name__}: {error}")
        context.measurement.error(error)
        context.info["error"] = f"{type(error).__name__}: {error}"
        succeeded = False
    if not context.arguments.no_ceph_check:
        context.info["ceph_after"] = ceph.snapshot(context.testbed.ceph, "after")
    for row in context.measurement.rows:
        log(f"  {row['messgroesse']:<32} {row['wert']} {row['einheit']}  {row['bemerkung']}")
    return succeeded


def main(definition: TestDefinition) -> int:
    """Führt den Test mit allen Wiederholungen aus. Rückgabe: Exit-Code (0 = alle Läufe ok)."""
    parser, arguments = _parse_arguments(definition)
    if arguments.summarize:
        summarize(arguments.summarize)
        return 0

    testbed = Testbed.load(arguments.testbed)
    if testbed.missing_secrets():
        parser.error("fehlende Umgebungsvariablen (oder .env): " + ", ".join(testbed.missing_secrets()))
    if not _confirmed(definition, arguments, testbed):
        return 1

    seed = arguments.seed if arguments.seed is not None else randrange(2**32)
    random_generator = Random(seed)
    log_directory = Path(arguments.log_directory) if arguments.log_directory else None
    if log_directory:
        log_directory.mkdir(parents=True, exist_ok=True)
    testbed.decision_service.accession_prefix = definition.test_id
    row_id = definition.row_id(arguments) if definition.row_id else definition.test_id
    label = definition.label(arguments) if definition.label else ""

    exit_code = 0
    with ResultFiles(Path(arguments.output_directory), definition.test_id, label) as files:
        files.metadata = {"test_id": definition.test_id, "seed": seed, "testbed": testbed.describe(),
                          "arguments": vars(arguments), "runs": []}
        log(f"{definition.test_id}: {arguments.runs} Lauf/Läufe, Seed {seed}; Ergebnisse: {files.csv_path}")
        for number in range(1, arguments.runs + 1):
            tag = f"{files.timestamp}_{number:02d}"
            context = Context(testbed=testbed, arguments=arguments, run=number, tag=tag,
                              prefix=definition.prefix,
                              measurement=Measurement(row_id, number, arguments.profile),
                              journal=Journal(files.journal_writer, files.journal_file, number, tag),
                              random_generator=random_generator, log_directory=log_directory,
                              info={"run": number, "tag": tag})
            log(f"===== Lauf {number}/{arguments.runs} =====")
            if not _run_once(definition, context):
                exit_code = 1
            files.write_rows(context.measurement.rows)
            files.metadata["runs"].append(context.info)
            files.write_metadata()
            if exit_code:
                log("Serie abgebrochen, damit ein Fehler nicht in den nächsten Lauf weiterwirkt.")
                break
    log(f"Fertig: {files.csv_path}")
    summarize([files.csv_path])
    return exit_code
