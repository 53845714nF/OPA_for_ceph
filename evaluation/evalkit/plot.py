"""
Hilfsfunktionen für die grafische Auswertung (t*/t*_plot.py): einheitlicher Stil und feste
Farben, Einlesen der Ergebnisdateien (CSV, Journal, JSON), Zeitachsen mit Phasen, Streudiagramme
mit Median, Speichern als PDF/PNG und LaTeX-Tabellen (booktabs, deutsches Dezimalkomma).

Benötigt matplotlib: python -m pip install -e '..[plot]'
"""

from __future__ import annotations

from argparse import ArgumentParser, Namespace, RawDescriptionHelpFormatter
from csv import DictReader
from dataclasses import dataclass
from json import loads
from pathlib import Path
from random import Random
from statistics import median

# Third party Modules
import matplotlib

matplotlib.use("Agg")  # ohne Display rendern; muss vor dem Import von pyplot stehen
# pylint: disable-next=wrong-import-position
from matplotlib import pyplot  # noqa: E402
# pylint: disable-next=wrong-import-position
from matplotlib.ticker import FuncFormatter, MultipleLocator, NullFormatter  # noqa: E402

# --------------------------------------------------------------------------- #
# Farben und Maße
# --------------------------------------------------------------------------- #

# Kategoriale Farben in fester Reihenfolge (validierte Referenzpalette, Slots 1-6). Eine Farbe
# folgt immer derselben Größe (Profil, Zone, Messgröße), nie ihrem Rang. Marker sind die zweite
# Kodierung für Graustufendruck und Farbsehschwäche.
SERIES_COLORS = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")
SERIES_MARKERS = ("o", "s", "^", "D", "v", "P")
TEXT_COLOR, SECONDARY_TEXT_COLOR, GRID_COLOR = "#191919", "#666666", "#e3e3e3"
# Phasen auf Zeitachsen (Ausfall, Partition): neutrales Grau, damit die Datenfarben frei bleiben
OUTAGE_COLOR, OUTAGE_LIGHT_COLOR = "#d4d4d4", "#ececec"
# Statusfarbe nur für echte Fehler (nie als Datenreihe)
CRITICAL_COLOR = "#d03b3b"

ZONE_STYLES = {
    "A": {"label": "Zone A", "color": SERIES_COLORS[0], "marker": "o"},
    "B": {"label": "Zone B", "color": SERIES_COLORS[1], "marker": "s"},
}

FIGURE_WIDTH = 6.3          # Zoll, Textbreite der Arbeit
P95_MINIMUM_COUNT = 20      # ab hier ist p95 aussagekräftig (wie in evalkit.results.summarize)


def series_style(index: int) -> dict:
    """Farbe und Marker des Slots index (fest, nicht zyklisch über die Palette hinaus)."""
    if index >= len(SERIES_COLORS):
        raise ValueError(f"höchstens {len(SERIES_COLORS)} Reihen je Grafik, sonst aufteilen")
    return {"color": SERIES_COLORS[index], "marker": SERIES_MARKERS[index]}


# --------------------------------------------------------------------------- #
# Kommandozeile
# --------------------------------------------------------------------------- #

def argument_parser(description: str, script_file: str) -> ArgumentParser:
    """
    Gemeinsame Argumente der Plot-Skripte. Standardordner liegen neben dem Skript
    (results/, results/plots/), damit es aus jedem Verzeichnis heraus läuft.
    """
    script_directory = Path(script_file).resolve().parent
    parser = ArgumentParser(description=description, formatter_class=RawDescriptionHelpFormatter)
    parser.add_argument("csv", nargs="*", type=Path,
                        help="Ergebnisdateien; ohne Angabe die gewerteten Dateien aus --results")
    parser.add_argument("--results", type=Path, default=script_directory / "results",
                        help="Ordner mit den Ergebnis-CSVs")
    parser.add_argument("--output-directory", type=Path, default=script_directory / "results" / "plots",
                        help="Zielordner für Grafiken und Tabellen")
    return parser


def prepare_output(arguments: Namespace, paths: list[Path]) -> Path:
    """Gibt die verwendeten Dateien aus, legt den Zielordner an und setzt den Stil."""
    print("Verwendete Dateien:")
    for path in paths:
        print(f"  {path}")
    output_directory = arguments.output_directory
    output_directory.mkdir(parents=True, exist_ok=True)
    setup_matplotlib()
    return output_directory


# --------------------------------------------------------------------------- #
# Einlesen
# --------------------------------------------------------------------------- #

def read_rows(path: Path) -> list[dict]:
    """Alle Zeilen einer CSV als Dicts."""
    with open(path, newline="", encoding="utf-8") as file:
        return list(DictReader(file))


