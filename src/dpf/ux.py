"""Rich terminal rendering, interactive prompts, output helpers, and exit codes."""

from __future__ import annotations

import functools
import importlib
import json
import os
import re
import select
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import click

if TYPE_CHECKING:
    from rich.console import Console, Group
    from rich.table import Table

    from dpf.diagnostics import DoctorReport
    from dpf.models import LoadedProduct, PlatformConfig
    from dpf.plugins import DiscoveredPlugin
    from dpf.policy import PolicyViolation
    from dpf.synthesizer import DriftIssue, SyncAction

EXIT_OK = 0
EXIT_RUNTIME_ERROR = 1
EXIT_VALIDATION_ERROR = 2

OutputFormat = Literal["table", "json", "txt"]

_PRODUCT_ARG_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)$")
_TERMIOS = importlib.import_module("termios") if os.name == "posix" else None
_TTY = importlib.import_module("tty") if os.name == "posix" else None
_SINGLE_KEY_MAP = {
    b"\r": "ENTER",
    b"\n": "ENTER",
    b" ": "SPACE",
    b"\x03": "CTRL_C",
    b"k": "UP",
    b"K": "UP",
    b"j": "DOWN",
    b"J": "DOWN",
    b"a": "ALL",
    b"A": "ALL",
}
_ESC_ARROW_MAP = {
    b"A": "UP",
    b"B": "DOWN",
    b"C": "RIGHT",
    b"D": "LEFT",
}


@dataclass(frozen=True)
class SelectOption:
    """Selectable option rendered in cursor or checkbox onboarding menus."""

    value: str
    label: str
    description: str = ""
    checked: bool = False


def __getattr__(name: str) -> Any:
    if name in ("Prompt", "Confirm"):
        from rich import prompt as rich_prompt

        attr = getattr(rich_prompt, name)
        globals()[name] = attr
        return attr
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _prompt_cls() -> Any:
    return sys.modules[__name__].Prompt


def _confirm_cls() -> Any:
    return sys.modules[__name__].Confirm


def _default_console() -> Console:
    from rich.console import Console

    return Console()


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


def should_prompt(
    interactive: bool | None,
    *,
    output_format: OutputFormat = "table",
    json_output: bool = False,
) -> bool:
    """Return True when interactive guided prompts should run."""
    if json_output or output_format != "table":
        return False
    if interactive is not None:
        return interactive
    return sys.stdin.isatty()


def render_diff(console: Console, diff_text: str) -> None:
    """Render colorized unified diff output."""
    if diff_text.strip():
        from rich.syntax import Syntax

        console.print(Syntax(diff_text.rstrip(), "diff", theme="ansi_dark"))


def _render_status_panel(
    console: Console, title: str, lines: list[str], hint: str, *, border_style: str
) -> None:
    from rich.panel import Panel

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


def render_policy_violations(
    console: Console,
    violations: list[PolicyViolation],
    *,
    has_ratchet_errors: bool = False,
) -> None:
    """Render blocking policy errors and non-blocking policy warnings in separate panels."""
    from rich.markup import escape

    errors = [v for v in violations if v.is_blocking]
    warnings = [v for v in violations if not v.is_blocking]

    def _format_line(v: PolicyViolation) -> str:
        prefix = f"[{v.rule_id}] [{v.scope}]" if v.rule_id else f"[{v.scope}]"
        suffix = " (baselined)" if v.baselined else ""
        return escape(f"{prefix} {v.message}{suffix}")

    if errors:
        hint = (
            "Fix data-product.yaml / platform.yaml or run `dpf check --update-baseline` "
            "to grandfather ratchet violations."
            if has_ratchet_errors
            else "Fix data-product.yaml or platform.yaml and re-run `dpf check`."
        )
        render_error_panel(
            console,
            f"Policy errors ({len(errors)})",
            [_format_line(v) for v in errors],
            hint,
        )
    if warnings:
        render_warning_panel(
            console,
            f"Policy warnings ({len(warnings)})",
            [_format_line(v) for v in warnings],
            "Warnings are non-blocking (`warn` mode or baselined `ratchet` violations).",
        )


def _make_table(title: str, columns: list[tuple[str, bool]]) -> Table:
    from rich.table import Table

    table = Table(title=title)
    for idx, (col_name, no_wrap) in enumerate(columns):
        style = "bold cyan" if idx == 0 else None
        table.add_column(col_name, style=style, no_wrap=no_wrap)
    return table


def render_status_table(
    console: Console,
    platform_name: str,
    prod_engine: str,
    rows: list[dict[str, Any]],
    *,
    dpf_version: str | None = None,
    orphan_count: int = 0,
) -> None:
    """Render workspace summary header and per-product fleet table."""
    from dpf import __version__

    ver = dpf_version or __version__
    orphan_str = (
        f"[yellow]{orphan_count}[/yellow]" if orphan_count else "[green]0[/green]"
    )
    console.print(
        f"[bold cyan]{platform_name}[/bold cyan] "
        f"[dim](prodEngine={prod_engine}, dpf=v{ver}, products={len(rows)},[/dim] "
        f"orphans={orphan_str}[dim])[/dim]"
    )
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

        warn_count = row.get("policy_warning_count", 0)
        if row["policy_count"] > 0:
            policy_str = f"[red]{row['policy_count']} error(s)[/red]"
        elif warn_count > 0:
            policy_str = f"[yellow]{warn_count} warn(s)[/yellow]"
        else:
            policy_str = "[green]ok[/green]"
        caps = " -> ".join(row["capabilities"])
        table.add_row(row["product"], row["owner"], caps, mode_str, drift_str, policy_str)

    console.print(table)


