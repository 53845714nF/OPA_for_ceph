#!/usr/bin/env python3
"""
T1 – grafische Auswertung von Standortausfall und Wiederherstellungszeit

Liest die Ergebnisdateien von t1_site_outage.py und erzeugt in --output-directory:

  t1_rto_datenmenge.pdf/.png   rto_objekte und rto_sync über der während des Ausfalls
                               geschriebenen Datenmenge (Median als Linie, Läufe als Punkte)
  t1_zeitachse.pdf/.png        je Datenmenge ein Lauf: Dauer jeder Grundlast-Anfrage über der
                               Zeit, Ausfall und Abgleich hinterlegt
  t1_tabelle.tex               Wiederherstellung je Datenmenge (Median, Min--Max)
  t1_verfuegbarkeit.tex        Fehlerraten und Uploaddauer während des Ausfalls

Ohne Dateiangabe werden die gewerteten Dateien der Stufe 1 genommen (T1_B_hard_*.csv);
Läufe aus EXCLUDED_RUNS (gestörter Lauf, siehe Auswertung.md 4.2) fallen weg.

  ./t1_plot.py
  ./t1_plot.py results/T1_B_hard_1024MB_....csv --timeline-run 2
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

# Own Module
from evalkit.plot import (
    CRITICAL_COLOR, FIGURE_WIDTH, OUTAGE_COLOR, OUTAGE_LIGHT_COLOR, PLAIN_FORMATTER, LatexTable,
    add_note, argument_parser, decimal_comma, format_number, legend_above, log_seconds_axis, mark_event,
    median_line, median_range, metrics_by_run, prepare_output, present, pyplot, read_journal,
    read_metadata, read_rows, result_files, run_metadata, save, series_style, shade_interval,
    style_grid, time_axis, uniform_legend_markers, write_latex_table,
)

DEFAULT_PATTERN = "T1_B_hard_*.csv"
# (Dateiname ohne Endung, Lauf) -> Grund; nicht gewertet
EXCLUDED_RUNS = {
    ("T1_B_hard_5120MB_20261127-230703", 4): "DS erreichte Zone A 6 min nicht (Auswertung 4.2)",
}
# Messgröße -> Beschriftung, Slot der Farbe (Farbe folgt der Messgröße)
RTO_METRICS = {
    "rto_objekte": ("alle Objekte in beiden Zonen", 0),
    "rto_sync": ("Sync-Status „caught up“", 1),
}
LOAD_KINDS = {"load": ("Upload (Grundlast)", 0), "read": ("Lesen", 2)}
MEGABYTES_PER_GIGABYTE = 1024


# --------------------------------------------------------------------------- #
# Daten
# --------------------------------------------------------------------------- #

@dataclass
class Run:
    """Ein gewerteter Lauf: Messgrößen, Zeitachse und Herkunft."""
    path: Path
    number: int
    volume_mb: int
    metrics: dict
    timeline: dict = field(default_factory=dict)


def collect(paths: list[Path]) -> list[Run]:
    """Alle gewerteten Läufe aus den Dateien (ohne EXCLUDED_RUNS)."""
    runs = []
    for path in paths:
        rows = read_rows(path)
        metadata = read_metadata(path)
        volume = next((int(row["dateigroesse_mb"]) for row in rows if row["dateigroesse_mb"]), 0)
        for number, metrics in sorted(metrics_by_run(rows).items()):
            reason = EXCLUDED_RUNS.get((path.stem, number))
            if reason:
                print(f"  nicht gewertet: {path.name}, Lauf {number} – {reason}")
                continue
            timeline = run_metadata(metadata, number).get("timeline_seconds", {})
            runs.append(Run(path, number, volume, metrics, timeline))
    return runs


def by_volume(runs: list[Run]) -> dict[int, list[Run]]:
    """Läufe je nominaler Datenmenge (--volume-mb), aufsteigend."""
    groups: dict[int, list[Run]] = {}
    for run in sorted(runs, key=lambda run: run.volume_mb):
        groups.setdefault(run.volume_mb, []).append(run)
    return groups


def volume_label(volume_mb: int) -> str:
    """100 MB, 1 GB, 5 GB."""
    return f"{volume_mb / 1024:g} GB" if volume_mb >= 1024 else f"{volume_mb} MB"


def values(runs: list[Run], metric: str) -> list[float]:
    """Vorhandene Werte einer Messgröße über die Läufe."""
    return present(run.metrics.get(metric) for run in runs)


# --------------------------------------------------------------------------- #
# Grafiken
# --------------------------------------------------------------------------- #

def plot_rto_vs_volume(groups: dict[int, list[Run]], output_directory: Path) -> None:
    """Grafik t1_rto_datenmenge: Wiederherstellungszeit über der Datenmenge im Ausfall."""
    figure, axes = pyplot.subplots(figsize=(FIGURE_WIDTH, 3.4))
    for metric, (label, slot) in RTO_METRICS.items():
        points = {volume: [(run.metrics["daten_ausfall_mb"] / MEGABYTES_PER_GIGABYTE, run.metrics[metric])
                           for run in runs if run.metrics.get(metric) is not None]
                  for volume, runs in groups.items()}
        median_line(axes, {volume: group for volume, group in points.items() if group},
                    series_style(slot), label)
    axes.set_xlim(0, None)
    axes.set_ylim(0, None)
    axes.set_xlim(right=axes.get_xlim()[1] * 1.32)  # Platz für die Direktbeschriftung
    axes.xaxis.set_major_formatter(PLAIN_FORMATTER)
    time_axis(axes, "y")
    axes.set_xlabel("während des Ausfalls geschriebene Daten [GB]")
    axes.set_ylabel("Zeit ab Rückkehr des RGW")
    style_grid(axes, "y")
    legend_above(axes, columns=2)
    add_note(figure, "Linie: Median je Datenmenge (100 MB, 1 GB, 5 GB) · Punkte: Einzelläufe · "
                     "Zone B hart ausgefallen")
    save(figure, output_directory, "t1_rto_datenmenge")


def plot_timeline_panel(axes, run: Run) -> None:
    """Ein Feld der Zeitachse; x = Sekunden seit dem Ausfall."""
    timeline, origin = run.timeline, run.timeline.get("failed_at", 0.0)

    def shifted(name: str) -> float | None:
        return timeline[name] - origin if timeline.get(name) is not None else None

    shade_interval(axes, shifted("failed_at"), shifted("up_at"), "Zone B ausgefallen (bis RGW antwortet)",
                   OUTAGE_COLOR)
    shade_interval(axes, shifted("up_at"), shifted("objects_at"), "Abgleich bis alle Objekte in B",
                   OUTAGE_LIGHT_COLOR)
    mark_event(axes, shifted("restarted_at"), "VM-Start", ":")
    mark_event(axes, shifted("synced_at"), "Sync „caught up“", "--")
    records = read_journal(run.path, run.number)
    for kind, (label, slot) in LOAD_KINDS.items():
        style = series_style(slot)
        succeeded = [record for record in records if record["kind"] == kind and record["ok"]]
        axes.scatter([record["started_at"] - origin for record in succeeded],
                     [record["duration"] for record in succeeded], s=4, color=style["color"],
                     marker=style["marker"], alpha=0.55, linewidths=0, zorder=2, label=label)
    failed = [record for record in records if record["kind"] in LOAD_KINDS and not record["ok"]]
    if failed:
        axes.scatter([record["started_at"] - origin for record in failed],
                     [max(record["duration"] or 0.0, 0.02) for record in failed], s=14, marker="x",
                     color=CRITICAL_COLOR, linewidths=1, zorder=4, label="fehlgeschlagen")
    log_seconds_axis(axes, "y")
    style_grid(axes, "y")
    gigabytes = decimal_comma(f"{run.metrics['daten_ausfall_mb'] / MEGABYTES_PER_GIGABYTE:.2f}")
    axes.set_title(f"{volume_label(run.volume_mb)} (Lauf {run.number}, {gigabytes} GB im Ausfall)", loc="left")


def plot_timeline(groups: dict[int, list[Run]], output_directory: Path, run_number: int | None) -> None:
    """Grafik t1_zeitachse: ein Lauf je Datenmenge (Standard: der erste gewertete)."""
    chosen = []
    for runs in groups.values():
        candidates = [run for run in runs if run.timeline and (run_number is None or run.number == run_number)]
        if candidates:
            chosen.append(candidates[0])
    if not chosen:
        print("  t1_zeitachse übersprungen: keine Zeitachse in den JSON-Dateien")
        return
    figure, axes_list = pyplot.subplots(len(chosen), 1, figsize=(FIGURE_WIDTH, 1.9 * len(chosen) + 0.6),
                                        squeeze=False, sharey=True)
    for axes, run in zip(axes_list[:, 0], chosen):
        plot_timeline_panel(axes, run)
    for axes in axes_list[:, 0]:
        time_axis(axes, "x")
    axes_list[-1, 0].set_xlabel("Zeit seit dem Ausfall")
    for axes in axes_list[:, 0]:
        axes.set_ylabel("Dauer")
    handles, labels = axes_list[0, 0].get_legend_handles_labels()
    figure.tight_layout(h_pad=1.0)
    uniform_legend_markers(figure.legend(handles, labels, loc="lower left", bbox_to_anchor=(0.0, 1.0), ncol=3,
                                         handlelength=1.8, columnspacing=1.4))
    add_note(figure, "Punkte: einzelne Anfragen über den Decision Service · y-Achse logarithmisch")
    save(figure, output_directory, "t1_zeitachse")


# --------------------------------------------------------------------------- #
# Tabellen
# --------------------------------------------------------------------------- #

def write_recovery_table(groups: dict[int, list[Run]], paths: list[Path], output_directory: Path) -> None:
    """LaTeX-Tabelle t1_tabelle.tex (wie Auswertung.md 3.1)."""
    body = []
    for volume, runs in groups.items():
        body.append(f"{volume_label(volume)} & {len(runs)} & "
                    f"{format_number(median(values(runs, 'daten_ausfall_mb')), 0)} & "
                    + " & ".join(median_range(values(runs, metric), 1)
                                 for metric in ("boot_dauer", "rto_objekte", "rto_sync", "rto_gesamt")))
    write_latex_table(output_directory / "t1_tabelle.tex", LatexTable(
        columns="lrrrrrr",
        header=["Datenmenge & $n$ & Daten im Ausfall & Boot & \\texttt{rto\\_objekte} & \\texttt{rto\\_sync} & "
                "\\texttt{rto\\_gesamt}",
                " & & [MB] & [s] & [s] & [s] & [s]"],
        body=body,
        caption="T1 -- Wiederherstellung nach hartem Ausfall von Zone~B, Median (Min--Max). "
                "Boot: VM-Start bis RGW antwortet; \\texttt{rto\\_objekte}/\\texttt{rto\\_sync}: ab Rückkehr "
                "des RGW bis alle Objekte in beiden Zonen liegen bzw. der Sync-Status „caught up“ meldet; "
                "\\texttt{rto\\_gesamt}: VM-Start bis beides erfüllt.",
        label="tab:t1-wiederherstellung"), paths, "t1_plot.py")


def write_availability_table(groups: dict[int, list[Run]], paths: list[Path], output_directory: Path) -> None:
    """LaTeX-Tabelle t1_verfuegbarkeit.tex (wie Auswertung.md 3.2)."""
    body = []
    for volume, runs in groups.items():
        error_cells = " & ".join(f"{format_number(max(values(runs, metric)), 1)}"
                                 for metric in ("fehlerrate_ausfall", "lese_fehlerrate_ausfall", "failover_anteil"))
        body.append(f"{volume_label(volume)} & {error_cells} & "
                    f"{format_number(median(values(runs, 'upload_dauer_median_grundlast')), 2)} & "
                    f"{format_number(median(values(runs, 'upload_dauer_median_ausfall')), 2)} & "
                    f"{format_number(median(values(runs, 'upload_dauer_p95_ausfall')), 2)} & "
                    f"{format_number(median(values(runs, 'schreib_unterbrechung')), 2)}")
    write_latex_table(output_directory / "t1_verfuegbarkeit.tex", LatexTable(
        columns="lrrrrrrr",
        header=["Datenmenge & \\multicolumn{3}{c}{Fehler im Ausfall (max.) [\\%]} & "
                "\\multicolumn{2}{c}{Upload Median [s]} & Upload p95 & Schreiblücke",
                " & Schreiben & Lesen & Failover & vorher & Ausfall & Ausfall [s] & [s]"],
        body=body,
        caption="T1 -- Verfügbarkeit über den Decision Service, während Zone~B ausgefallen ist. "
                "Fehler und Failover: größter Wert über die Läufe; Uploaddauer und größte Lücke zwischen zwei "
                "erfolgreichen Uploads (Schreiblücke): Median über die Läufe.",
        label="tab:t1-verfuegbarkeit"), paths, "t1_plot.py")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def print_overview(groups: dict[int, list[Run]]) -> None:
    """Kurzüberblick auf der Konsole."""
    print("\nKurzüberblick (Median):")
    for volume, runs in groups.items():
        cells = ", ".join(f"{metric} {median(values(runs, metric)):.1f} s"
                          for metric in ("boot_dauer", "rto_objekte", "rto_sync", "rto_gesamt"))
        lost = sum(values(runs, "rpo_verloren"))
        hashes = sum(values(runs, "hash_fehler"))
        print(f"  {volume_label(volume):>7} (n={len(runs)}): {cells}; verloren {lost:g}, Hash-Fehler {hashes:g}")


def main() -> int:
    """Liest die Ergebnisse, schreibt Grafiken und Tabellen. Rückgabe: Exit-Code."""
    parser = argument_parser(__doc__, __file__)
    parser.add_argument("--timeline-run", type=int, help="Lauf für t1_zeitachse (Standard: erster gewerteter)")
    arguments = parser.parse_args()
    paths = arguments.csv or result_files(arguments.results, DEFAULT_PATTERN)
    if not paths:
        print("Keine Ergebnisdateien gefunden.", file=sys.stderr)
        return 1
    output_directory = prepare_output(arguments, paths)
    groups = by_volume(collect(paths))
    if not groups:
        print("Keine gewerteten Läufe.", file=sys.stderr)
        return 1
    print_overview(groups)
    print("\nGeschrieben:")
    plot_rto_vs_volume(groups, output_directory)
    plot_timeline(groups, output_directory, arguments.timeline_run)
    write_recovery_table(groups, paths, output_directory)
    write_availability_table(groups, paths, output_directory)
    return 0


if __name__ == "__main__":
    sys.exit(main())