def result_files(results_directory: Path, pattern: str, exclude: tuple[str, ...] = ()) -> list[Path]:
    """
    Nicht-leere Ergebnis-CSVs in results_directory (ohne Unterordner und Journale), sortiert
    nach Name; Dateien, deren Name einen Teil aus exclude enthält, fallen weg.
    """
    paths = []
    for path in sorted(results_directory.glob(pattern)):
        if path.name.endswith("_journal.csv") or any(part in path.name for part in exclude):
            continue
        if read_rows(path):
            paths.append(path)
    return paths


def journal_path(csv_path: Path) -> Path:
    """Journal-CSV zur Ergebnis-CSV."""
    return csv_path.with_name(f"{csv_path.stem}_journal.csv")


def read_journal(csv_path: Path, run: int | None = None) -> list[dict]:
    """
    Journal zur Ergebnis-CSV (optional nur ein Lauf). Zeiten und Dauer als float,
    ok/failover als bool, run als int.
    """
    path = journal_path(csv_path)
    if not path.exists():
        return []
    records = []
    for row in read_rows(path):
        if run is not None and int(row["run"]) != run:
            continue
        row["run"] = int(row["run"])
        for name in ("started_at", "ended_at", "duration", "size_mb"):
            row[name] = parse_float(row[name])
        row["ok"] = row["ok"] == "1"
        row["failover"] = row["failover"] == "1"
        records.append(row)
    return records


def read_metadata(csv_path: Path) -> dict:
    """JSON (Metadaten, Zeitachse, Cluster-Zustand) zur Ergebnis-CSV; leer, wenn sie fehlt."""
    path = csv_path.with_suffix(".json")
    return loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def run_metadata(metadata: dict, run: int) -> dict:
    """Eintrag eines Laufs aus metadata["runs"]; leer, wenn er fehlt."""
    return next((entry for entry in metadata.get("runs", []) if entry.get("run") == run), {})


def parse_float(text) -> float | None:
    """float oder None für leere/ungültige Werte."""
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def metrics_by_run(rows: list[dict]) -> dict[int, dict[str, float | None]]:
    """{lauf: {messgroesse: wert}} einer Ergebnis-CSV (leere Werte als None)."""
    runs: dict[int, dict[str, float | None]] = {}
    for row in rows:
        if not row["lauf"]:
            continue
        runs.setdefault(int(row["lauf"]), {})[row["messgroesse"]] = parse_float(row["wert"])
    return runs


def present(values) -> list[float]:
    """Nur die vorhandenen Werte (ohne None)."""
    return [value for value in values if value is not None]


# --------------------------------------------------------------------------- #
# Zahlen formatieren
# --------------------------------------------------------------------------- #

def decimal_comma(text: str) -> str:
    """Dezimalpunkt durch Komma ersetzen (Achsenbeschriftung)."""
    return text.replace(".", ",")


def format_seconds(value: float, _position=None) -> str:
    """Achsenbeschriftung in s, min oder h (deutsches Dezimalkomma)."""
    if abs(value) < 60:
        return decimal_comma(f"{value:g} s")
    if abs(value) < 3600:
        return decimal_comma(f"{value / 60:g} min")
    return decimal_comma(f"{value / 3600:g} h")


def format_plain(value: float, _position=None) -> str:
    """Achsenbeschriftung ohne Einheit (deutsches Dezimalkomma)."""
    return decimal_comma(f"{value:g}")


SECONDS_FORMATTER = FuncFormatter(format_seconds)
# runde Schrittweiten je Einheit für lineare Zeitachsen
TIME_UNITS = (("s", 1), ("min", 60), ("h", 3600))
NICE_STEPS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 20, 30, 60, 120)
PLAIN_FORMATTER = FuncFormatter(format_plain)


def format_number(value: float | None, digits: int | None = None) -> str:
    """Zahl für LaTeX mit Dezimalkomma; ohne digits 1 Nachkommastelle unter 100, sonst 0."""
    if value is None:
        return "--"
    if digits is None:
        digits = 1 if abs(value) < 100 else 0
    return f"{value:.{digits}f}".replace(".", "{,}")


def format_rate(value: float) -> str:
    """Durchsatz für LaTeX: 2 Nachkommastellen unter 10, sonst ganze Zahl."""
    return format_number(value, 2 if value < 10 else 0)


def median_range(values: list[float], digits: int | None = None) -> str:
    """LaTeX-Zelle „Median (Min--Max)“; bei einem Wert nur dieser, ohne Werte „--“."""
    values = present(values)
    if not values:
        return "--"
    if len(values) == 1:
        return format_number(values[0], digits)
    return (f"{format_number(median(values), digits)} "
            f"\\footnotesize({format_number(min(values), digits)}--{format_number(max(values), digits)})")


