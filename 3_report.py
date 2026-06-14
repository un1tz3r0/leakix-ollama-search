#!.venv/bin/python3

import json
from collections import defaultdict
from pathlib import Path
from typing import Callable

import click
from rich.console import Console
from rich.table import Table
import time

from report_html import (
    PARAM_BINS_PER_DECADE_CHOICES,
    CONTEXT_BINS_PER_OCTAVE_CHOICES,
    THEME_CHOICES,
    _fmt_context as _shared_fmt_context,
    render_html,
)

def iter_records(path: Path):
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def extract_stats(info: object) -> dict:
    if not isinstance(info, dict):
        return {}
    details = info.get("details") if isinstance(info.get("details"), dict) else {}
    model_info = info.get("model_info") if isinstance(info.get("model_info"), dict) else {}

    family = _clean_str(details.get("family"))
    params = _clean_str(details.get("parameter_size"))
    quant = _clean_str(details.get("quantization_level"))

    context = None
    arch = model_info.get("general.architecture")
    if isinstance(arch, str):
        ctx_val = model_info.get(f"{arch}.context_length")
        if isinstance(ctx_val, (int, float)):
            context = int(ctx_val)

    return {
        "family": family,
        "params": params,
        "params_n": _parse_size(params),
        "quant": quant,
        "context": context,
    }


def aggregate(path: Path, verbose: bool = True, status_interval: float = 3.0) -> tuple[list[dict], set[str], set[str]]:
    rows: list[dict] = []
    all_list_hosts: set[str] = set()
    all_ps_hosts: set[str] = set()
    start_time: float = time.monotonic()
    last_status_time: float = time.monotonic()
    
    for rec in iter_records(path):
        if not isinstance(rec, list) or len(rec) != 2:
            continue
        name, value = rec
        if not isinstance(name, str) or not isinstance(value, list) or len(value) != 3:
            continue
        list_servers, ps_servers, info = value
        list_servers = list_servers if isinstance(list_servers, list) else []
        ps_servers = ps_servers if isinstance(ps_servers, list) else []
        all_list_hosts.update(list_servers)
        all_ps_hosts.update(ps_servers)
        stats = extract_stats(info)
        rows.append(
            {
                "name": name,
                "installed": len(list_servers),
                "running": len(ps_servers),
                "has_info": isinstance(info, dict),
                **stats,
            }
        )
        if verbose and time.monotonic() > last_status_time + status_interval:
            print(f"aggregate({path}): read {len(rows)} rows, {len(all_list_hosts)} list hosts, {len(all_ps_hosts)} ps hosts")
            last_status_time = time.monotonic()

    print(f"aggregate({path}): finished!\n\telapsed time: {time.monotonic() - start_time}s\n\tread: {len(rows)} rows\n\tfound:\n\t\t{len(all_list_hosts)} list hosts\n\t\t{len(all_ps_hosts)} ps hosts")
    return rows, all_list_hosts, all_ps_hosts


def render_table(
    title: str,
    rows: list[dict],
    limit: int | None,
    sort_by: str,
    fold_overflow: bool = False,
) -> Table:
    key = {
        "installed": lambda r: (-r["installed"], -r["running"], r["name"]),
        "running": lambda r: (-r["running"], -r["installed"], r["name"]),
        "name": lambda r: (r["name"], -r["installed"], -r["running"]),
        "params": lambda r: (-(_param_sort_key(r["params"])), -r["installed"], r["name"]),
        "context": lambda r: (-(r["context"] or 0), -r["installed"], r["name"]),
    }[sort_by]
    rows = sorted(rows, key=key)
    if limit is not None:
        rows = rows[:limit]

    table = Table(title=title, expand=True)
    table.add_column("Model", overflow="fold" if fold_overflow else None)
    table.add_column("Hosts installed", justify="right", style="cyan")
    table.add_column("Hosts running", justify="right", style="magenta")
    table.add_column("Family", style="green")
    table.add_column("Params", justify="right")
    table.add_column("Quant", style="yellow")
    table.add_column("Context", justify="right")
    for r in rows:
        table.add_row(
            r["name"],
            str(r["installed"]),
            str(r["running"]) if r["running"] else "-",
            (r["family"] or "-") if "family" in r.keys() else "-",
            (_fmt_params(r["params"]) if r["params"] else "-") if "params" in r.keys() else "-",
            (r["quant"] or "-") if "quant" in r.keys() else "-",
            (_fmt_context(r["context"])) if "context" in r.keys() else "-"
        )
    return table


