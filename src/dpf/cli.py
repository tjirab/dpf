"""Click CLI entrypoint for Data Product Factory (`dpf`)."""

from __future__ import annotations

import functools
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from dpf import __version__
from dpf.ux import (
    EXIT_RUNTIME_ERROR,
    EXIT_VALIDATION_ERROR,
    OutputFormat,
    emit_json,
    emit_txt,
    should_prompt,
    with_output_options,
)

if TYPE_CHECKING:
    from rich.console import Console

    from dpf.synthesizer import SyncActionKind

_PRODUCT_ARG_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)$")


def __getattr__(name: str) -> Any:
    if name in ("UpgradeError", "perform_upgrade"):
        from dpf import upgrade as dpf_upgrade

        attr = getattr(dpf_upgrade, name)
        globals()[name] = attr
        return attr
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@functools.lru_cache(maxsize=1)
def _get_console() -> Console:
    from rich.console import Console

    return Console()


def _install_workspace_deps(root: Path, *, verbose: bool = False) -> None:
    from dpf.runner import DevStepError, sync_workspace_dependencies

    try:
        sync_workspace_dependencies(root, verbose=verbose)
    except DevStepError as exc:
        from dpf.ux import render_error_panel

        tail = exc.output.splitlines()[-15:] if exc.output else ["(no output captured)"]
        render_error_panel(
            _get_console(),
            f"Dependency sync failed: {exc.step_name}",
            tail,
            f"Run `uv sync` directly in {root} to inspect the full error.",
        )
        raise SystemExit(EXIT_RUNTIME_ERROR) from exc
    except FileNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc


