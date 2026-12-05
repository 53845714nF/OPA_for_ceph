"""
Abgleich der Zonen nach einer Störung (T1, T2, T4): Warten, bis alle erwarteten Objekte überall
liegen und der Sync überall "caught up" meldet; danach Hash-Prüfung.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from time import monotonic, sleep
from typing import TYPE_CHECKING

# Own Module
from .ceph import sync_ok_all
from .load import UPLOAD_KINDS
from .log import log
from .s3 import S3_ERRORS, remove_existing, sha256_of_object

if TYPE_CHECKING:  # nur für Typangaben
    from .results import Measurement


@dataclass
class Convergence:
    """Ergebnis von wait_for_convergence(); Zeiten in time.monotonic()."""
    objects_at: float | None = None   # alle Objekte in allen Zonen (monotonic)
    synced_at: float | None = None    # Sync überall caught up – und bis zum Ende geblieben
    missing: dict[str, set] = field(default_factory=dict)   # Zone -> {(bucket, key)}
    sync_output: dict = field(default_factory=dict)         # letzte Rohausgaben je Zone
    count: int = 0

    @property
    def done(self) -> bool:
        """True, wenn Objekte und Sync abgeglichen sind."""
        return self.objects_at is not None and self.synced_at is not None

    @property
    def lost(self) -> set:
        """In keiner Zone vorhanden."""
        missing_per_zone = list(self.missing.values())
        return set.intersection(*missing_per_zone) if missing_per_zone else set()


def expected_objects(records: list[dict], category: str) -> list[dict]:
    """Bestätigte Uploads der replizierten Klasse."""
    return [record for record in records
            if record["kind"] in UPLOAD_KINDS and record["ok"] and record["category"] == category]


def wait_for_convergence(testbed, expected: list[dict], timeout: float, interval: float = 5,
                         reference_time: float | None = None) -> Convergence:
    """Prüft alle interval s Objekte (head) und Sync-Status aller Zonen, bis beides stimmt."""
    reference_time = reference_time or monotonic()
    convergence = Convergence(
        missing={zone: {(record["bucket"], record["key"]) for record in expected} for zone in testbed.zones},
        count=len(expected))
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if convergence.objects_at is None:
            remove_existing(testbed.s3, convergence.missing)
            if not any(convergence.missing.values()):
                convergence.objects_at = monotonic()
                log(f"  alle {convergence.count} Objekte in allen Zonen nach "
                    f"{convergence.objects_at - reference_time:.1f} s")
        all_ok, results = sync_ok_all(testbed.ceph)
        convergence.sync_output = {zone: result[2] for zone, result in results.items()}
        # muss bis zum Ende gelten: fällt der Sync zurück, beginnt die Zeit neu
        convergence.synced_at = (convergence.synced_at or monotonic()) if all_ok else None
        if convergence.done:
            break
        missing = "/".join(str(len(objects)) for objects in convergence.missing.values())
        status = "/".join("ok" if result[0] else str(result[1]) for result in results.values())
        log(f"  fehlend {'/'.join(convergence.missing)}: {missing}, Sync (ok/behind): {status}")
        sleep(interval)
    return convergence


@dataclass
class HashCheck:
    """Ergebnis von verify_hashes(); Einträge als 'Zone:key'."""
    checked: int = 0                                         # geprüfte Objekte (je in allen Zonen)
    mismatches: list[str] = field(default_factory=list)      # gelesen, aber Inhalt weicht ab
    read_errors: list[str] = field(default_factory=list)     # auch nach allen Versuchen nicht lesbar
    recovered: int = 0                                       # erst bei einer Wiederholung gelesen

    @property
    def ok(self) -> bool:
        """True, wenn alle Objekte in allen Zonen lesbar waren und stimmen."""
        return not self.mismatches and not self.read_errors


def hash_status(client, record: dict, attempts: int, retry_delay: float) -> tuple[str, str, int]:
    """
    Prüft ein Objekt in einer Zone. Rückgabe: (Status, Fehlertext, benötigte Versuche) mit
    Status "ok", "mismatch" (gelesen, aber falscher Inhalt) oder "read_error" (nicht lesbar).
    Nur Lesefehler werden wiederholt; ein falscher Inhalt ist sofort ein Befund.
    """
    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            matches = sha256_of_object(client, record["bucket"], record["key"]) == record["sha256"]
            return ("ok" if matches else "mismatch"), "", attempt
        except S3_ERRORS as error:
            last_error = f"{type(error).__name__}: {error}"
            if attempt < attempts:
                sleep(retry_delay)
    return "read_error", last_error, attempts


def verify_hashes(testbed, records: list[dict], workers: int = 4, attempts: int = 3,
                  retry_delay: float = 5.0) -> HashCheck:
    """SHA-256 jedes Objekts in jeder Zone gegen das Journal; Lesefehler werden wiederholt."""
    pairs = [(record, zone) for record in records for zone in testbed.zones]
    with ThreadPoolExecutor(workers) as executor:
        results = list(executor.map(
            lambda pair: hash_status(testbed.s3[pair[1]], pair[0], attempts, retry_delay), pairs))
    check = HashCheck(checked=len(records))
    for (record, zone), (status, error, used_attempts) in zip(pairs, results):
        name = f"{zone}:{record['key']}"
        if status == "mismatch":
            check.mismatches.append(name)
        elif status == "read_error":
            check.read_errors.append(f"{name} ({error[:80]})")
        elif used_attempts > 1:
            check.recovered += 1
    return check


def record_hash_check(measurement: Measurement, testbed, records: list[dict], attempts: int = 3) -> HashCheck:
    """
    Prüft alle Objekte und schreibt zwei Zeilen:
      hash_fehler      gelesen, aber Inhalt weicht vom SHA-256 im Journal ab (Integritätsbefund)
      hash_lesefehler  auch nach attempts Versuchen nicht lesbar (Befund der Verfügbarkeit, nicht
                       der Integrität)
    """
    log(f"Prüfe SHA-256 von {len(records)} Objekten in allen Zonen ...")
    check = verify_hashes(testbed, records, attempts=attempts)
    mismatch_note = f"{check.checked} geprüft" + (": " + "; ".join(check.mismatches[:5]) if check.mismatches else "")
    measurement.add("hash_fehler", len(check.mismatches), "objekte", mismatch_note[:300])
    read_note = (f"nach {attempts} Versuchen nicht lesbar; {check.recovered} erst bei Wiederholung gelesen"
                 + (": " + "; ".join(check.read_errors[:3]) if check.read_errors else ""))
    measurement.add("hash_lesefehler", len(check.read_errors), "objekte", read_note[:300])
    return check


def sync_errors_by_zone(testbed) -> dict[str, list[dict] | None]:
    """Sync-Fehlerliste je Zone (kumulativ); vor der Störung aufrufen und an record_sync_errors geben."""
    return {zone: testbed.ceph[zone].sync_errors() for zone in testbed.zones}


def record_sync_errors(measurement: Measurement, testbed, before: dict[str, list[dict] | None],
                       marker: str) -> None:
    """
    Je Zone eine Zeile sync_fehler_<zone>: Anzahl der Einträge, deren Objektname marker enthält
    (z. B. das Tag des Laufs). Die Liste ist kumulativ und enthält auch alte Läufe; die
    Bemerkung nennt deshalb zusätzlich, um wie viele Einträge sie insgesamt gewachsen ist.
    """
    for zone in testbed.zones:
        metric = f"sync_fehler_{zone.lower()}"
        sync_errors = testbed.ceph[zone].sync_errors()
        if sync_errors is None:
            measurement.add(metric, "", "eintraege", "Abfrage fehlgeschlagen")
            continue
        own_errors = [entry for entry in sync_errors if marker in entry.get("name", "")]
        new_entries = len(sync_errors) - len(before[zone]) if before.get(zone) is not None else "?"
        messages = sorted({entry.get("info", {}).get("message", "") for entry in own_errors})
        change = f"{new_entries:+d}" if isinstance(new_entries, int) else new_entries
        note = f"Liste gesamt {change}; " + "; ".join(messages)[:200]   # kann schrumpfen (RGW kürzt alte Einträge)
        measurement.add(metric, len(own_errors), "eintraege", note)
