"""
Testbed-Konfiguration aus testbed.toml (Topologie) und Umgebung/.env (Geheimnisse).

  testbed = Testbed.load()                # evaluation/testbed.toml + evaluation/.env
  testbed.zones["A"].rgw                  # http://192.168.178.166:80
  testbed.decision_service, testbed.s3["B"], testbed.proxmox, testbed.ceph["A"]
                                          # Clients, werden erst bei Bedarf angelegt
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from os import environ
from pathlib import Path
from tomllib import load as toml_load

# Own Module
from .ceph import Ceph
from .decision_service import DecisionService
from .network import Network
from .proxmox import Proxmox
from .s3 import s3_client

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TESTBED = ROOT / "testbed.toml"
DEFAULT_ENVIRONMENT_FILE = ROOT / ".env"
# Attribut -> Umgebungsvariable (die Namen der Variablen teilt T3)
SECRETS = {"decision_service_user": "DS_USER", "decision_service_password": "DS_PASSWORD",
           "s3_access_key": "S3_ACCESS_KEY", "s3_secret_key": "S3_SECRET_KEY"}


def load_environment_file(path: Path) -> None:
    """Einfache .env (KEY=VALUE je Zeile); bereits gesetzte Umgebungsvariablen gewinnen."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        environ.setdefault(name.strip(), value.strip().strip("'\""))


@dataclass(frozen=True)
class Zone:
    """Eine Zone des Testbeds, wie in testbed.toml beschrieben (ein Feld je Eintrag)."""
    key: str             # "A" / "B" (Bezeichnung in den Tests)
    name: str            # "zone-a" (Name in Ceph und im Decision Service)
    host: str
    ip: str
    rgw: str
    vmid: int
    interface: str
    master: bool
    ssh_target: str      # root@ceph1
    ceph_command: str    # Präfix für ceph/radosgw-admin


class Testbed:
    """Topologie, Zugangsdaten und (bei Bedarf angelegte) Clients des Testbeds."""

    def __init__(self, data: dict, source: Path):
        self.source = source
        ceph = data.get("ceph", {})
        ssh_user = ceph.get("ssh_user", "root")
        command_template = ceph.get("command", "ssh -o BatchMode=yes {ssh_target} cephadm shell --")
        self.zones: dict[str, Zone] = {}
        for key, zone in data["zones"].items():
            ssh_target = f"{ssh_user}@{zone['host']}"
            self.zones[key] = Zone(key=key, name=zone["name"], host=zone["host"], ip=zone["ip"],
                                   rgw=zone["rgw"], vmid=int(zone["vmid"]),
                                   interface=zone.get("interface", "ens18"),
                                   master=bool(zone.get("master", False)), ssh_target=ssh_target,
                                   ceph_command=command_template.format(ssh_target=ssh_target))
        decision_service = data["decision_service"]
        self.decision_service_url: str = decision_service["url"]
        self.primary_zone: Zone = self.zones[decision_service.get("primary_zone", "A")]
        self.proxmox_ssh: str = data["proxmox"]["ssh"]
        self.s3_region: str = data.get("s3", {}).get("region", "default")
        self.netem_profiles: dict[str, str] = dict(data.get("netem_profiles", {}))
        self.decision_service_user: str | None = environ.get(SECRETS["decision_service_user"])
        self.decision_service_password: str | None = environ.get(SECRETS["decision_service_password"])
        self.s3_access_key: str | None = environ.get(SECRETS["s3_access_key"])
        self.s3_secret_key: str | None = environ.get(SECRETS["s3_secret_key"])

    @classmethod
    def load(cls, path: str | Path | None = None) -> Testbed:
        """Liest testbed.toml (Standard: evaluation/testbed.toml) und evaluation/.env."""
        load_environment_file(DEFAULT_ENVIRONMENT_FILE)
        testbed_path = Path(path) if path else DEFAULT_TESTBED
        with open(testbed_path, "rb") as file:
            return cls(toml_load(file), testbed_path)

    # ---- Hilfen ---------------------------------------------------------- #

    def missing_secrets(self) -> list[str]:
        """Namen der Umgebungsvariablen, die noch fehlen."""
        return [variable for attribute, variable in SECRETS.items() if not getattr(self, attribute)]

    @property
    def master(self) -> Zone:
        """Die Master-Zone des Multisite-Verbunds."""
        return next(zone for zone in self.zones.values() if zone.master)

    def other(self, key: str) -> str:
        """Die jeweils andere Zone (Testbed mit genau zwei Zonen)."""
        others = [other_key for other_key in self.zones if other_key != key]
        if len(others) != 1:
            raise ValueError("other() setzt genau zwei Zonen voraus")
        return others[0]

    def zone_by_name(self, name: str) -> Zone | None:
        """Zone zu einem Ceph-Namen wie 'zone-a' (z. B. aus uploaded_zone des DS)."""
        return next((zone for zone in self.zones.values() if zone.name == name), None)

    def describe(self) -> dict:
        """Für die Ergebnis-JSON (ohne Geheimnisse)."""
        return {"source": str(self.source), "decision_service_url": self.decision_service_url,
                "primary_zone": self.primary_zone.key, "proxmox_ssh": self.proxmox_ssh,
                "zones": {key: {**zone.__dict__} for key, zone in self.zones.items()}}

    # ---- Clients (erst bei Bedarf) --------------------------------------- #

    @cached_property
    def decision_service(self) -> DecisionService:
        """Angemeldeter Decision-Service-Client (meldet sich beim ersten Zugriff an)."""
        return DecisionService(self.decision_service_url, self.decision_service_user,
                               self.decision_service_password)

    @cached_property
    def s3(self) -> dict:
        """S3-Client je Zone (direkt am RGW)."""
        return {key: s3_client(zone.rgw, self.s3_access_key, self.s3_secret_key, self.s3_region)
                for key, zone in self.zones.items()}

    @cached_property
    def proxmox(self) -> Proxmox:
        """Steuerung der Zonen-VMs."""
        return Proxmox(self.proxmox_ssh, {key: zone.vmid for key, zone in self.zones.items()})

    @cached_property
    def network(self) -> Network:
        """Netzwerkeingriffe zwischen den Zonen (Partition per iptables)."""
        return Network(self.zones, netem_profiles=self.netem_profiles)

    @cached_property
    def ceph(self) -> dict:
        """Ceph-Zugriff je Zone (sync status, ceph df, …)."""
        return {key: Ceph(key, zone.ceph_command) for key, zone in self.zones.items()}