def _run_sync(
    root: Path,
    *,
    dry_run: bool = False,
    show_diff: bool = False,
    prune: bool = False,
    install_deps: bool = False,
    output_format: OutputFormat = "table",
) -> dict[SyncActionKind, int]:
    from dpf.engine import resolve_workspace
    from dpf.models import discover_products, load_platform_config
    from dpf.policy import validate_workspace
    from dpf.synthesizer import (
        SyncActionKind,
        apply_sync_plan,
        compute_sync_plan,
        compute_unified_diff,
        find_orphaned_managed_files,
    )

    platform = load_platform_config(root)
    products = discover_products(root)
    violations = validate_workspace(platform, products)
    if violations:
        if output_format == "json":
            emit_json(
                {
                    "ok": False,
                    "dry_run": dry_run,
                    "policy_violations": [
                        {"scope": v.scope, "message": v.message} for v in violations
                    ],
                }
            )
        elif output_format == "txt":
            emit_txt([["POLICY", v.scope, v.message] for v in violations])
        else:
            from dpf.ux import render_error_panel

            lines = [f"[{v.scope}] {v.message}" for v in violations]
            render_error_panel(
                _get_console(),
                "Policy validation failed",
                lines,
                "Fix data-product.yaml or platform.yaml and re-run `dpf check`.",
            )
        raise SystemExit(EXIT_VALIDATION_ERROR)

    _, specs = resolve_workspace(platform, products, root=root)
    actions = compute_sync_plan(root, specs, prune=prune)
    orphans = [] if prune else find_orphaned_managed_files(root, specs)
    diffs: list[str] = []
    if show_diff and output_format == "table":
        diffs = [
            compute_unified_diff(root, action.relative_path, action.rendered_content)
            for action in actions
            if action.kind != SyncActionKind.UNCHANGED
        ]
    counts = apply_sync_plan(root, actions, dry_run=dry_run)
    deps_synced = False
    if install_deps and not dry_run:
        if output_format == "table":
            _get_console().print("[cyan]Syncing workspace dependencies[/cyan] via `uv sync`...")
        _install_workspace_deps(root)
        deps_synced = True

    if output_format == "json":
        payload: dict[str, Any] = {
            "ok": True,
            "dry_run": dry_run,
            "prune": prune,
            "counts": {k.value: v for k, v in counts.items()},
            "actions": [
                {
                    "path": a.relative_path.as_posix(),
                    "ownership": a.ownership.value,
                    "action": a.kind.value,
                }
                for a in actions
                if a.kind != SyncActionKind.UNCHANGED
            ],
            "orphaned_files": [o.relative_path.as_posix() for o in orphans],
        }
        if install_deps:
            payload["deps_synced"] = deps_synced
        emit_json(payload)
        return counts

    if output_format == "txt":
        rows = [
            [a.kind.value, a.ownership.value, a.relative_path.as_posix()]
            for a in actions
            if a.kind != SyncActionKind.UNCHANGED
        ]
        rows.extend([["ORPHAN", "managed", o.relative_path.as_posix()] for o in orphans])
        rows.append(
            [
                "SUMMARY",
                f"created={counts[SyncActionKind.CREATE]}",
                f"updated={counts[SyncActionKind.UPDATE]}",
                f"unchanged={counts[SyncActionKind.UNCHANGED]}",
                f"deleted={counts[SyncActionKind.DELETE]}",
            ]
        )
        emit_txt(rows)
        return counts

    from dpf.ux import render_diff, render_sync_table, render_warning_panel

    out = _get_console()
    render_sync_table(out, actions, dry_run=dry_run)
    for diff_text in diffs:
        render_diff(out, diff_text)

    prefix = "[yellow](dry-run)[/yellow] " if dry_run else ""
    delete_suffix = (
        f", {counts[SyncActionKind.DELETE]} deleted"
        if prune or counts[SyncActionKind.DELETE]
        else ""
    )
    out.print(
        f"{prefix}Sync complete: {counts[SyncActionKind.CREATE]} created, "
        f"{counts[SyncActionKind.UPDATE]} updated, "
        f"{counts[SyncActionKind.UNCHANGED]} unchanged{delete_suffix}."
    )
    if orphans:
        render_warning_panel(
            out,
            f"Orphaned managed files ({len(orphans)})",
            [o.relative_path.as_posix() for o in orphans],
            "Run `dpf sync --prune` to remove stale managed files.",
        )
    if deps_synced:
        out.print("  [green]✓[/green] Workspace dependencies synced.")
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
@click.option(
    "--transform-engine",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core", "both"]),
    default="sqlmesh",
    show_default=True,
    help="Default transformation engine ('sqlmesh', 'dbt'/'dbt-core', or 'both').",
)
@click.option(
    "--allow-transform-engine",
    "allow_transform_engines",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core"]),
    multiple=True,
    help="Additional transformation engines to allow in platform.yaml.",
)
@click.option(
    "--dpf-version",
    default=None,
    help=(
        "Optional dpf dependency specifier (PEP 508, version, git/file URL, or local path) "
        "for root [dependency-groups].dev."
    ),
)
@click.option(
    "--tff/--no-tff",
    "enable_tff",
    default=False,
    show_default=True,
    help="Enable transformation fitness functions (tff) config and CI checks.",
)
@click.option(
    "--tff-fail-under",
    "tff_fail_under",
    type=click.IntRange(0, 100),
    default=None,
    help="Minimum tff health score (0-100) required in CI (implies --tff).",
)
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
def init(
    name: str,
    target_dir: Path,
    prod_engine: str,
    transform_engine: str,
    allow_transform_engines: tuple[str, ...],
    dpf_version: str | None,
    enable_tff: bool,
    tff_fail_under: int | None,
    interactive: bool | None,
) -> None:
    """Initialize a new dpf monorepo with platform.yaml, uv workspace, and base CI."""
    import yaml

    from dpf.models import (
        FitnessFunctionsPolicy,
        PlatformConfig,
        PlatformDefaults,
        PlatformMetadata,
        PlatformPolicies,
        PlatformProviders,
        ProviderPolicy,
    )
    from dpf.ux import normalize_transform_engine, prompt_init_options, render_init_next_steps

    root = target_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    platform_path = root / "platform.yaml"
    if platform_path.exists():
        raise click.ClickException(f"{platform_path} already exists.")

    if tff_fail_under is not None:
        enable_tff = True

    policy_overrides: dict[str, bool] = {}
    if transform_engine == "both":
        default_transform = "sqlmesh"
        allowed_transforms = ["sqlmesh", "dbt"]
    else:
        default_transform = normalize_transform_engine(transform_engine)
        allowed_transforms = [default_transform]

    for extra in allow_transform_engines:
        norm = normalize_transform_engine(extra)
        if norm not in allowed_transforms:
            allowed_transforms.append(norm)

    out = _get_console()
    if should_prompt(interactive):
        opts = prompt_init_options(
            name,
            prod_engine,
            transform_engine=default_transform,
            allowed_transforms=allowed_transforms,
            enable_tff=enable_tff,
            console=out,
        )
        name = opts["name"]
        prod_engine = opts["prod_engine"]
        allowed_transforms = opts["allowed_transforms"]
        default_transform = opts["default_transform"]
        enable_tff = opts["enable_tff"]
        policy_overrides = {
            key: opts[key]
            for key in (
                "generate_codeowners",
                "generate_dagster",
                "generate_catalog",
                "require_owner",
                "require_domain_tag",
                "require_mart_contracts",
            )
            if key in opts
        }

    config = PlatformConfig(
        metadata=PlatformMetadata(name=name),
        defaults=PlatformDefaults(prod_engine=prod_engine, dpf_version=dpf_version),  # type: ignore[arg-type]
        providers=PlatformProviders(
            transformation=ProviderPolicy(
                allowed=allowed_transforms,
                default=default_transform,
            )
        ),
        policies=PlatformPolicies(
            **policy_overrides,
            fitness_functions=FitnessFunctionsPolicy(
                enabled=enable_tff,
                fail_under=tff_fail_under if enable_tff else None,
            ),
        ),
    )
    payload = config.model_dump(by_alias=True)
    platform_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    out.print(f"Created {platform_path.relative_to(root)}")
    _run_sync(root)
    render_init_next_steps(out, name, prod_engine, default_transform, allowed_transforms)


