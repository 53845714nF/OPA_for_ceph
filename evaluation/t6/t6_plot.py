#!/usr/bin/env python3
"""
T6 – grafische Auswertung von Durchsatz und Skalierung des Decision Service

Liest die gewerteten Ergebnisdateien von run_t6.sh (Läufe r1–r3, siehe Auswertung.md) und
erzeugt in --output-directory:

  t6_latenz_rate.pdf/.png   1-MB-Uploads: Median und p95 der Latenz über der Upload-Rate für
                            R, DS×1 und DS×2 (Median der Läufe als Linie, Läufe als Punkte)
  t6_failover.pdf/.png      Ausfall einer DS-Instanz (stop und kill, je ein Lauf): Dauer jeder
                            Anfrage über der Zeit und Anfragen/s je Instanz laut HAProxy

  ./t6_plot.py
  ./t6_plot.py --failover-run 2
"""

from __future__ import annotations

import sys
from csv import DictReader
from dataclasses import dataclass
from gzip import open as gzip_open
from pathlib import Path

# Own Module
from evalkit.plot import (
    CRITICAL_COLOR, FIGURE_WIDTH, OUTAGE_COLOR, OUTAGE_LIGHT_COLOR, PLAIN_FORMATTER, add_note,
    argument_parser, log_seconds_axis, mark_event, median_line, metrics_by_run, prepare_output,
    pyplot, read_rows, save, series_style, shade_interval, style_grid, time_axis,
    uniform_legend_markers,
)

GRADED_RUNS = (1, 2, 3)          # r0 = Pilot, r9 = Diagnose (nicht gewertet)
# Variante -> Beschriftung, Slot der Farbe (Farbe folgt der Variante)
VARIANTS = {
    "R": ("Referenz (direkt am RGW)", 2),
    "ds1": ("DS×1", 0),
    "ds2": ("DS×2", 1),
}
# HAProxy-Server -> Beschriftung, Slot der Farbe
INSTANCES = {"ds1": ("Instanz 1 (fällt aus)", 3), "ds2": ("Instanz 2", 5)}
LATENCY_METRICS = {"latenz_median": "Median", "latenz_p95": "p95"}
RATE_WINDOW_S = 5                # gleitendes Fenster für Anfragen/s je Instanz


# --------------------------------------------------------------------------- #
# Daten
# --------------------------------------------------------------------------- #

def graded_files(results: Path, variant: str, phase: str) -> list[Path]:
    """Gewertete Ergebnis-CSVs einer Variante und Phase (ohne _haproxy, _check usw.)."""
    paths = []
    for run in GRADED_RUNS:
        paths += [path for path in sorted(results.glob(f"T6_{variant}_{phase}_r{run}_*.csv"))
                  if path.stem.count("_") == 4]
    return paths


def stage_metrics(path: Path) -> dict[int, dict[str, float | None]]:
    """{Rate: {messgroesse: wert}} einer small-Datei (Rate steht in der Spalte parallelitaet)."""
    stages: dict[int, dict[str, float | None]] = {}
    for row in read_rows(path):
        stages.setdefault(int(row["parallelitaet"]), {})[row["messgroesse"]] = float(row["wert"])
    return stages


@dataclass
class FailoverRun:
    """Ein Failover-Lauf: Art (stop/kill), Ereigniszeiten (s, absolut) und Anfragen."""
    path: Path
    kind: str
    events: dict[str, float]
    requests: list[tuple[float, float, bool]]          # (Start, Dauer, ok)
    instance_rates: dict[str, list[tuple[float, float]]]  # Server -> [(Zeit, Anfragen/s)]
    removed_at: float | None
    readded_at: float | None


def read_events(path: Path) -> dict[str, float]:
    """Ereignisse (stop/kill, start_container, start, ende) in s."""
    with open(path.with_name(f"{path.stem}_events.csv"), newline="", encoding="utf-8") as file:
        return {row["ereignis"]: int(row["zeit_ms"]) / 1000 for row in DictReader(file)}


def read_requests(path: Path, scenario: str) -> list[tuple[float, float, bool]]:
    """
    Anfragen des Szenarios aus dem k6-Rohexport: je Iteration folgen request_start_ms,
    request_end_ms und request_ok aufeinander (ms-genau, anders als die Zeitstempelspalte).
    """
    requests, start, end = [], None, None
    with gzip_open(path.with_name(f"{path.stem}_raw.csv.gz"), "rt", newline="", encoding="utf-8") as file:
        for row in DictReader(file):
            if row["scenario"] != scenario:
                continue
            name, value = row["metric_name"], float(row["metric_value"])
            if name == "request_start_ms":
                start = value / 1000
            elif name == "request_end_ms":
                end = value / 1000
            elif name == "request_ok" and start is not None and end is not None:
                requests.append((start, end - start, value == 1))
                start = end = None
    return requests


