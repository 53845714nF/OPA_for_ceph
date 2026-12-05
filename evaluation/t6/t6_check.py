#!/usr/bin/env python3
"""
T6 – Prüfung nach einem Lauf (evaluation.md, T6: „gleiche Ergebnisse“)

Für alle Objekte mit dem Präfix des Laufs (t6_<variante>_<phase>_r<lauf>_):
  1. Bucket-Zuordnung und Replikation: wartet, bis alle in Zone A und B liegen (raw_primary)
  2. Anzahl gegen die erfolgreichen Uploads laut Zusammenfassung (k6 bzw. t6_reference.py)
  3. Inhalt: SHA-256 einer Stichprobe in beiden Zonen gegen den Hash im Schlüssel
  4. Policy-Log (nur über den DS): genau ein Eintrag (source = pep_enforcement) je Objekt

  ../t1/.venv/bin/python t6_check.py --prefix t6_ds1_small_r1_ --summary results/..._summary.json \\
      --output results/..._check.csv --variant ds1 --phase small --run 1
"""

from __future__ import annotations

import csv
import json
from argparse import ArgumentParser
from datetime import date
from hashlib import sha256
from pathlib import Path
from random import Random
from subprocess import run as run_process
from time import monotonic, sleep

# Own Module
from evalkit.config import Testbed
from evalkit.s3 import CHUNK_SIZE, S3_ERRORS

SIZE_MB = {"small": 1, "failover": 1, "large": 100, "validate": 0}
FIELDS = ["test_id", "lauf", "datum", "netzprofil", "dateigroesse_mb", "parallelitaet",
          "messgroesse", "wert", "einheit", "erfolg", "bemerkung"]


def list_keys(client, bucket: str, prefix: str) -> dict[str, int] | None:
    """Schlüssel -> Größe aller Objekte mit Präfix; None, wenn die Zone nicht abfragbar ist."""
    try:
        keys = {}
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            keys.update({entry["Key"]: entry["Size"] for entry in page.get("Contents", [])})
        return keys
    except S3_ERRORS:
        return None


def content_hash(client, bucket: str, key: str) -> str | None:
    """Die ersten 16 Zeichen des SHA-256 des Objekts; None bei Lesefehler."""
    try:
        body = client.get_object(Bucket=bucket, Key=key)["Body"]
        hasher = sha256()
        for chunk in iter(lambda: body.read(CHUNK_SIZE), b""):
            hasher.update(chunk)
        return hasher.hexdigest()[:16]
    except S3_ERRORS:
        return None


def expected_uploads(summary_path: Path) -> int:
    """Erfolgreiche Uploads laut Zusammenfassung (Format von k6 handleSummary)."""
    metrics = json.loads(summary_path.read_text(encoding="utf-8"))["metrics"]
    return int(metrics.get("uploads_ok", {}).get("values", {}).get("count", 0))


def policy_log(container_tool: str, container: str, prefix: str) -> dict[str, int] | None:
    """Schlüssel -> Anzahl Einträge im Policy-Log des DS; None, wenn die Abfrage scheitert."""
    query = ("SELECT key, count(*) FROM policy_decisions "
             f"WHERE source = 'pep_enforcement' AND key LIKE '{prefix}%' GROUP BY key")
    result = run_process([container_tool, "exec", container, "psql", "-U", "decision", "-d", "policy_logs",
                          "-At", "-F", ",", "-c", query], capture_output=True, text=True, timeout=120, check=False)
    if result.returncode != 0:
        print(f"Policy-Log nicht abfragbar: {result.stderr.strip()[:200]}")
        return None
    entries = {}
    for line in result.stdout.splitlines():
        key, count = line.rsplit(",", 1)
        entries[key] = int(count)
    return entries


