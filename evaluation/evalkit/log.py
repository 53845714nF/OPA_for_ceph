"""Einheitliche Konsolenausgabe mit Uhrzeit."""

from __future__ import annotations

from datetime import datetime


def log(message: str) -> None:
    """Gibt message mit vorangestellter Uhrzeit aus und leert den Puffer sofort."""
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)