def read_haproxy(path: Path) -> tuple[dict[str, list[tuple[float, float]]], float | None, float | None]:
    """
    Anfragen/s je Instanz (gleitendes Fenster über den Zähler stot) sowie die Zeitpunkte, zu
    denen HAProxy Instanz 1 aus der Verteilung nimmt (erstes DOWN/MAINT) und nach dem Neustart
    wieder aufnimmt (erstes UP ohne Zwischenstand).
    """
    samples: dict[str, list[tuple[float, int]]] = {}
    statuses = []
    with open(path.with_name(f"{path.stem}_haproxy.csv"), newline="", encoding="utf-8") as file:
        for row in DictReader(file):
            if row["svname"] not in INSTANCES:
                continue
            time = int(row["zeit_ms"]) / 1000
            samples.setdefault(row["svname"], []).append((time, int(row["stot"] or 0)))
            if row["svname"] == "ds1":
                statuses.append((time, row["status"]))
    rates = {}
    for server, points in samples.items():
        rates[server] = []
        for index in range(RATE_WINDOW_S, len(points)):
            (time_before, count_before), (time, count) = points[index - RATE_WINDOW_S], points[index]
            rates[server].append((time - (time - time_before) / 2, (count - count_before) / (time - time_before)))
    removed = next((time for time, status in statuses if status.startswith(("DOWN", "MAINT"))), None)
    readded = None
    if removed is not None:
        readded = next((time for time, status in statuses if time > removed and status == "UP"), None)
    return rates, removed, readded


def collect_failover(results: Path, run: int) -> list[FailoverRun]:
    """stop- und kill-Lauf der Wiederholung run."""
    runs = []
    for path in graded_files(results, "ds2", "failover"):
        if f"_r{run}_" not in path.name:
            continue
        events = read_events(path)
        kind = "kill" if "kill" in events else "stop"
        rates, removed, readded = read_haproxy(path)
        runs.append(FailoverRun(path, kind, events, read_requests(path, "failover_rate5"), rates, removed, readded))
    return sorted(runs, key=lambda entry: entry.kind != "stop")


# --------------------------------------------------------------------------- #
# Grafiken
# --------------------------------------------------------------------------- #

def plot_latency_vs_rate(results: Path, output_directory: Path) -> None:
    """Grafik t6_latenz_rate: Median und p95 der Latenz bei 1-MB-Uploads über der Rate."""
    figure, axes_list = pyplot.subplots(1, 2, figsize=(FIGURE_WIDTH, 3.0), sharey=True)
    for axes, (metric, title) in zip(axes_list, LATENCY_METRICS.items()):
        for variant, (label, slot) in VARIANTS.items():
            points: dict[int, list[tuple[float, float]]] = {}
            for path in graded_files(results, variant, "small"):
                for rate, metrics in stage_metrics(path).items():
                    points.setdefault(rate, []).append((rate, metrics[metric]))
            median_line(axes, points, series_style(slot), label, direct_label=False)
        axes.set_xscale("log", base=2)
        axes.set_xticks([5, 10, 20, 40])
        axes.xaxis.set_major_formatter(PLAIN_FORMATTER)
        axes.xaxis.set_minor_formatter(PLAIN_FORMATTER)
        axes.minorticks_off()
        log_seconds_axis(axes, "y")
        style_grid(axes, "y")
        axes.set_title(f"Latenz {title}", loc="left")
        axes.set_xlabel("Upload-Rate [1/s]")
    axes_list[0].set_ylabel("Antwortzeit je Upload")
    handles, labels = axes_list[0].get_legend_handles_labels()
    figure.tight_layout(w_pad=2.0)
    figure.legend(handles, labels, loc="lower left", bbox_to_anchor=(0.0, 1.0), ncol=3,
                  handlelength=1.8, columnspacing=1.4)
    add_note(figure, "Linie: Median über 3 Läufe · Punkte: Einzelläufe · 1-MB-Uploads, feste Rate je 120 s · "
                     "y-Achse logarithmisch")
    save(figure, output_directory, "t6_latenz_rate")


