"""Local DuckDB development pipeline CLI command (`dpf dev`)."""

from __future__ import annotations

from pathlib import Path

import click

from dpf.cli.shared import _get_console, _run_sync, with_path_option
from dpf.ux import EXIT_RUNTIME_ERROR


@click.command()
@click.argument("product")
@with_path_option()
@click.option(
    "--ingest/--no-ingest",
    "run_ingest",
    default=True,
    show_default=True,
    help="Run the ingestion step.",
)
@click.option(
    "--export/--no-export",
    "run_export",
    default=True,
    show_default=True,
    help="Run the export step.",
)
@click.option(
    "--capture-schema/--no-capture-schema",
    default=True,
    show_default=True,
    help="Snapshot dlt DuckDB schema into schemas/raw.yaml and re-sync external_models.yaml.",
)
@click.option(
    "--capture-schema-only",
    is_flag=True,
    help="Only capture dlt raw DuckDB table schemas into schemas/raw.yaml and re-sync.",
)
@click.option("--test-only", is_flag=True, help="Run transformation tests only.")
@click.option(
    "--with-upstream",
    is_flag=True,
    help="Run upstream consumed products in topological order first.",
)
@click.option("--verbose", is_flag=True, help="Stream raw subprocess output directly.")
@click.option(
    "--install/--no-install",
    "install_deps",
    default=True,
    show_default=True,
    help="Automatically run `uv sync` if .venv or required product dependencies are missing.",
)
def dev(
    product: str,
    root_dir: Path,
    run_ingest: bool,
    run_export: bool,
    capture_schema: bool,
    capture_schema_only: bool,
    test_only: bool,
    with_upstream: bool,
    verbose: bool,
    install_deps: bool,
) -> None:
    """Run local DuckDB ingest -> schema capture -> transform -> export for <domain>/<name>."""
    from rich.markup import escape

    from dpf.runner import DevStepError, capture_raw_schemas, find_product, run_product_dev

    root = root_dir.resolve()
    out = _get_console()

    if capture_schema_only:
        try:
            item = find_product(root, product)
            db_path = root / item.path / "local_data" / "warehouse.duckdb"
            out_path = capture_raw_schemas(root, item, db_path)
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc
        out.print(f"Captured raw schema to {out_path.relative_to(root)}")
        _run_sync(root)
        return

    def _on_deps_sync(missing: list[str]) -> None:
        out.print(
            f"[cyan]Syncing workspace dependencies[/cyan] ({', '.join(missing)}) via `uv sync`..."
        )

    def _on_start(idx: int, total: int, name: str) -> None:
        out.print(f"[cyan][{idx}/{total}][/cyan] {escape(name)}...")

    def _on_done(name: str, elapsed: float) -> None:
        out.print(f"  [green]✓[/green] {escape(name)} ({elapsed:.2f}s)")

    try:
        result = run_product_dev(
            root,
            product,
            skip_ingest=not run_ingest,
            skip_export=not run_export,
            capture_schema=capture_schema,
            test_only=test_only,
            with_upstream=with_upstream,
            verbose=verbose,
            sync_deps=install_deps,
            on_deps_sync=_on_deps_sync,
            on_step_start=_on_start,
            on_step_done=_on_done,
        )
    except DevStepError as exc:
        from dpf.ux import render_error_panel

        tail = exc.output.splitlines()[-15:] if exc.output else ["(no output captured)"]
        render_error_panel(
            out,
            f"Dev step failed: {exc.step_name}",
            tail,
            f"Re-run `dpf dev {product} --verbose` to inspect full output.",
        )
        raise SystemExit(EXIT_RUNTIME_ERROR) from exc
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    total_s = sum(s.duration_s for s in result.steps)
    out.print(f"[green]Dev run complete[/green]: {product} ({total_s:.2f}s)")