def render_platform_details(console: Console, info: dict[str, Any]) -> None:
    """Render `dpf status --platform` settings, policies, and plugin summary."""
    ws_table = _make_table(
        f"dpf status — platform ({info['platform']})",
        [("Setting", True), ("Value", False)],
    )
    ws_table.add_row("API version", info["api_version"])
    ws_table.add_row("Production engine", info["defaults"]["prod_engine"])
    ws_table.add_row("Production environment", info["defaults"].get("prod_environment", "prod"))
    ws_table.add_row("Production auth", info["defaults"].get("prod_auth", "auto"))
    ws_table.add_row("Secret provider", info["defaults"].get("secret_provider", "env"))
    ws_table.add_row(
        "SQLMesh state backend",
        info["defaults"].get("sqlmesh_state_backend", "auto"),
    )
    ws_table.add_row(
        "SQLMesh state schema",
        info["defaults"].get("sqlmesh_state_schema") or "default",
    )
    ws_table.add_row("Local engine", info["defaults"]["local_engine"])
    ws_table.add_row("Python default", info["defaults"]["python"])
    ws_table.add_row("Package manager", info["defaults"]["package_manager"])
    ws_table.add_row("dpfVersion", info["defaults"]["dpf_version"] or "none")
    ws_table.add_row("Products dir", info["defaults"]["products_dir"])
    for cap in ("ingestion", "transformation", "export", "bi", "api"):
        cfg = info["providers"][cap]
        ws_table.add_row(
            f"Provider ({cap})", f"{cfg['default']} (allowed: {', '.join(cfg['allowed'])})"
        )
    pol = info["policies"]
    enabled_policies = [
        key
        for key in (
            "require_owner",
            "require_domain_tag",
            "enforce_managed_check_in_ci",
            "require_mart_contracts",
            "manage_root_pyproject",
            "manage_gitignore",
            "generate_ci_workflow",
            "generate_product_workflows",
            "generate_codeowners",
            "generate_dagster",
            "generate_catalog",
            "generate_contracts",
            "require_merge_primary_key",
            "enforce_consumer_separation",
        )
        if pol[key]
    ]
    if not pol["allow_custom_ingestion"]:
        enabled_policies.append("allow_custom_ingestion=false")
    if pol["max_consumes_depth"] is not None:
        enabled_policies.append(f"max_consumes_depth={pol['max_consumes_depth']}")
    tff_pol = pol["fitness_functions"]
    if tff_pol["enabled"]:
        if tff_pol["fail_under"] is not None:
            enabled_policies.append(f"fitness_functions(fail_under={tff_pol['fail_under']})")
        else:
            enabled_policies.append("fitness_functions")
    if pol["allowed_export_destinations"] is not None:
        enabled_policies.append(
            f"allowed_export_destinations={','.join(pol['allowed_export_destinations'])}"
        )
    if pol.get("enforcement"):
        rules_str = ", ".join(f"{rule}={mode}" for rule, mode in sorted(pol["enforcement"].items()))
        enabled_policies.append(f"enforcement({rules_str})")
    ws_table.add_row("Policies", ", ".join(enabled_policies) or "none")
    if info.get("waivers"):
        ws_table.add_row("Waivers", f"{len(info['waivers'])} configured")
    counts = info["product_counts"]
    ws_table.add_row(
        "Products",
        f"{counts['total']} total ({counts['managed']} managed, {counts['ejected']} ejected)",
    )
    ws_table.add_row("Plugins", f"{len(info['plugins'])} registered")
    console.print(ws_table)


