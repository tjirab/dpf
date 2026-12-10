"""Rich terminal rendering, interactive prompts, output helpers, and exit codes."""

from __future__ import annotations

import functools
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import click
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.syntax import Syntax
from rich.table import Table

from dpf.engine import resolve_workspace
from dpf.models import LoadedProduct, PlatformConfig
from dpf.plugins import DiscoveredPlugin
from dpf.policy import validate_workspace
from dpf.runner import DoctorCheck
from dpf.synthesizer import SyncAction, SyncActionKind, check_managed_drift

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_VALIDATION_ERROR = 2

OutputFormat = Literal["table", "json", "txt"]

_PRODUCT_ARG_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)$")


def with_output_options(func: Callable[..., Any]) -> Callable[..., Any]:
    """Attach consistent `-o/--output [table|json|txt]` and `--json` flags."""

    @click.option("--json", "as_json", is_flag=True, help="Shortcut for --output json.")
    @click.option(
        "-o",
        "--output",
        "output_fmt",
        type=click.Choice(["table", "json", "txt"]),
        default="table",
        show_default=True,
        help="Output format.",
    )
    @functools.wraps(func)
    def wrapper(*args: Any, output_fmt: str, as_json: bool, **kwargs: Any) -> Any:
        fmt: OutputFormat = "json" if as_json else output_fmt  # type: ignore[assignment]
        return func(*args, output_format=fmt, **kwargs)

    return wrapper


def emit_json(payload: Any) -> None:
    """Print structured JSON to stdout."""
    click.echo(json.dumps(payload, indent=2))


def emit_txt(rows: list[list[str]]) -> None:
    """Print plain tab-delimited lines for shell/script consumption."""
    for row in rows:
        click.echo("\t".join(row))


def should_prompt(interactive: bool | None, *, json_output: bool = False) -> bool:
    """Return True when interactive guided prompts should run."""
    if json_output:
        return False
    if interactive is not None:
        return interactive
    return sys.stdin.isatty()


def render_diff(console: Console, diff_text: str) -> None:
    """Render colorized unified diff output."""
    if diff_text.strip():
        console.print(Syntax(diff_text.rstrip(), "diff", theme="ansi_dark"))


def _render_status_panel(
    console: Console, title: str, lines: list[str], hint: str, *, border_style: str
) -> None:
    body = "\n".join(lines)
    if hint:
        body += f"\n\n[bold yellow]Hint:[/bold yellow] {hint}"
    console.print(Panel(body, title=title, border_style=border_style, expand=False))


def render_error_panel(console: Console, title: str, lines: list[str], hint: str) -> None:
    """Render an actionable red error panel with recovery guidance."""
    _render_status_panel(console, title, lines, hint, border_style="red")


def render_warning_panel(console: Console, title: str, lines: list[str], hint: str) -> None:
    """Render a yellow warning panel with cleanup guidance."""
    _render_status_panel(console, title, lines, hint, border_style="yellow")


def _make_table(title: str, columns: list[tuple[str, bool]]) -> Table:
    table = Table(title=title)
    for idx, (col_name, no_wrap) in enumerate(columns):
        style = "bold cyan" if idx == 0 else None
        table.add_column(col_name, style=style, no_wrap=no_wrap)
    return table


def render_status_table(
    console: Console, platform_name: str, prod_engine: str, rows: list[dict[str, Any]]
) -> None:
    """Render a summary table of all data products in the monorepo."""
    table = _make_table(
        f"dpf status — {platform_name} (prodEngine={prod_engine})",
        [
            ("Product", True),
            ("Owner", False),
            ("Capabilities", False),
            ("Mode", True),
            ("Drift", True),
            ("Policy", True),
        ],
    )

    for row in rows:
        mode_str = "[green]managed[/green]" if row["managed"] else "[yellow]ejected[/yellow]"
        if not row["managed"]:
            drift_str = "[dim]n/a[/dim]"
        elif row["drift_count"] == 0:
            drift_str = "[green]clean[/green]"
        else:
            drift_str = f"[red]{row['drift_count']} drifted[/red]"

        policy_str = (
            "[green]ok[/green]"
            if row["policy_count"] == 0
            else f"[red]{row['policy_count']} error(s)[/red]"
        )
        caps = " -> ".join(row["capabilities"])
        table.add_row(row["product"], row["owner"], caps, mode_str, drift_str, policy_str)

    console.print(table)


def render_doctor_table(console: Console, checks: list[DoctorCheck]) -> None:
    """Render `dpf doctor` check results as a Rich table."""
    table = _make_table(
        "dpf doctor",
        [("Check", True), ("Status", True), ("Detail", False), ("Hint", False)],
    )
    for chk in checks:
        status = "[green]OK[/green]" if chk.ok else "[red]FAIL[/red]"
        table.add_row(chk.name, status, chk.detail, chk.hint)
    console.print(table)


def render_plugins_table(console: Console, items: list[DiscoveredPlugin]) -> None:
    """Render `dpf plugins` using the standard Rich table layout."""
    table = _make_table(
        "dpf plugins",
        [("Name", True), ("Group", True), ("Source", False)],
    )
    for item in items:
        table.add_row(item.name, item.group, item.source)
    console.print(table)