@main.command()
@click.argument("product", required=False)
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--owner", default="data-team@example.com", show_default=True)
@click.option("--tag", "tags", multiple=True, default=("core",))
@click.option("--ingest/--no-ingest", default=True, show_default=True)
@click.option("--transform/--no-transform", default=True, show_default=True)
@click.option(
    "--transform-engine",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core"]),
    default=None,
    help="Transformation engine (defaults to platform.yaml providers.transformation.default).",
)
@click.option("--export/--no-export", "with_export", default=True, show_default=True)
@click.option("--sync/--no-sync", "do_sync", default=True, show_default=True)
@click.option(
    "--install/--no-install",
    "install_deps",
    default=None,
    help="Run `uv sync` after synthesizing workspace dependencies.",
)
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
def add(
    product: str | None,
    root_dir: Path,
    owner: str,
    tags: tuple[str, ...],
    ingest: bool,
    transform: bool,
    transform_engine: str | None,
    with_export: bool,
    do_sync: bool,
    install_deps: bool | None,
    interactive: bool | None,
) -> None:
    """Add a new data product (<domain>/<name>) and synthesize its files."""
    import shutil

    import yaml

    from dpf.models import load_platform_config
    from dpf.ux import normalize_transform_engine, prompt_add_options

    source_type = "custom"
    source_name: str | None = None
    resources: list[str] | None = None
    schedule: str | None = "0 * * * *"
    chosen_tags = list(tags)

    root = root_dir.resolve()
    allowed_transforms = ["sqlmesh"]
    default_transform = "sqlmesh"
    try:
        platform = load_platform_config(root)
        allowed_transforms = list(platform.providers.transformation.allowed)
        default_transform = platform.providers.transformation.default
    except FileNotFoundError:
        platform = None

    chosen_transform_provider = (
        normalize_transform_engine(transform_engine)
        if transform_engine is not None
        else default_transform
    )

    if should_prompt(interactive) or product is None:
        if not should_prompt(interactive) and product is None:
            raise click.ClickException(
                "Missing argument 'PRODUCT' (<domain>/<name>) in non-interactive mode."
            )
        opts = prompt_add_options(
            product,
            owner,
            tags,
            ingest,
            transform,
            with_export,
            allowed_transforms=allowed_transforms,
            default_transform=chosen_transform_provider,
        )
        product = opts["product"]
        owner = opts["owner"]
        chosen_tags = opts["tags"]
        ingest = opts["ingest"]
        source_type = opts["source_type"]
        source_name = opts["source_name"]
        resources = opts["resources"]
        schedule = opts["schedule"]
        transform = opts["transform"]
        chosen_transform_provider = opts["transform_provider"]
        with_export = opts["export"]

    assert product is not None
    match = _PRODUCT_ARG_RE.match(product)
    if not match:
        raise click.ClickException("Product must match '<domain>/<name>' (lowercase snake_case).")
    domain, name = match.groups()
    if not any([ingest, transform, with_export]):
        raise click.ClickException(
            "Select at least one capability (--ingest/--transform/--export)."
        )

    if platform is None:
        load_platform_config(root)

    product_dir = root / "products" / domain / name
    manifest_path = product_dir / "data-product.yaml"
    if manifest_path.exists():
        raise click.ClickException(f"Data product already exists at {manifest_path}")

    capabilities: dict[str, Any] = {}
    if ingest:
        ing_cfg: dict[str, Any] = {
            "provider": "dlt",
            "source": {
                "type": source_type,
                "name": source_name or f"{domain}_{name}_source",
                "resources": resources or [name],
                "writeDisposition": "merge",
                "primaryKey": "id",
            },
        }
        if schedule:
            ing_cfg["schedule"] = schedule
        capabilities["ingestion"] = ing_cfg
    if transform:
        mart_name = f"mart_{name}"
        transform_cfg: dict[str, Any] = {
            "provider": chosen_transform_provider,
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
        if chosen_transform_provider == "sqlmesh":
            transform_cfg["dialect"] = "duckdb"
        capabilities["transformation"] = transform_cfg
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
            "tags": chosen_tags,
        },
        "capabilities": capabilities,
    }
    product_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(yaml.safe_dump(manifest_data, sort_keys=False), encoding="utf-8")
    out = _get_console()
    out.print(f"Created {manifest_path.relative_to(root)}")

    if do_sync:
        _run_sync(root)
        if install_deps is None and should_prompt(interactive) and shutil.which("uv"):
            from rich.prompt import Confirm

            install_deps = Confirm.ask(
                "Install/sync workspace dependencies now with `uv sync`?",
                default=True,
            )
        if install_deps:
            out.print("[cyan]Installing workspace dependencies[/cyan] via `uv sync`...")
            _install_workspace_deps(root)
            out.print("  [green]✓[/green] Workspace dependencies synced.")
        elif not (root / ".venv" / "bin" / "python").is_file():
            out.print(
                f"[dim]Next: run[/dim] [cyan]uv sync[/cyan] [dim](or[/dim] "
                f"[cyan]dpf sync --install[/cyan][dim]) to install dependencies, then[/dim] "
                f"[cyan]dpf dev {domain}/{name}[/cyan][dim].[/dim]"
            )


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--dry-run", is_flag=True, help="Preview changes without writing files.")
@click.option("--diff", "show_diff", is_flag=True, help="Show colorized unified diffs.")
@click.option(
    "--prune",
    is_flag=True,
    help="Delete orphaned managed files no longer declared in manifests.",
)
@click.option(
    "--install",
    "install_deps",
    is_flag=True,
    help="Run `uv sync` after syncing files (ignored with --dry-run).",
)
@with_output_options
def sync(
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    prune: bool,
    install_deps: bool,
    output_format: OutputFormat,
) -> None:
    """Synthesize managed files and scaffold missing user files across the monorepo."""
    _run_sync(
        root_dir.resolve(),
        dry_run=dry_run,
        show_diff=show_diff,
        prune=prune,
        install_deps=install_deps,
        output_format=output_format,
    )


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--diff", "show_diff", is_flag=True, help="Show unified diffs for drifted files.")
@click.option(
    "--strict",
    is_flag=True,
    help="Treat orphaned managed files as validation errors instead of warnings.",
)
@with_output_options
def check(root_dir: Path, show_diff: bool, strict: bool, output_format: OutputFormat) -> None:
    """Validate manifests, platform policies, contracts, and managed-file drift."""
    from dpf.engine import resolve_workspace
    from dpf.models import discover_products, load_platform_config
    from dpf.policy import validate_workspace
    from dpf.synthesizer import (
        check_managed_drift,
        compute_unified_diff,
        find_orphaned_managed_files,
    )

    root = root_dir.resolve()
    try:
        platform = load_platform_config(root)
        products = discover_products(root)
    except (FileNotFoundError, ValueError) as exc:
        if output_format == "json":
            emit_json({"ok": False, "error": str(exc)})
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        if output_format == "txt":
            emit_txt([["ERROR", str(exc)]])
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        raise click.ClickException(str(exc)) from exc

    violations = validate_workspace(platform, products)
    _, specs = resolve_workspace(platform, products, root=root)
    drift = check_managed_drift(root, specs)
    orphans = find_orphaned_managed_files(root, specs)
    managed_count = sum(1 for s in specs if s.ownership.value == "managed")
    ok = not violations and not drift and (not strict or not orphans)

    if output_format == "json":
        emit_json(
            {
                "ok": ok,
                "products": len(products),
                "managed_files": managed_count,
                "policy_violations": [
                    {"scope": v.scope, "message": v.message} for v in violations
                ],
                "drift_issues": [
                    {"path": d.relative_path.as_posix(), "reason": d.reason} for d in drift
                ],
                "orphaned_files": [
                    {"path": o.relative_path.as_posix(), "reason": o.reason} for o in orphans
                ],
            }
        )
        raise SystemExit(0 if ok else EXIT_VALIDATION_ERROR)

    if output_format == "txt":
        if ok:
            rows = [["OK", f"products={len(products)}", f"managed={managed_count}"]]
            rows.extend([["ORPHAN", o.relative_path.as_posix(), o.reason] for o in orphans])
            emit_txt(rows)
            return
        rows = [["POLICY", v.scope, v.message] for v in violations]
        rows.extend([["DRIFT", d.relative_path.as_posix(), d.reason] for d in drift])
        rows.extend([["ORPHAN", o.relative_path.as_posix(), o.reason] for o in orphans])
        emit_txt(rows)
        raise SystemExit(EXIT_VALIDATION_ERROR)

    from rich.markup import escape

    from dpf.ux import render_diff, render_error_panel, render_warning_panel

    out = _get_console()
    if violations:
        render_error_panel(
            out,
            f"Policy errors ({len(violations)})",
            [f"[{v.scope}] {v.message}" for v in violations],
            "Fix data-product.yaml or platform.yaml and re-run `dpf check`.",
        )

    if drift:
        render_error_panel(
            out,
            f"Managed drift detected ({len(drift)})",
            [f"[{d.relative_path}] {d.reason}" for d in drift],
            "Run `dpf sync` to restore managed files, `dpf sync --dry-run --diff` to inspect, "
            "or `dpf eject <domain>/<name>` to opt out.",
        )
        if show_diff:
            for d in drift:
                diff_text = compute_unified_diff(root, d.relative_path, d.expected_content)
                render_diff(out, diff_text)

    if orphans:
        panel_fn = render_error_panel if strict else render_warning_panel
        panel_fn(
            out,
            f"Orphaned managed files ({len(orphans)})",
            [escape(f"[{o.relative_path.as_posix()}] {o.reason}") for o in orphans],
            "Run `dpf sync --prune` to remove stale managed files.",
        )

    if not ok:
        raise SystemExit(EXIT_VALIDATION_ERROR)

    out.print(
        f"[green]Check passed[/green]: {len(products)} data product(s), "
        f"{managed_count} managed file(s) verified."
    )


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@with_output_options
def status(root_dir: Path, output_format: OutputFormat) -> None:
    """Show a summary of all data products, capabilities, drift, and policy status."""
    from dpf.models import discover_products, load_platform_config
    from dpf.ux import build_status_rows

    root = root_dir.resolve()
    try:
        platform = load_platform_config(root)
        products = discover_products(root)
    except (FileNotFoundError, ValueError) as exc:
        if output_format == "json":
            emit_json({"ok": False, "error": str(exc)})
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        if output_format == "txt":
            emit_txt([["ERROR", str(exc)]])
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        raise click.ClickException(str(exc)) from exc

    rows = build_status_rows(root, platform, products)
    if output_format == "json":
        emit_json(
            {
                "platform": platform.metadata.name,
                "prod_engine": platform.defaults.prod_engine,
                "products": rows,
            }
        )
        return
    if output_format == "txt":
        emit_txt(
            [
                [
                    r["product"],
                    r["owner"],
                    "managed" if r["managed"] else "ejected",
                    f"drift={r['drift_count']}",
                    f"policy={r['policy_count']}",
                ]
                for r in rows
            ]
        )
        return
    from dpf.ux import render_status_table

    render_status_table(_get_console(), platform.metadata.name, platform.defaults.prod_engine, rows)


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@with_output_options
def doctor(root_dir: Path, output_format: OutputFormat) -> None:
    """Verify local Python, uv, git, and workspace toolchains."""
    from dpf.runner import collect_doctor_checks

    root = root_dir.resolve()
    checks = collect_doctor_checks(root)
    all_ok = all(c.ok for c in checks)
    if output_format == "json":
        emit_json(
            {
                "ok": all_ok,
                "checks": [
                    {"name": c.name, "ok": c.ok, "detail": c.detail, "hint": c.hint}
                    for c in checks
                ],
            }
        )
        raise SystemExit(0 if all_ok else EXIT_RUNTIME_ERROR)

    if output_format == "txt":
        emit_txt(
            [
                ["OK" if c.ok else "FAIL", c.name, c.detail, c.hint]
                for c in checks
            ]
        )
        raise SystemExit(0 if all_ok else EXIT_RUNTIME_ERROR)

    from dpf.ux import render_doctor_table

    render_doctor_table(_get_console(), checks)
    if not all_ok:
        raise SystemExit(EXIT_RUNTIME_ERROR)