def main() -> int:
    """Prüft einen Lauf und schreibt die Ergebnisse als CSV."""
    parser = ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--prefix", required=True, help="z. B. t6_ds1_small_r1_")
    parser.add_argument("--summary", type=Path, required=True, help="Zusammenfassung (*_summary.json)")
    parser.add_argument("--output", type=Path, required=True, help="CSV mit den Prüfergebnissen")
    parser.add_argument("--variant", required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--run", default="1")
    parser.add_argument("--bucket", default="raw-primary")
    parser.add_argument("--sample", type=int, default=20, help="Objekte je Zone für die Hash-Prüfung")
    parser.add_argument("--timeout", type=float, default=900, help="max. Wartezeit auf die Replikation")
    parser.add_argument("--idle-timeout", type=float, default=180,
                        help="Abbruch, wenn sich so lange nichts mehr ändert")
    parser.add_argument("--policy-log", action="store_true", help="Policy-Log prüfen (Varianten über den DS)")
    parser.add_argument("--container-tool", default="podman")
    parser.add_argument("--postgres-container", default="ceph-decision-postgresql")
    arguments = parser.parse_args()

    testbed = Testbed.load()
    expected = expected_uploads(arguments.summary)
    rows: list[dict] = []

    def add(metric: str, value, unit: str, ok: bool = True, note: str = "") -> None:
        rows.append({"test_id": "T6", "lauf": arguments.run, "datum": date.today().isoformat(),
                     "netzprofil": "lan", "dateigroesse_mb": SIZE_MB.get(arguments.phase, ""),
                     "parallelitaet": "", "messgroesse": metric, "wert": value, "einheit": unit,
                     "erfolg": "ja" if ok else "nein", "bemerkung": f"{arguments.variant} {note}".strip()})
        print(f"  {metric:28s} {value} {unit}  {note}")

    # 1./2. Replikation und Anzahl
    print(f"Prüfe {arguments.prefix}* (erwartet {expected}) in allen Zonen ...")
    started_at, last_change, previous = monotonic(), monotonic(), None
    while True:
        keys = {zone: list_keys(client, arguments.bucket, arguments.prefix) or {}
                for zone, client in testbed.s3.items()}
        counts = {zone: len(found) for zone, found in keys.items()}
        state = tuple(sorted(counts.items()))
        if state != previous:
            print(f"  {counts}")
            previous, last_change = state, monotonic()
        all_keys = set().union(*(set(found) for found in keys.values()))
        if all(len(found) == len(all_keys) for found in keys.values()) and len(all_keys) >= expected:
            break
        if monotonic() - started_at > arguments.timeout or monotonic() - last_change > arguments.idle_timeout:
            break
        sleep(5)
    add("nachlauf_replikation", round(monotonic() - started_at, 1), "s", note="bis alle Objekte in allen Zonen")
    add("objekte_erwartet", expected, "anzahl", note="erfolgreiche Uploads laut Lastgenerator")
    for zone, found in keys.items():
        missing = len(all_keys - set(found))
        add(f"objekte_{zone.lower()}", len(found), "anzahl", len(found) >= expected)
        add(f"objekte_fehlend_{zone.lower()}", missing, "anzahl", missing == 0, "in anderer Zone vorhanden")
    add("objekte_zusaetzlich", max(0, len(all_keys) - expected), "anzahl",
        note="mehr als bestätigt (z. B. Timeout beim Client, Upload trotzdem erfolgt)")
    wrong_size = [key for found in keys.values() for key, size in found.items()
                  if SIZE_MB.get(arguments.phase) and size != SIZE_MB[arguments.phase] * 1024 * 1024]
    add("groesse_falsch", len(wrong_size), "objekte", not wrong_size)

    # 3. Inhalt (Stichprobe)
    sample = Random(42).sample(sorted(all_keys), min(arguments.sample, len(all_keys)))
    checked, wrong, unreadable = 0, [], []
    for zone, client in testbed.s3.items():
        for key in sample:
            if key not in keys[zone]:
                continue
            digest = content_hash(client, arguments.bucket, key)
            checked += 1
            if digest is None:
                unreadable.append(f"{zone}:{key}")
            elif digest != key[len(arguments.prefix):].split("_")[0]:
                wrong.append(f"{zone}:{key}")
    add("hash_geprueft", checked, "objekte", note=f"Stichprobe {len(sample)} je Zone")
    add("hash_fehler", len(wrong), "objekte", not wrong, "; ".join(wrong)[:200])
    add("hash_lesefehler", len(unreadable), "objekte", not unreadable, "; ".join(unreadable)[:200])

    # 4. Policy-Log
    if arguments.policy_log:
        entries = policy_log(arguments.container_tool, arguments.postgres_container, arguments.prefix)
        if entries is None:
            add("policy_log_eintraege", "", "anzahl", False, "Abfrage fehlgeschlagen")
        else:
            stored = set().union(*(set(found) for found in keys.values()))
            duplicates = [key for key, count in entries.items() if count > 1]
            add("policy_log_eintraege", sum(entries.values()), "anzahl", note=f"{len(entries)} Schlüssel")
            add("policy_log_doppelt", len(duplicates), "schluessel", not duplicates, "; ".join(duplicates)[:200])
            add("policy_log_fehlend", len(stored - set(entries)), "objekte", not stored - set(entries),
                "Objekt gespeichert, aber kein Eintrag")
            add("policy_log_ohne_objekt", len(set(entries) - stored), "schluessel",
                note="Entscheidung protokolliert, Upload danach gescheitert")

    with open(arguments.output, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    failed = [row["messgroesse"] for row in rows if row["erfolg"] == "nein"]
    print(f"Prüfung: {'ok' if not failed else 'AUFFÄLLIG: ' + ', '.join(failed)} -> {arguments.output}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
