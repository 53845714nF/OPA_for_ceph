"""Shell-Befehle ausführen und auf Bedingungen warten."""

from __future__ import annotations

from subprocess import TimeoutExpired, run
from time import monotonic, sleep
from typing import Callable


def run_shell(command: str, timeout: float = 600, environment: dict | None = None) -> tuple[int, str]:
    """Führt command in der Shell aus. Rückgabe: (return_code, stdout+stderr); -1 bei Timeout."""
    try:
        result = run(command, shell=True, capture_output=True, text=True, timeout=timeout,
                     env=environment, check=False)  # Rückgabecode wertet der Aufrufer aus
        return result.returncode, (result.stdout + result.stderr).strip()
    except TimeoutExpired:
        return -1, f"Timeout nach {timeout:.0f} s"


def run_shell_separate(command: str, timeout: float = 600) -> tuple[int, str, str]:
    """Wie run_shell(), aber stdout und stderr getrennt (z. B. um JSON aus stdout zu lesen)."""
    try:
        result = run(command, shell=True, capture_output=True, text=True, timeout=timeout,
                     check=False)  # Rückgabecode wertet der Aufrufer aus
        return result.returncode, result.stdout, result.stderr
    except TimeoutExpired:
        return -1, "", f"Timeout nach {timeout:.0f} s"


def wait_until(condition: Callable[[], bool], timeout: float, interval: float) -> float | None:
    """Wartet, bis condition() wahr ist. Rückgabe: monotoner Zeitpunkt oder None (Timeout)."""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if condition():
            return monotonic()
        sleep(interval)
    return None
