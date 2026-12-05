#!/usr/bin/env python3
"""
T2 – grafische Auswertung der Netzwerkpartition

Liest die Ergebnisdateien von t2_partition.py und erzeugt in --output-directory:

  t2_zeitachse.pdf/.png    ein Lauf: Uploaddauer über der Zeit je Seite (Zone A/B),
                           Partition und Abgleich hinterlegt, Konflikt-Schreibzugriffe markiert
  t2_konvergenz.pdf/.png   Sync-Anlauf und Konvergenzzeiten nach der Heilung je Lauf
  t2_konflikte.pdf/.png    Konflikte: Erhalt beider Versionen und welche Version latest wird
                           (kleinere Version-ID, später geschrieben, Zone A)
  t2_tabelle.tex           Abgleich nach der Heilung (Median, Min--Max)

Ohne Dateiangabe werden alle T2_*.csv aus --results genommen, außer denen in EXCLUDED_FILES
(Pilot, siehe Auswertung.md).

  ./t2_plot.py
  ./t2_plot.py results/T2_120s_....csv results/T2_300s_....csv   # z. B. mit Pilot
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from statistics import median

# Own Module
from evalkit.plot import (
    FIGURE_WIDTH, OUTAGE_COLOR, OUTAGE_LIGHT_COLOR, SECONDARY_TEXT_COLOR, SERIES_COLORS, TEXT_COLOR,
    ZONE_STYLES, LatexTable, add_note, argument_parser, legend_above, mark_event,
    median_range, metrics_by_run, prepare_output, present, pyplot, read_journal, read_metadata,
    read_rows, result_files, run_metadata, save, shade_interval, strip_plot, style_grid, time_axis,
    write_latex_table,
)

DEFAULT_PATTERN = "T2_*.csv"
EXCLUDED_FILES = ("T2_120s_20261128-131349",)  # Pilot (120 s, nicht gewertet)
ZONE_NAMES = {"zone-a": "A", "zone-b": "B"}
# Messgröße -> Beschriftung, in der Reihenfolge des Ablaufs
CONVERGENCE_METRICS = {
    "sync_anlauf_b_a": "Sync-Anlauf B → A",
    "sync_anlauf_a_b": "Sync-Anlauf A → B",
    "konvergenz_objekte": "alle Objekte in beiden Zonen",
    "konvergenz_sync": "Sync-Status „caught up“",
    "konvergenz_konflikte": "Konflikt-Versionen abgeglichen",
}


# --------------------------------------------------------------------------- #
# Daten
# --------------------------------------------------------------------------- #

@dataclass
class Run:
    """Ein Lauf: Messgrößen, Zeitachse, Konflikte und Herkunft."""
    path: Path
    number: int
    metrics: dict
    timeline: dict
    conflicts: list


def collect(paths: list[Path]) -> list[Run]:
    """Alle Läufe aus den Dateien."""
    runs = []
    for path in paths:
        metadata = read_metadata(path)
        for number, metrics in sorted(metrics_by_run(read_rows(path)).items()):
            entry = run_metadata(metadata, number)
            runs.append(Run(path, number, metrics, entry.get("timeline_seconds", {}), entry.get("conflicts", [])))
    return runs


def values(runs: list[Run], metric: str) -> list[float]:
    """Vorhandene Werte einer Messgröße über die Läufe."""
    return present(run.metrics.get(metric) for run in runs)


@dataclass
class ConflictOutcome:
    """Auswertung eines Konflikts aus der JSON (alle Angaben aus beiden Zonen)."""
    both_kept: bool          # beide geschriebenen Inhalte als Version in beiden Zonen
    consistent: bool         # gleiche latest-Version in beiden Zonen
    smaller_version_id: bool  # latest = Version mit der (als Zeichenkette) kleineren version_id
    later_written: bool      # latest = Inhalt mit dem späteren last_modified
    from_zone_a: bool        # latest = Inhalt, der über Zone A geschrieben wurde


def conflict_outcome(conflict: dict) -> ConflictOutcome | None:
    """Wertet einen Konflikt aus; None, wenn die Versionen unvollständig sind."""
    written, versions = conflict.get("written", {}), conflict.get("versions", {})
    if set(written) != {"A", "B"} or set(versions) != {"A", "B"}:
        return None
    written_hashes = set(written.values())
    by_hash = {version["sha256"]: version for version in versions["A"] if version["sha256"] in written_hashes}
    latest = {zone: next((version for version in versions[zone] if version["is_latest"]), None)
              for zone in ("A", "B")}
    if len(by_hash) != 2 or latest["A"] is None:
        return None
    both_kept = all(written_hashes <= {version["sha256"] for version in versions[zone]} for zone in ("A", "B"))
    winner = latest["A"]
    smaller = min(by_hash.values(), key=lambda version: version["version_id"])
    later = max(by_hash.values(), key=lambda version: version["last_modified"])
    return ConflictOutcome(
        both_kept=both_kept,
        consistent=latest["B"] is not None and latest["A"]["version_id"] == latest["B"]["version_id"],
        smaller_version_id=winner["version_id"] == smaller["version_id"],
        later_written=winner["sha256"] == later["sha256"],
        from_zone_a=winner["sha256"] == written["A"],
    )


# --------------------------------------------------------------------------- #
# Grafiken
# --------------------------------------------------------------------------- #

def plot_timeline(run: Run, output_directory: Path) -> None:
    """Grafik t2_zeitachse: Uploaddauer je Seite über der Zeit, x = Sekunden seit der Partition."""
    timeline, origin = run.timeline, run.timeline.get("partitioned_at", 0.0)

    def shifted(name: str) -> float | None:
        return timeline[name] - origin if timeline.get(name) is not None else None

    figure, axes = pyplot.subplots(figsize=(FIGURE_WIDTH, 2.9))
    shade_interval(axes, shifted("partitioned_at"), shifted("healed_at"), "Partition A ↔ B", OUTAGE_COLOR)
    shade_interval(axes, shifted("healed_at"), shifted("objects_at"), "Abgleich bis alle Objekte in beiden Zonen",
                   OUTAGE_LIGHT_COLOR)
    mark_event(axes, shifted("synced_at"), "Sync „caught up“", "--")
    records = [record for record in read_journal(run.path, run.number) if record["ok"]]
    for zone_name, zone in ZONE_NAMES.items():
        style = ZONE_STYLES[zone]
        loads = [record for record in records if record["kind"] == "load" and record["uploaded_zone"] == zone_name]
        axes.scatter([record["started_at"] - origin for record in loads], [record["duration"] for record in loads],
                     s=4, color=style["color"], marker=style["marker"], alpha=0.55, linewidths=0, zorder=2,
                     label=f"Upload über {style['label']}")
    conflicts = [record for record in records if record["kind"] == "conflict"]
    axes.scatter([record["started_at"] - origin for record in conflicts], [record["duration"] for record in conflicts],
                 s=46, facecolors="none", edgecolors=TEXT_COLOR, linewidths=0.9, zorder=3,
                 label="Konflikt-Schreibzugriff")
    failed = len([record for record in read_journal(run.path, run.number) if not record["ok"]])
    axes.set_ylim(0, None)
    time_axis(axes, "x")
    time_axis(axes, "y", target_ticks=4)
    style_grid(axes, "y")
    axes.set_xlabel("Zeit seit Beginn der Partition")
    axes.set_ylabel("Uploaddauer")
    legend_above(axes, columns=3)
    add_note(figure, f"Lauf {run.number} aus {run.path.name} · {failed} fehlgeschlagene Anfragen")
    save(figure, output_directory, "t2_zeitachse")


def plot_convergence(runs: list[Run], output_directory: Path) -> None:
    """Grafik t2_konvergenz: Zeiten ab der Heilung, ein Punkt je Lauf."""
    groups = [(label, values(runs, metric)) for metric, label in CONVERGENCE_METRICS.items()]
    figure, axes = pyplot.subplots(figsize=(FIGURE_WIDTH, 2.4))
    strip_plot(axes, groups)
    axes.set_xlim(0, None)
    time_axis(axes, "x")
    axes.set_xlabel("Zeit ab Heilung der Partition")
    add_note(figure, f"Strich: Median · Punkte: Einzelläufe (n = {len(runs)})")
    save(figure, output_directory, "t2_konvergenz")


def plot_conflicts(outcomes: list[ConflictOutcome], output_directory: Path) -> None:
    """Grafik t2_konflikte: Anteil der Konflikte je Aussage, mit Zufallslinie bei 50 %."""
    total = len(outcomes)
    rows = [
        ("beide Inhalte als Version erhalten", sum(outcome.both_kept for outcome in outcomes)),
        ("gleiche latest-Version in A und B", sum(outcome.consistent for outcome in outcomes)),
        ("latest = kleinere Version-ID", sum(outcome.smaller_version_id for outcome in outcomes)),
        ("latest = später geschrieben", sum(outcome.later_written for outcome in outcomes)),
        ("latest = über Zone A geschrieben", sum(outcome.from_zone_a for outcome in outcomes)),
    ]
    figure, axes = pyplot.subplots(figsize=(FIGURE_WIDTH, 2.3))
    positions = list(range(len(rows) - 1, -1, -1))
    shares = [100 * count / total for _, count in rows]
    axes.barh(positions, shares, height=0.62, color=SERIES_COLORS[0], zorder=2)
    for position, share, (_, count) in zip(positions, shares, rows):
        axes.annotate(f"{count}/{total}", (share, position), xytext=(4, 0), textcoords="offset points",
                      va="center", fontsize=8, color=TEXT_COLOR)
    axes.axvline(50, color=SECONDARY_TEXT_COLOR, lw=0.9, ls="--", zorder=1)
    axes.annotate("Münzwurf", (50, len(rows) - 0.45), xytext=(3, 0), textcoords="offset points",
                  fontsize=7.5, color=SECONDARY_TEXT_COLOR, va="bottom")
    axes.axhline(2.5, color=SECONDARY_TEXT_COLOR, lw=0.5, zorder=1)
    axes.set_yticks(positions)
    axes.set_yticklabels([label for label, _ in rows])
    axes.tick_params(axis="y", length=0)
    axes.spines["left"].set_visible(False)
    axes.set_xlim(0, 112)
    axes.set_xticks([0, 25, 50, 75, 100])
    axes.set_xticklabels([f"{tick} %" for tick in (0, 25, 50, 75, 100)])
    axes.set_ylim(-0.6, len(rows) - 0.2)
    style_grid(axes, "x")
    axes.set_xlabel("Anteil der Konflikte")
    add_note(figure, f"{total} Konflikte (gleicher Schlüssel in A und B während der Partition geschrieben)")
    save(figure, output_directory, "t2_konflikte")


# --------------------------------------------------------------------------- #
# Tabelle
# --------------------------------------------------------------------------- #

def write_table(runs: list[Run], paths: list[Path], output_directory: Path) -> None:
    """LaTeX-Tabelle t2_tabelle.tex (wie Auswertung.md 3.2)."""
    body = [f"{label} & {len(values(runs, metric))} & {median_range(values(runs, metric), 1)}"
            for metric, label in CONVERGENCE_METRICS.items()]
    write_latex_table(output_directory / "t2_tabelle.tex", LatexTable(
        columns="lrr",
        header=["Messgröße (ab Heilung) & $n$ & Median (Min--Max) [s]"],
        body=body,
        caption="T2 -- Abgleich nach einer Partition von Zone~A und Zone~B. Sync-Anlauf: erstes während der "
                "Partition geschriebenes Objekt in der Gegenzone sichtbar (Stichprobe 20, Abfrage 1\\,s). "
                "Konvergenz: alle Objekte, Sync-Status bzw. Konflikt-Versionen in beiden Zonen gleich.",
        label="tab:t2-abgleich"), paths, "t2_plot.py")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def print_overview(runs: list[Run], outcomes: list[ConflictOutcome]) -> None:
    """Kurzüberblick auf der Konsole."""
    print("\nKurzüberblick (Median über die Läufe):")
    for metric in CONVERGENCE_METRICS:
        found = values(runs, metric)
        if found:
            print(f"  {metric:<22} {median(found):6.1f} s  (n={len(found)})")
    for metric in ("objekte_verloren", "hash_fehler", "konflikte_verloren", "souveraenitaet_verstoesse"):
        print(f"  {metric:<22} {sum(values(runs, metric)):g} (Summe)")
    total = len(outcomes)
    print(f"  Konflikte: {total}, latest = kleinere Version-ID {sum(o.smaller_version_id for o in outcomes)}, "
          f"später geschrieben {sum(o.later_written for o in outcomes)}, "
          f"Zone A {sum(o.from_zone_a for o in outcomes)}")


def main() -> int:
    """Liest die Ergebnisse, schreibt Grafiken und Tabellen. Rückgabe: Exit-Code."""
    parser = argument_parser(__doc__, __file__)
    parser.add_argument("--timeline-run", type=int, default=1, help="Lauf für t2_zeitachse (Standard: 1)")
    arguments = parser.parse_args()
    paths = arguments.csv or result_files(arguments.results, DEFAULT_PATTERN, EXCLUDED_FILES)
    if not paths:
        print("Keine Ergebnisdateien gefunden.", file=sys.stderr)
        return 1
    output_directory = prepare_output(arguments, paths)
    runs = collect(paths)
    outcomes = [outcome for run in runs for conflict in run.conflicts
                if (outcome := conflict_outcome(conflict)) is not None]
    print_overview(runs, outcomes)
    print("\nGeschrieben:")
    timeline_run = next((run for run in runs if run.number == arguments.timeline_run and run.timeline), None)
    if timeline_run:
        plot_timeline(timeline_run, output_directory)
    plot_convergence(runs, output_directory)
    if outcomes:
        plot_conflicts(outcomes, output_directory)
    write_table(runs, paths, output_directory)
    return 0


if __name__ == "__main__":
    sys.exit(main())
