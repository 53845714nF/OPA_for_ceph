"""
Netzwerkeingriffe zwischen den Zonen (T2: Partition, T3/T4: netem-Profile).

  with testbed.network.partition("A", "B") as partition:
      ...                         # A und B erreichen sich nicht mehr, Clients erreichen beide
      partition.heal()            # optional: Zeitpunkt der Heilung selbst bestimmen

  with testbed.network.profile("wan_100ms") as profile:
      ...                         # Verkehr A <-> B verzögert (Profile aus testbed.toml)

Ein netem-Profil wirkt per tc auf BEIDEN Hosts nur auf den ausgehenden Verkehr zur Gegenzone
(prio-qdisc + u32-Filter auf die Ziel-IP, wie netem.sh aus T3). Beim Verlassen des Blocks wird
die root-qdisc wieder entfernt, auch nach einer Ausnahme.

Die Partition sperrt per iptables auf BEIDEN Hosts nur den Verkehr zur IP der jeweils anderen
Zone (INPUT und OUTPUT). Messrechner und Decision Service erreichen weiterhin beide Zonen.
Alle Regeln tragen den Kommentar PARTITION_COMMENT und werden beim Verlassen des Blocks
garantiert entfernt, auch nach einer Ausnahme.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from shlex import quote
from time import monotonic
from typing import TYPE_CHECKING
from re import compile as regex_compile
from urllib.parse import urlsplit

# Own Module
from .log import log
from .shell import run_shell

if TYPE_CHECKING:  # nur für Typangaben, vermeidet den Import-Zyklus mit config
    from .config import Zone

PARTITION_COMMENT = "evalkit-partition"
DEFAULT_SSH_COMMAND = "ssh -o BatchMode=yes -o ConnectTimeout=5 {ssh_target}"
NO_PROFILE = "lan"   # Profilname für "keine Störung"
ROUND_TRIP_REGEX = regex_compile(r"= [\d.]+/([\d.]+)/")   # avg aus "rtt min/avg/max/mdev = a/b/c/d ms"


@dataclass
class Partition:
    """Zustand einer Partition aus Network.partition(); Zeiten in time.monotonic()."""
    zones: tuple[str, str]
    started_at: float = 0.0              # Regeln auf beiden Hosts gesetzt
    healed_at: float | None = None       # Regeln auf beiden Hosts entfernt
    verified: bool = False               # Gegenzone vom Host aus tatsächlich nicht erreichbar
    _network: "Network | None" = field(default=None, repr=False)

    @property
    def healed(self) -> bool:
        """True, sobald die Regeln wieder entfernt sind."""
        return self.healed_at is not None

    def heal(self) -> None:
        """Partition aufheben (kontrolliert, innerhalb des with-Blocks)."""
        self._network.remove_rules(*self.zones)
        self.healed_at = monotonic()


@dataclass
class NetemProfile:
    """Zustand eines Netzprofils aus Network.profile(); Zeiten in time.monotonic()."""
    name: str
    arguments: str | None                # netem-Argumente, None = keine Störung
    applied_at: float = 0.0
    verified: bool = False               # netem-qdisc auf beiden Hosts nachgewiesen (bzw. keine bei lan)
    round_trip_ms: dict = field(default_factory=dict)   # Zone -> mittlere RTT zur Gegenzone (ping)


class Network:
    """Setzt und entfernt Firewall-Regeln und netem-Profile auf den Zonen-Hosts per SSH."""

    def __init__(self,
                 zones: dict[str, Zone],
                 ssh_command: str = DEFAULT_SSH_COMMAND,
                 netem_profiles: dict[str, str] | None = None):
        """
        ssh_command:    Vorlage mit {ssh_target}; der Befehl wird angehängt.
        netem_profiles: Profilname -> netem-Argumente (aus testbed.toml, [netem_profiles]).
        """
        self.zones = zones
        self.ssh_command = ssh_command
        self.netem_profiles = netem_profiles or {}

    def peer_of(self,
                zone: str) -> str:
        """Die Gegenzone (Testbed mit genau zwei Zonen)."""

        others = [other for other in self.zones if other != zone]
        if len(others) != 1:
            raise ValueError("Netzwerkeingriffe setzen genau zwei Zonen voraus")
        return others[0]

    def run_on(self,
               zone: str,
               command: str,
               timeout: float = 60) -> tuple[int, str]:
        """Führt command als root auf dem Host der Zone aus."""

        prefix = self.ssh_command.format(ssh_target=self.zones[zone].ssh_target)
        return run_shell(f"{prefix} {quote(command)}", timeout)

    def block_peer(self,
                   zone: str,
                   peer: str) -> None:
        """Sperrt auf dem Host von zone den Verkehr von und zu peer."""

        peer_ip = self.zones[peer].ip
        rule = f"-m comment --comment {PARTITION_COMMENT} -j DROP"
        return_code, output = self.run_on(
            zone, f"iptables -w -I INPUT -s {peer_ip} {rule} && iptables -w -I OUTPUT -d {peer_ip} {rule}")

        if return_code != 0:
            raise RuntimeError(f"Zone {zone}: Regeln gegen {peer} ließen sich nicht setzen: {output[-300:]}")

    def remove_rules(self,
                     *zones: str) -> None:
        """Entfernt alle evalkit-Regeln auf den Hosts der Zonen (idempotent)."""

        remove = (f"iptables -w -S | grep -- '--comment {PARTITION_COMMENT}' | sed 's/^-A /-D /' "
                  f"| while read -r rule; do iptables -w $rule; done; "
                  f"iptables -w -S | grep -c -- '--comment {PARTITION_COMMENT}' || true")

        for zone in zones:
            return_code, output = self.run_on(zone, remove)
            remaining = output.strip().splitlines()[-1] if output.strip() else "?"
            if return_code != 0 or remaining != "0":
                log(f"!!! Zone {zone}: Partitionsregeln evtl. nicht vollständig entfernt ({output[-200:]})")

    def can_reach(self,
                  zone: str,
                  peer: str,
                  timeout: float = 3) -> bool:
        """True, wenn der Host von zone den RGW-Port von peer per TCP erreicht."""

        endpoint = urlsplit(self.zones[peer].rgw)
        port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
        return_code, _ = self.run_on(
            zone, f"timeout {timeout:.0f} bash -c '</dev/tcp/{endpoint.hostname}/{port}' && echo reachable",
            timeout + 30)
        return return_code == 0

    @contextmanager
    def partition(self,
                  first: str,
                  second: str):
        """Trennt first und second voneinander; heilt garantiert beim Verlassen des Blocks."""

        partition = Partition((first, second), _network=self)
        reachable_before = self.can_reach(first, second) and self.can_reach(second, first)
        try:
            self.block_peer(first, second)
            self.block_peer(second, first)
            partition.started_at = monotonic()
            # wirksam nur, wenn die Zonen sich vorher erreicht haben und jetzt nicht mehr
            partition.verified = (reachable_before and not self.can_reach(first, second)
                                  and not self.can_reach(second, first))
            yield partition
        finally:
            if not partition.healed:
                log(f"Partition {first}|{second} wird aufgehoben ...")
                partition.heal()

    # ---- netem ---------------------------------------------------------- #

    def clear_netem(self,
                    *zones: str) -> None:
        """Entfernt die root-qdisc (und damit jedes netem-Profil) auf den Hosts der Zonen."""

        for zone in zones:
            interface = self.zones[zone].interface
            self.run_on(zone, f"tc qdisc del dev {interface} root 2>/dev/null || true")

    def apply_netem(self,
                    zone: str,
                    peer: str,
                    arguments: str) -> None:
        """Setzt netem auf dem Host von zone für den ausgehenden Verkehr zu peer."""

        interface, peer_ip = self.zones[zone].interface, self.zones[peer].ip
        commands = " && ".join([
            f"tc qdisc del dev {interface} root 2>/dev/null; true",
            # prio-qdisc mit 4 Bändern; die priomap schickt allen normalen Verkehr in Band 1:1,
            # nur Pakete an peer_ip landen per Filter in Band 1:4 mit netem
            f"tc qdisc add dev {interface} root handle 1: prio bands 4 priomap {' '.join(['0'] * 16)}",
            f"tc qdisc add dev {interface} parent 1:4 handle 40: netem {arguments} limit 100000",
            f"tc filter add dev {interface} parent 1:0 protocol ip prio 1 u32 match ip dst {peer_ip}/32 flowid 1:4",
        ])
        return_code, output = self.run_on(zone, commands)
        if return_code != 0:
            raise RuntimeError(f"Zone {zone}: netem ließ sich nicht setzen: {output[-300:]}")

    def has_netem(self,
                  zone: str) -> bool:
        """True, wenn auf dem Interface der Zone eine netem-qdisc aktiv ist."""

        return_code, output = self.run_on(zone, f"tc qdisc show dev {self.zones[zone].interface}")
        return return_code == 0 and "netem" in output

    def round_trip(self,
                   zone: str,
                   peer: str,
                   count: int = 5) -> float | None:
        """Mittlere RTT in ms vom Host von zone zu peer (ping); None, wenn nicht messbar."""

        return_code, output = self.run_on(zone, f"ping -c {count} -q {self.zones[peer].ip}", 30 + count * 3)
        match = ROUND_TRIP_REGEX.search(output)
        return float(match.group(1)) if return_code == 0 and match else None

    @contextmanager
    def profile(self,
                name: str):
        """Setzt das Netzprofil name auf allen Zonen (je zur Gegenzone); entfernt es garantiert wieder."""

        if name != NO_PROFILE and name not in self.netem_profiles:
            known = ", ".join([NO_PROFILE, *self.netem_profiles])
            raise ValueError(f"Unbekanntes Netzprofil {name!r} (bekannt: {known})")
        profile = NetemProfile(name, self.netem_profiles.get(name))
        zones = list(self.zones)
        try:
            self.clear_netem(*zones)
            if profile.arguments:
                for zone in zones:
                    self.apply_netem(zone, self.peer_of(zone), profile.arguments)
            profile.applied_at = monotonic()
            active = [self.has_netem(zone) for zone in zones]
            profile.verified = all(active) if profile.arguments else not any(active)
            for zone in zones:
                profile.round_trip_ms[zone] = self.round_trip(zone, self.peer_of(zone))
            log(f"Netzprofil {name!r} gesetzt ({profile.arguments or 'keine Störung'}), "
                f"RTT {profile.round_trip_ms} ms, nachgewiesen: {profile.verified}")
            yield profile
        finally:
            if profile.arguments:
                log(f"Netzprofil {name!r} wird entfernt ...")
            self.clear_netem(*zones)
