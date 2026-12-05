"""
Steuerung der Ceph-VMs über Proxmox (`qm` per SSH auf dem Proxmox-Host).

  proxmox = Proxmox("ssh -o BatchMode=yes root@pve2", {"A": 10008, "B": 10009})
  proxmox.is_running("A")
  return_code, output, fallback = proxmox.power_off("B", "soft")   # soft: qm shutdown, notfalls qm stop
  return_code, output = proxmox.start("B")

Alle Methoden geben den Rückgabecode und die (gekürzte) Ausgabe von `qm` zurück,
statt Ausnahmen zu werfen. Die Bewertung übernimmt der Aufrufer.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic

# Own Module
from .log import log
from .shell import run_shell

MODES = ("hard", "soft")


@dataclass
class Outage:
    """Zustand eines Ausfalls aus Proxmox.outage(); Zeiten in time.monotonic()."""
    zone: str
    mode: str
    started_at: float = 0.0              # Befehl zum Abschalten abgeschickt
    off_at: float = 0.0                  # Befehl zurückgekehrt
    restarted_at: float | None = None    # qm start erfolgreich abgeschickt
    fallback: bool = False               # soft gescheitert, hart gestoppt
    output: str = ""
    _proxmox: "Proxmox | None" = field(default=None, repr=False)

    @property
    def restarted(self) -> bool:
        """True, sobald die VM wieder gestartet wurde."""
        return self.restarted_at is not None

    def restart(self, timeout: float = 300) -> None:
        """VM wieder starten (kontrolliert, innerhalb des with-Blocks)."""
        requested_at = monotonic()
        return_code, output = self._proxmox.start(self.zone, timeout)
        if return_code != 0:
            raise RuntimeError(f"qm start für Zone {self.zone} fehlgeschlagen: {output[-300:]}")
        self.restarted_at = requested_at


class Proxmox:
    """Steuert die VMs der Zonen mit `qm` auf dem Proxmox-Host."""

    def __init__(self, ssh_command: str = "ssh -o BatchMode=yes root@pve2",
                 vmids: dict[str, int] | None = None):
        """
        ssh_command: Befehlspräfix, mit dem `qm` auf dem Proxmox-Host ausgeführt wird
                     ('' = lokal, falls das Skript direkt auf dem Host läuft).
        vmids:       Zuordnung Zone -> VMID.
        """
        self.ssh_command = ssh_command
        self.vmids = vmids or {"A": 10008, "B": 10009}

    # ---- intern ----------------------------------------------------------- #

    def qm(self, subcommand: str, zone: str, options: str = "", timeout: float = 600) -> tuple[int, str]:
        """Führt `qm <subcommand> <vmid> [options]` für die VM der Zone aus."""
        if zone not in self.vmids:
            raise ValueError(f"Unbekannte Zone {zone!r} (bekannt: {', '.join(self.vmids)})")
        command = f"{self.ssh_command} qm {subcommand} {self.vmids[zone]} {options}".strip()
        return run_shell(command, timeout)

    # ---- Abfragen --------------------------------------------------------- #

    def status(self, zone: str) -> str:
        """'running', 'stopped' o. Ä.; 'unbekannt (...)' wenn die Abfrage scheitert."""
        return_code, output = self.qm("status", zone, timeout=60)
        if return_code == 0 and output.startswith("status:"):
            return output.split(":", 1)[1].strip()
        return f"unbekannt ({output[-120:]})"

    def is_running(self, zone: str) -> bool:
        """True, wenn qm status 'running' meldet."""
        return self.status(zone) == "running"

    # ---- Aktionen --------------------------------------------------------- #

    def start(self, zone: str, timeout: float = 300) -> tuple[int, str]:
        """Startet die VM der Zone (qm start)."""
        return self.qm("start", zone, timeout=timeout)

    def stop(self, zone: str, timeout: float = 120) -> tuple[int, str]:
        """hard: entspricht Stecker ziehen (kein Herunterfahren des Gastsystems)."""
        return self.qm("stop", zone, timeout=timeout)

    def shutdown(self, zone: str, timeout: float = 300) -> tuple[int, str]:
        """soft: ACPI-Shutdown, wartet höchstens `timeout` s auf das Gastsystem."""
        return self.qm("shutdown", zone, options=f"--timeout {timeout:.0f}", timeout=timeout + 60)

    def power_off(self, zone: str, mode: str, timeout: float = 300) -> tuple[int, str, bool]:
        """
        Schaltet die VM der Zone ab. mode = 'hard' (qm stop) oder 'soft' (qm shutdown).
        Scheitert das weiche Herunterfahren, wird hart gestoppt.
        Rückgabe: (return_code, output, fallback_used)
        """
        if mode not in MODES:
            raise ValueError(f"mode muss {' oder '.join(MODES)} sein, nicht {mode!r}")
        if mode == "hard":
            return_code, output = self.stop(zone)
            return return_code, output, False
        return_code, output = self.shutdown(zone, timeout)
        if return_code == 0:
            return return_code, output, False
        stop_return_code, stop_output = self.stop(zone)
        return stop_return_code, f"shutdown: {output[-200:]} | stop: {stop_output[-200:]}", True

    @contextmanager
    def outage(self, zone: str, mode: str, timeout: float = 300):
        """
        Schaltet die VM der Zone ab und startet sie beim Verlassen des Blocks garantiert wieder,
        auch nach einer Ausnahme. Mit outage.restart() startet man sie kontrolliert vorher.

          with proxmox.outage("B", "hard") as outage:
              ...                    # Zone B ist aus
              outage.restart()       # optional: Zeitpunkt des Neustarts selbst bestimmen
        """
        outage = Outage(zone, mode, _proxmox=self)
        outage.started_at = monotonic()
        return_code, output, outage.fallback = self.power_off(zone, mode, timeout)
        outage.off_at, outage.output = monotonic(), output
        if return_code != 0:
            self.start(zone)  # Zustand unklar: sicherheitshalber (wieder) starten
            raise RuntimeError(f"VM der Zone {zone} ließ sich nicht abschalten: {output[-300:]}")
        try:
            yield outage
        finally:
            if not outage.restarted:
                log(f"!!! Ausfallblock verlassen, ohne Zone {zone} zu starten – starte VM jetzt")
                return_code, output = self.start(zone)
                log(f"    qm start: return_code={return_code} {output[-200:]}")