@main.command()
@click.argument("product", required=False)
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@with_output_options
def info(product: str | None, root_dir: Path, output_format: OutputFormat) -> None:
    """Display dpf CLI, workspace platform, or single data-product metadata."""
    import yaml

    from dpf.diagnostics import collect_product_info, collect_workspace_info

    root = root_dir.resolve()
    try:
        data = (
            collect_product_info(root, product)
            if product is not None
            else collect_workspace_info(root)
        )
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        if output_format == "json":
            emit_json({"ok": False, "error": str(exc)})
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        if output_format == "txt":
            emit_txt([["ERROR", str(exc)]])
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        raise click.ClickException(str(exc)) from exc

    if output_format == "json":
        emit_json(data)
        return

    if output_format == "txt":
        if product is not None:
            emit_txt(
                [
                    ["product", data["product"]],
                    ["path", data["path"]],
                    ["package", data["package_name"]],
                    ["mode", "managed" if data["managed"] else "ejected"],
                    ["owner", data["owner"]],
                    ["duckdb_exists", str(data["local_state"]["duckdb_exists"]).lower()],
                    ["drift_count", str(data["files"]["drift_count"])],
                    ["policy_violation_count", str(data["files"]["policy_violation_count"])],
                ]
            )
            return
        ws = data["workspace"]
        rows = [
            ["dpf_version", data["environment"]["dpf_version"]],
            ["python", data["environment"]["python_version"]],
        ]
        if ws["initialized"]:
            rows.extend(
                [
                    ["workspace", ws["name"]],
                    ["prod_engine", ws["defaults"]["prod_engine"]],
                    ["products", str(ws["product_counts"]["total"])],
                    ["plugins", str(len(data["plugins"]))],
                ]
            )
        else:
            rows.append(["workspace", "uninitialized"])
        emit_txt(rows)
        return

    from dpf.ux import render_product_info, render_workspace_info

    out = _get_console()
    if product is not None:
        render_product_info(out, data)
    else:
        render_workspace_info(out, data)


