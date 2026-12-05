"""
Ceph-RGW-Multisite: Sync-Status, Sync-Fehler, Cluster-Zustand, Preflight, Aufräumen.

Jede Zone wird über ein Befehlspräfix angesprochen, z. B.
  Ceph("A", "ssh -o BatchMode=yes root@ceph1 cephadm shell --")
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from json import loads as json_loads
from operator import methodcaller
from os import environ
from pathlib import Path
from re import compile as regex_compile
from time import sleep

# Own Module
from .log import log
from .shell import run_shell, run_shell_separate, wait_until

BEHIND_REGEX = regex_compile(r"behind on (\d+) shards")
FULL_CHECKS = ("OSD_NEARFULL", "OSD_BACKFILLFULL", "OSD_FULL", "POOL_NEARFULL", "POOL_FULL")
CLEANUP_SCRIPT = Path(__file__).resolve().parent / "scripts" / "cleanup_ceph.sh"
# Fehler beim Abfragen und Auswerten eines Ceph-Befehls (Befehl scheitert, kein/kaputtes JSON)
QUERY_ERRORS = (RuntimeError, ValueError, KeyError, AttributeError)


def parse_json_output(output: str):
    """JSON aus einer Ausgabe lesen, vor der evtl. noch Textzeilen stehen (cephadm)."""
    starts = [index for index in (output.find("{"), output.find("[")) if index >= 0]
    if not starts:
        raise ValueError(f"keine JSON-Ausgabe: {output.strip()[:200]!r}")
    return json_loads(output[min(starts):])


class Ceph:
    """Eine Ceph-Zone, angesprochen über ein Befehlspräfix (SSH + cephadm shell)."""

    def __init__(self, zone: str, command_prefix: str):
        self.zone, self.command_prefix = zone, command_prefix

    def _run(self, subcommand: str, timeout: float = 300) -> str:
        """Führt subcommand in der Zone aus und gibt stdout zurück; wirft bei Fehler."""
        return_code, stdout, stderr = run_shell_separate(f"{self.command_prefix} {subcommand}", timeout)
        if return_code != 0:
            raise RuntimeError(f"Zone {self.zone}: '{subcommand}' fehlgeschlagen: {stderr.strip()[-300:]}")
        return stdout

    def command(self, subcommand: str, timeout: float = 300) -> str:
        """Beliebiger ceph/radosgw-admin/rados-Befehl in der Zone; stdout, wirft bei Fehler."""
        return self._run(subcommand, timeout)

    def command_json(self, subcommand: str, timeout: float = 300):
        """Wie command(), aber die Ausgabe als JSON (Befehl muss JSON liefern, z. B. -f json)."""
        return parse_json_output(self._run(subcommand, timeout))

    # ---- Sync ------------------------------------------------------------ #

    def sync_status(self) -> tuple[bool, int, str]:
        """(caught_up, behind_shards, rohausgabe); behind_shards = -1 bei Timeout."""
        return_code, output, _ = run_shell_separate(f"{self.command_prefix} radosgw-admin sync status", 120)
        if return_code == -1:
            return False, -1, "timeout"
        behind_shards = sum(int(count) for count in BEHIND_REGEX.findall(output))
        caught_up = (behind_shards == 0 and "behind" not in output and "caught up" in output
                     and "recovering" not in output and "failed" not in output.lower())
        return caught_up, behind_shards, output

    def sync_errors(self) -> list[dict] | None:
        """Einträge aus 'radosgw-admin sync error list' (kumulativ!); None bei Fehler."""
        try:
            shards = parse_json_output(self._run("radosgw-admin sync error list"))
            return [entry for shard in shards for entry in shard.get("entries", [])]
        except QUERY_ERRORS:
            return None

    # ---- Zustand --------------------------------------------------------- #

    def state(self) -> dict:
        """Füllstand, GC-Warteschlange und Health der Zone."""
        statistics = parse_json_output(self._run("ceph df -f json"))["stats"]
        garbage_collection = parse_json_output(self._run("radosgw-admin gc list --include-all"))
        health = parse_json_output(self._run("ceph health -f json"))
        return {
            "time": datetime.now().isoformat(timespec="seconds"),
            "raw_used_percent": round(statistics["total_used_raw_ratio"] * 100, 2),
            "raw_used_gib": round(statistics["total_used_raw_bytes"] / 2**30, 2),
            "raw_total_gib": round(statistics["total_bytes"] / 2**30, 2),
            "gc_entries": len(garbage_collection),
            "gc_objects": sum(len(entry.get("objs", [])) for entry in garbage_collection),
            "health": health.get("status"),
            "health_checks": sorted(health.get("checks", {})),
        }

    def gc_process(self) -> None:
        """Arbeitet die GC-Warteschlange sofort ab, statt rgw_gc_obj_min_wait abzuwarten."""
        self._run("radosgw-admin gc process --include-all", timeout=3600)


# --------------------------------------------------------------------------- #
# Über alle Zonen
# --------------------------------------------------------------------------- #

def sync_ok_all(ceph_zones: dict[str, Ceph]) -> tuple[bool, dict[str, tuple[bool, int, str]]]:
    """Fragt den Sync-Status aller Zonen parallel ab."""
    with ThreadPoolExecutor(len(ceph_zones)) as executor:
        results = dict(zip(ceph_zones, executor.map(methodcaller("sync_status"), ceph_zones.values())))
    return all(result[0] for result in results.values()), results


def wait_for_sync(ceph_zones: dict[str, Ceph], timeout: float, interval: float = 5) -> bool:
    """Wartet, bis alle Zonen 'caught up' melden. False bei Timeout."""
    return wait_until(lambda: sync_ok_all(ceph_zones)[0], timeout, interval) is not None


def snapshot(ceph_zones: dict[str, Ceph], phase: str) -> list[dict]:
    """Zustand aller Zonen; eine fehlgeschlagene Abfrage wird vermerkt statt geworfen."""
    states = []
    for zone, ceph in ceph_zones.items():
        try:
            state = {"zone": zone, "phase": phase, **ceph.state()}
            log(f"Zone {zone} ({phase}): {state['raw_used_percent']:.1f} % belegt "
                f"({state['raw_used_gib']:.1f}/{state['raw_total_gib']:.1f} GiB), "
                f"GC-Einträge {state['gc_entries']}, {state['health']}")
        except QUERY_ERRORS as error:  # Abfrage darf die Messung nicht verhindern
            state = {"zone": zone, "phase": phase, "time": datetime.now().isoformat(timespec="seconds"),
                     "error": f"{type(error).__name__}: {error}"}
            log(f"Zone {zone} ({phase}): Abfrage fehlgeschlagen: {state['error']}")
        states.append(state)
    return states


def problems(state: dict, max_raw_used_percent: float, max_gc_entries: int) -> list[str]:
    """Gründe, warum eine Zone nicht im Ausgangszustand ist (leer = alles in Ordnung)."""
    if "error" in state:
        return [state["error"]]
    found = []
    if state["raw_used_percent"] > max_raw_used_percent:
        found.append(f"Rohbelegung {state['raw_used_percent']:.1f} % > {max_raw_used_percent:.0f} %")
    if state["gc_entries"] > max_gc_entries:
        found.append(f"{state['gc_entries']} GC-Einträge ({state['gc_objects']} Objekte) noch nicht "
                     f"freigegeben > {max_gc_entries}")
    full = [check for check in state["health_checks"] if check in FULL_CHECKS]
    if full:
        found.append("Health: " + ", ".join(full))
    return found


def preflight(ceph_zones: dict[str, Ceph], max_raw_used_percent: float = 50, max_gc_entries: int = 0,
              gc_first: bool = True) -> tuple[bool, list[dict]]:
    """Prüft, ob alle Zonen leer genug sind (optional GC vorher abarbeiten)."""
    states = snapshot(ceph_zones, "before")
    if gc_first:
        with_garbage = [state for state in states if state.get("gc_entries", 0) > 0]
        for state in with_garbage:
            log(f"Zone {state['zone']}: arbeite GC-Warteschlange ab (gc process --include-all) ...")
            try:
                ceph_zones[state["zone"]].gc_process()
            except RuntimeError as error:
                log(f"  FEHLER: {error}")
        if with_garbage:
            log("Warte 30 s, bis BlueStore den Platz freigibt ...")
            sleep(30)
            states = snapshot(ceph_zones, "before")

    ok = True
    for state in states:
        state["problems"] = problems(state, max_raw_used_percent, max_gc_entries)
        for problem in state["problems"]:
            log(f"  Zone {state['zone']}: {problem}")
            ok = False
    return ok, states


def cleanup(testbed, prefix: str, really: bool = True, timeout: float = 7200) -> tuple[int, str]:
    """Löscht alle Objekte mit Präfix in beiden Zonen (cleanup_ceph.sh), inkl. Multipart + GC."""
    zone_a, zone_b = testbed.zones["A"], testbed.zones["B"]
    environment = {**environ, "PREFIX": prefix, "S3_REGION": testbed.s3_region,
                   "CEPH_HOST_A": zone_a.ssh_target, "RGW_ENDPOINT_A": zone_a.rgw,
                   "CEPH_HOST_B": zone_b.ssh_target, "RGW_ENDPOINT_B": zone_b.rgw}
    return run_shell(f"{CLEANUP_SCRIPT}{' --yes' if really else ''}", timeout, environment=environment)
