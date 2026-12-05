"""
Ergebnisse im Format aus evaluation.md, Abschnitt 4 (eine Zeile je Lauf und Messgröße),
plus Journal-CSV und JSON mit Zeitachse/Cluster-Zustand. Statistik und Zusammenfassung.

Die Spaltennamen der Ergebnis-CSV (CSV_HEADER) sind das Datenformat aus evaluation.md.
"""

from __future__ import annotations

from csv import DictReader, DictWriter
from datetime import date, datetime
from json import dumps
from pathlib import Path
from statistics import median

# Own Module
from .load import JOURNAL_FIELDS

CSV_HEADER = [
    "test_id", "lauf", "datum", "netzprofil", "dateigroesse_mb", "parallelitaet",
    "messgroesse", "wert", "einheit", "erfolg", "bemerkung",
]


# --------------------------------------------------------------------------- #
# Statistik
# --------------------------------------------------------------------------- #

def percentile(values: list[float], rank: float) -> float:
    """Perzentil mit linearer Interpolation; rank in Prozent."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * rank / 100
    lower_index = int(position)
    upper_index = min(lower_index + 1, len(ordered) - 1)
    return ordered[lower_index] + (ordered[upper_index] - ordered[lower_index]) * (position - lower_index)


def percent(numerator: int, denominator: int) -> float | str:
    """Anteil in Prozent (2 Nachkommastellen); leer, wenn der Nenner 0 ist."""
    return round(100.0 * numerator / denominator, 2) if denominator else ""


def median_or_blank(values: list[float]) -> float | str:
    """Median (3 Nachkommastellen); leer ohne Werte."""
    return round(median(values), 3) if values else ""


def p95_or_blank(values: list[float]) -> float | str:
    """95. Perzentil (3 Nachkommastellen); leer ohne Werte."""
    return round(percentile(values, 95), 3) if values else ""


# --------------------------------------------------------------------------- #
# Messzeilen eines Laufs
# --------------------------------------------------------------------------- #

class Measurement:
    """
    Sammelt die Zeilen eines Laufs. defaults gelten für jede Zeile und lassen sich je Zeile
    überschreiben: size_mb, parallelism, test_id und run (Spalte lauf), z. B.
    defaults["size_mb"] = 100 oder add(..., size_mb=10, run=3).
    """

    def __init__(self, test_id: str, run: int, network_profile: str, **defaults):
        self.test_id, self.run, self.network_profile = test_id, run, network_profile
        self.defaults = {"size_mb": "", "parallelism": 1, **defaults}
        self.rows: list[dict] = []

    def add(self,
            metric: str,
            value,
            unit: str,
            note: str = "",
            *,
            ok: bool | None = None,
            **overrides) -> None:
        """
        Eine Zeile. erfolg = ok, falls angegeben; sonst "nein" bei leerem Wert (None/""),
        z. B. um die Dauer eines fehlgeschlagenen Uploads mit erfolg = nein einzutragen.
        """

        fields = {"test_id": self.test_id, "run": self.run, **self.defaults, **overrides}
        blank = value is None or value == ""
        succeeded = not blank if ok is None else ok
        self.rows.append({
            "test_id": fields["test_id"], "lauf": fields["run"], "datum": date.today().isoformat(),
            "netzprofil": self.network_profile, "dateigroesse_mb": fields["size_mb"],
            "parallelitaet": fields["parallelism"], "messgroesse": metric,
            "wert": "" if blank else value, "einheit": unit,
            "erfolg": "ja" if succeeded else "nein", "bemerkung": note,
        })

    def error(self, error: Exception) -> None:
        """Zeile 'fehler' für einen abgebrochenen Lauf."""
        self.add("fehler", "", "", f"{type(error).__name__}: {error}"[:300])


# --------------------------------------------------------------------------- #
# Dateien eines Durchlaufs
# --------------------------------------------------------------------------- #

class ResultFiles:
    """
    <output_directory>/<test_id>_<label>_<zeitstempel>.csv          Messgrößen
                                                     _journal.csv  alle Anfragen
                                                     .json         Metadaten, Zeitachse, Cluster-Zustand
    Bestehende Dateien werden nie überschrieben.
    """

    def __init__(self, output_directory: Path, test_id: str, label: str = ""):
        self.timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        output_directory.mkdir(parents=True, exist_ok=True)
        name = "_".join(part for part in (test_id, label, self.timestamp) if part)
        self.csv_path = output_directory / f"{name}.csv"
        self.journal_path = output_directory / f"{name}_journal.csv"
        self.json_path = output_directory / f"{name}.json"
        self.metadata: dict = {}
        self._csv_file = None
        self._journal_file = None
        self.writer: DictWriter | None = None
        self.journal_writer: DictWriter | None = None

    def __enter__(self) -> "ResultFiles":
        # pylint: disable-next=consider-using-with  # bleiben bis __exit__ offen
        self._csv_file = open(self.csv_path, "x", newline="", encoding="utf-8")
        # pylint: disable-next=consider-using-with
        self._journal_file = open(self.journal_path, "x", newline="", encoding="utf-8")
        self.writer = DictWriter(self._csv_file, fieldnames=CSV_HEADER)
        self.writer.writeheader()
        self.journal_writer = DictWriter(self._journal_file, fieldnames=JOURNAL_FIELDS)
        self.journal_writer.writeheader()
        return self

    def __exit__(self, *exception_info) -> None:
        self._csv_file.close()
        self._journal_file.close()
        self.write_metadata()

    @property
    def journal_file(self):
        """Offene Journal-Datei (für Journal.add → flush)."""
        return self._journal_file

    def write_rows(self, rows: list[dict]) -> None:
        """Schreibt die Messzeilen eines Laufs und leert den Puffer."""
        for row in rows:
            self.writer.writerow(row)
        self._csv_file.flush()

    def write_metadata(self) -> None:
        """Schreibt die JSON neu (nach jedem Lauf, damit ein Abbruch nichts verliert)."""
        self.json_path.write_text(dumps(self.metadata, indent=2, ensure_ascii=False, default=str),
                                  encoding="utf-8")


# --------------------------------------------------------------------------- #
# Zusammenfassung über Läufe/Dateien
# --------------------------------------------------------------------------- #

def summarize(paths: list[str | Path]) -> None:
    """Median, p95 (ab n = 20), Min, Max je (test_id, dateigroesse_mb, messgroesse)."""
    groups: dict[tuple, list[float]] = {}
    for path in paths:
        with open(path, newline="", encoding="utf-8") as file:
            for row in DictReader(file):
                try:
                    value = float(row["wert"])
                except ValueError:
                    continue
                groups.setdefault((row["test_id"], row["dateigroesse_mb"], row["messgroesse"]), []).append(value)
    print(f"{'Szenario':<14}{'MB':>7}  {'Messgröße':<32}{'n':>4}{'Median':>10}{'p95':>10}"
          f"{'Min':>10}{'Max':>10}")
    for group in sorted(groups, key=lambda group: (group[0], float(group[1] or 0), group[2])):
        values = groups[group]
        p95 = f"{percentile(values, 95):>10.2f}" if len(values) >= 20 else f"{'-':>10}"
        print(f"{group[0]:<14}{group[1]:>7}  {group[2]:<32}{len(values):>4}{median(values):>10.2f}{p95}"
              f"{min(values):>10.2f}{max(values):>10.2f}")
    print("\nHinweis: p95 erst ab 20 Werten, darunter ist er praktisch das Maximum.")