@main.command()
@click.argument("product", required=False)
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@with_output_options
def debug(product: str | None, root_dir: Path, output_format: OutputFormat) -> None:
    """Run comprehensive environment, workspace, and product diagnostics."""
    from dpf.diagnostics import collect_debug_report

    report = collect_debug_report(root_dir.resolve(), product_id=product)
    if output_format == "json":
        emit_json(report.to_dict())
        raise SystemExit(0 if report.ok else EXIT_RUNTIME_ERROR)

    if output_format == "txt":
        emit_txt(
            [
                [c.status.upper(), c.category, c.name, c.detail, c.hint]
                for c in report.checks
            ]
        )
        raise SystemExit(0 if report.ok else EXIT_RUNTIME_ERROR)

    from dpf.ux import render_debug_report

    render_debug_report(_get_console(), report)
    if not report.ok:
        raise SystemExit(EXIT_RUNTIME_ERROR)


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
@click.option("--test-only", is_flag=True, help="Run transformation tests only.")
@click.option(
    "--with-upstream",
    is_flag=True,
    help="Run upstream consumed products in topological order first.",
)
@click.option("--verbose", is_flag=True, help="Stream raw subprocess output directly.")
@click.option(
    "--sync-deps/--no-sync-deps",
    default=True,
    show_default=True,
    help="Automatically run `uv sync` if .venv or required product dependencies are missing.",
)
def dev(
    product: str,
    root_dir: Path,
    skip_ingest: bool,
    skip_export: bool,
    capture_schema: bool,
    test_only: bool,
    with_upstream: bool,
    verbose: bool,
    sync_deps: bool,
) -> None:
    """Run local DuckDB ingest -> schema capture -> transform -> export for <domain>/<name>."""
    from rich.markup import escape

    from dpf.runner import DevStepError, run_product_dev

    root = root_dir.resolve()
    out = _get_console()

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
            skip_ingest=skip_ingest,
            skip_export=skip_export,
            capture_schema=capture_schema,
            test_only=test_only,
            with_upstream=with_upstream,
            verbose=verbose,
            sync_deps=sync_deps,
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


