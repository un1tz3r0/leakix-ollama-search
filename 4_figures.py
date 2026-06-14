#!.venv/bin/python3
"""Generate publication-ready bar charts and tables (PNG) from scan results.

Intended for embedding in articles/blog posts that only accept standard image
uploads. Each category (family / quant / params / context) produces one bar
chart and one styled table, both written as PNG to the output directory.

Default theme is light (black-on-white) to suit Medium/Substack. Pass
--theme dark to match the HTML report.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import click
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from great_tables import GT, html as gt_html, loc, style

from report_html import (
    CONTEXT_BINS_PER_OCTAVE_CHOICES,
    PARAM_BINS_PER_DECADE_CHOICES,
    THEME_CHOICES,
    _bucket_aggregate,
    _fmt_context,
    _fmt_params,
    make_context_buckets,
    make_param_buckets,
)


def _load_report_logic():
    """Pull aggregate() from 3_report.py (numeric filename can't be imported normally)."""
    spec = importlib.util.spec_from_file_location(
        "report_logic", Path(__file__).parent / "3_report.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MPL_THEMES: dict[str, dict] = {
    "dark": {
        "rc": {
            "figure.facecolor": "#0f1115",
            "axes.facecolor": "#161a22",
            "axes.edgecolor": "#262c39",
            "axes.labelcolor": "#e6e8ec",
            "axes.titlecolor": "#e6e8ec",
            "text.color": "#e6e8ec",
            "xtick.color": "#8a93a6",
            "ytick.color": "#8a93a6",
            "grid.color": "#262c39",
            "savefig.facecolor": "#0f1115",
            "font.family": "sans-serif",
        },
        "bar_install": "#6ea8ff",
        "bar_running": "#c084fc",
        "text_value": "#e6e8ec",
    },
    "light": {
        "rc": {
            "figure.facecolor": "#ffffff",
            "axes.facecolor": "#ffffff",
            "axes.edgecolor": "#9ca3af",
            "axes.labelcolor": "#1a1d23",
            "axes.titlecolor": "#1a1d23",
            "text.color": "#1a1d23",
            "xtick.color": "#374151",
            "ytick.color": "#374151",
            "grid.color": "#e4e8ef",
            "savefig.facecolor": "#ffffff",
            "font.family": "sans-serif",
        },
        "bar_install": "#2563eb",
        "bar_running": "#a21caf",
        "text_value": "#1a1d23",
    },
}


GT_THEMES: dict[str, dict] = {
    "dark": {
        "table_background_color": "#161a22",
        "table_font_color": "#e6e8ec",
        "heading_background_color": "#1d222d",
        "heading_title_font_size": "18px",
        "heading_subtitle_font_size": "12px",
        "column_labels_background_color": "#1d222d",
        "column_labels_font_weight": "bold",
        "column_labels_font_size": "11px",
        "table_border_top_color": "#262c39",
        "table_border_bottom_color": "#262c39",
        "table_body_border_top_color": "#262c39",
        "table_body_border_bottom_color": "#262c39",
        "row_group_background_color": "#1d222d",
        "stub_background_color": "#161a22",
        "table_font_size": "13px",
        "data_row_padding": "6px",
    },
    "light": {
        "table_background_color": "#ffffff",
        "table_font_color": "#1a1d23",
        "heading_background_color": "#f8f9fb",
        "heading_title_font_size": "18px",
        "heading_subtitle_font_size": "12px",
        "column_labels_background_color": "#f3f4f6",
        "column_labels_font_weight": "bold",
        "column_labels_font_size": "11px",
        "table_border_top_color": "#d1d5db",
        "table_border_bottom_color": "#d1d5db",
        "table_body_border_top_color": "#e5e7eb",
        "table_body_border_bottom_color": "#e5e7eb",
        "table_font_size": "13px",
        "data_row_padding": "6px",
    },
}


def _flat_df(rows: list[dict], key: str) -> pd.DataFrame:
    """One row per distinct value of rows[i][key]."""
    groups: dict[str, dict] = {}
    for r in rows:
        v = r.get(key)
        if not isinstance(v, str) or not v:
            v = "—"
        g = groups.setdefault(v, {"label": v, "models": 0, "installed": 0, "running": 0})
        g["models"] += 1
        g["installed"] += r["installed"]
        g["running"] += r["running"]
    return pd.DataFrame(groups.values())


def _bucket_df(
    rows: list[dict],
    key: str,
    buckets: list,
    fmt_fn,
    id_prefix: str,
) -> pd.DataFrame:
    bs = _bucket_aggregate(rows, key, buckets, fmt_fn, id_prefix=id_prefix)
    return pd.DataFrame(
        [{"label": b["label"], "models": b["models"], "installed": b["installed"], "running": b["running"]} for b in bs]
    )


def _make_bar_chart(
    df: pd.DataFrame,
    title: str,
    xlabel: str,
    out: Path,
    theme: str,
    top_n: int,
    preserve_order: bool,
    *,
    dpi: int = 150,
    fig_width: float = 9.0,
    row_height: float = 0.42,
    font_scale: float = 1.0,
    bar_scale: float = 1.0,
    title_pad: float = 14.0,
    tick_pad: float = 4.0,
    value_label_offset: float = 0.01,
    layout_pad: float = 1.08,
    bar_install_color: str | None = None,
    bar_running_color: str | None = None,
    text_value_color: str | None = None,
) -> None:
    if df.empty:
        return
    th = dict(MPL_THEMES[theme])
    if bar_install_color:
        th["bar_install"] = bar_install_color
    if bar_running_color:
        th["bar_running"] = bar_running_color
    if text_value_color:
        th["text_value"] = text_value_color
    if preserve_order:
        plot_df = df.copy()
    else:
        plot_df = df.sort_values("installed", ascending=False).head(top_n)
    plot_df = plot_df.iloc[::-1].reset_index(drop=True)

    fig_height = max(3.0, row_height * len(plot_df) + 1.4)
    fs = font_scale
    with plt.rc_context(th["rc"]):
        fig, ax = plt.subplots(figsize=(fig_width, fig_height))
        y = list(range(len(plot_df)))
        ax.barh(
            y,
            plot_df["installed"],
            color=th["bar_install"],
            height=0.72 * bar_scale,
            label="Install events",
            zorder=2,
        )
        if plot_df["running"].sum() > 0:
            ax.barh(
                y,
                plot_df["running"],
                color=th["bar_running"],
                height=0.42 * bar_scale,
                label="Running",
                zorder=3,
            )
        ax.set_yticks(y)
        ax.set_yticklabels(plot_df["label"].astype(str).tolist(), fontsize=10 * fs)
        ax.set_title(title, fontsize=15 * fs, fontweight="bold", pad=title_pad, loc="left")
        ax.set_xlabel("Count", fontsize=10 * fs)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.tick_params(axis="x", labelsize=9 * fs, pad=tick_pad)
        ax.tick_params(axis="y", pad=tick_pad)
        ax.grid(axis="x", alpha=0.35, linewidth=0.5, zorder=1)
        ax.legend(loc="lower right", frameon=False, fontsize=10 * fs)
        xmax = plot_df["installed"].max() or 1
        for i, v in enumerate(plot_df["installed"]):
            ax.text(
                v + xmax * value_label_offset,
                i,
                f"{int(v):,}",
                va="center",
                fontsize=9 * fs,
                color=th["text_value"],
            )
        ax.set_xlim(0, xmax * (1.0 + value_label_offset * 12))
        fig.tight_layout(pad=layout_pad)
        fmt = out.suffix.lstrip(".")
        fig.savefig(out, dpi=dpi, bbox_inches="tight", format=fmt)
        plt.close(fig)


def _make_gt_table(
    df: pd.DataFrame,
    title: str,
    subtitle: str,
    label_col: str,
    out: Path,
    theme: str,
    top_n: int,
    preserve_order: bool,
    *,
    table_scale: float = 2.0,
    table_accent_color: str | None = None,
    models_col_label: str = "Models",
) -> None:
    if df.empty:
        return
    if preserve_order:
        view = df.copy()
    else:
        view = df.sort_values("installed", ascending=False).head(top_n).reset_index(drop=True)

    total_installed = int(view["installed"].sum())
    total_running = int(view["running"].sum())
    total_models = int(view["models"].sum())

    if table_accent_color:
        palette = ["#dbeafe" if theme == "light" else "#1e3a8a", table_accent_color]
    else:
        palette = ["#dbeafe", "#2563eb"] if theme == "light" else ["#1e3a8a", "#6ea8ff"]

    g = (
        GT(view.rename(columns={"label": label_col, "models": models_col_label, "installed": "Install events", "running": "Running"}))
        .tab_header(title=title, subtitle=subtitle)
        .tab_source_note(
            source_note=f"Totals shown: {total_models:,} models · "
            f"{total_installed:,} install events · {total_running:,} running"
        )
        .fmt_number(columns=[models_col_label, "Install events", "Running"], decimals=0, use_seps=True)
        .data_color(
            columns=["Install events"],
            palette=palette,
        )
        .cols_align(align="right", columns=[models_col_label, "Install events", "Running"])
        .tab_options(**GT_THEMES[theme])
    )
    g.save(str(out), web_driver="chrome", scale=table_scale)


def _geo_df(input_file: Path, geo_db: Path) -> pd.DataFrame:
    """Aggregate install/running events by country using a MaxMind GeoLite2 Country .mmdb."""
    import geoip2.database
    import geoip2.errors

    ip_installed: dict[str, int] = {}
    ip_running: dict[str, int] = {}

    with input_file.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, list) or len(rec) != 2:
                continue
            _, value = rec
            if not isinstance(value, list) or len(value) != 3:
                continue
            list_servers, ps_servers, _ = value
            for ip in (list_servers or []):
                ip_installed[ip] = ip_installed.get(ip, 0) + 1
            for ip in (ps_servers or []):
                ip_running[ip] = ip_running.get(ip, 0) + 1

    all_ips = set(ip_installed) | set(ip_running)
    country_data: dict[str, dict] = {}

    with geoip2.database.Reader(str(geo_db)) as reader:
        for ip in all_ips:
            try:
                rec = reader.country(ip)
                label = rec.country.name or "Unknown"
            except (geoip2.errors.AddressNotFoundError, ValueError):
                label = "Unknown"
            g = country_data.setdefault(label, {"label": label, "installed": 0, "running": 0, "models": 0})
            g["installed"] += ip_installed.get(ip, 0)
            g["running"] += ip_running.get(ip, 0)
            g["models"] += 1

    if not country_data:
        return pd.DataFrame(columns=["label", "installed", "running", "models"])
    return pd.DataFrame(list(country_data.values()))


