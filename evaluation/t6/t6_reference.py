#!/usr/bin/env python3
"""
T6 – Referenz R: dieselbe Last wie t6_load.js, aber direkt gegen den RGW der Zone A (ohne DS)

Obergrenze des Testbeds, um den Overhead des DS vom Engpass des Testbeds zu trennen.
Gleiche Stufen, Schlüssel (t6_R_<phase>_r<lauf>_<sha256[:16]>_...), Bucket (raw-primary, repliziert)
und Multipart-Einstellungen wie der DS (TransferConfig(max_concurrency=2)).

  small  1 MB, feste Ankunftsrate 5/10/20/40 pro s je STAGE_SECONDS (offene Last; wie k6
         constant-arrival-rate: max. 10 × Rate gleichzeitig, sonst verworfen)
  large  100 MB, LARGE_UPLOADS Uploads je Stufe mit 1/4/8 parallel

Schreibt <prefix>.csv (gleiche Messgrößen wie t6_load.js) und <prefix>_summary.json (uploads_ok).
Start über run_t6.sh (Variante R).
"""

from __future__ import annotations

import csv
import json
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date
from hashlib import sha256
from io import BytesIO
from os import urandom
from statistics import median
from threading import Lock
from time import monotonic, sleep, time

# Third party Modules
from boto3 import client as boto3_client
from boto3.s3.transfer import TransferConfig
from botocore.config import Config

# Own Module
from evalkit.config import Testbed
from evalkit.s3 import MB, S3_ERRORS

GAP_SECONDS = 10                                    # wie t6_load.js
UPLOAD_TRANSFER_CONFIG = TransferConfig(max_concurrency=2)  # wie der DS (clients/s3.py)
FIELDS = ["test_id", "lauf", "datum", "netzprofil", "dateigroesse_mb", "parallelitaet",
          "messgroesse", "wert", "einheit", "erfolg", "bemerkung"]


def percentile(values: list[float], fraction: float) -> float | str:
    """Perzentil (nächster Rang) oder leer."""
    if not values:
        return ""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(fraction * len(ordered) + 0.5) - 1))]


class Stage:
    """Ergebnisse einer Laststufe."""

    def __init__(self, name: str, level: int):
        self.name, self.level = name, level
        self.durations: list[float] = []
        self.ok = self.requests = self.dropped = 0
        self.first_start: float | None = None
        self.last_end: float | None = None
        self.lock = Lock()

    def record(self, started_at: float, ended_at: float, ok: bool) -> None:
        """Eine abgeschlossene Anfrage."""
        with self.lock:
            self.requests += 1
            self.ok += int(ok)
            self.durations.append(ended_at - started_at)
            self.first_start = started_at if self.first_start is None else min(self.first_start, started_at)
            self.last_end = ended_at if self.last_end is None else max(self.last_end, ended_at)


class Reference:
    """Uploads direkt an den RGW der Zone A."""

    def __init__(self, arguments):
        self.arguments = arguments
        testbed = Testbed.load()
        zone = testbed.zones[arguments.zone]
        self.client = boto3_client(
            "s3", endpoint_url=zone.rgw, aws_access_key_id=testbed.s3_access_key,
            aws_secret_access_key=testbed.s3_secret_key, region_name=testbed.s3_region,
            config=Config(retries={"max_attempts": 1, "mode": "standard"}, connect_timeout=5, read_timeout=600,
                          max_pool_connections=512, s3={"addressing_style": "path"}))
        self.size_mb = 100 if arguments.phase == "large" else 1
        self.data = urandom(self.size_mb * MB)
        self.hash = sha256(self.data).hexdigest()[:16]
        self.prefix = f"t6_R_{arguments.phase}_r{arguments.run}_{self.hash}_"
        self.counter = 0
        self.counter_lock = Lock()

    def next_key(self) -> str:
        """Eindeutiger Schlüssel (gleiches Schema wie t6_load.js)."""
        with self.counter_lock:
            self.counter += 1
            return f"{self.prefix}{self.counter:06d}_{int(time() * 1000)}"

    def upload(self, stage: Stage) -> None:
        """Ein Upload; 1 MB als put_object, 100 MB wie der DS per upload_fileobj (Multipart)."""
        key = self.next_key()
        started_at = monotonic()
        try:
            if self.size_mb > 8:
                self.client.upload_fileobj(BytesIO(self.data), self.arguments.bucket, key,
                                           Config=UPLOAD_TRANSFER_CONFIG)
            else:
                self.client.put_object(Bucket=self.arguments.bucket, Key=key, Body=self.data)
            ok = True
        except S3_ERRORS as error:
            print(f"  Fehler {key}: {error}"[:200])
            ok = False
        stage.record(started_at, monotonic(), ok)

    def rate_stage(self, rate: int) -> Stage:
        """Offene Last: alle 1/rate s ein Upload; ist kein Worker frei, wird er verworfen."""
        stage = Stage(f"small_rate{rate}", rate)
        workers = rate * 10
        active, active_lock = [0], Lock()

        def task() -> None:
            try:
                self.upload(stage)
            finally:
                with active_lock:
                    active[0] -= 1

        with ThreadPoolExecutor(workers) as executor:
            started_at = monotonic()
            for number in range(int(rate * self.arguments.stage_seconds)):
                delay = started_at + number / rate - monotonic()
                if delay > 0:
                    sleep(delay)
                with active_lock:
                    if active[0] >= workers:
                        stage.dropped += 1
                        continue
                    active[0] += 1
                executor.submit(task)
        return stage

    def iteration_stage(self, parallel: int) -> Stage:
        """Feste Anzahl Uploads, verteilt auf parallel Worker."""
        stage = Stage(f"large_iters{parallel}", parallel)
        with ThreadPoolExecutor(parallel) as executor:
            # wie k6 shared-iterations: mindestens ein Upload je Worker
            wait([executor.submit(self.upload, stage) for _ in range(max(self.arguments.large_uploads, parallel))])
        return stage

    def execute(self) -> list[Stage]:
        """Alle Stufen der Phase nacheinander."""
        stages = []
        if self.arguments.phase == "large":
            levels, runner = [1, 4, 8], self.iteration_stage
        else:
            levels, runner = [5, 10, 20, 40], self.rate_stage
        for index, level in enumerate(levels):
            if index:
                sleep(GAP_SECONDS)
            print(f"Stufe {runner.__name__} {level} ...")
            stage = runner(level)
            print(f"  {stage.ok}/{stage.requests} ok, {stage.dropped} verworfen")
            stages.append(stage)
        return stages