_fmt_context = _shared_fmt_context


_SIZE_SUFFIXES = {"K": 1_000, "M": 1_000_000, "G": 1_000_000_000, "B": 1_000_000_000, "T"	: 1_000_000_000_000}


def _clean_str(v: object) -> str | None:
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v or None


def _parse_size(s: str | int | float | None) -> int | None:
    """Normalize values like '3.2B', '134.52M', '8k', 32768 to a plain integer."""
    if isinstance(s, bool):
        return None
    if isinstance(s, int):
        return s
    if isinstance(s, float):
        return int(s)
    if not isinstance(s, str):
        return None
    s = s.strip()
    if not s:
        return None
    mult = 1
    num = s
    unit = s[-1].upper()
    if unit in _SIZE_SUFFIXES:
        mult = _SIZE_SUFFIXES[unit]
        num = s[:-1]
    try:
        return int(float(num) * mult)
    except ValueError:
        return None


def _param_sort_key(s: str | None) -> float:
    """Best-effort numeric weight from strings like '3.2B', '134.52M', '7.6B'."""
    n = _parse_size(s)
    return float(n) if n is not None else 0.0


def _fmt_params(n: int | None) -> str:
    if n is None:
        return "-"
    n = _param_sort_key(n)
    for thresh, suffix in ((1_000_000_000_000, "T"), (1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if n >= thresh:
            v = n / thresh
            return f"{v:.2f}".rstrip("0").rstrip(".") + suffix
    return str(n)


def aggregate_by(
    rows: list[dict],
    key_fn: Callable[[dict], object],
) -> list[dict]:
    """Bucket rows1 by key_fn(row), summing installed/running and counting models."""
    groups: dict[object, dict] = defaultdict(lambda: {"installed": 0, "running": 0, "models": 0})
    for r in rows:
        k = key_fn(r)
        g = groups[k]
        g["installed"] += r["installed"]
        g["running"] += r["running"]
        g["models"] += 1
    return [{"key": k, **v} for k, v in groups.items()]


def render_group_table(
    title: str,
    group_label: str,
    groups: list[dict],
    display_fn: Callable[[object], str],
    sort_key_fn: Callable[[dict], object] | None = None,
    limit: int | None = None,
) -> Table:
    sort_fn = sort_key_fn or (lambda g: (-g["installed"], -g["running"], display_fn(g["key"])))
    ordered = sorted(groups, key=sort_fn)
    if limit is not None:
        ordered = ordered[:limit]

    table = Table(title=title, expand=True)
    table.add_column(group_label, style="green")
    table.add_column("Models", justify="right")
    table.add_column("Install events", justify="right", style="cyan")
    table.add_column("Run events", justify="right", style="magenta")
    for g in ordered:
        table.add_row(
            display_fn(g["key"]),
            str(g["models"]),
            str(g["installed"]),
            str(g["running"]) if g["running"] else "-",
        )
    return table


def write_jsonl(path: Path, rows: list[dict]) -> None:
    rows = sorted(rows, key=lambda r: r["name"])
    with path.open("w") as f:
        for r in rows:
            f.write(
                json.dumps(
                    {
                        "model": r["name"],
                        "hosts_installed": r["installed"],
                        "hosts_running": r["running"],
                        "family": r["family"] if "family" in r.keys() else None,
                        "parameter_size": r["params"] if "params" in r.keys() else None,
                        "quantization": r["quant"] if "quant" in r.keys() else None,
                        "context_length": r["context"] if "context" in r.keys() else None
                    }
                )
                + "\n"
            )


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
    "--limit",
    "-n",
    type=int,
    default=50,
    show_default=True,
    help="Show only the top N rows (0 for all).",
)
@click.option(
    "--sort-by",
    type=click.Choice(["installed", "running", "name", "params", "context"]),
    default="installed",
    show_default=True,
    help="Sort the report by this column.",
)
@click.option(
    "--export",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Optional path to write the full aggregated report as JSONL.",
)
@click.option(
    "--html",
    "html_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Optional path to write a self-contained HTML report with sortable tables.",
)
@click.option(
    "--param-bins-per-decade",
    type=click.Choice([str(c) for c in PARAM_BINS_PER_DECADE_CHOICES]),
    default="2",
    show_default=True,
    help="Bin granularity for the parameter-size histogram (log10-spaced).",
)
@click.option(
    "--context-bins-per-octave",
    type=click.Choice([str(c) for c in CONTEXT_BINS_PER_OCTAVE_CHOICES]),
    default="4",
    show_default=True,
    help="Bin granularity for the context-window histogram (log2-spaced).",
)
@click.option(
    "--theme",
    type=click.Choice(list(THEME_CHOICES)),
    default="dark",
    show_default=True,
    help="Color theme for the HTML report.",
)
@click.option(
    "--install-threshold",
    type=int,
    default=20,
    show_default=True,
    help="Models with fewer installs than this are hidden behind a 'Show all…' button in the HTML table.",
)
@click.option(
    "--repo-url",
    type=str,
    default=None,
    help="If set, link to this repo URL in the HTML report header (e.g. https://github.com/foo/bar).",
)
def main(
    input_file: Path,
    limit: int,
    sort_by: str,
    export: Path | None,
    html_file: Path | None,
    param_bins_per_decade: str,
    context_bins_per_octave: str,
    theme: str,
    install_threshold: int,
    repo_url: str | None,
) -> None:
    param_bins_per_decade_n = int(param_bins_per_decade)
    context_bins_per_octave_n = int(context_bins_per_octave)
    console = Console()
    rows, list_hosts, ps_hosts = aggregate(input_file)

    total_installed = sum(r["installed"] for r in rows)
    total_running = sum(r["running"] for r in rows)
    with_info = sum(1 for r in rows if r["has_info"])

    console.print(f"[bold cyan]Input:[/]              {input_file}")
    console.print(f"[bold cyan]Unique models:[/]      {len(rows)}")
    console.print(f"[bold cyan]Models w/ info:[/]     {with_info}")
    console.print(f"[bold cyan]Hosts w/ list:[/]      {len(list_hosts)}")
    console.print(f"[bold cyan]Hosts w/ ps:[/]        {len(ps_hosts)}")
    console.print(
        f"[bold cyan]Install events:[/]     {total_installed}  "
        f"[bold cyan]Run events:[/] {total_running}"
    )
    console.print()

    table = render_table(
        title=f"Models by host count (sorted by {sort_by})",
        rows=rows,
        limit=None if limit == 0 else limit,
        sort_by=sort_by,
    )
    console.print(table)

    console.print()
    console.print(render_group_table(
        title="Installed models by family",
        group_label="Family",
        groups=aggregate_by(rows, lambda r: r.get("family")),
        display_fn=lambda v: v if isinstance(v, str) and v else "-",
    ))
    console.print()
    console.print(render_group_table(
        title="Installed models by quantization",
        group_label="Quantization",
        groups=aggregate_by(rows, lambda r: r.get("quant")),
        display_fn=lambda v: v if isinstance(v, str) and v else "-",
    ))
    console.print()
    console.print(render_group_table(
        title="Installed models by parameter size",
        group_label="Params",
        groups=aggregate_by(rows, lambda r: r.get("params_n")),
        display_fn=_fmt_params,
        sort_key_fn=lambda g: (-(g["key"] or 0), -g["installed"]),
    ))
    console.print()
    console.print(render_group_table(
        title="Installed models by context window",
        group_label="Context",
        groups=aggregate_by(rows, lambda r: r.get("context")),
        display_fn=_fmt_context,
        sort_key_fn=lambda g: (-(g["key"] or 0), -g["installed"]),
    ))

    if export is not None:
        write_jsonl(export, rows)
        console.print(f"\n[dim]Wrote full report to {export}[/]")

    if html_file is not None:
        html_file.write_text(
            render_html(
                rows,
                list_hosts,
                ps_hosts,
                input_file,
                param_bins_per_decade=param_bins_per_decade_n,
                context_bins_per_octave=context_bins_per_octave_n,
                theme=theme,
                install_threshold=install_threshold,
                repo_url=repo_url,
            )
        )
        console.print(f"[dim]Wrote HTML report to {html_file}[/]")


if __name__ == "__main__":
    main()