def render_product_status(console: Console, info: dict[str, Any]) -> None:
    """Render `dpf status <domain>/<name>` product metadata, IR contracts, and local state."""
    table = _make_table(f"dpf status — {info['product']}", [("Field", True), ("Value", False)])
    mode_str = "[green]managed[/green]" if info["managed"] else "[yellow]ejected[/yellow]"
    caps = info["capabilities"]
    cap_parts: list[str] = []
    if caps["ingestion"]:
        cap_parts.append(
            f"ingest:{caps['ingestion']['provider']} ({', '.join(caps['ingestion']['resources'])})"
        )
    if caps["transformation"]:
        cap_parts.append(f"transform:{caps['transformation']['provider']}")
    if caps["export"]:
        cap_parts.append(
            f"export:{caps['export']['provider']} ({len(caps['export']['targets'])} target(s))"
        )
    if caps["bi"]:
        cap_parts.append(f"bi:{caps['bi']['provider']} (port {caps['bi']['port']})")
    if caps["api"]:
        cap_parts.append(f"api:{caps['api']['provider']} (port {caps['api']['port']})")

    local_state = info["local_state"]
    duckdb_str = (
        f"[green]present[/green] ({local_state['duckdb_size_bytes']} bytes)"
        if local_state["duckdb_exists"]
        else "[dim]not built[/dim]"
    )
    raw_str = (
        f"[green]captured[/green] ({', '.join(local_state['raw_schema_tables']) or '0 tables'})"
        if local_state["raw_schema_captured"]
        else "[dim]not captured[/dim]"
    )
    files = info["files"]
    health_style = (
        "green" if files["drift_count"] == 0 and files["policy_violation_count"] == 0 else "red"
    )

    table.add_row("Platform", f"{info['platform']} (prodEngine={info['prod_engine']})")
    table.add_row("Path", info["path"])
    table.add_row("Package", info["package_name"])
    table.add_row("Mode", mode_str)
    table.add_row("Owner", info["owner"])
    table.add_row("Tags", ", ".join(info["tags"]) or "-")
    table.add_row("Capabilities", " -> ".join(cap_parts))
    table.add_row("Consumes", ", ".join(info["consumes"]) or "none")
    table.add_row(
        "Exposed marts",
        ", ".join(f"{m['schema_name']}.{m['name']}" for m in info["exposed_marts"]) or "none",
    )
    table.add_row("Dependencies", ", ".join(info["dependencies"]) or "none")
    table.add_row("DuckDB", duckdb_str)
    table.add_row("Raw schema", raw_str)
    table.add_row("Files", f"{files['managed']} managed, {files['scaffold']} scaffold")
    table.add_row(
        "Health",
        f"[{health_style}]drift={files['drift_count']}, "
        f"policy_violations={files['policy_violation_count']}[/{health_style}]",
    )
    console.print(table)


def render_doctor_report(
    console: Console, report: DoctorReport, *, full: bool = False
) -> None:
    """Render `dpf doctor` diagnostics table and optional bug-report environment panel."""
    from rich.markup import escape
    from rich.panel import Panel

    if full:
        env = report.environment
        git = report.git
        if git["available"]:
            dirty_label = "clean" if not git["dirty"] else f"{git['dirty_files']} dirty"
            git_str = f"{git['branch']}@{git['commit'] or 'unborn'} ({dirty_label})"
        else:
            git_str = "not a git repository"
        env_var_str = ", ".join(f"{k}={v}" for k, v in report.env_vars.items()) or "none"

        body = (
            f"[bold]dpf:[/bold] {escape(env['dpf_version'])} "
            f"({escape(env['install_mode'])}, {escape(env['install_source'])})\n"
            f"[bold]dpf binary:[/bold] {escape(env['dpf_executable'])}\n"
            f"[bold]Python:[/bold] {escape(env['python_version'])} "
            f"({escape(env['python_executable'])})\n"
            f"[bold]OS:[/bold] {escape(env['os'])}\n"
            f"[bold]Workspace:[/bold] {escape(env['workspace_root'])}\n"
            f"[bold]Git:[/bold] {escape(git_str)}\n"
            f"[bold]DPF_* env:[/bold] {escape(env_var_str)}"
        )
        console.print(
            Panel(body, title="dpf doctor — environment", border_style="cyan", expand=False)
        )

    table = _make_table(
        "dpf doctor — diagnostics",
        [
            ("Category", True),
            ("Check", True),
            ("Status", True),
            ("Detail", False),
            ("Hint", False),
        ],
    )
    status_styles = {
        "ok": "[green]OK[/green]",
        "warn": "[yellow]WARN[/yellow]",
        "fail": "[red]FAIL[/red]",
    }
    for chk in report.checks:
        table.add_row(
            chk.category,
            chk.name,
            status_styles[chk.status],
            escape(chk.detail),
            escape(chk.hint),
        )
    console.print(table)

    fails = sum(1 for c in report.checks if c.status == "fail")
    warns = sum(1 for c in report.checks if c.status == "warn")
    oks = sum(1 for c in report.checks if c.status == "ok")
    if fails == 0:
        console.print(f"[green]Diagnostics passed[/green]: {oks} ok, {warns} warning(s).")
    else:
        console.print(
            f"[red]Diagnostics found {fails} failure(s)[/red]: {oks} ok, {warns} warning(s)."
        )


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