@click.command()
@click.option(
    "--input",
    "-i",
    "input_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=Path("scan-results.jsonl"),
    show_default=True,
    help="Per-model aggregation JSONL produced by 2_scan.py.",
)
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(file_okay=False, path_type=Path),
    default=Path("figures"),
    show_default=True,
    help="Directory to write PNG figures into (created if missing).",
)
@click.option(
    "--theme",
    type=click.Choice(list(THEME_CHOICES)),
    default="light",
    show_default=True,
    help="Color theme. Light is recommended for article embedding.",
)
@click.option(
    "--top-n",
    type=int,
    default=15,
    show_default=True,
    help="Top-N rows to show in unbucketed charts/tables (family, quant).",
)
@click.option(
    "--param-bins-per-decade",
    type=click.Choice([str(c) for c in PARAM_BINS_PER_DECADE_CHOICES]),
    default="2",
    show_default=True,
)
@click.option(
    "--context-bins-per-octave",
    type=click.Choice([str(c) for c in CONTEXT_BINS_PER_OCTAVE_CHOICES]),
    default="4",
    show_default=True,
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["png", "svg", "pdf"]),
    default="png",
    show_default=True,
    help="Output format for bar charts. Tables always render as PNG.",
)
@click.option(
    "--dpi",
    type=int,
    default=150,
    show_default=True,
    help="PNG output DPI (ignored for svg/pdf).",
)
@click.option(
    "--fig-width",
    type=float,
    default=9.0,
    show_default=True,
    help="Bar chart figure width in inches.",
)
@click.option(
    "--row-height",
    type=float,
    default=0.42,
    show_default=True,
    help="Figure height allocated per bar row, in inches. Lower = more compact.",
)
@click.option(
    "--font-scale",
    type=float,
    default=1.0,
    show_default=True,
    help="Multiply all bar chart font sizes by this factor.",
)
@click.option(
    "--bar-scale",
    type=float,
    default=1.0,
    show_default=True,
    help="Multiply bar thickness by this factor (1.0 = full-slot bars).",
)
@click.option(
    "--table-scale",
    type=float,
    default=2.0,
    show_default=True,
    help="Pixel density scale for table PNGs (2.0 = 2×/retina).",
)
@click.option(
    "--title-pad",
    type=float,
    default=14.0,
    show_default=True,
    help="Padding (points) between the chart title and the plot area.",
)
@click.option(
    "--tick-pad",
    type=float,
    default=4.0,
    show_default=True,
    help="Padding (points) between axis tick labels and the axis line.",
)
@click.option(
    "--value-label-offset",
    type=float,
    default=0.01,
    show_default=True,
    help="Fraction of x-axis range used as gap between bar end and its numeric label.",
)
@click.option(
    "--layout-pad",
    type=float,
    default=1.08,
    show_default=True,
    help="Padding passed to tight_layout (fractional font-size units; 1.08 is matplotlib default).",
)
@click.option(
    "--bar-install-color",
    default=None,
    metavar="COLOR",
    help="Override bar color for install-event bars (any matplotlib color string, e.g. '#e63946' or 'tomato').",
)
@click.option(
    "--bar-running-color",
    default=None,
    metavar="COLOR",
    help="Override bar color for running-instance bars.",
)
@click.option(
    "--text-value-color",
    default=None,
    metavar="COLOR",
    help="Override color of the numeric labels printed beside each bar.",
)
@click.option(
    "--table-accent-color",
    default=None,
    metavar="COLOR",
    help="Override the high-end color of the install-events heat gradient in tables (hex or CSS color).",
)
@click.option(
    "--geo-db",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    metavar="MMDB",
    help="Path to a MaxMind GeoLite2 Country .mmdb file. When provided, produces geo_bars and geo_table outputs.",
)
def main(
    input_file: Path,
    output_dir: Path,
    theme: str,
    top_n: int,
    param_bins_per_decade: str,
    context_bins_per_octave: str,
    output_format: str,
    dpi: int,
    fig_width: float,
    row_height: float,
    font_scale: float,
    bar_scale: float,
    title_pad: float,
    tick_pad: float,
    value_label_offset: float,
    layout_pad: float,
    table_scale: float,
    bar_install_color: str | None,
    bar_running_color: str | None,
    text_value_color: str | None,
    table_accent_color: str | None,
    geo_db: Path | None,
) -> None:
    report_logic = _load_report_logic()
    rows, _, _ = report_logic.aggregate(input_file, verbose=False)
    output_dir.mkdir(parents=True, exist_ok=True)

    pbd = int(param_bins_per_decade)
    cbo = int(context_bins_per_octave)

    targets = [
        (
            "family",
            _flat_df(rows, "family"),
            "Installed models by family",
            "Family",
            f"Top {top_n} families by install events",
            False,
        ),
        (
            "quant",
            _flat_df(rows, "quant"),
            "Installed models by quantization",
            "Quantization",
            f"Top {top_n} quantization levels by install events",
            False,
        ),
        (
            "params",
            _bucket_df(rows, "params_n", make_param_buckets(pbd), _fmt_params, "p"),
            "Installed models by parameter size",
            "Parameter range",
            f"Log10-spaced bins, {pbd}/decade",
            True,
        ),
        (
            "context",
            _bucket_df(rows, "context", make_context_buckets(cbo), _fmt_context, "c"),
            "Installed models by context window",
            "Context range",
            f"Log2-spaced bins, {cbo}/octave",
            True,
        ),
    ]

    for slug, df, title, label_col, subtitle, preserve_order in targets:
        if df.empty:
            click.echo(f"  skip {slug} (no data)")
            continue
        chart_path = output_dir / f"{slug}_bars.{output_format}"
        table_path = output_dir / f"{slug}_table.png"
        _make_bar_chart(
            df, title, label_col, chart_path, theme, top_n, preserve_order,
            dpi=dpi, fig_width=fig_width, row_height=row_height,
            font_scale=font_scale, bar_scale=bar_scale,
            title_pad=title_pad, tick_pad=tick_pad,
            value_label_offset=value_label_offset, layout_pad=layout_pad,
            bar_install_color=bar_install_color,
            bar_running_color=bar_running_color,
            text_value_color=text_value_color,
        )
        click.echo(f"  wrote {chart_path}")
        _make_gt_table(
            df, title, subtitle, label_col, table_path, theme, top_n, preserve_order,
            table_scale=table_scale,
            table_accent_color=table_accent_color,
        )
        click.echo(f"  wrote {table_path}")

    if geo_db is not None:
        click.echo("  building geo data...")
        geo_df = _geo_df(input_file, geo_db)
        if geo_df.empty:
            click.echo("  skip geo (no data resolved)")
        else:
            chart_path = output_dir / f"geo_bars.{output_format}"
            table_path = output_dir / "geo_table.png"
            _make_bar_chart(
                geo_df, "Ollama hosts by country", "Country", chart_path, theme, top_n, False,
                dpi=dpi, fig_width=fig_width, row_height=row_height,
                font_scale=font_scale, bar_scale=bar_scale,
                title_pad=title_pad, tick_pad=tick_pad,
                value_label_offset=value_label_offset, layout_pad=layout_pad,
                bar_install_color=bar_install_color,
                bar_running_color=bar_running_color,
                text_value_color=text_value_color,
            )
            click.echo(f"  wrote {chart_path}")
            _make_gt_table(
                geo_df, "Ollama hosts by country",
                f"Top {top_n} countries by install events",
                "Country", table_path, theme, top_n, False,
                table_scale=table_scale,
                table_accent_color=table_accent_color,
                models_col_label="Hosts",
            )
            click.echo(f"  wrote {table_path}")


if __name__ == "__main__":
    main()