@main.command("capture-schema")
@click.argument("product")
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
def capture_schema_cmd(product: str, root_dir: Path) -> None:
    """Capture dlt raw DuckDB table schemas into schemas/raw.yaml and sync external models."""
    from dpf.runner import capture_raw_schemas, find_product

    root = root_dir.resolve()
    try:
        item = find_product(root, product)
        db_path = root / item.path / "local_data" / "warehouse.duckdb"
        out_path = capture_raw_schemas(root, item, db_path)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    _get_console().print(f"Captured raw schema to {out_path.relative_to(root)}")
    _run_sync(root)


@main.command()
@click.argument("product")
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
def eject(product: str, root_dir: Path) -> None:
    """Disconnect <domain>/<name> from dpf sync/check and strip managed headers."""
    from dpf.runner import eject_product

    root = root_dir.resolve()
    try:
        stripped = eject_product(root, product)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    _get_console().print(
        f"[yellow]Ejected[/yellow] {product}: stripped {len(stripped)} managed header(s); "
        "set managed: false in data-product.yaml."
    )


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--base", "base_ref", default="origin/main", show_default=True)
@click.option("--changed-file", "changed_files", multiple=True, help="Explicit changed paths.")
@with_output_options
def affected(
    root_dir: Path,
    base_ref: str,
    changed_files: tuple[str, ...],
    output_format: OutputFormat,
) -> None:
    """List '<domain>/<name>' data products impacted by git diff or --changed-file."""
    from dpf.affected import compute_affected_products

    root = root_dir.resolve()
    products = compute_affected_products(
        root,
        changed_files=list(changed_files) if changed_files else None,
        base_ref=base_ref,
    )
    if output_format == "json":
        emit_json(products)
        return
    if output_format == "txt":
        emit_txt([[p] for p in products])
        return
    from dpf.ux import render_affected_table

    render_affected_table(_get_console(), products)