def render_lineage_tree(console: Console, view: dict[str, Any]) -> None:
    """Render `dpf lineage` workspace overview or single-product blast-radius tree."""
    from rich.tree import Tree

    platform = view["platform"]
    target = view["product"]

    if target is None:
        tree = Tree(
            f"[bold cyan]{platform['name']}[/bold cyan] "
            f"[dim](prodEngine={platform['prod_engine']})[/dim]"
        )
        by_domain: dict[str, list[dict[str, Any]]] = {}
        for prod in view["products"]:
            by_domain.setdefault(prod["domain"], []).append(prod)

        for domain in sorted(by_domain):
            dom_node = tree.add(f"[bold]{domain}[/bold]")
            for prod in by_domain[domain]:
                caps = ", ".join(prod["capabilities"]) or "none"
                marts = ", ".join(m["name"] for m in prod["marts"]) or "-"
                consumes = ", ".join(prod["consumes"]) or "-"
                label = (
                    f"[cyan]{prod['id']}[/cyan] "
                    f"[dim]({caps}; marts={marts}; consumes={consumes})[/dim]"
                )
                dom_node.add(label)
        console.print(tree)
        return

    tree = Tree(
        f"[bold cyan]{target['id']}[/bold cyan] "
        f"[dim](owner={target['owner'] or '-'})[/dim]"
    )
    up_branch = tree.add("[bold teal]Upstream[/bold teal]")
    if view["upstream_edges"]:
        for edge in view["upstream_edges"]:
            up_branch.add(f"{edge['from']} [dim]({edge['mart']})[/dim] -> {edge['to']}")
    else:
        up_branch.add("[dim]none[/dim]")

    cap_branch = tree.add("[bold]Details[/bold]")
    cap_branch.add(f"Capabilities: {', '.join(target['capabilities']) or 'none'}")
    if target["datasets"]:
        tables = [f"{ds['schema']}.{tbl}" for ds in target["datasets"] for tbl in ds["tables"]]
        cap_branch.add(f"Raw datasets: {', '.join(tables)}")
    if target["marts"]:
        marts = [f"{m['schema']}.{m['name']}" for m in target["marts"]]
        cap_branch.add(f"Exposed marts: {', '.join(marts)}")

    down_branch = tree.add("[bold yellow]Downstream (blast radius)[/bold yellow]")
    if view["downstream_edges"]:
        for edge in view["downstream_edges"]:
            down_branch.add(f"{edge['from']} [dim]({edge['mart']})[/dim] -> {edge['to']}")
    else:
        down_branch.add("[dim]none[/dim]")

    console.print(tree)


def render_sync_table(console: Console, actions: list[SyncAction], *, dry_run: bool) -> None:
    """Render pending or applied `dpf sync` actions as a Rich table."""
    from dpf.synthesizer import SyncActionKind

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
    root: Path,
    platform: PlatformConfig,
    products: list[LoadedProduct],
    *,
    violations: list[PolicyViolation] | None = None,
    drift_issues: list[DriftIssue] | None = None,
) -> list[dict[str, Any]]:
    """Collect per-product capability, drift, and policy summaries."""
    if violations is None:
        from dpf.policy import validate_workspace

        violations = validate_workspace(platform, products, root=root)
    if drift_issues is None:
        from dpf.engine import resolve_workspace
        from dpf.synthesizer import check_managed_drift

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
        if dp.capabilities.api:
            caps.append(f"api:{dp.capabilities.api.provider}")

        if not dp.managed:
            p_drift = 0
        else:
            product_prefix = f"{item.path.as_posix()}/"
            p_drift = sum(
                1 for d in drift_issues if d.relative_path.as_posix().startswith(product_prefix)
            )
        p_policy = sum(1 for v in violations if v.is_blocking and v.scope == dp.qualified_id)
        p_policy_warnings = sum(
            1 for v in violations if not v.is_blocking and v.scope == dp.qualified_id
        )
        rows.append(
            {
                "product": dp.qualified_id,
                "owner": dp.metadata.owner or "-",
                "capabilities": caps,
                "managed": dp.managed,
                "drift_count": p_drift,
                "policy_count": p_policy,
                "policy_warning_count": p_policy_warnings,
            }
        )
    return rows


def normalize_transform_engine(value: str) -> str:
    """Normalize CLI/user transformation engine alias ('dbt-core' -> 'dbt')."""
    cleaned = value.strip().lower()
    return "dbt" if cleaned == "dbt-core" else cleaned


def _read_key_from_tty(fd: int) -> str:
    """Read one keypress or ANSI arrow escape sequence from a cbreak file descriptor."""
    ch = os.read(fd, 1)
    if ch != b"\x1b":
        return _SINGLE_KEY_MAP.get(ch, "UNKNOWN")
    ready, _, _ = select.select([fd], [], [], 0.05)
    if not ready:
        return "ESC"
    nxt = os.read(fd, 1)
    if nxt in (b"[", b"O"):
        code = os.read(fd, 1)
        return _ESC_ARROW_MAP.get(code, "UNKNOWN")
    return "ESC"


def _can_use_tui() -> bool:
    """Return True when stdin/stdout support POSIX cbreak terminal input."""
    if _TERMIOS is None or _TTY is None:
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        sys.stdin.fileno()
        return True
    except (AttributeError, OSError):
        return False


@contextmanager
def _open_key_reader() -> Iterator[Callable[[], str]]:
    """Temporarily put stdin into cbreak mode and yield a blocking key reader."""
    assert _TERMIOS is not None and _TTY is not None
    fd = sys.stdin.fileno()
    old_attrs = _TERMIOS.tcgetattr(fd)
    try:
        _TTY.setcbreak(fd)
        yield lambda: _read_key_from_tty(fd)
    finally:
        _TERMIOS.tcsetattr(fd, _TERMIOS.TCSADRAIN, old_attrs)