# --------------------------------------------------------------------------- #
# Stil und Speichern
# --------------------------------------------------------------------------- #

def setup_matplotlib() -> None:
    """Einheitlicher, druckfreundlicher Stil (Serifenschrift wie in der Arbeit)."""
    pyplot.rcParams.update({
        "font.family": "serif",
        "mathtext.fontset": "cm",
        "font.size": 9,
        "axes.edgecolor": SECONDARY_TEXT_COLOR,
        "axes.labelcolor": TEXT_COLOR,
        "axes.titlesize": 9,
        "axes.titlecolor": TEXT_COLOR,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.linewidth": 0.6,
        "axes.axisbelow": True,
        "xtick.color": SECONDARY_TEXT_COLOR,
        "ytick.color": SECONDARY_TEXT_COLOR,
        "xtick.labelcolor": TEXT_COLOR,
        "ytick.labelcolor": TEXT_COLOR,
        "legend.frameon": False,
        "legend.fontsize": 8,
        "savefig.bbox": "tight",
        "pdf.fonttype": 42,
        "axes.formatter.use_locale": False,
    })


def style_grid(axes, axis: str = "y") -> None:
    """Dezentes Gitter entlang axis ("x", "y" oder "both")."""
    axes.grid(axis=axis, color=GRID_COLOR, lw=0.6, zorder=0)


def add_note(figure, text: str) -> None:
    """
    Lesehinweis (z. B. „Linie: Median · Punkte: Einzelläufe“) rechtsbündig UNTER allem, was
    bereits gezeichnet ist (inkl. Achsenbeschriftung). Als letzten Schritt vor save() aufrufen.
    """
    box = figure.get_tightbbox(figure.canvas.get_renderer())  # in Zoll
    width, height = figure.get_size_inches()
    figure.text(box.x1 / width, (box.y0 - 0.06) / height, text, ha="right", va="top", fontsize=7.5,
                color=SECONDARY_TEXT_COLOR)


def save(figure, output_directory: Path, name: str) -> None:
    """Speichert die Grafik als PDF (für LaTeX) und PNG (zur Ansicht)."""
    for extension in ("pdf", "png"):
        figure.savefig(output_directory / f"{name}.{extension}", dpi=200)
    pyplot.close(figure)
    print(f"  {output_directory / name}.pdf / .png")


# --------------------------------------------------------------------------- #
# Bausteine für Grafiken
# --------------------------------------------------------------------------- #

def shade_interval(axes, start: float | None, end: float | None, label: str | None = None,
                   color: str = OUTAGE_COLOR, **options) -> None:
    """Hinterlegt einen Zeitraum (Ausfall, Partition, Abgleich); fehlende Grenzen überspringen."""
    if start is None or end is None:
        return
    axes.axvspan(start, end, color=color, lw=0, zorder=0, label=label, **options)


def mark_event(axes, position: float | None, label: str | None = None, style: str = ":") -> None:
    """Senkrechte Linie für einen Zeitpunkt (z. B. VM-Start, Sync „caught up“)."""
    if position is None:
        return
    axes.axvline(position, color=TEXT_COLOR, lw=0.9, ls=style, zorder=1, label=label)


def strip_plot(axes, groups: list[tuple[str, list[float]]], colors: list[str] | None = None,
               markers: list[str] | None = None, seed: int = 1) -> None:
    """
    Waagerechtes Streudiagramm: je Gruppe eine Zeile, Einzelwerte als Punkte (leicht gestreut),
    Median als senkrechter Strich. groups = [(Beschriftung, Werte), ...] von oben nach unten.
    Ohne colors bekommen alle Gruppen Slot 1 (eine Reihe = eine Farbe).
    """
    random_generator = Random(seed)
    for row, (_, values) in enumerate(groups):
        position = len(groups) - 1 - row
        color = colors[row] if colors else SERIES_COLORS[0]
        marker = markers[row] if markers else "o"
        values = present(values)
        if not values:
            continue
        jittered = [position + random_generator.uniform(-0.16, 0.16) for _ in values]
        axes.scatter(values, jittered, s=22, color=color, alpha=0.75, marker=marker,
                     edgecolors="white", linewidths=0.6, zorder=2)
        middle = median(values)
        axes.plot([middle, middle], [position - 0.3, position + 0.3], color=TEXT_COLOR, lw=1.6, zorder=3)
    axes.set_yticks(range(len(groups)))
    axes.set_yticklabels([label for label, _ in reversed(groups)])
    axes.set_ylim(-0.6, len(groups) - 0.4)
    axes.tick_params(axis="y", length=0)
    axes.spines["left"].set_visible(False)
    style_grid(axes, "x")


