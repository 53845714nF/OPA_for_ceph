#!/usr/bin/env python3
"""
T4 – grafische Auswertung der intermittierenden Verbindung

Liest die Ergebnisdateien von t4_intermittent.py und erzeugt in --output-directory:

  t4_rueckstand.pdf/.png    je Szenario: Rückstand in Zone B (bestätigt, aber noch nicht
                            repliziert) über der Zeit, Trennungen hinterlegt
  t4_sync_anlauf.pdf/.png   Zeit vom Beginn einer verbundenen Phase bis zum ersten
                            nachgeholten Objekt, je Szenario
  t4_tabelle.tex            Kennzahlen je Szenario (Last, Rückstand, Konvergenz, Verlust, Fehler)

Ohne Dateiangabe werden alle T4_*.csv aus --results genommen, außer Pilot- und Kontrollläufen
(EXCLUDED_PARTS, siehe Protokoll.md).

  ./t4_plot.py
  ./t4_plot.py results/T4_lan_60-120s_600s_....csv
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from statistics import median

# Own Module
from evalkit.plot import (
    FIGURE_WIDTH, OUTAGE_COLOR, OUTAGE_LIGHT_COLOR, LatexTable, add_note,
    argument_parser, decimal_comma, format_number, mark_event, metrics_by_run, prepare_output,
    present, pyplot, read_metadata, read_rows, result_files, run_metadata, save, series_style,
    shade_interval, strip_plot, style_grid, time_axis, write_latex_table,
)

DEFAULT_PATTERN = "T4_*.csv"
EXCLUDED_PARTS = ("_600s_",)  # Pilot und Kontrolllauf (10 min)
# Netzprofil -> Beschriftung, Slot der Farbe (Farbe folgt dem Profil)
PROFILE_STYLES = {"lan": ("LAN", 0), "krise": ("Krisenleitung", 1)}


# --------------------------------------------------------------------------- #
# Daten
# --------------------------------------------------------------------------- #

@dataclass
class Scenario:
    """Ein Lauf eines Szenarios (Datei + Lauf) mit Messgrößen und Phasen aus der JSON."""
    path: Path
    number: int
    profile: str
    metrics: dict
    arguments: dict
    entry: dict

    @property
    def flapping(self) -> bool:
        """Mit Trennungen (off_seconds > 0)?"""
        return bool(self.arguments.get("off_seconds"))

    @property
    def label(self) -> str:
        """z. B. „LAN, 60 s an / 120 s aus“ oder „Krisenleitung, stabil“."""
        name = PROFILE_STYLES.get(self.profile, (self.profile, 0))[0]
        if not self.flapping:
            return f"{name}, stabil"
        return (f"{name}, {format_plain_seconds(self.arguments.get('on_seconds'))} an / "
                f"{format_plain_seconds(self.arguments.get('off_seconds'))} aus")

    @property
    def short_label(self) -> str:
        """Kurzform für Achsen: „LAN Flapping“, „Krise stabil“."""
        name = PROFILE_STYLES.get(self.profile, (self.profile, 0))[0].replace("Krisenleitung", "Krise")
        return f"{name} {'Flapping' if self.flapping else 'stabil'}"

    @property
    def style(self) -> dict:
        """Farbe/Marker des Profils."""
        return series_style(PROFILE_STYLES.get(self.profile, ("", 2))[1])


def format_plain_seconds(value) -> str:
    """60 -> „60 s“."""
    return "?" if value is None else decimal_comma(f"{float(value):g} s")


def collect(paths: list[Path]) -> list[Scenario]:
    """Alle Läufe aus den Dateien, LAN vor Krise, stabil vor Flapping."""
    scenarios = []
    for path in paths:
        rows = read_rows(path)
        metadata = read_metadata(path)
        profile = rows[0]["netzprofil"]
        for number, metrics in sorted(metrics_by_run(rows).items()):
            scenarios.append(Scenario(path, number, profile, metrics, metadata.get("arguments", {}),
                                      run_metadata(metadata, number)))
    order = list(PROFILE_STYLES)
    return sorted(scenarios, key=lambda scenario: (order.index(scenario.profile) if scenario.profile in order
                                                   else len(order), scenario.flapping, scenario.path.name))


# --------------------------------------------------------------------------- #
# Grafiken
# --------------------------------------------------------------------------- #

def plot_backlog_panel(axes, scenario: Scenario) -> None:
    """Rückstand in B über der Zeit (Beginn und Ende jeder verbundenen Phase)."""
    timeline = scenario.entry.get("timeline_seconds", {})
    for cycle in scenario.entry.get("cycles", []):
        verified = cycle.get("verified")
        shade_interval(axes, cycle["off_at"], cycle["on_at"], color=OUTAGE_COLOR if verified else OUTAGE_LIGHT_COLOR,
                       label="getrennt" if verified else "getrennt (Trennung nicht nachgewiesen)")
    times, backlog = [], []
    for phase in scenario.entry.get("connected_phases", []):
        times += [phase["start_at"], phase["start_at"] + phase["seconds"]]
        backlog += [phase["backlog_start_objects"], phase["backlog_end_objects"]]
    style = scenario.style
    axes.plot(times, backlog, color=style["color"], lw=1.2, zorder=3, label="Rückstand in Zone B")
    axes.scatter(times, backlog, s=6, color=style["color"], zorder=3, linewidths=0)
    mark_event(axes, timeline.get("stable_at"), "Ende der Störung", "--")
    axes.set_ylim(0, max(backlog + [1]) * 1.15)
    axes.set_xlim(0, None)
    time_axis(axes, "x")
    style_grid(axes, "y")
    axes.set_title(f"{scenario.label} – {convergence_text(scenario)}", loc="left")


def convergence_text(scenario: Scenario) -> str:
    """Ergebnis des Abgleichs nach Ende der Störung, für den Feldtitel."""
    metrics = scenario.metrics
    converged = metrics.get("konvergenz_objekte")
    if converged is not None:
        return f"alle Objekte {decimal_comma(f'{converged:.0f}')} s nach Ende der Störung in B"
    missing = metrics.get("objekte_nicht_repliziert")
    return f"Abgleich nicht erreicht, {missing:g} Objekte fehlen in B" if missing is not None else "ohne Abgleich"


LEGEND_ORDER = ("Rückstand in Zone B", "getrennt", "getrennt (Trennung nicht nachgewiesen)", "Ende der Störung")


def unique_legend(axes_list) -> tuple[list, list]:
    """Legendeneinträge aller Felder ohne Doppelte, in der Reihenfolge LEGEND_ORDER."""
    entries: dict[str, object] = {}
    for axes in axes_list:
        for handle, label in zip(*axes.get_legend_handles_labels()):
            entries.setdefault(label, handle)
    labels = sorted(entries, key=lambda label: LEGEND_ORDER.index(label) if label in LEGEND_ORDER
                    else len(LEGEND_ORDER))
    return [entries[label] for label in labels], labels


def plot_backlog(scenarios: list[Scenario], output_directory: Path) -> None:
    """Grafik t4_rueckstand: ein Feld je Szenario, y-Skala je Feld."""
    with_phases = [scenario for scenario in scenarios if scenario.entry.get("connected_phases")]
    if not with_phases:
        print("  t4_rueckstand übersprungen: keine connected_phases in den JSON-Dateien")
        return
    figure, axes_list = pyplot.subplots(len(with_phases), 1, figsize=(FIGURE_WIDTH, 1.85 * len(with_phases) + 0.6),
                                        squeeze=False)
    axes_list = list(axes_list[:, 0])
    for axes, scenario in zip(axes_list, with_phases):
        plot_backlog_panel(axes, scenario)
        axes.set_ylabel("Objekte")
    axes_list[-1].set_xlabel("Zeit seit Beginn der Last")
    figure.tight_layout(h_pad=1.2)
    handles, labels = unique_legend(axes_list)
    figure.legend(handles, labels, loc="lower left", bbox_to_anchor=(0.0, 1.0), ncol=4, handlelength=1.8,
                  columnspacing=1.4)
    add_note(figure, "Rückstand: bestätigt, aber noch nicht in Zone B · gemessen zu Beginn und Ende jeder "
                     "verbundenen Phase · y-Achse je Feld eigene Skala")
    save(figure, output_directory, "t4_rueckstand")


def sync_start_values(scenario: Scenario) -> tuple[list[float], int]:
    """
    Sync-Anlauf je Phase mit Rückstand zu Beginn: (Werte in s, Anzahl Phasen ohne Anlauf).
    Bei Flapping nur Phasen nach einer Trennung.
    """
    phases = [phase for phase in scenario.entry.get("connected_phases", [])
              if phase["backlog_start_objects"] and (phase["after_disconnect"] or not scenario.flapping)]
    started = present(phase["sync_start_s"] for phase in phases)
    return started, len(phases) - len(started)


def plot_sync_start(scenarios: list[Scenario], output_directory: Path) -> None:
    """Grafik t4_sync_anlauf: Verteilung des Sync-Anlaufs je Szenario."""
    groups, colors, markers = [], [], []
    for scenario in scenarios:
        started, never = sync_start_values(scenario)
        if not started and not never:
            continue
        groups.append((f"{scenario.short_label}\n(n = {len(started) + never}, ohne Anlauf: {never})", started))
        colors.append(scenario.style["color"])
        markers.append(scenario.style["marker"])
    if not groups:
        print("  t4_sync_anlauf übersprungen: keine Phasen mit Rückstand")
        return
    figure, axes = pyplot.subplots(figsize=(FIGURE_WIDTH, 0.75 * len(groups) + 0.8))
    strip_plot(axes, groups, colors, markers)
    axes.set_xlim(0, None)
    time_axis(axes, "x")
    axes.set_xlabel("Beginn der verbundenen Phase → erstes fehlendes Objekt in B")
    add_note(figure, "Strich: Median · Punkte: Phasen mit Rückstand (bei Flapping nur nach einer Trennung) · "
                     "ohne Anlauf: in der Phase kein Objekt nachgeholt")
    save(figure, output_directory, "t4_sync_anlauf")


# --------------------------------------------------------------------------- #
# Tabelle
# --------------------------------------------------------------------------- #

TABLE_ROWS = (  # (Beschriftung, Messgröße, Nachkommastellen)
    ("Zyklen (nachgewiesen)", None, 0),
    ("Unterbrechung gesamt [min]", "unterbrechung_gesamt", 0),
    ("Uploads bestätigt", "uploads_bestaetigt", 0),
    ("Daten [MB]", "daten_mb", 1),
    ("Fehlerrate Upload [\\%]", "fehlerrate_upload", 1),
    ("Rückstand max. [Objekte]", "rueckstand_max_objekte", 0),
    ("Rückstand bei Ende [Objekte]", "rueckstand_bei_ende_objekte", 0),
    ("Sync-Anlauf Median [s]", "sync_anlauf_median", 1),
    ("Phasen abgebaut", "phasen_abgebaut", 0),
    ("Konvergenz Objekte [s]", "konvergenz_objekte", 1),
    ("Konvergenz Sync [s]", "konvergenz_sync", 1),
    ("nicht repliziert / verloren", None, 0),
    ("Hash-Fehler / -Lesefehler", None, 0),
    ("Sync-Fehler A / B", None, 0),
)


def table_cell(scenario: Scenario, label: str, metric: str | None, digits: int) -> str:
    """Eine Zelle der Kennzahlentabelle."""
    metrics = scenario.metrics

    def number(name: str, places: int = 0) -> str:
        return format_number(metrics.get(name), places)

    combined = {
        "Zyklen (nachgewiesen)": f"{number('zyklen')} ({number('zyklen_wirksam')})",
        "nicht repliziert / verloren": f"{number('objekte_nicht_repliziert')} / {number('objekte_verloren')}",
        "Hash-Fehler / -Lesefehler": f"{number('hash_fehler')} / {number('hash_lesefehler')}",
        "Sync-Fehler A / B": f"{number('sync_fehler_a')} / {number('sync_fehler_b')}",
    }
    if metric is None:
        return combined[label]
    if metric == "unterbrechung_gesamt":
        value = metrics.get(metric)
        return format_number(value / 60 if value is not None else None, digits)
    if metric == "phasen_abgebaut":
        return f"{number(metric)} von {number('phasen_verbunden')}"
    return number(metric, digits)


def write_table(scenarios: list[Scenario], paths: list[Path], output_directory: Path) -> None:
    """LaTeX-Tabelle t4_tabelle.tex: Kennzahlen, ein Szenario je Spalte."""
    body = [f"{label} & " + " & ".join(table_cell(scenario, label, metric, digits) for scenario in scenarios)
            for label, metric, digits in TABLE_ROWS]
    durations = " & ".join(format_number(float(scenario.arguments.get("duration_seconds", 0)) / 3600, 1)
                           for scenario in scenarios)
    write_latex_table(output_directory / "t4_tabelle.tex", LatexTable(
        columns="l" + "r" * len(scenarios),
        header=[" & " + " & ".join(scenario.short_label for scenario in scenarios),
                f"Dauer der Störung [h] & {durations}"],
        body=body,
        caption="T4 -- Intermittierende Verbindung zwischen Zone~A und Zone~B. Flapping: wiederholte Trennung "
                "(60\\,s an, 120\\,s aus, gestreut); Krisenleitung: netem \\texttt{delay 500ms loss 10\\% rate "
                "512kbit}. Rückstand: bestätigt, aber noch nicht in Zone~B. Konvergenz ab Ende der Störung; "
                "„--“: nicht erreicht.",
        label="tab:t4-kennzahlen"), paths, "t4_plot.py")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def print_overview(scenarios: list[Scenario]) -> None:
    """Kurzüberblick auf der Konsole."""
    print("\nKurzüberblick:")
    for scenario in scenarios:
        started, never = sync_start_values(scenario)
        start_text = f"{median(started):.1f} s" if started else "-"
        metrics = scenario.metrics
        print(f"  {scenario.label:<34} Rückstand max {metrics.get('rueckstand_max_objekte') or 0:g}, "
              f"Anlauf Median {start_text} (ohne Anlauf {never}), {convergence_text(scenario)}")


def main() -> int:
    """Liest die Ergebnisse, schreibt Grafiken und Tabellen. Rückgabe: Exit-Code."""
    arguments = argument_parser(__doc__, __file__).parse_args()
    paths = arguments.csv or result_files(arguments.results, DEFAULT_PATTERN, EXCLUDED_PARTS)
    if not paths:
        print("Keine Ergebnisdateien gefunden.", file=sys.stderr)
        return 1
    output_directory = prepare_output(arguments, paths)
    scenarios = collect(paths)
    print_overview(scenarios)
    print("\nGeschrieben:")
    plot_backlog(scenarios, output_directory)
    plot_sync_start(scenarios, output_directory)
    write_table(scenarios, paths, output_directory)
    return 0


if __name__ == "__main__":
    sys.exit(main())