def plot_failover_panel(latency_axes, rate_axes, run: FailoverRun) -> None:
    """Zwei Felder eines Laufs; x = Sekunden seit stop/kill von Instanz 1."""
    origin = run.events[run.kind]

    def shifted(time: float | None) -> float | None:
        return time - origin if time is not None else None

    for axes in (latency_axes, rate_axes):
        shade_interval(axes, 0.0, shifted(run.events.get("start_container")), "Instanz 1 gestoppt", OUTAGE_COLOR)
        shade_interval(axes, shifted(run.events.get("start_container")), shifted(run.readded_at),
                       "Neustart bis wieder aufgenommen", OUTAGE_LIGHT_COLOR)
        mark_event(axes, shifted(run.removed_at), "HAProxy nimmt Instanz 1 heraus", ":")

    style = series_style(VARIANTS["ds2"][1])
    succeeded = [(start, duration) for start, duration, ok in run.requests if ok]
    latency_axes.scatter([shifted(start) for start, _ in succeeded], [duration for _, duration in succeeded],
                         s=5, color=style["color"], marker=style["marker"], alpha=0.6, linewidths=0, zorder=2,
                         label="Upload über DS×2")
    failed = [(start, duration) for start, duration, ok in run.requests if not ok]
    if failed:
        latency_axes.scatter([shifted(start) for start, _ in failed], [max(duration, 0.02) for _, duration in failed],
                             s=22, marker="x", color=CRITICAL_COLOR, linewidths=1.2, zorder=4, label="fehlgeschlagen")
    log_seconds_axis(latency_axes, "y")
    style_grid(latency_axes, "y")
    errors = len(failed)
    latency_axes.set_title(f"{run.kind} · {errors} von {len(run.requests):,} fehlgeschlagen".replace(",", "\u2009"),
                           loc="left")

    for server, (label, slot) in INSTANCES.items():
        points = run.instance_rates.get(server, [])
        rate_axes.plot([shifted(time) for time, _ in points], [rate for _, rate in points],
                       color=series_style(slot)["color"], lw=1.4, zorder=2, label=label)
    rate_axes.set_ylim(0, None)
    rate_axes.yaxis.set_major_formatter(PLAIN_FORMATTER)
    style_grid(rate_axes, "y")


def plot_failover(results: Path, output_directory: Path, run_number: int) -> None:
    """Grafik t6_failover: stop und kill eines Laufs nebeneinander."""
    runs = collect_failover(results, run_number)
    runs = [run for run in runs if run.instance_rates and run.removed_at is not None]
    if not runs:
        print(f"  t6_failover übersprungen: kein Failover-Lauf r{run_number} mit HAProxy-Mitschnitt")
        return
    figure, axes_grid = pyplot.subplots(2, len(runs), figsize=(FIGURE_WIDTH, 4.6), squeeze=False,
                                        sharex=True, sharey="row", height_ratios=(1.6, 1))
    for column, run in enumerate(runs):
        plot_failover_panel(axes_grid[0, column], axes_grid[1, column], run)
        stage_start = min(start for start, _, _ in run.requests) - run.events[run.kind]
        stage_end = max(start + duration for start, duration, _ in run.requests) - run.events[run.kind]
        axes_grid[1, column].set_xlim(max(stage_start, -45), min(stage_end, 150))
        time_axis(axes_grid[1, column], "x")
        axes_grid[1, column].set_xlabel(f"Zeit seit {run.kind} von Instanz 1")
    axes_grid[0, 0].set_ylabel("Dauer je Upload")
    axes_grid[1, 0].set_ylabel(f"Anfragen/s\n(Mittel über {RATE_WINDOW_S} s)")
    handles, labels = [], []
    for axes in (axes_grid[0, 0], axes_grid[1, 0], *axes_grid[0, 1:]):
        for handle, label in zip(*axes.get_legend_handles_labels()):
            if label not in labels:
                handles.append(handle)
                labels.append(label)
    figure.tight_layout(h_pad=0.8, w_pad=1.5)
    uniform_legend_markers(figure.legend(handles, labels, loc="lower left", bbox_to_anchor=(0.0, 1.0), ncol=3,
                                         handlelength=1.8, columnspacing=1.4))
    add_note(figure, "Last: 5 Uploads/s à 1 MB über HAProxy · Anfragen/s je Instanz aus der HAProxy-Statistik · "
                     "obere Zeile logarithmisch")
    save(figure, output_directory, "t6_failover")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def print_overview(results: Path) -> None:
    """Kurzüberblick der verwendeten Dateien je Variante."""
    for variant in VARIANTS:
        print(f"  {variant}: small {len(graded_files(results, variant, 'small'))} Läufe")
    for path in graded_files(results, "ds2", "failover"):
        runs = metrics_by_run(read_rows(path))
        print(f"  failover: {path.name} ({len(runs)} Lauf)")


def main() -> int:
    """Liest die Ergebnisse und schreibt die Grafiken. Rückgabe: Exit-Code."""
    parser = argument_parser(__doc__, __file__)
    parser.add_argument("--failover-run", type=int, default=1,
                        help="Wiederholung (1–3) für t6_failover; Lauf 2 stop hat keinen HAProxy-Mitschnitt")
    arguments = parser.parse_args()
    paths = [path for variant in VARIANTS for path in graded_files(arguments.results, variant, "small")]
    paths += graded_files(arguments.results, "ds2", "failover")
    if not paths:
        print("Keine Ergebnisdateien gefunden.", file=sys.stderr)
        return 1
    output_directory = prepare_output(arguments, paths)
    print_overview(arguments.results)
    print("\nGeschrieben:")
    plot_latency_vs_rate(arguments.results, output_directory)
    plot_failover(arguments.results, output_directory, arguments.failover_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