def _render_menu_panel(
    title: str,
    hint: str,
    options: list[SelectOption],
    cursor: int,
    *,
    selected: set[str] | None = None,
    error_msg: str = "",
) -> Group:
    """Build a Rich renderable for a cursor or checkbox selection menu."""
    from rich.console import Group
    from rich.table import Table
    from rich.text import Text

    header = Text.assemble(
        ("? ", "bold cyan"),
        (title, "bold"),
        (f"  ({hint})", "dim"),
    )
    grid = Table.grid(padding=(0, 2))
    grid.add_column(no_wrap=True)
    if selected is not None:
        grid.add_column(no_wrap=True)
    grid.add_column(no_wrap=True)
    grid.add_column()

    for idx, opt in enumerate(options):
        focused = idx == cursor
        pointer = "[bold cyan]❯[/bold cyan]" if focused else " "
        label = f"[bold cyan]{opt.label}[/bold cyan]" if focused else opt.label
        desc = f"[dim]{opt.description}[/dim]" if opt.description else ""
        if selected is not None:
            box = "[bold green][✓][/bold green]" if opt.value in selected else "[dim][ ][/dim]"
            grid.add_row(pointer, box, label, desc)
        else:
            grid.add_row(pointer, label, desc)

    items: list[Any] = [header, grid]
    if error_msg:
        items.append(Text(f"  ! {error_msg}", style="bold red"))
    return Group(*items)


def _drive_menu_keys(
    console: Console,
    render_fn: Callable[[], Group],
    on_key: Callable[[str], bool],
    *,
    key_reader: Callable[[], str] | None = None,
) -> None:
    """Run an interactive Live menu loop until on_key returns True."""
    from rich.live import Live

    reader_cm = nullcontext(key_reader) if key_reader is not None else _open_key_reader()
    with reader_cm as read_key:
        with Live(render_fn(), console=console, auto_refresh=False, transient=True) as live:
            while True:
                key = read_key()
                if key in ("CTRL_C", "ESC"):
                    raise click.Abort()
                if on_key(key):
                    return
                live.update(render_fn(), refresh=True)


def select_one(
    title: str,
    options: list[SelectOption],
    *,
    default: str | None = None,
    console: Console | None = None,
    key_reader: Callable[[], str] | None = None,
) -> str:
    """Interactively select one option using a cursor menu (with Prompt.ask fallback)."""
    out = console or _default_console()
    values = [o.value for o in options]
    default_val = default if default in values else values[0]

    if key_reader is not None or _can_use_tui():
        cursor = values.index(default_val)

        def _on_key(key: str) -> bool:
            nonlocal cursor
            if key == "UP":
                cursor = (cursor - 1) % len(options)
            elif key == "DOWN":
                cursor = (cursor + 1) % len(options)
            elif key == "ENTER":
                return True
            return False

        _drive_menu_keys(
            out,
            lambda: _render_menu_panel(title, "↑/↓ move · Enter confirm", options, cursor),
            _on_key,
            key_reader=key_reader,
        )
        chosen = options[cursor]
    else:
        out.print(f"[bold]{title}[/bold]")
        chosen_val = _prompt_cls().ask(title, choices=values, default=default_val)
        chosen = options[values.index(chosen_val)]

    out.print(f"[green]✓[/green] [bold]{title}:[/bold] [cyan]{chosen.label}[/cyan]")
    return chosen.value


def select_many(
    title: str,
    options: list[SelectOption],
    *,
    defaults: list[str] | None = None,
    min_selected: int = 0,
    console: Console | None = None,
    key_reader: Callable[[], str] | None = None,
) -> list[str]:
    """Interactively toggle multiple options via checkboxes (with Prompt.ask fallback)."""
    out = console or _default_console()
    values = [o.value for o in options]
    valid_set = set(values)
    default_list = (
        [v for v in defaults if v in valid_set]
        if defaults is not None
        else [o.value for o in options if o.checked]
    )

    if key_reader is not None or _can_use_tui():
        selected = set(default_list)
        cursor = 0
        error_msg = ""

        def _on_key(key: str) -> bool:
            nonlocal cursor, error_msg
            if key == "UP":
                cursor = (cursor - 1) % len(options)
                error_msg = ""
            elif key == "DOWN":
                cursor = (cursor + 1) % len(options)
                error_msg = ""
            elif key == "SPACE":
                val = options[cursor].value
                if val in selected:
                    selected.remove(val)
                else:
                    selected.add(val)
                error_msg = ""
            elif key == "ALL":
                if len(selected) == len(options):
                    selected.clear()
                else:
                    selected.update(values)
                error_msg = ""
            elif key == "ENTER":
                if len(selected) < min_selected:
                    error_msg = f"Select at least {min_selected} option(s)."
                    return False
                return True
            return False

        _drive_menu_keys(
            out,
            lambda: _render_menu_panel(
                title,
                "↑/↓ move · Space toggle · a all · Enter confirm",
                options,
                cursor,
                selected=selected,
                error_msg=error_msg,
            ),
            _on_key,
            key_reader=key_reader,
        )
        chosen_values = [o.value for o in options if o.value in selected]
    else:
        chosen_values = _fallback_select_many(out, title, options, default_list, min_selected)

    chosen_set = set(chosen_values)
    summary = ", ".join(o.label for o in options if o.value in chosen_set) or "none"
    out.print(f"[green]✓[/green] [bold]{title}:[/bold] [cyan]{summary}[/cyan]")
    return chosen_values