def write_results(arguments, reference: Reference, stages: list[Stage]) -> None:
    """CSV mit denselben Messgrößen wie t6_load.js und eine Zusammenfassung für t6_check.py."""
    rows = []
    for stage in stages:
        # wie t6_load.js: bei fester Anzahl (large) gemessen, bei Raten-Stufen die eingestellte Dauer
        measured = arguments.phase == "large" and stage.first_start is not None
        seconds = (stage.last_end - stage.first_start) if measured else arguments.stage_seconds
        error_rate = 1 - stage.ok / stage.requests if stage.requests else ""
        values = [
            ("latenz_median", median(stage.durations) if stage.durations else "", "s"),
            ("latenz_p95", percentile(stage.durations, 0.95), "s"),
            ("latenz_p99", percentile(stage.durations, 0.99), "s"),
            ("latenz_max", max(stage.durations) if stage.durations else "", "s"),
            ("fehlerrate", error_rate, "anteil"),
            ("verworfene_iterationen", stage.dropped, "anzahl"),
            ("anfragen", stage.requests, "anzahl"),
            ("uploads_ok", stage.ok, "anzahl"),
            ("dauer_stufe", seconds, "s"),
            ("durchsatz_uploads", stage.ok / seconds if seconds else "", "1/s"),
            ("durchsatz_mb", stage.ok * reference.size_mb / seconds if seconds else "", "MB/s"),
        ]
        kind = "VUs" if arguments.phase == "large" else "Rate/s"
        for metric, value, unit in values:
            rows.append({"test_id": "T6", "lauf": arguments.run, "datum": date.today().isoformat(),
                         "netzprofil": "lan", "dateigroesse_mb": reference.size_mb, "parallelitaet": stage.level,
                         "messgroesse": metric, "wert": round(value, 3) if isinstance(value, float) else value,
                         "einheit": unit, "erfolg": "ja" if error_rate == 0 else "nein",
                         "bemerkung": f"R {kind} {stage.name}"})
    with open(f"{arguments.result_prefix}.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    summary = {"metrics": {"uploads_ok": {"values": {"count": sum(stage.ok for stage in stages)}}},
               "stages": {stage.name: {"ok": stage.ok, "requests": stage.requests, "dropped": stage.dropped}
                          for stage in stages}}
    with open(f"{arguments.result_prefix}_summary.json", "w", encoding="utf-8") as file:
        json.dump(summary, file, indent=2)


def main() -> int:
    """Führt eine Phase der Referenz aus."""
    parser = ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--phase", choices=["small", "large"], required=True)
    parser.add_argument("--run", default="1")
    parser.add_argument("--result-prefix", required=True, help="Pfad ohne Endung für die Ergebnisdateien")
    parser.add_argument("--stage-seconds", type=float, default=120)
    parser.add_argument("--large-uploads", type=int, default=16)
    parser.add_argument("--zone", default="A")
    parser.add_argument("--bucket", default="raw-primary")
    arguments = parser.parse_args()

    reference = Reference(arguments)
    stages = reference.execute()
    write_results(arguments, reference, stages)
    print(f"Ergebnisse: {arguments.result_prefix}.csv")
    return 0 if all(stage.ok == stage.requests for stage in stages) else 1


if __name__ == "__main__":
    raise SystemExit(main())
