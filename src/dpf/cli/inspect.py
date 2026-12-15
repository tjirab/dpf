"""Inspection and diagnostics CLI commands (`dpf status`, `dpf doctor`)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import click

from dpf.cli.shared import _get_console, emit_cli_error, with_path_option
from dpf.ux import (
    EXIT_RUNTIME_ERROR,
    OutputFormat,
    emit_json,
    emit_txt,
    with_output_options,
)


@click.command()
@click.argument("product", required=False)
@with_path_option()
@click.option(
    "--platform",
    "--verbose",
    "show_platform",
    is_flag=True,
    help="Include full platform.yaml defaults, providers, policies, and plugin summary.",
)
@with_output_options
def status(
    product: str | None,
    root_dir: Path,
    show_platform: bool,
    output_format: OutputFormat,
) -> None:
    """Show workspace fleet summary or single-product status and local state."""
    import yaml

    from dpf.diagnostics import collect_product_info, collect_workspace_status

    root = root_dir.resolve()
    try:
        if product is not None:
            data = collect_product_info(root, product)
        else:
            data = collect_workspace_status(root, include_platform=show_platform)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    if output_format == "json":
        payload = {"ok": True, **data} if product is not None else data
        emit_json(payload)
        return

    if output_format == "txt":
        if product is not None:
            caps = [k for k, v in data["capabilities"].items() if v is not None]
            emit_txt(
                [
                    ["product", data["product"]],
                    ["path", data["path"]],
                    ["package", data["package_name"]],
                    ["mode", "managed" if data["managed"] else "ejected"],
                    ["owner", data["owner"]],
                    ["capabilities", ",".join(caps) or "-"],
                    ["duckdb_exists", str(data["local_state"]["duckdb_exists"]).lower()],
                    ["drift_count", str(data["files"]["drift_count"])],
                    ["policy_violation_count", str(data["files"]["policy_violation_count"])],
                ]
            )
            return

        emit_txt(
            [
                [
                    r["product"],
                    r["owner"],
                    ",".join(r["capabilities"]) or "-",
                    "managed" if r["managed"] else "ejected",
                    f"drift={r['drift_count']}",
                    f"policy={r['policy_count']}",
                ]
                for r in data["products"]
            ]
        )
        return

    from dpf.ux import render_platform_details, render_product_status, render_status_table

    out = _get_console()
    if product is not None:
        render_product_status(out, data)
        return

    render_status_table(
        out,
        data["platform"],
        data["prod_engine"],
        data["products"],
        dpf_version=data["dpf_version"],
        orphan_count=data["orphaned_files_count"],
    )
    if show_platform:
        render_platform_details(out, data)


@click.command()
@click.argument("product", required=False)
@with_path_option()
@click.option(
    "--scope",
    type=click.Choice(["all", "toolchain", "workspace", "product"]),
    default="all",
    show_default=True,
    help="Limit diagnostic checks to a specific scope.",
)
@click.option(
    "--full",
    "--verbose",
    "full",
    is_flag=True,
    help="Include environment, git, and redacted DPF_* env var bug-report details.",
)
@with_output_options
def doctor(
    product: str | None,
    root_dir: Path,
    scope: Literal["all", "toolchain", "workspace", "product"],
    full: bool,
    output_format: OutputFormat,
) -> None:
    """Verify local toolchain, workspace health, and optional product runtime state."""
    from dpf.diagnostics import collect_doctor_report

    try:
        report = collect_doctor_report(
            root_dir.resolve(),
            product_id=product,
            scope=scope,
        )
    except ValueError as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    if output_format == "json":
        emit_json(report.to_dict(full=full))
        raise SystemExit(report.exit_code)

    if output_format == "txt":
        emit_txt(
            [
                [c.status.upper(), c.category, c.name, c.detail, c.hint]
                for c in report.checks
            ]
        )
        raise SystemExit(report.exit_code)

    from dpf.ux import render_doctor_report

    render_doctor_report(_get_console(), report, full=full)
    if report.exit_code:
        raise SystemExit(report.exit_code)