def _fallback_select_many(
    out: Console,
    title: str,
    options: list[SelectOption],
    defaults: list[str],
    min_selected: int,
) -> list[str]:
    valid_values = [o.value for o in options]
    valid_set = set(valid_values)
    out.print(f"[bold]{title}[/bold] (options: {', '.join(valid_values)})")
    default_str = ",".join(defaults) if defaults else "none"
    while True:
        raw = _prompt_cls().ask(f"{title} (comma-separated)", default=default_str)
        cleaned = raw.strip()
        if cleaned.lower() in ("", "none") and "none" not in valid_set:
            chosen: list[str] = []
        else:
            tokens = [t.strip() for t in cleaned.split(",") if t.strip()]
            invalid = [t for t in tokens if t not in valid_set]
            if invalid:
                out.print(f"[red]Invalid choice(s): {', '.join(invalid)}[/red]")
                continue
            chosen = [o.value for o in options if o.value in set(tokens)]
        if len(chosen) < min_selected:
            out.print(f"[red]Select at least {min_selected} option(s).[/red]")
            continue
        return chosen


def render_init_onboarding(console: Console) -> None:
    """Display a welcoming onboarding banner for `dpf init`."""
    from rich.panel import Panel

    body = (
        "Bootstrap a declarative data platform monorepo ([bold]platform.yaml[/bold]).\n"
        "• Local dev & CI run fast on [cyan]DuckDB[/cyan] via [bold]dpf dev[/bold]\n"
        "• Pick your production warehouse, transformation engine(s), and guardrails"
    )
    console.print(
        Panel(
            body,
            title="Welcome to Data Product Factory (dpf)",
            border_style="cyan",
            expand=False,
        )
    )


def render_init_next_steps(
    console: Console,
    platform_name: str,
    prod_engine: str,
    default_transform: str,
    allowed_transforms: list[str],
) -> None:
    """Display platform summary and recommended next commands after `dpf init`."""
    from rich.panel import Panel

    allowed_str = ", ".join(allowed_transforms)
    body = (
        f"[bold]Platform:[/bold] {platform_name}\n"
        f"[bold]Production engine:[/bold] {prod_engine}\n"
        f"[bold]Transformation engine:[/bold] {default_transform} (allowed: {allowed_str})\n\n"
        "[bold]Next steps:[/bold]\n"
        "  1. [cyan]dpf product add billing/invoices --install[/cyan] "
        "— create your first product & sync deps\n"
        "  2. [cyan]dpf dev billing/invoices[/cyan]           "
        "— run local DuckDB ingest -> transform -> export\n"
        "  3. [cyan]dpf check[/cyan]                          — verify policies, contracts & drift"
    )
    console.print(Panel(body, title="Platform initialized", border_style="green", expand=False))


def prompt_init_options(
    name: str,
    prod_engine: str,
    transform_engine: str = "sqlmesh",
    *,
    allowed_transforms: list[str] | None = None,
    enable_tff: bool = False,
    console: Console | None = None,
) -> dict[str, Any]:
    """Interactively guide platform teams through `dpf init` configuration."""
    out = console or _default_console()
    render_init_onboarding(out)

    chosen_name = _prompt_cls().ask("Platform name", default=name)

    chosen_engine = select_one(
        "Production warehouse engine",
        [
            SelectOption("snowflake", "snowflake", "Snowflake cloud data warehouse"),
            SelectOption("bigquery", "bigquery", "Google Cloud BigQuery"),
            SelectOption("postgres", "postgres", "PostgreSQL (managed or self-hosted)"),
            SelectOption("motherduck", "motherduck", "Serverless cloud DuckDB via MotherDuck"),
            SelectOption("databricks", "databricks", "Databricks Lakehouse SQL Warehouse"),
        ],
        default=prod_engine,
        console=out,
    )

    if allowed_transforms is not None:
        initial_transforms = [normalize_transform_engine(t) for t in allowed_transforms]
    elif transform_engine == "both":
        initial_transforms = ["sqlmesh", "dbt"]
    else:
        initial_transforms = [normalize_transform_engine(transform_engine)]

    selected_transforms = select_many(
        "Transformation engines",
        [
            SelectOption(
                "sqlmesh",
                "sqlmesh",
                "Semantic SQL models, unit tests, audits & virtual envs",
            ),
            SelectOption(
                "dbt",
                "dbt",
                "Standard dbt-core SQL models, schema/data tests & dbt-duckdb",
            ),
        ],
        defaults=initial_transforms,
        min_selected=1,
        console=out,
    )

    if len(selected_transforms) > 1:
        default_t = normalize_transform_engine(transform_engine)
        if default_t not in selected_transforms:
            default_t = selected_transforms[0]
        default_transform = select_one(
            "Default transformation engine for new products",
            [
                SelectOption(
                    t,
                    t,
                    "Default engine used when `dpf product add` omits --transform-engine",
                )
                for t in selected_transforms
            ],
            default=default_t,
            console=out,
        )
    else:
        default_transform = selected_transforms[0]

    selected_policies = set(
        select_many(
            "Platform features & guardrails",
            [
                SelectOption(
                    "generate_codeowners",
                    "CODEOWNERS",
                    "Auto-generate .github/CODEOWNERS from product owners",
                    checked=True,
                ),
                SelectOption(
                    "generate_dagster",
                    "Dagster",
                    "Generate Dagster assets & schedules (orchestration/)",
                    checked=False,
                ),
                SelectOption(
                    "generate_catalog",
                    "Catalog",
                    "Generate static lineage & contract docs (catalog/)",
                    checked=False,
                ),
                SelectOption(
                    "enable_tff",
                    "Fitness functions (tff)",
                    "Generate tff fitness_functions.yaml and CI checks for transforms",
                    checked=enable_tff,
                ),
                SelectOption(
                    "require_owner",
                    "Require owner",
                    "Require metadata.owner on every data product",
                    checked=True,
                ),
                SelectOption(
                    "require_domain_tag",
                    "Require tags",
                    "Require at least one metadata.tags entry per product",
                    checked=True,
                ),
                SelectOption(
                    "require_mart_contracts",
                    "Mart contracts",
                    "Require uniqueKey or notNull contracts on marts",
                    checked=True,
                ),
                SelectOption(
                    "generate_contracts",
                    "Contracts",
                    "Export BI-neutral contracts, JSON Schemas & OpenAPI (contracts/)",
                    checked=False,
                ),
            ],
            console=out,
        )
    )

    return {
        "name": chosen_name,
        "prod_engine": chosen_engine,
        "allowed_transforms": selected_transforms,
        "default_transform": default_transform,
        "generate_codeowners": "generate_codeowners" in selected_policies,
        "generate_dagster": "generate_dagster" in selected_policies,
        "generate_catalog": "generate_catalog" in selected_policies,
        "generate_contracts": "generate_contracts" in selected_policies,
        "enable_tff": "enable_tff" in selected_policies,
        "require_owner": "require_owner" in selected_policies,
        "require_domain_tag": "require_domain_tag" in selected_policies,
        "require_mart_contracts": "require_mart_contracts" in selected_policies,
    }