def render_affected_table(console: Console, products: list[str]) -> None:
    """Render `dpf affected` using the standard Rich table layout."""
    if not products:
        console.print("[dim]No affected data products.[/dim]")
        return
    table = _make_table(
        "dpf affected",
        [("Product", True), ("Scope", False)],
    )
    for product in products:
        table.add_row(product, "impacted")
    console.print(table)


def render_sync_table(console: Console, actions: list[SyncAction], *, dry_run: bool) -> None:
    """Render pending or applied `dpf sync` actions as a Rich table."""
    changed = [a for a in actions if a.kind != SyncActionKind.UNCHANGED]
    if not changed:
        return
    title = "dpf sync (dry-run)" if dry_run else "dpf sync"
    table = _make_table(
        title,
        [("Path", False), ("Action", True), ("Ownership", True)],
    )
    action_colors = {
        SyncActionKind.CREATE: "green",
        SyncActionKind.UPDATE: "yellow",
        SyncActionKind.DELETE: "red",
    }
    for action in changed:
        color = action_colors.get(action.kind, "white")
        table.add_row(
            action.relative_path.as_posix(),
            f"[{color}]{action.kind.value}[/{color}]",
            action.ownership.value,
        )
    console.print(table)


def build_status_rows(
    root: Path, platform: PlatformConfig, products: list[LoadedProduct]
) -> list[dict[str, Any]]:
    """Collect per-product capability, drift, and policy summaries."""
    violations = validate_workspace(platform, products)
    _, specs = resolve_workspace(platform, products, root=root)
    drift_issues = check_managed_drift(root, specs)

    rows: list[dict[str, Any]] = []
    for item in products:
        dp = item.manifest
        caps: list[str] = []
        if dp.capabilities.ingestion:
            caps.append(f"ingest:{dp.capabilities.ingestion.provider}")
        if dp.capabilities.transformation:
            caps.append(f"transform:{dp.capabilities.transformation.provider}")
        if dp.capabilities.export:
            caps.append(f"export:{dp.capabilities.export.provider}")
        if dp.capabilities.bi:
            caps.append(f"bi:{dp.capabilities.bi.provider}")

        product_prefix = f"{item.path.as_posix()}/"
        p_drift = sum(
            1 for d in drift_issues if d.relative_path.as_posix().startswith(product_prefix)
        )
        p_policy = sum(1 for v in violations if v.scope == dp.qualified_id)
        rows.append(
            {
                "product": dp.qualified_id,
                "owner": dp.metadata.owner or "-",
                "capabilities": caps,
                "managed": dp.managed,
                "drift_count": p_drift,
                "policy_count": p_policy,
            }
        )
    return rows


def prompt_init_options(name: str, prod_engine: str) -> tuple[str, str, bool]:
    """Interactively prompt for `dpf init` configuration."""
    chosen_name = Prompt.ask("Platform name", default=name)
    chosen_engine = Prompt.ask(
        "Production warehouse engine",
        choices=["snowflake", "bigquery", "postgres", "motherduck"],
        default=prod_engine,
    )
    gen_codeowners = Confirm.ask("Generate .github/CODEOWNERS automatically?", default=True)
    return chosen_name, chosen_engine, gen_codeowners


def prompt_add_options(
    product: str | None,
    owner: str,
    tags: tuple[str, ...],
    ingest: bool,
    transform: bool,
    with_export: bool,
) -> dict[str, Any]:
    """Interactively prompt for `dpf add` configuration."""
    chosen_product = product or ""
    while not _PRODUCT_ARG_RE.match(chosen_product):
        chosen_product = Prompt.ask("Data product (<domain>/<name>)", default="billing/invoices")

    chosen_owner = Prompt.ask("Owner (email or @team)", default=owner)
    raw_tags = Prompt.ask("Tags (comma-separated)", default=",".join(tags))
    chosen_tags = [t.strip() for t in raw_tags.split(",") if t.strip()] or ["core"]

    enable_ingest = Confirm.ask("Enable ingestion capability (dlt)?", default=ingest)
    source_type = "custom"
    source_name = chosen_product.replace("/", "_") + "_source"
    resources = [chosen_product.split("/")[1]]
    schedule: str | None = "0 * * * *"

    if enable_ingest:
        source_type = Prompt.ask(
            "Ingestion source type", choices=["custom", "verified"], default="custom"
        )
        source_name = Prompt.ask("Source name", default=source_name)
        raw_res = Prompt.ask("Resources (comma-separated)", default=",".join(resources))
        resources = [r.strip() for r in raw_res.split(",") if r.strip()] or resources
        sched_val = Prompt.ask("Cron schedule (blank for none)", default="0 * * * *")
        schedule = sched_val.strip() or None

    enable_transform = Confirm.ask("Enable transformation capability (SQLMesh)?", default=transform)
    enable_export = Confirm.ask("Enable export capability (dlt)?", default=with_export)

    return {
        "product": chosen_product,
        "owner": chosen_owner,
        "tags": chosen_tags,
        "ingest": enable_ingest,
        "source_type": source_type,
        "source_name": source_name,
        "resources": resources,
        "schedule": schedule,
        "transform": enable_transform,
        "export": enable_export,
    }