@main.command()
@click.argument("product", required=False)
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@with_output_options
def lineage(product: str | None, root_dir: Path, output_format: OutputFormat) -> None:
    """Inspect workspace or single-product upstream/downstream lineage."""
    import yaml

    from dpf.explorer import build_lineage_view

    root = root_dir.resolve()
    try:
        view = build_lineage_view(root, product_id=product)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        if output_format == "json":
            emit_json({"ok": False, "error": str(exc)})
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        if output_format == "txt":
            emit_txt([["ERROR", str(exc)]])
            raise SystemExit(EXIT_RUNTIME_ERROR) from exc
        raise click.ClickException(str(exc)) from exc

    if output_format == "json":
        emit_json(view)
        return

    if output_format == "txt":
        if product is None:
            rows = [
                [
                    "PRODUCT",
                    p["id"],
                    ",".join(p["capabilities"]),
                    ",".join(p["consumes"]) or "-",
                ]
                for p in view["products"]
            ]
            rows.extend([["EDGE", e["from"], e["to"], e["mart"]] for e in view["edges"]])
            emit_txt(rows)
            return
        rows = [
            ["UPSTREAM", e["from"], e["to"], e["mart"]] for e in view["upstream_edges"]
        ]
        rows.extend(
            [["DOWNSTREAM", e["from"], e["to"], e["mart"]] for e in view["downstream_edges"]]
        )
        emit_txt(rows)
        return

    from dpf.ux import render_lineage_tree

    render_lineage_tree(_get_console(), view)


@main.command()
@click.option("--path", "root_dir", type=click.Path(path_type=Path), default=Path("."))
@click.option("--out", "out_path", type=click.Path(path_type=Path), default=None)
@click.option(
    "--open/--no-open",
    "open_browser",
    default=False,
    show_default=True,
    help="Open the generated HTML explorer in the default web browser.",
)
@click.option(
    "--serve",
    is_flag=True,
    help="Serve the explorer directory over localhost HTTP.",
)
@click.option("--port", default=8765, show_default=True, type=int)
def explore(
    root_dir: Path,
    out_path: Path | None,
    open_browser: bool,
    serve: bool,
    port: int,
) -> None:
    """Generate and optionally open/serve the interactive HTML catalog explorer."""
    import webbrowser

    import yaml

    from dpf.explorer import generate_explorer_html, serve_explorer_directory

    root = root_dir.resolve()
    resolved_out = out_path.resolve() if out_path is not None else None
    try:
        html_path = generate_explorer_html(root, out_path=resolved_out)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        raise click.ClickException(str(exc)) from exc

    out = _get_console()
    out.print(f"Generated explorer: [cyan]{html_path}[/cyan] ({html_path.as_uri()})")
    if open_browser:
        webbrowser.open(html_path.as_uri())
    if serve:
        serve_explorer_directory(
            html_path.parent,
            port=port,
            on_ready=lambda url: out.print(
                f"Serving explorer at [cyan]{url}/{html_path.name}[/cyan] (Ctrl-C to stop)"
            ),
        )


