#!/usr/bin/env python3
"""
T3 – grafische Auswertung der Replikationslatenz (LAN, WAN, schlecht)

Liest die Ergebnisdateien von t3_replication_latency.py (bzw. dem früheren
t3_replikationslatenz.py) und erzeugt in --output-directory:

  t3_latenz_groesse.pdf/.png   Replikationslatenz über Dateigröße, eine Linie (Median)
                               je Netzprofil, Einzelläufe als Punkte (Evaluation.md, T3)
  t3_verteilung.pdf/.png       Verteilung der Einzelläufe je Dateigröße und Profil
  t3_tabelle.tex               LaTeX-Tabelle (booktabs) mit n, Median, p95, Min, Max
                               und dem Median der Uploaddauer
  t3_durchsatz.tex             effektiver Durchsatz in Mbit/s (Upload; Replikation nur,
                               wo die Übertragung den Sync-Sockel klar überwiegt)

Ohne Dateiangabe wird pro Netzprofil die NEUESTE nicht-leere CSV direkt in results/
genommen (Unterordner wie _probe/, Profile mit "probe" im Namen und Journal-Dateien werden
ignoriert). Welche Dateien verwendet wurden, steht in der Ausgabe und als Kommentar in der Tabelle.

  ./t3_plot.py                                                        # automatisch
  ./t3_plot.py results/T3_lan_....csv results/T3_wan_100ms_....csv    # explizit

Läufe, die noch nicht fertig sind (z. B. "schlecht" während der Messung), werden mit
dem bisherigen Stand dargestellt; einfach nach Abschluss erneut ausführen.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from random import Random
from statistics import median

# Third party Modules
from matplotlib.ticker import FixedLocator, FuncFormatter, NullLocator

# Own Module
from evalkit.plot import (
    GRID_COLOR, P95_MINIMUM_COUNT, SERIES_COLORS, SERIES_MARKERS, TEXT_COLOR, add_note, argument_parser,
    format_number, format_rate, format_seconds, prepare_output, pyplot, read_rows, save, time_axis,
    uniform_legend_markers,
)
from evalkit.results import percentile

# Feste Zuordnung Profil -> Farbe/Marker (Farbe folgt dem Profil, nicht der Reihenfolge).
# Farben: erste drei Slots der validierten Referenzpalette; Marker als zweite Kodierung
# für Graustufendruck und Farbsehschwäche.
PROFILE_STYLES = {
    "lan":       {"label": "LAN",                                      "color": SERIES_COLORS[0], "marker": "o"},
    "wan_100ms": {"label": "WAN (100 ms ± 20 ms)",                     "color": SERIES_COLORS[1], "marker": "s"},
    "schlecht":  {"label": "Schlecht (300 ms, 2 % Verlust, 2 Mbit/s)", "color": SERIES_COLORS[2], "marker": "^"},
}
EXTRA_STYLES = list(zip(SERIES_COLORS[3:], SERIES_MARKERS[3:]))
MEGABITS_PER_MEGABYTE = 1024 * 1024 * 8 / 1e6  # Dateigrößen sind MiB (Messskript: MB = 1024*1024)
FLOOR_FACTOR = 3  # Replikationsdurchsatz nur, wenn Median-Latenz >= 3x Sockel
LATENCY_TICKS = (1, 2, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800, 86400)


# --------------------------------------------------------------------------- #
# Daten einlesen
# --------------------------------------------------------------------------- #

@dataclass
class Collected:
    """Messwerte aus allen Dateien, jeweils je (Profil, Dateigröße in MB)."""
    latencies: dict = field(default_factory=lambda: defaultdict(list))        # -> [s]
    uploads: dict = field(default_factory=lambda: defaultdict(list))          # -> [s], replizierte Klasse
    failures: dict = field(default_factory=lambda: defaultdict(int))          # -> Anzahl ohne Latenz
    hash_failures: dict = field(default_factory=lambda: defaultdict(int))     # -> Anzahl
    negative_controls: dict = field(default_factory=lambda: defaultdict(lambda: [0, 0]))  # Profil -> [ok, gesamt]

    def sizes(self, profile: str | None = None) -> list[int]:
        """Dateigrößen mit Latenzen (für ein Profil oder alle)."""
        return sorted({size for current, size in self.latencies if profile is None or current == profile})

    def add_row(self, row: dict) -> None:
        """Ordnet eine Zeile der Ergebnis-CSV ein."""
        if not row["dateigroesse_mb"]:  # z. B. Zeile "fehler" eines abgebrochenen Durchlaufs
            return
        key = (row["netzprofil"], int(row["dateigroesse_mb"]))
        metric = row["messgroesse"]
        succeeded = row["erfolg"] == "ja" and row["wert"] != ""
        if row["test_id"] == "T3-neg":
            if metric == "nicht_repliziert":
                self.negative_controls[key[0]][1] += 1
                self.negative_controls[key[0]][0] += succeeded and float(row["wert"]) == 1
            return
        if metric == "replikationslatenz":
            if succeeded:
                self.latencies[key].append(float(row["wert"]))
            else:
                self.failures[key] += 1
        elif metric == "upload_dauer" and succeeded:
            self.uploads[key].append(float(row["wert"]))
        elif metric == "hash_ok" and not (succeeded and float(row["wert"]) == 1):
            self.hash_failures[key] += 1


def find_result_files(results_directory: Path) -> list[Path]:
    """Neueste nicht-leere Ergebnis-CSV je Netzprofil (ohne Journale und Probeläufe)."""
    newest: dict[str, Path] = {}
    for path in sorted(results_directory.glob("T3_*.csv")):
        if path.name.endswith("_journal.csv"):  # Anfrage-Journal von evalkit, keine Messzeilen
            continue
        rows = read_rows(path)
        if not rows:
            continue
        profile = rows[0]["netzprofil"]
        if "probe" in profile:
            continue
        if profile not in newest or path.stat().st_mtime > newest[profile].stat().st_mtime:
            newest[profile] = path
    return list(newest.values())


def collect(paths: list[Path]) -> Collected:
    """Liest alle Dateien ein."""
    collected = Collected()
    for path in paths:
        for row in read_rows(path):
            collected.add_row(row)
    return collected


# --------------------------------------------------------------------------- #
# Darstellung
# --------------------------------------------------------------------------- #

def profile_style(profile: str, index: int) -> dict:
    """Farbe, Marker und Beschriftung eines Profils (unbekannte Profile aus EXTRA_STYLES)."""
    if profile in PROFILE_STYLES:
        return PROFILE_STYLES[profile]
    color, marker = EXTRA_STYLES[index % len(EXTRA_STYLES)]
    return {"label": profile, "color": color, "marker": marker}


def short_label(profile: str, order: list[str]) -> str:
    """Beschriftung ohne Klammerzusatz, z. B. 'WAN' statt 'WAN (100 ms ± 20 ms)'."""
    index = order.index(profile) if profile in order else 0
    return profile_style(profile, index)["label"].split(" (")[0]


def profile_order(collected: Collected) -> list[str]:
    """Bekannte Profile in fester Reihenfolge, danach unbekannte alphabetisch."""
    present = {profile for profile, _ in collected.latencies}
    known = [profile for profile in PROFILE_STYLES if profile in present]
    return known + sorted(present - set(known))


# ---- Latenz über Dateigröße ------------------------------------------------ #

def plot_profile_line(axes, collected: Collected, profile: str, position: tuple[int, int],
                      random_generator: Random) -> None:
    """Einzelläufe als Punkte und Median als Linie für ein Profil; position = (Index, Anzahl Profile)."""
    index, profile_count = position
    style = profile_style(profile, index)
    sizes = collected.sizes(profile)
    # leichter Versatz je Profil, damit sich die Punktwolken nicht verdecken
    shift = 1.10 ** (index - (profile_count - 1) / 2)
    for size in sizes:
        values = collected.latencies[(profile, size)]
        jittered = [size * shift * 1.02 ** random_generator.uniform(-1, 1) for _ in values]
        axes.scatter(jittered, values, s=9, color=style["color"], alpha=0.35, linewidths=0, zorder=2)
    medians = [median(collected.latencies[(profile, size)]) for size in sizes]
    positions = [size * shift for size in sizes]
    axes.plot(positions, medians, color=style["color"], lw=2, marker=style["marker"], ms=6,
              markeredgecolor="white", markeredgewidth=1, zorder=3, label=style["label"])
    # Direktbeschriftung am letzten Punkt
    axes.annotate(style["label"].split(" (")[0], (positions[-1], medians[-1]), xytext=(7, 0),
                  textcoords="offset points", va="center", color=TEXT_COLOR, fontsize=8.5)


def format_latency_axes(axes, collected: Collected) -> None:
    """Logarithmische Achsen mit lesbaren Beschriftungen für Größe und Latenz."""
    all_sizes = collected.sizes()
    axes.set_xscale("log")
    axes.set_yscale("log")
    axes.xaxis.set_major_locator(FixedLocator(all_sizes))
    axes.xaxis.set_minor_locator(NullLocator())
    axes.xaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:g}"))
    axes.set_xlim(min(all_sizes) / 1.6, max(all_sizes) * 2.4)
    smallest = min(min(values) for values in collected.latencies.values())
    largest = max(max(values) for values in collected.latencies.values())
    axes.yaxis.set_major_locator(FixedLocator([tick for tick in LATENCY_TICKS
                                               if smallest / 1.5 <= tick <= largest * 1.5]))
    axes.yaxis.set_minor_locator(NullLocator())
    axes.yaxis.set_major_formatter(FuncFormatter(format_seconds))
    axes.grid(axis="y", color=GRID_COLOR, lw=0.6, zorder=0)
    axes.set_xlabel("Dateigröße [MB]")
    axes.set_ylabel("Replikationslatenz (Verlustfenster)")
    axes.legend(loc="lower left", bbox_to_anchor=(0, 1.02), ncol=2, fontsize=8.5,
                handlelength=2.2, borderaxespad=0, columnspacing=1.5)


def plot_latency_vs_size(collected: Collected, order: list[str], output_directory: Path) -> None:
    """Grafik t3_latenz_groesse: Latenz über Dateigröße, eine Linie je Profil."""
    random_generator = Random(1)
    figure, axes = pyplot.subplots(figsize=(6.3, 3.8))
    for index, profile in enumerate(order):
        plot_profile_line(axes, collected, profile, (index, len(order)), random_generator)
    format_latency_axes(axes, collected)
    add_note(figure, "Linie: Median · Punkte: Einzelläufe · beide Achsen logarithmisch")
    save(figure, output_directory, "t3_latenz_groesse")


# ---- Verteilung je Größe --------------------------------------------------- #

def plot_size_panel(axes, collected: Collected, order: list[str], size: int, random_generator: Random) -> None:
    """Ein Feld der Verteilungsgrafik: alle Profile einer Dateigröße."""
    profiles = [profile for profile in order if (profile, size) in collected.latencies]
    for position, profile in enumerate(profiles):
        style = profile_style(profile, order.index(profile))
        values = collected.latencies[(profile, size)]
        jittered = [position + random_generator.uniform(-0.18, 0.18) for _ in values]
        axes.scatter(jittered, values, s=10, color=style["color"], alpha=0.55, linewidths=0,
                     marker=style["marker"], zorder=2, label=style["label"])
        middle = median(values)
        axes.plot([position - 0.3, position + 0.3], [middle, middle], color=TEXT_COLOR, lw=1.5, zorder=3)
    # Profile stehen in der gemeinsamen Legende; Beschriftungen unter schmalen Feldern überlappen
    axes.set_xticks([])
    axes.set_xlim(-0.6, len(profiles) - 0.4)
    axes.set_ylim(bottom=0)
    time_axis(axes, "y", target_ticks=5)
    axes.set_title(f"{size:g} MB", fontsize=9, color=TEXT_COLOR)
    axes.grid(axis="y", color=GRID_COLOR, lw=0.6, zorder=0)


def plot_distribution(collected: Collected, order: list[str], output_directory: Path) -> None:
    """Grafik t3_verteilung: Einzelläufe je Dateigröße und Profil."""
    random_generator = Random(2)
    sizes = collected.sizes()
    widths = [len([profile for profile in order if (profile, size) in collected.latencies]) + 0.6
              for size in sizes]
    figure, axes_grid = pyplot.subplots(1, len(sizes), figsize=(6.3, 2.9), squeeze=False,
                                        gridspec_kw={"width_ratios": widths})
    for axes, size in zip(axes_grid[0], sizes):
        plot_size_panel(axes, collected, order, size, random_generator)
    axes_grid[0][0].set_ylabel("Replikationslatenz")
    figure.tight_layout(w_pad=1.2)
    labels: dict[str, object] = {}
    for axes in axes_grid[0]:
        for handle, label in zip(*axes.get_legend_handles_labels()):
            labels.setdefault(label, handle)
    uniform_legend_markers(figure.legend(list(labels.values()), list(labels), loc="lower left",
                                         bbox_to_anchor=(0.0, 1.0), ncol=3, handlelength=1.2, columnspacing=1.4))
    add_note(figure, "Strich: Median · Punkte: Einzelläufe · y-Achse je Feld eigene Skala")
    save(figure, output_directory, "t3_verteilung")


# ---- Tabellen -------------------------------------------------------------- #

def latency_table_rows(collected: Collected, order: list[str]) -> list[str]:
    """Tabellenzeilen n, Fehl, Median, p95, Min, Max, Upload je Profil und Größe."""
    lines = []
    for index, profile in enumerate(order):
        label = profile_style(profile, index)["label"].split(" (")[0]
        for row_number, size in enumerate(collected.sizes(profile)):
            values = collected.latencies[(profile, size)]
            p95 = format_number(percentile(values, 95)) if len(values) >= P95_MINIMUM_COUNT else "--"
            uploads = collected.uploads.get((profile, size))
            upload = format_number(median(uploads)) if uploads else "--"
            lines.append(f"{label if row_number == 0 else ''} & {size} & {len(values)} & "
                         f"{collected.failures.get((profile, size), 0)} & {format_number(median(values))} & "
                         f"{p95} & {format_number(min(values))} & {format_number(max(values))} & {upload} \\\\")
        if index < len(order) - 1:
            lines.append("\\midrule")
    return lines


def write_table(collected: Collected, order: list[str], paths: list[Path], output_directory: Path) -> None:
    """LaTeX-Tabelle t3_tabelle.tex."""
    negative_text = "; ".join(f"{short_label(profile, order)}: {succeeded}/{total}"
                              for profile, (succeeded, total) in collected.negative_controls.items() if total)
    lines = [
        "% erzeugt von t3_plot.py aus: " + ", ".join(path.name for path in paths),
        "\\begin{table}[htbp]",
        "\\centering",
        "\\small",
        "\\begin{tabular}{llrrrrrrr}",
        "\\toprule",
        "Profil & Größe & $n$ & Fehl & Median & p95 & Min & Max & Upload \\\\",
        " & [MB] & & & [s] & [s] & [s] & [s] & [s] \\\\",
        "\\midrule",
        *latency_table_rows(collected, order),
        "\\bottomrule",
        "\\end{tabular}",
        "\\caption{T3 -- Replikationslatenz je Netzprofil und Dateigröße. "
        f"p95 nur ab $n \\geq {P95_MINIMUM_COUNT}$ angegeben. Upload: Median der Uploaddauer über den "
        "Decision Service. "
        + (f"Negativkontrolle (nicht replizierte Klasse, nicht in Zone~B angekommen): {negative_text}."
           if negative_text else "")
        + "}",
        "\\label{tab:t3-replikationslatenz}",
        "\\end{table}",
    ]
    (output_directory / "t3_tabelle.tex").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  {output_directory / 't3_tabelle.tex'}")


def throughput(collected: Collected, order: list[str]) -> tuple[float | None, dict]:
    """
    Liefert Sockel und je (Profil, Größe): (n, Upload-Median, Replikation (Median, Min, Max) | None).

    Sockel = Median der LAN-Latenz bei der kleinsten Größe (reine Sync-Wartezeit).
    Replikationsdurchsatz je Lauf = Größe / (Latenz - Sockel), nur wenn die Übertragung
    dominiert (Median >= FLOOR_FACTOR x Sockel); sonst None.
    """
    lan_sizes = collected.sizes("lan")
    floor = median(collected.latencies[("lan", lan_sizes[0])]) if lan_sizes else None
    results = {}
    for profile in order:
        for size in collected.sizes(profile):
            values, megabits = collected.latencies[(profile, size)], size * MEGABITS_PER_MEGABYTE
            uploads = collected.uploads.get((profile, size))
            upload_rate = median(megabits / duration for duration in uploads) if uploads and size >= 10 else None
            replication = None
            if floor and median(values) >= FLOOR_FACTOR * floor:
                rates = [megabits / (latency - floor) for latency in values if latency > floor]
                if rates:
                    replication = (median(rates), min(rates), max(rates))
            results[(profile, size)] = (len(values), upload_rate, replication)
    return floor, results


def throughput_table_rows(collected: Collected, order: list[str], results: dict) -> list[str]:
    """Tabellenzeilen n, Upload-Durchsatz, Replikationsdurchsatz je Profil und Größe."""
    lines = []
    for index, profile in enumerate(order):
        label = profile_style(profile, index)["label"].split(" (")[0]
        for row_number, size in enumerate(collected.sizes(profile)):
            count, upload_rate, replication = results[(profile, size)]
            middle = format_rate(replication[0]) if replication and count >= 5 else "--"
            replication_cells = (f"{middle} & {format_rate(replication[1])}--{format_rate(replication[2])}"
                                 if replication else "-- & --")
            lines.append(f"{label if row_number == 0 else ''} & {size} & {count} & "
                         f"{format_rate(upload_rate) if upload_rate else '--'} & {replication_cells} \\\\")
        if index < len(order) - 1:
            lines.append("\\midrule")
    return lines


def write_throughput_table(collected: Collected, order: list[str], output_directory: Path) -> tuple[float | None, dict]:
    """LaTeX-Tabelle t3_durchsatz.tex; gibt Sockel und Durchsätze für die Konsolenausgabe zurück."""
    floor, results = throughput(collected, order)
    floor_text = format_number(floor) if floor else "?"
    lines = [
        "% erzeugt von t3_plot.py",
        "\\begin{table}[htbp]",
        "\\centering",
        "\\small",
        "\\begin{tabular}{llrrrr}",
        "\\toprule",
        "Profil & Größe & $n$ & Upload & \\multicolumn{2}{c}{Replikation} \\\\",
        " & [MB] & & [Mbit/s] & Median [Mbit/s] & Min--Max [Mbit/s] \\\\",
        "\\midrule",
        *throughput_table_rows(collected, order, results),
        "\\bottomrule",
        "\\end{tabular}",
        "\\caption{T3 -- Effektiver Durchsatz. Upload: Größe/Uploaddauer (ab 10\\,MB). "
        f"Replikation: Größe/(Latenz $-$ Sockel) mit Sockel = {floor_text}\\,s (Median LAN, kleinste Größe), "
        f"nur angegeben, wenn die Median-Latenz mindestens das {FLOOR_FACTOR}-Fache des Sockels beträgt; "
        "sonst dominiert die Sync-Wartezeit und ein Durchsatz ist nicht sinnvoll bestimmbar. "
        "Median erst ab $n \\geq 5$. "
        "1\\,MB = $2^{20}$\\,Byte, 1\\,Mbit = $10^6$\\,Bit.}",
        "\\label{tab:t3-durchsatz}",
        "\\end{table}",
    ]
    (output_directory / "t3_durchsatz.tex").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  {output_directory / 't3_durchsatz.tex'}")
    return floor, results


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def print_overview(collected: Collected, order: list[str]) -> None:
    """Kurzüberblick auf der Konsole: Median je Größe, Hash-Fehler, Negativkontrolle."""
    print("\nKurzüberblick (Replikationslatenz, Median):")
    for profile in order:
        cells = ", ".join(f"{size} MB: {median(collected.latencies[(profile, size)]):.1f} s "
                          f"(n={len(collected.latencies[(profile, size)])})"
                          for size in collected.sizes(profile))
        print(f"  {profile:<10} {cells}")
    for key, count in collected.hash_failures.items():
        print(f"  WARNUNG: {count} Läufe mit falschem Hash in {key}")
    for profile, (succeeded, total) in collected.negative_controls.items():
        print(f"  Negativkontrolle {profile}: {succeeded}/{total} nicht repliziert")


def print_throughput(floor: float | None, results: dict) -> None:
    """Durchsatz je Profil und Größe auf der Konsole."""
    print(f"\nDurchsatz (Sockel {floor:.1f} s):" if floor else "\nDurchsatz (kein LAN-Sockel):")
    for (profile, size), (_, upload_rate, replication) in results.items():
        upload_text = f"{upload_rate:7.1f}" if upload_rate else "      -"
        replication_text = (f"{replication[0]:8.2f}  ({replication[1]:.2f} - {replication[2]:.2f})"
                            if replication else "       -  (Sockel dominiert)")
        print(f"  {profile:<10}{size:>6} MB  Upload {upload_text} Mbit/s  Replikation {replication_text}")


def main() -> int:
    """Liest die Ergebnisse, schreibt Grafiken und Tabellen. Rückgabe: Exit-Code."""
    arguments = argument_parser(__doc__, __file__).parse_args()
    paths = arguments.csv or find_result_files(arguments.results)
    if not paths:
        print("Keine Ergebnisdateien gefunden.", file=sys.stderr)
        return 1
    output_directory = prepare_output(arguments, paths)

    collected = collect(paths)
    if not collected.latencies:
        print("Keine Replikationslatenzen in den Dateien.", file=sys.stderr)
        return 1
    order = profile_order(collected)
    print_overview(collected, order)

    print("\nGeschrieben:")
    plot_latency_vs_size(collected, order, output_directory)
    plot_distribution(collected, order, output_directory)
    write_table(collected, order, paths, output_directory)
    print_throughput(*write_throughput_table(collected, order, output_directory))
    return 0


if __name__ == "__main__":
    sys.exit(main())