def median_line(axes, points: dict[float, list[tuple[float, float]]], style: dict, label: str,
                direct_label: bool = True) -> None:
    """
    Einzelläufe als Punkte und Median je Gruppe als Linie. points = {Gruppe: [(x, y), ...]};
    die Linie verbindet (Median x, Median y) je Gruppe, sortiert nach Gruppe.
    """
    for group_points in points.values():
        axes.scatter([x for x, _ in group_points], [y for _, y in group_points], s=14,
                     color=style["color"], alpha=0.45, linewidths=0, marker=style["marker"], zorder=2)
    groups = sorted(points)
    medians_x = [median(x for x, _ in points[group]) for group in groups]
    medians_y = [median(y for _, y in points[group]) for group in groups]
    axes.plot(medians_x, medians_y, color=style["color"], lw=2, marker=style["marker"], ms=6,
              markeredgecolor="white", markeredgewidth=1, zorder=3, label=label)
    if direct_label:
        axes.annotate(label, (medians_x[-1], medians_y[-1]), xytext=(7, 0), textcoords="offset points",
                      va="center", color=TEXT_COLOR, fontsize=8)


def time_axis(axes, axis: str = "x", target_ticks: int = 6) -> None:
    """
    Lineare Zeitachse (Werte in s) mit runden Schritten und EINER Einheit für die ganze Achse:
    s bis 5 min Spannweite, min bis 5 h, darüber h. Erst nach dem Zeichnen und Setzen der
    Achsengrenzen aufrufen.
    """
    target = axes.xaxis if axis == "x" else axes.yaxis
    lower, upper = axes.get_xlim() if axis == "x" else axes.get_ylim()
    span = abs(upper - lower)
    unit, factor = TIME_UNITS[0] if span <= 300 else TIME_UNITS[1] if span <= 5 * 3600 else TIME_UNITS[2]
    step = next((step for step in NICE_STEPS if span / factor / step <= target_ticks), NICE_STEPS[-1])
    target.set_major_locator(MultipleLocator(step * factor))
    target.set_major_formatter(FuncFormatter(
        lambda value, _: decimal_comma(f"{round(value / factor, 6):g} {unit}")))


def log_seconds_axis(axes, axis: str = "y") -> None:
    """Logarithmische Zeitachse, beschriftet in s/min/h, ohne Beschriftung der Zwischenstriche."""
    target = axes.yaxis if axis == "y" else axes.xaxis
    (axes.set_yscale if axis == "y" else axes.set_xscale)("log")
    target.set_major_formatter(SECONDS_FORMATTER)
    target.set_minor_formatter(NullFormatter())


def legend_above(axes, columns: int = 4, **options):
    """Legende in einer Zeile über der Zeichenfläche; Punktsymbole einheitlich groß."""
    legend = axes.legend(loc="lower left", bbox_to_anchor=(0, 1.02), ncol=columns, borderaxespad=0,
                         handlelength=1.8, columnspacing=1.4, **options)
    uniform_legend_markers(legend)
    return legend


def uniform_legend_markers(legend, size: float = 24) -> None:
    """Streupunkte in der Legende gleich groß und deckend (im Diagramm sind sie oft winzig/transparent)."""
    for handle in legend.legend_handles:
        if hasattr(handle, "set_sizes"):
            handle.set_sizes([size])
            handle.set_alpha(1)


# --------------------------------------------------------------------------- #
# LaTeX
# --------------------------------------------------------------------------- #

@dataclass
class LatexTable:
    """
    Inhalt einer booktabs-Tabelle. header/body sind fertige Zeilen ohne Zeilenende-Befehl;
    Zeilen wie \\midrule werden unverändert übernommen.
    """
    columns: str
    header: list[str]
    body: list[str]
    caption: str
    label: str


def write_latex_table(path: Path, table: LatexTable, sources: list[Path], generator: str) -> None:
    """Schreibt table als LaTeX-Datei; die Quelldateien stehen als Kommentar in der ersten Zeile."""
    def line(text: str) -> str:
        return text if text.startswith("\\") and text.rstrip().endswith("rule") else f"{text} \\\\"

    lines = [
        f"% erzeugt von {generator} aus: " + ", ".join(source.name for source in sources),
        "\\begin{table}[htbp]",
        "\\centering",
        "\\small",
        f"\\begin{{tabular}}{{{table.columns}}}",
        "\\toprule",
        *(line(text) for text in table.header),
        "\\midrule",
        *(line(text) for text in table.body),
        "\\bottomrule",
        "\\end{tabular}",
        f"\\caption{{{table.caption}}}",
        f"\\label{{{table.label}}}",
        "\\end{table}",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  {path}")