def prompt_add_options(
    product: str | None,
    owner: str,
    tags: tuple[str, ...],
    ingest: bool,
    transform: bool,
    with_export: bool,
    *,
    bi: bool = False,
    api: bool = False,
    consumes: tuple[str, ...] = (),
    available_consumes: list[str] | None = None,
    allowed_transforms: list[str] | None = None,
    default_transform: str = "sqlmesh",
) -> dict[str, Any]:
    """Interactively prompt for `dpf product add` configuration."""
    chosen_product = product or ""
    while not _PRODUCT_ARG_RE.match(chosen_product):
        chosen_product = _prompt_cls().ask(
            "Data product (<domain>/<name>)", default="billing/invoices"
        )

    chosen_owner = _prompt_cls().ask("Owner (email or @team)", default=owner)
    raw_tags = _prompt_cls().ask("Tags (comma-separated)", default=",".join(tags))
    chosen_tags = [t.strip() for t in raw_tags.split(",") if t.strip()] or ["core"]

    enable_ingest = _confirm_cls().ask("Enable ingestion capability (dlt)?", default=ingest)
    source_type = "custom"
    source_name = chosen_product.replace("/", "_") + "_source"
    resources = [chosen_product.split("/")[1]]
    schedule: str | None = "0 * * * *"

    if enable_ingest:
        source_type = _prompt_cls().ask(
            "Ingestion source type", choices=["custom", "verified"], default="custom"
        )
        source_name = _prompt_cls().ask("Source name", default=source_name)
        raw_res = _prompt_cls().ask("Resources (comma-separated)", default=",".join(resources))
        resources = [r.strip() for r in raw_res.split(",") if r.strip()] or resources
        sched_val = _prompt_cls().ask("Cron schedule (blank for none)", default="0 * * * *")
        schedule = sched_val.strip() or None

    allowed = allowed_transforms or ["sqlmesh"]
    default_engine = default_transform if default_transform in allowed else allowed[0]
    engine_label = allowed[0] if len(allowed) == 1 else "/".join(allowed)
    enable_transform = _confirm_cls().ask(
        f"Enable transformation capability ({engine_label})?", default=transform
    )
    chosen_transform = default_engine
    if enable_transform and len(allowed) > 1:
        chosen_transform = _prompt_cls().ask(
            "Transformation engine",
            choices=allowed,
            default=default_engine,
        )

    enable_export = _confirm_cls().ask("Enable export capability (dlt)?", default=with_export)
    enable_bi = _confirm_cls().ask("Enable BI dashboard capability (streamlit)?", default=bi)
    enable_api = _confirm_cls().ask("Enable REST API capability (fastapi)?", default=api)

    chosen_consumes = list(consumes)
    if available_consumes:
        chosen_consumes = select_many(
            "Upstream marts to consume (optional)",
            [SelectOption(ref, ref, checked=(ref in consumes)) for ref in available_consumes],
            defaults=list(consumes),
            min_selected=0,
        )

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
        "transform_provider": chosen_transform,
        "export": enable_export,
        "bi": enable_bi,
        "api": enable_api,
        "consumes": chosen_consumes,
    }


