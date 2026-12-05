"""
evalkit – Mini-Framework für die Evaluation des Ceph-Multisite-Testbeds.

Module:
  config            Testbed aus testbed.toml + .env (Zonen, Endpunkte, VMIDs, Clients)
  decision_service  Client für den Decision Service (Upload, Lesen, Token)
  s3                direkter Zugriff auf die RGWs (head, Hash, Bucket anlegen)
  ceph              Sync-Status, Sync-Fehler, Cluster-Zustand, Preflight, Aufräumen
  proxmox           VMs stoppen/starten, Context Manager outage()
  load              Journal, Uploads, offene Last, Lesezugriffe
  convergence       Warten auf Abgleich der Zonen, Hash-Prüfung
  results           CSV/Journal/JSON, Statistik, Zusammenfassung
  cli               gemeinsamer Ablauf: main(test_id, run, ...)
"""

from .config import Testbed, Zone
from .log import log
from .results import Measurement, summarize

__all__ = ["Testbed", "Zone", "Measurement", "summarize", "log"]
