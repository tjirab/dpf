"""Click CLI entrypoint for Data Product Factory (`dpf`)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import click
import yaml
from rich.console import Console

from dpf import __version__
from dpf.affected import compute_affected_products
from dpf.engine import resolve_workspace
from dpf.models import (
    PlatformConfig,
    PlatformDefaults,
    PlatformMetadata,
    discover_products,
    load_platform_config,
)
from dpf.plugins import list_registered_providers
from dpf.policy import validate_workspace
from dpf.runner import capture_raw_schemas, eject_product, find_product, run_product_dev
from dpf.synthesizer import (
    SyncActionKind,
    apply_sync_plan,
    check_managed_drift,
    compute_sync_plan,
)

console = Console()
_PRODUCT_ARG_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)$")


def _run_sync(root: Path, *, dry_run: bool = False) -> dict[SyncActionKind, int]:
    platform = load_platform_config(root)
    products = discover_products(root)
    violations = validate_workspace(platform, products)
    if violations:
        for v in violations:
            console.print(f"[red]Policy error[/red] [{v.scope}]: {v.message}")
        raise click.ClickException("Validation failed; aborting sync.")

    _, specs = resolve_workspace(platform, products, root=root)
    actions = compute_sync_plan(root, specs)
    counts = apply_sync_plan(root, actions, dry_run=dry_run)

    prefix = "[yellow](dry-run)[/yellow] " if dry_run else ""
    for action in actions:
        if action.kind != SyncActionKind.UNCHANGED:
            console.print(f"  {prefix}{action.kind.value:9s} {action.relative_path}")

    console.print(
        f"{prefix}Sync complete: {counts[SyncActionKind.CREATE]} created, "
        f"{counts[SyncActionKind.UPDATE]} updated, "
        f"{counts[SyncActionKind.UNCHANGED]} unchanged."
    )
    return counts


@click.group()
@click.version_option(__version__)
def main() -> None:
    """Data Product Factory (dpf) CLI."""


@main.command()
@click.argument("name", default="data-platform")
@click.option(
    "--path",
    "target_dir",
    type=click.Path(path_type=Path),
    default=Path("."),
    help="Directory to initialize.",
)
@click.option(
    "--prod-engine",
    type=click.Choice(["snowflake", "bigquery", "postgres", "motherduck"]),
    default="snowflake",
    show_default=True,
)
def init(name: str, target_dir: Path, prod_engine: str) -> None:
    """Initialize a new dpf monorepo with platform.yaml, uv workspace, and base CI."""
    root = target_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    platform_path = root / "platform.yaml"
    if platform_path.exists():
        raise click.ClickException(f"{platform_path} already exists.")

    config = PlatformConfig(
        metadata=PlatformMetadata(name=name),
        defaults=PlatformDefaults(prod_engine=prod_engine),  # type: ignore[arg-type]
    )
    payload = config.model_dump(by_alias=True)
    platform_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    console.print(f"Created {platform_path.relative_to(root)}")
    _run_sync(root)


@main.command()
@click.argument("product")
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--owner", default="data-team@example.com", show_default=True)
@click.option("--tag", "tags", multiple=True, default=("core",))
@click.option("--ingest/--no-ingest", default=True, show_default=True)
@click.option("--transform/--no-transform", default=True, show_default=True)
@click.option("--export/--no-export", "with_export", default=True, show_default=True)
@click.option("--sync/--no-sync", "do_sync", default=True, show_default=True)
def add(
    product: str,
    root_dir: Path,
    owner: str,
    tags: tuple[str, ...],
    ingest: bool,
    transform: bool,
    with_export: bool,
    do_sync: bool,
) -> None:
    """Add a new data product (<domain>/<name>) and synthesize its files."""
    match = _PRODUCT_ARG_RE.match(product)
    if not match:
        raise click.ClickException("Product must match '<domain>/<name>' (lowercase snake_case).")
    domain, name = match.groups()
    if not any([ingest, transform, with_export]):
        raise click.ClickException(
            "Select at least one capability (--ingest/--transform/--export)."
        )

    root = root_dir.resolve()
    load_platform_config(root)

    product_dir = root / "products" / domain / name
    manifest_path = product_dir / "data-product.yaml"
    if manifest_path.exists():
        raise click.ClickException(f"Data product already exists at {manifest_path}")

    capabilities: dict = {}
    if ingest:
        capabilities["ingestion"] = {
            "provider": "dlt",
            "source": {
                "type": "custom",
                "name": f"{domain}_{name}_source",
                "resources": [name],
                "writeDisposition": "merge",
                "primaryKey": "id",
            },
            "schedule": "0 * * * *",
        }
    if transform:
        mart_name = f"mart_{name}"
        capabilities["transformation"] = {
            "provider": "sqlmesh",
            "dialect": "duckdb",
            "marts": [
                {
                    "name": mart_name,
                    "contract": {
                        "uniqueKey": ["id"],
                        "notNull": ["id"],
                    },
                }
            ],
        }
    if with_export:
        mart_name = f"mart_{name}"
        capabilities["export"] = {
            "provider": "dlt",
            "targets": [
                {
                    "name": f"{domain}-{name}-export",
                    "fromMart": mart_name,
                    "destination": "filesystem",
                    "format": "parquet",
                }
            ],
        }

    manifest_data = {
        "apiVersion": "dpf.dev/v1alpha1",
        "kind": "DataProduct",
        "metadata": {
            "name": name,
            "domain": domain,
            "owner": owner,
            "tags": list(tags),
        },
        "capabilities": capabilities,
    }
    product_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(yaml.safe_dump(manifest_data, sort_keys=False), encoding="utf-8")
    console.print(f"Created {manifest_path.relative_to(root)}")

    if do_sync:
        _run_sync(root)


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--dry-run", is_flag=True, help="Preview changes without writing files.")
def sync(root_dir: Path, dry_run: bool) -> None:
    """Synthesize managed files and scaffold missing user files across the monorepo."""
    _run_sync(root_dir.resolve(), dry_run=dry_run)


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
def check(root_dir: Path) -> None:
    """Validate manifests, platform policies, contracts, and managed-file drift."""
    root = root_dir.resolve()
    try:
        platform = load_platform_config(root)
        products = discover_products(root)
    except (FileNotFoundError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc

    violations = validate_workspace(platform, products)
    _, specs = resolve_workspace(platform, products, root=root)
    drift = check_managed_drift(root, specs)

    for v in violations:
        console.print(f"[red]Policy error[/red] [{v.scope}]: {v.message}")
    for d in drift:
        console.print(f"[red]Drift error[/red] [{d.relative_path}]: {d.reason}")

    if violations or drift:
        raise click.ClickException(
            f"Check failed: {len(violations)} policy error(s), {len(drift)} drift issue(s)."
        )

    console.print(
        f"[green]Check passed[/green]: {len(products)} data product(s), "
        f"{sum(1 for s in specs if s.ownership.value == 'managed')} managed file(s) verified."
    )


@main.command()
@click.argument("product")
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--skip-ingest", is_flag=True, help="Skip ingestion step.")
@click.option("--skip-export", is_flag=True, help="Skip export step.")
@click.option(
    "--capture-schema/--no-capture-schema",
    default=True,
    show_default=True,
    help="Snapshot dlt DuckDB schema into schemas/raw.yaml and re-sync external_models.yaml.",
)
@click.option("--test-only", is_flag=True, help="Run SQLMesh unit tests only.")
def dev(
    product: str,
    root_dir: Path,
    skip_ingest: bool,
    skip_export: bool,
    capture_schema: bool,
    test_only: bool,
) -> None:
    """Run local DuckDB ingest -> schema capture -> SQLMesh -> export for <domain>/<name>."""
    root = root_dir.resolve()
    try:
        run_product_dev(
            root,
            product,
            skip_ingest=skip_ingest,
            skip_export=skip_export,
            capture_schema=capture_schema,
            test_only=test_only,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(f"[green]Dev run complete[/green]: {product}")


@main.command("capture-schema")
@click.argument("product")
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
def capture_schema_cmd(product: str, root_dir: Path) -> None:
    """Capture dlt raw DuckDB table schemas into schemas/raw.yaml and sync external models."""
    root = root_dir.resolve()
    try:
        item = find_product(root, product)
        db_path = root / item.path / "local_data" / "warehouse.duckdb"
        out_path = capture_raw_schemas(root, item, db_path)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(f"Captured raw schema to {out_path.relative_to(root)}")
    _run_sync(root)


@main.command()
@click.argument("product")
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
def eject(product: str, root_dir: Path) -> None:
    """Disconnect <domain>/<name> from dpf sync/check and strip managed headers."""
    root = root_dir.resolve()
    try:
        stripped = eject_product(root, product)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(
        f"[yellow]Ejected[/yellow] {product}: stripped {len(stripped)} managed header(s); "
        "set managed: false in data-product.yaml."
    )


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--base", "base_ref", default="origin/main", show_default=True)
@click.option("--changed-file", "changed_files", multiple=True, help="Explicit changed paths.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON array for CI matrices.")
def affected(
    root_dir: Path,
    base_ref: str,
    changed_files: tuple[str, ...],
    as_json: bool,
) -> None:
    """List '<domain>/<name>' data products impacted by git diff or --changed-file."""
    root = root_dir.resolve()
    products = compute_affected_products(
        root,
        changed_files=list(changed_files) if changed_files else None,
        base_ref=base_ref,
    )
    if as_json:
        click.echo(json.dumps(products))
        return
    for item in products:
        click.echo(item)


@main.command()
def plugins() -> None:
    """List registered product and horizontal workspace provider plugins."""
    for item in list_registered_providers():
        console.print(f"{item.group:32s} {item.name:18s} ({item.source})")
