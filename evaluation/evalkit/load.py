"""
Last über den Decision Service: Journal aller Anfragen, Uploads, offene Last, Lesezugriffe.

Jede Anfrage wird mit relativen Zeiten (Sekunden seit Laufbeginn, time.monotonic()) ins Journal
geschrieben. Daraus rechnen die Tests ihre Messgrößen.

  uploader = Uploader(decision_service, journal, category="raw_primary", author="T1",
                      timeout=(120, 900), key_prefix="t1_")
  uploader.upload("bulk", sequence=1, size_mb=128)
  LoadGenerator(uploader, LoadProfile(rate=5, size_mb=1, negative_category="metadata_manifests",
                                      negative_every=10)).start()

Arten (kind):   load = Grundlast, negative = nicht replizierte Klasse, bulk = Datenmenge, read = Lesen
Phasen (phase): frei wählbar, Standard "baseline"; T1 nutzt baseline / outage / recovery
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from os import urandom
from random import Random
from threading import Event, Lock, Thread
from time import monotonic
from typing import Callable

# Third party Modules
from requests import RequestException

# Own Module
from .s3 import MB

JOURNAL_FIELDS = [
    "run", "sequence", "kind", "phase", "category", "author", "bucket", "key", "size_mb", "sha256",
    "started_at", "ended_at", "duration", "wall_clock_start", "http_status", "ok",
    "uploaded_zone", "failover", "error", "queue_delay",
]
UPLOAD_KINDS = ("load", "negative", "bulk")
# Netzwerkfehler, Timeouts und unlesbare Antworten zählen als fehlgeschlagene Anfrage
REQUEST_ERRORS = (RequestException, ValueError, TypeError)


class Journal:
    """Thread-sicheres Protokoll eines Laufs; schreibt jede Anfrage sofort in die CSV."""

    def __init__(self, writer, file, run: int, tag: str, phase: str = "baseline"):
        self.run, self.tag, self.phase = run, tag, phase
        self.start_time = monotonic()
        self.records: list[dict] = []
        self._lock = Lock()
        self._writer, self._file = writer, file

    def relative(self, timestamp: float | None = None) -> float:
        """Zeitpunkt (monotonic) relativ zum Laufbeginn in s; ohne Angabe: jetzt."""
        return round((monotonic() if timestamp is None else timestamp) - self.start_time, 3)

    def add(self, record: dict) -> None:
        """Hängt einen Eintrag an und schreibt ihn sofort in die Journal-CSV."""
        record["run"] = self.run
        with self._lock:
            self.records.append(record)
            self._writer.writerow({field: record.get(field, "") for field in JOURNAL_FIELDS})
            self._file.flush()

    def snapshot(self) -> list[dict]:
        """Kopie aller bisherigen Einträge (sicher, während weiter geschrieben wird)."""
        with self._lock:
            return list(self.records)


def _now() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


class Uploader:
    """Lädt Zufallsdaten über den DS hoch und protokolliert jeden Upload im Journal."""

    def __init__(self, decision_service, journal: Journal, *, category: str, author: str,
                 timeout, key_prefix: str):
        """
        category:   Standard-Klasse (pro Upload überschreibbar)
        timeout:    (connect/senden, lesen) in s; in requests gilt der erste Wert auch beim Senden
        key_prefix: Präfix der Objektschlüssel, z. B. "t1_" (wird vor jedem Lauf gelöscht)
        """
        self.decision_service, self.journal = decision_service, journal
        self.category, self.author = category, author
        self.timeout, self.key_prefix = timeout, key_prefix

    def upload(self,
               kind: str,
               sequence: int,
               size_mb: float,
               category: str | None = None,
               author: str | None = None,
               scheduled_at: float | None = None) -> dict:
        """
        Ein Upload; gibt den Journal-Eintrag zurück (ok = 1 bei HTTP 200).
        author überschreibt den Standard, z. B. um per Policy in eine andere Primärzone zu schreiben.
        scheduled_at (monotonic): geplanter Sendezeitpunkt der offenen Last; die Wartezeit bis zum
        tatsächlichen Senden steht in queue_delay (duration enthält sie nicht).
        """

        category = category or self.category
        author = author or self.author

        key = f"{self.key_prefix}{self.journal.tag}_{kind}_{sequence:05d}.bin"
        data = urandom(int(size_mb * MB))
        record = {"sequence": sequence,
                  "kind": kind,
                  "phase": self.journal.phase,
                  "category": category,
                  "author": author,
                  "key": key,
                  "size_mb": size_mb,
                  "sha256": sha256(data).hexdigest(),
                  "wall_clock_start": _now(), 
                  "ok": 0}

        started_at = monotonic()

        try:
            record.update(self._send(data, key, category, author))
        except REQUEST_ERRORS as error:
            record["error"] = f"{type(error).__name__}: {error}"[:300]
        ended_at = monotonic()
        record.update(started_at=self.journal.relative(started_at), ended_at=self.journal.relative(ended_at),
                      duration=round(ended_at - started_at, 3))
        if scheduled_at is not None:
            record["queue_delay"] = round(max(0.0, started_at - scheduled_at), 3)
        self.journal.add(record)

        return record

    def _send(self, data: bytes, key: str, category: str, author: str) -> dict:
        """Schickt den Upload ab (einmal neu anmelden bei HTTP 401) und wertet die Antwort aus."""
        response = self.decision_service.upload_bytes(data, key, category, author, self.timeout)
        result: dict = {}
        if response.status_code == 401:
            self.decision_service.relogin()
            response = self.decision_service.upload_bytes(data, key, category, author, self.timeout)
            result["error"] = "nach 401 neu angemeldet"
        result["http_status"] = response.status_code
        if response.status_code != 200:
            result["error"] = response.text[:300]
            return result
        response_data = response.json()
        result.update(ok=1, bucket=response_data.get("bucket", ""),
                      uploaded_zone=response_data.get("uploaded_zone", ""),
                      failover=int(bool(response_data.get("failover_active"))))
        return result


@dataclass(frozen=True)
class LoadProfile:
    """Form der offenen Last."""
    rate: float                          # Uploads pro Sekunde
    size_mb: float                       # Größe je Upload
    workers: int = 32                    # max. gleichzeitige Uploads
    negative_category: str | None = None
    negative_every: int = 0              # jede n-te Anfrage in negative_category (0 = nie)
    size_cycle: tuple[float, ...] = ()   # gemischte Größen: der Reihe nach, ersetzt size_mb

    def size_for(self, sequence: int) -> float:
        """Größe der sequence-ten Anfrage (1 …): size_cycle der Reihe nach oder size_mb."""
        return self.size_cycle[(sequence - 1) % len(self.size_cycle)] if self.size_cycle else self.size_mb


class LoadGenerator(Thread):
    """
    Offene Last: alle 1/rate s wird ein Upload abgeschickt, unabhängig davon, wie lange die
    vorigen dauern. Mit negative_every > 0 nutzt jede n-te Anfrage negative_category
    (kind = "negative").

    Sind alle Worker belegt, warten weitere Uploads im Pool (queue_delay im Journal). stop()
    verwirft Uploads, die bis dahin nicht gesendet wurden, und zählt sie in not_sent.
    """

    def __init__(self, uploader: Uploader, profile: LoadProfile):
        super().__init__(daemon=True)
        self.uploader, self.profile = uploader, profile
        self.pool = ThreadPoolExecutor(max_workers=profile.workers)
        self._halt = Event()
        self.not_sent = 0
        self._futures: list = []

    def run(self) -> None:
        """Schickt Uploads nach Fahrplan ab, bis stop() aufgerufen wird."""
        profile = self.profile
        interval, next_time, sequence = 1.0 / profile.rate, monotonic(), 0
        while not self._halt.is_set():
            sequence += 1
            negative = bool(profile.negative_category and profile.negative_every
                            and sequence % profile.negative_every == 0)
            size_mb = profile.size_for(sequence)
            if negative:
                future = self.pool.submit(self.uploader.upload, "negative", sequence, size_mb,
                                          profile.negative_category, scheduled_at=next_time)
            else:
                future = self.pool.submit(self.uploader.upload, "load", sequence, size_mb, scheduled_at=next_time)
            self._futures.append(future)
            next_time += interval
            self._halt.wait(max(0.0, next_time - monotonic()))

    def stop(self) -> None:
        """Hält den Fahrplan an, verwirft noch nicht gesendete Uploads, wartet auf die laufenden."""
        self._halt.set()
        if self.is_alive():
            self.join(timeout=10)
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.not_sent = sum(future.cancelled() for future in self._futures)


def _baseline_object(record: dict) -> bool:
    return record["kind"] == "load" and record["ok"] and record["phase"] == "baseline"


class ReadProber(Thread):
    """Liest periodisch ein zufälliges, bereits bestätigtes Objekt über den DS."""

    def __init__(self, decision_service, journal: Journal, *, interval: float,
                 random_generator: Random, select: Callable[[dict], bool] = _baseline_object,
                 timeout=(5, 60)):
        super().__init__(daemon=True)
        self.decision_service, self.journal = decision_service, journal
        self.interval, self.random_generator = interval, random_generator
        self.select, self.timeout = select, timeout
        self._halt = Event()

    def run(self) -> None:
        """Liest alle interval s ein Objekt, bis stop() aufgerufen wird."""
        sequence = 0
        while not self._halt.wait(self.interval):
            candidates = [record for record in self.journal.snapshot() if self.select(record)]
            if not candidates:
                continue
            sequence += 1
            self.journal.add(self._read(sequence, self.random_generator.choice(candidates)))

    def _read(self, sequence: int, source: dict) -> dict:
        """Ein Lesezugriff; ok = 1, wenn HTTP 200 und die Größe stimmt."""
        record = {"sequence": sequence, "kind": "read", "phase": self.journal.phase,
                  "category": source["category"], "bucket": source["bucket"],
                  "key": source["key"], "size_mb": source["size_mb"], "ok": 0,
                  "wall_clock_start": _now()}
        started_at = monotonic()
        try:
            response = self.decision_service.read(source["bucket"], source["key"], timeout=self.timeout)
            record["http_status"] = response.status_code
            if response.status_code == 200:
                response_data = response.json()
                record["uploaded_zone"] = response_data.get("zone", "")  # Label der Zone, aus der gelesen wurde
                size_matches = int(response_data.get("size", -1)) == int(float(source["size_mb"]) * MB)
                record["ok"] = int(size_matches)
                if not size_matches:
                    record["error"] = f"Größe {response_data.get('size')} statt {source['size_mb']} MB"
            else:
                record["error"] = response.text[:300]
        except REQUEST_ERRORS as error:
            record["error"] = f"{type(error).__name__}: {error}"[:300]
        ended_at = monotonic()
        record.update(started_at=self.journal.relative(started_at), ended_at=self.journal.relative(ended_at),
                      duration=round(ended_at - started_at, 3))
        return record

    def stop(self) -> None:
        """Beendet das Lesen nach dem laufenden Zugriff."""
        self._halt.set()
        if self.is_alive():
            self.join(timeout=90)