def prompt_capability_config(
    capability: str,
    *,
    product_id: str,
    platform: PlatformConfig,
    existing_marts: list[str],
    console: Console | None = None,
) -> dict[str, Any]:
    """Interactively prompt for configuration of a single capability."""
    from dpf.lifecycle import (
        build_api_dict,
        build_bi_dict,
        build_export_dict,
        build_export_target_dict,
        build_ingestion_dict,
        build_mart_dict,
        build_transformation_dict,
    )

    out = console or _default_console()
    domain, name = product_id.split("/", 1)

    if capability == "ingestion":
        source_type = _prompt_cls().ask(
            "Ingestion source type", choices=["custom", "verified"], default="custom"
        )
        source_name = _prompt_cls().ask("Source name", default=f"{domain}_{name}_source")
        raw_res = _prompt_cls().ask("Resources (comma-separated)", default=name)
        resources = [r.strip() for r in raw_res.split(",") if r.strip()] or [name]
        write_disp = _prompt_cls().ask(
            "Write disposition",
            choices=["merge", "append", "replace"],
            default="merge",
        )
        pk_raw = _prompt_cls().ask("Primary key (blank for none)", default="id")
        sched_raw = _prompt_cls().ask("Cron schedule (blank for none)", default="0 * * * *")
        return build_ingestion_dict(
            provider=platform.providers.ingestion.default,
            source_type=source_type,
            source_name=source_name,
            resources=resources,
            write_disposition=write_disp,
            primary_key=pk_raw.strip() or None,
            schedule=sched_raw.strip() or None,
        )

    if capability == "transformation":
        allowed = list(platform.providers.transformation.allowed)
        default_engine = platform.providers.transformation.default
        if len(allowed) > 1:
            engine = select_one(
                "Transformation engine",
                [SelectOption(e, e) for e in allowed],
                default=default_engine,
                console=out,
            )
        else:
            engine = allowed[0]
        mart_name = _prompt_cls().ask("Initial mart name", default=f"mart_{name}")
        return build_transformation_dict(
            provider=engine,
            marts=[build_mart_dict(mart_name)],
        )

    if capability == "export":
        default_mart = existing_marts[0] if existing_marts else f"mart_{name}"
        if len(existing_marts) > 1:
            from_mart = select_one(
                "Mart to export",
                [SelectOption(m, m) for m in existing_marts],
                default=default_mart,
                console=out,
            )
        else:
            from_mart = _prompt_cls().ask("Mart to export", default=default_mart)
        target_name = _prompt_cls().ask("Export target name", default=f"{domain}-{name}-export")
        dest_choices = list(
            platform.policies.allowed_export_destinations
            or ["filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"]
        )
        destination = select_one(
            "Export destination",
            [SelectOption(d, d) for d in dest_choices],
            default=dest_choices[0],
            console=out,
        )
        fmt = _prompt_cls().ask(
            "Export format", choices=["parquet", "jsonl", "table"], default="parquet"
        )
        endpoint_env: str | None = None
        if destination in ("webhook", "custom"):
            endpoint_env = (
                _prompt_cls().ask(
                    "Webhook/custom endpoint env var", default="DPF_EXPORT_WEBHOOK_URL"
                ).strip()
                or None
            )
        return build_export_dict(
            provider=platform.providers.export.default,
            targets=[
                build_export_target_dict(
                    target_name,
                    from_mart=from_mart,
                    destination=destination,
                    fmt=fmt,
                    endpoint_env=endpoint_env,
                )
            ],
        )

    if capability == "bi":
        title_raw = _prompt_cls().ask(
            "BI dashboard title (blank for default)", default=f"{product_id} Dashboard"
        )
        port_raw = _prompt_cls().ask("BI port", default="8501")
        return build_bi_dict(
            provider=platform.providers.bi.default,
            title=title_raw.strip() or None,
            port=int(port_raw),
        )

    title_raw = _prompt_cls().ask("API title (blank for default)", default=f"{product_id} API")
    port_raw = _prompt_cls().ask("API port", default="8000")
    return build_api_dict(
        provider=platform.providers.api.default,
        title=title_raw.strip() or None,
        port=int(port_raw),
    )


def prompt_update_options(
    product: LoadedProduct,
    *,
    console: Console | None = None,
) -> dict[str, Any]:
    """Interactively prompt for metadata and existing capability settings on a product."""
    _ = console
    dp = product.manifest

    owner = _prompt_cls().ask("Owner (email or @team)", default=dp.metadata.owner)
    raw_tags = _prompt_cls().ask("Tags (comma-separated)", default=",".join(dp.metadata.tags))
    set_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]

    cap_updates: dict[str, dict[str, Any]] = {}
    if dp.capabilities.ingestion is not None:
        sched_raw = _prompt_cls().ask(
            "Ingestion cron schedule (blank for none)",
            default=dp.capabilities.ingestion.schedule or "",
        )
        cap_updates["ingestion"] = {"schedule": sched_raw.strip() or None}

    if dp.capabilities.bi is not None:
        bi_title = _prompt_cls().ask(
            "BI dashboard title (blank for default)",
            default=dp.capabilities.bi.title or "",
        )
        bi_port = int(
            _prompt_cls().ask("BI port", default=str(dp.capabilities.bi.port))
        )
        cap_updates["bi"] = {"title": bi_title.strip() or None, "port": bi_port}

    if dp.capabilities.api is not None:
        api_title = _prompt_cls().ask(
            "API title (blank for default)",
            default=dp.capabilities.api.title or "",
        )
        api_port = int(
            _prompt_cls().ask("API port", default=str(dp.capabilities.api.port))
        )
        cap_updates["api"] = {"title": api_title.strip() or None, "port": api_port}

    return {
        "owner": owner,
        "set_tags": set_tags,
        "capability_updates": cap_updates,
    }