@main.command()
@with_output_options
def plugins(output_format: OutputFormat) -> None:
    """List registered product and horizontal workspace provider plugins."""
    from dpf.plugins import list_registered_providers

    items = list_registered_providers()
    if output_format == "json":
        emit_json([{"group": i.group, "name": i.name, "source": i.source} for i in items])
        return
    if output_format == "txt":
        emit_txt([[i.group, i.name, i.source] for i in items])
        return
    from dpf.ux import render_plugins_table

    render_plugins_table(_get_console(), items)


@main.command()
@click.option(
    "--version",
    "target_version",
    default=None,
    help="Install a specific GitHub release tag or ref (e.g. v0.2.0).",
)
@click.option(
    "--edge",
    is_flag=True,
    help="Install the latest commit from the GitHub main branch.",
)
@click.option(
    "--check",
    "check_only",
    is_flag=True,
    help="Check for a newer release without modifying the local installation.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Reinstall even if already up to date or running from an editable checkout.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the resolved target and uv command without executing it.",
)
@with_output_options
def upgrade(
    target_version: str | None,
    edge: bool,
    check_only: bool,
    force: bool,
    dry_run: bool,
    output_format: OutputFormat,
) -> None:
    """Install or upgrade the local `dpf` CLI from GitHub via `uv tool`."""
    cli_mod = sys.modules[__name__]
    perform_upgrade_fn = cli_mod.perform_upgrade
    upgrade_error_cls = cli_mod.UpgradeError

    try:
        result = perform_upgrade_fn(
            version=target_version,
            edge=edge,
            check_only=check_only,
            force=force,
            dry_run=dry_run,
        )
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc
    except upgrade_error_cls as exc:
        if output_format == "json":
            emit_json({"ok": False, "error": str(exc), "hint": exc.hint})
        elif output_format == "txt":
            emit_txt([["ERROR", str(exc), exc.hint]])
        else:
            from dpf.ux import render_error_panel

            render_error_panel(
                _get_console(), "Upgrade failed", str(exc).splitlines(), exc.hint
            )
        raise SystemExit(EXIT_RUNTIME_ERROR) from exc

    if result.upgraded:
        status = "upgraded"
    elif result.already_up_to_date:
        status = "up_to_date"
    elif dry_run:
        status = "dry_run"
    else:
        status = "update_available"

    if output_format == "json":
        emit_json(
            {
                "status": status,
                "current_version": result.current_version,
                "target_version": result.target.version_label,
                "target_ref": result.target.ref,
                "source": result.target.source,
                "package_spec": result.target.package_spec,
                "command": result.command,
                "upgraded": result.upgraded,
                "already_up_to_date": result.already_up_to_date,
            }
        )
        return

    if output_format == "txt":
        emit_txt(
            [
                [
                    status,
                    result.current_version,
                    result.target.version_label,
                    result.target.ref,
                    result.target.package_spec,
                ]
            ]
        )
        return

    out = _get_console()
    if dry_run:
        out.print(
            f"[yellow](dry-run)[/yellow] Target: {result.target.version_label} "
            f"({result.target.source}) -> [cyan]{' '.join(result.command)}[/cyan]"
        )
        return
    if result.already_up_to_date and not force:
        out.print(
            f"[green]dpf is already up to date[/green] (v{result.current_version})."
        )
        return
    if check_only:
        out.print(
            f"[cyan]Update available:[/cyan] v{result.current_version} -> "
            f"{result.target.version_label} ({result.target.ref}). "
            "Run `dpf upgrade` to install."
        )
        return
    out.print(
        f"[green]Upgraded dpf[/green]: v{result.current_version} -> "
        f"{result.target.version_label} ({result.target.ref})."
    )


@main.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion(shell: str) -> None:
    """Print shell completion script for bash, zsh, or fish."""
    from click.shell_completion import get_completion_class

    comp_cls = get_completion_class(shell)
    assert comp_cls is not None
    comp = comp_cls(main, {}, "dpf", "_DPF_COMPLETE")
    click.echo(comp.source())
