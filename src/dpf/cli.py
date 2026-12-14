"""Click CLI entrypoint for Data Product Factory (`dpf`)."""

from __future__ import annotations

import functools
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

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

    from dpf.lifecycle import LifecycleError, MutationResult
    from dpf.models import LoadedProduct, PlatformConfig
    from dpf.synthesizer import SyncAction, SyncActionKind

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


def _build_conflict_hint(conflicts: list[SyncAction]) -> str:
    for conflict in conflicts:
        parts = conflict.relative_path.parts
        if len(parts) >= 4 and parts[0] == "products":
            product_id = f"{parts[1]}/{parts[2]}"
            rel = "/".join(parts[3:])
            return (
                f"Run `dpf sync --force` to overwrite local edits, or "
                f"`dpf eject {product_id} --file {rel}` (or add to `unmanagedFiles` in "
                "data-product.yaml) to keep them."
            )
    return (
        "Run `dpf sync --force` to overwrite local edits, or inspect changes with "
        "`dpf sync --dry-run --diff`."
    )


def _emit_sync_conflicts(
    root: Path,
    conflicts: list[SyncAction],
    *,
    output_format: OutputFormat,
) -> None:
    from dpf.synthesizer import compute_unified_diff

    hint = _build_conflict_hint(conflicts)
    diffs = [
        compute_unified_diff(root, c.relative_path, c.rendered_content)
        for c in conflicts
    ]
    if output_format == "json":
        emit_json(
            {
                "ok": False,
                "dry_run": False,
                "conflicts": [
                    {
                        "path": c.relative_path.as_posix(),
                        "reason": c.conflict_reason,
                        "diff": diff_text,
                    }
                    for c, diff_text in zip(conflicts, diffs, strict=True)
                ],
                "hint": hint,
            }
        )
        return
    if output_format == "txt":
        emit_txt(
            [["CONFLICT", c.relative_path.as_posix(), c.conflict_reason] for c in conflicts]
        )
        return

    from rich.markup import escape

    from dpf.ux import render_diff, render_error_panel

    out = _get_console()
    render_error_panel(
        out,
        f"Sync aborted: {len(conflicts)} locally modified managed file(s)",
        [escape(f"[{c.relative_path.as_posix()}] {c.conflict_reason}") for c in conflicts],
        hint,
    )
    for diff_text in diffs:
        render_diff(out, diff_text)


def _run_sync(
    root: Path,
    *,
    dry_run: bool = False,
    show_diff: bool = False,
    prune: bool = False,
    force: bool = False,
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

    wir, specs = resolve_workspace(platform, products, root=root)
    actions = compute_sync_plan(
        root,
        specs,
        prune=prune,
        force=force,
        unmanaged_paths=wir.unmanaged_files,
    )
    conflicts = [a for a in actions if a.conflict]
    if conflicts and not dry_run:
        _emit_sync_conflicts(root, conflicts, output_format=output_format)
        raise SystemExit(EXIT_VALIDATION_ERROR)

    orphans = (
        []
        if prune
        else find_orphaned_managed_files(root, specs, unmanaged_paths=wir.unmanaged_files)
    )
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
        if conflicts:
            payload["conflicts"] = [c.relative_path.as_posix() for c in conflicts]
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
    if conflicts:
        from rich.markup import escape

        render_warning_panel(
            out,
            f"Local edits would block `dpf sync` ({len(conflicts)})",
            [escape(f"[{c.relative_path.as_posix()}] {c.conflict_reason}") for c in conflicts],
            _build_conflict_hint(conflicts),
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
@click.option("--bi/--no-bi", "with_bi", default=False, show_default=True)
@click.option("--bi-title", default=None, help="Optional BI dashboard title.")
@click.option("--bi-port", default=8501, show_default=True, type=int, help="BI dashboard port.")
@click.option("--api/--no-api", "with_api", default=False, show_default=True)
@click.option("--api-title", default=None, help="Optional FastAPI title.")
@click.option("--api-port", default=8000, show_default=True, type=int, help="API server port.")
@click.option(
    "--consume",
    "consumes",
    multiple=True,
    help="Upstream mart to consume (<domain>/<name>.<mart>).",
)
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
    with_bi: bool,
    bi_title: str | None,
    bi_port: int,
    with_api: bool,
    api_title: str | None,
    api_port: int,
    consumes: tuple[str, ...],
    do_sync: bool,
    install_deps: bool | None,
    interactive: bool | None,
) -> None:
    """Add a new data product (<domain>/<name>) and synthesize its files."""
    import shutil

    import yaml
    from pydantic import ValidationError

    from dpf.lifecycle import (
        build_api_dict,
        build_bi_dict,
        build_export_dict,
        build_export_target_dict,
        build_ingestion_dict,
        build_mart_dict,
        build_transformation_dict,
        discover_available_upstream_marts,
    )
    from dpf.models import DataProduct, LoadedProduct, discover_products, load_platform_config
    from dpf.policy import validate_workspace
    from dpf.ux import normalize_transform_engine, prompt_add_options, render_error_panel

    source_type = "custom"
    source_name: str | None = None
    resources: list[str] | None = None
    schedule: str | None = "0 * * * *"
    chosen_tags = list(tags)
    chosen_consumes = list(consumes)

    root = root_dir.resolve()
    allowed_transforms = ["sqlmesh"]
    default_transform = "sqlmesh"
    existing_products: list[LoadedProduct] = []
    available_consumes: list[str] = []
    try:
        platform = load_platform_config(root)
        allowed_transforms = list(platform.providers.transformation.allowed)
        default_transform = platform.providers.transformation.default
        existing_products = discover_products(root)
        available_consumes = discover_available_upstream_marts(existing_products)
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
            bi=with_bi,
            api=with_api,
            consumes=consumes,
            available_consumes=available_consumes,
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
        with_bi = opts["bi"]
        with_api = opts["api"]
        chosen_consumes = opts["consumes"]

    assert product is not None
    match = _PRODUCT_ARG_RE.match(product)
    if not match:
        raise click.ClickException("Product must match '<domain>/<name>' (lowercase snake_case).")
    domain, name = match.groups()
    if not any([ingest, transform, with_export, with_bi, with_api]):
        raise click.ClickException(
            "Select at least one capability (--ingest/--transform/--export/--bi/--api)."
        )

    if platform is None:
        platform = load_platform_config(root)

    products_root = Path(platform.defaults.products_dir)
    product_rel = (
        Path(domain) / name if products_root == Path(".") else products_root / domain / name
    )
    product_dir = root / product_rel
    manifest_path = product_dir / "data-product.yaml"
    if manifest_path.exists():
        raise click.ClickException(f"Data product already exists at {manifest_path}")

    capabilities: dict[str, Any] = {}
    if ingest:
        capabilities["ingestion"] = build_ingestion_dict(
            provider=platform.providers.ingestion.default,
            source_type=source_type,
            source_name=source_name or f"{domain}_{name}_source",
            resources=resources or [name],
            schedule=schedule,
        )
    if transform:
        mart_name = f"mart_{name}"
        capabilities["transformation"] = build_transformation_dict(
            provider=chosen_transform_provider,
            marts=[build_mart_dict(mart_name)],
        )
    if with_export:
        mart_name = f"mart_{name}"
        capabilities["export"] = build_export_dict(
            provider=platform.providers.export.default,
            targets=[build_export_target_dict(f"{domain}-{name}-export", from_mart=mart_name)],
        )
    if with_bi:
        capabilities["bi"] = build_bi_dict(
            provider=platform.providers.bi.default,
            title=bi_title,
            port=bi_port,
        )
    if with_api:
        capabilities["api"] = build_api_dict(
            provider=platform.providers.api.default,
            title=api_title,
            port=api_port,
        )

    manifest_data: dict[str, Any] = {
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
    if chosen_consumes:
        manifest_data["consumes"] = chosen_consumes

    try:
        candidate = DataProduct.model_validate(manifest_data)
    except (ValidationError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc

    candidate_products = [
        *existing_products,
        LoadedProduct(manifest=candidate, path=product_rel),
    ]
    violations = validate_workspace(platform, candidate_products)
    if violations:
        render_error_panel(
            _get_console(),
            "Policy validation failed",
            [f"[{v.scope}] {v.message}" for v in violations],
            "Adjust options or platform.yaml and re-run `dpf add`.",
        )
        raise SystemExit(EXIT_VALIDATION_ERROR)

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
    "--force",
    is_flag=True,
    help="Overwrite locally modified managed files.",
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
    force: bool,
    install_deps: bool,
    output_format: OutputFormat,
) -> None:
    """Synthesize managed files and scaffold missing user files across the monorepo."""
    _run_sync(
        root_dir.resolve(),
        dry_run=dry_run,
        show_diff=show_diff,
        prune=prune,
        force=force,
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
    wir, specs = resolve_workspace(platform, products, root=root)
    drift = check_managed_drift(root, specs)
    orphans = find_orphaned_managed_files(root, specs, unmanaged_paths=wir.unmanaged_files)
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
            "Run `dpf sync --force` to restore managed files, `dpf sync --dry-run --diff` to "
            "inspect, or `dpf eject <domain>/<name> [--file <relpath>]` to opt out.",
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
@click.option(
    "--file",
    "files",
    multiple=True,
    help="Opt out specific managed file(s) relative to the product directory (repeatable).",
)
def eject(product: str, root_dir: Path, files: tuple[str, ...]) -> None:
    """Disconnect <domain>/<name> (or specific files via --file) from dpf sync/check."""
    from dpf.runner import eject_product, eject_product_files

    root = root_dir.resolve()
    try:
        if files:
            opted_out, stripped = eject_product_files(root, product, files)
            _get_console().print(
                f"[yellow]Ejected file(s)[/yellow] from {product}: "
                f"{', '.join(opted_out)} (stripped {len(stripped)} managed header(s); "
                "added to unmanagedFiles in data-product.yaml)."
            )
            return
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


def _with_lifecycle_sync_options(
    *,
    default_prune: bool = True,
    include_install: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def _decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        wrapped = with_output_options(func)
        if include_install:
            wrapped = click.option(
                "--install/--no-install",
                "install_deps",
                default=None,
                help="Run `uv sync` after synthesizing workspace dependencies.",
            )(wrapped)
        wrapped = click.option(
            "--prune/--no-prune",
            default=default_prune,
            show_default=True,
            help="Delete orphaned managed files no longer declared in manifests.",
        )(wrapped)
        wrapped = click.option(
            "--sync/--no-sync",
            "do_sync",
            default=True,
            show_default=True,
            help="Synthesize workspace files after updating the manifest.",
        )(wrapped)
        wrapped = click.option(
            "--diff",
            "show_diff",
            is_flag=True,
            help="Show unified diffs for manifest and synthesized files.",
        )(wrapped)
        wrapped = click.option(
            "--dry-run",
            is_flag=True,
            help="Validate and preview changes without modifying files on disk.",
        )(wrapped)
        wrapped = click.option(
            "--path",
            "root_dir",
            type=click.Path(path_type=Path),
            default=Path("."),
        )(wrapped)
        return wrapped

    return _decorator


def _handle_lifecycle_error(exc: LifecycleError, output_format: OutputFormat) -> NoReturn:
    if output_format == "json":
        payload: dict[str, Any] = {"ok": False, "error": exc.message}
        if exc.violations:
            payload["policy_violations"] = [
                {"scope": v.scope, "message": v.message} for v in exc.violations
            ]
        if exc.hint:
            payload["hint"] = exc.hint
        emit_json(payload)
    elif output_format == "txt":
        rows = (
            [["POLICY", v.scope, v.message] for v in exc.violations]
            if exc.violations
            else [["ERROR", exc.message]]
        )
        emit_txt(rows)
    else:
        from dpf.ux import render_error_panel

        lines = (
            [f"[{v.scope}] {v.message}" for v in exc.violations]
            if exc.violations
            else exc.message.splitlines()
        )
        title = exc.message if exc.violations else "Lifecycle command failed"
        render_error_panel(_get_console(), title, lines, exc.hint)
    raise SystemExit(exc.exit_code) from exc


def _finish_lifecycle_mutation(
    root: Path,
    result: MutationResult,
    *,
    do_sync: bool,
    prune: bool,
    show_diff: bool,
    install_deps: bool | None = None,
    interactive: bool | None = False,
    prompt_install: bool = False,
    output_format: OutputFormat = "table",
) -> None:
    import shutil

    from dpf.engine import resolve_workspace
    from dpf.synthesizer import (
        SyncActionKind,
        apply_sync_plan,
        compute_sync_plan,
        compute_unified_diff,
        find_orphaned_managed_files,
    )

    actions: list[SyncAction] = []
    counts: dict[SyncActionKind, int] = {}
    orphans = []
    diffs: list[str] = []
    deps_synced = False

    if do_sync:
        wir, specs = resolve_workspace(result.platform, result.candidate_products, root=root)
        actions = compute_sync_plan(
            root,
            specs,
            prune=prune,
            unmanaged_paths=wir.unmanaged_files,
        )
        conflicts = [a for a in actions if a.conflict]
        if conflicts and not result.dry_run:
            _emit_sync_conflicts(root, conflicts, output_format=output_format)
            raise SystemExit(EXIT_VALIDATION_ERROR)
        orphans = (
            []
            if prune
            else find_orphaned_managed_files(root, specs, unmanaged_paths=wir.unmanaged_files)
        )
        if show_diff and output_format == "table":
            diffs = [
                compute_unified_diff(root, action.relative_path, action.rendered_content)
                for action in actions
                if action.kind != SyncActionKind.UNCHANGED
            ]
        counts = apply_sync_plan(root, actions, dry_run=result.dry_run)

        if not result.dry_run:
            if (
                install_deps is None
                and prompt_install
                and should_prompt(interactive, json_output=(output_format == "json"))
                and shutil.which("uv")
            ):
                from dpf.ux import Confirm

                install_deps = Confirm.ask(
                    "Install/sync workspace dependencies now with `uv sync`?",
                    default=True,
                )
            if install_deps:
                if output_format == "table":
                    _get_console().print(
                        "[cyan]Installing workspace dependencies[/cyan] via `uv sync`..."
                    )
                _install_workspace_deps(root)
                deps_synced = True

    if output_format == "json":
        payload: dict[str, Any] = {
            "ok": True,
            "action": result.action,
            "product": result.product_id,
            "summary": result.summary,
            "dry_run": result.dry_run,
            "manifest_path": result.manifest_path.as_posix(),
            "leftover_user_files": [p.as_posix() for p in result.leftover_user_files],
        }
        if do_sync:
            payload["sync"] = {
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
                "deps_synced": deps_synced,
            }
        emit_json(payload)
        return

    if output_format == "txt":
        rows = [["MUTATION", result.action, result.product_id, result.summary]]
        rows.extend([["LEFTOVER", p.as_posix()] for p in result.leftover_user_files])
        if do_sync:
            rows.extend(
                [
                    [a.kind.value, a.ownership.value, a.relative_path.as_posix()]
                    for a in actions
                    if a.kind != SyncActionKind.UNCHANGED
                ]
            )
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
        return

    from dpf.ux import render_diff, render_sync_table, render_warning_panel

    out = _get_console()
    prefix = "[yellow](dry-run)[/yellow] " if result.dry_run else ""
    out.print(f"{prefix}[green]✓[/green] {result.summary}")

    if show_diff and result.manifest_diff:
        render_diff(out, result.manifest_diff)
    if do_sync:
        render_sync_table(out, actions, dry_run=result.dry_run)
        for diff_text in diffs:
            render_diff(out, diff_text)
        if orphans:
            render_warning_panel(
                out,
                f"Orphaned managed files ({len(orphans)})",
                [o.relative_path.as_posix() for o in orphans],
                "Run `dpf sync --prune` to remove stale managed files.",
            )
    if result.leftover_user_files:
        render_warning_panel(
            out,
            f"Preserved user-owned files ({len(result.leftover_user_files)})",
            [p.as_posix() for p in result.leftover_user_files],
            "These domain-owned files were intentionally preserved; delete manually if unwanted.",
        )
    if deps_synced:
        out.print("  [green]✓[/green] Workspace dependencies synced.")


def _resolve_product_arg(
    root: Path,
    product: str | None,
    interactive: bool | None,
    *,
    output_format: OutputFormat,
) -> str:
    if product is not None:
        return product
    if not should_prompt(interactive, json_output=(output_format == "json")):
        raise click.ClickException(
            "Missing argument 'PRODUCT' (<domain>/<name>) in non-interactive mode."
        )

    from dpf.models import discover_products
    from dpf.ux import SelectOption, select_one

    try:
        products = discover_products(root)
    except (FileNotFoundError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if not products:
        raise click.ClickException("No data products found in workspace.")
    return select_one(
        "Select data product",
        [
            SelectOption(
                p.manifest.qualified_id, p.manifest.qualified_id, p.manifest.metadata.owner
            )
            for p in products
        ],
        console=_get_console(),
    )


def _build_capability_config_from_flags(
    capability: str,
    *,
    product_id: str,
    platform: PlatformConfig,
    existing_marts: list[str],
    transform_engine: str | None = None,
    mart_name: str | None = None,
    source_type: str = "custom",
    source_name: str | None = None,
    resources: tuple[str, ...] = (),
    write_disposition: str = "merge",
    primary_key: str | None = "id",
    no_primary_key: bool = False,
    schedule: str | None = "0 * * * *",
    target_name: str | None = None,
    from_mart: str | None = None,
    destination: str = "filesystem",
    export_format: str = "parquet",
    endpoint_env: str | None = None,
    bi_title: str | None = None,
    bi_port: int = 8501,
    api_title: str | None = None,
    api_port: int = 8000,
) -> dict[str, Any]:
    from dpf.lifecycle import (
        build_api_dict,
        build_bi_dict,
        build_export_dict,
        build_export_target_dict,
        build_ingestion_dict,
        build_mart_dict,
        build_transformation_dict,
    )
    from dpf.ux import normalize_transform_engine

    domain, name = product_id.split("/", 1)
    if capability == "ingestion":
        pk = None if no_primary_key else (primary_key or None)
        return build_ingestion_dict(
            provider=platform.providers.ingestion.default,
            source_type=source_type,
            source_name=source_name or f"{domain}_{name}_source",
            resources=list(resources) if resources else [name],
            write_disposition=write_disposition,
            primary_key=pk,
            schedule=schedule or None,
        )
    if capability == "transformation":
        provider = (
            normalize_transform_engine(transform_engine)
            if transform_engine is not None
            else platform.providers.transformation.default
        )
        chosen_mart = mart_name or f"mart_{name}"
        return build_transformation_dict(
            provider=provider,
            marts=[build_mart_dict(chosen_mart)],
        )
    if capability == "export":
        chosen_mart = from_mart or (existing_marts[0] if existing_marts else f"mart_{name}")
        return build_export_dict(
            provider=platform.providers.export.default,
            targets=[
                build_export_target_dict(
                    target_name or f"{domain}-{name}-export",
                    from_mart=chosen_mart,
                    destination=destination,
                    fmt=export_format,
                    endpoint_env=endpoint_env,
                )
            ],
        )
    if capability == "bi":
        return build_bi_dict(
            provider=platform.providers.bi.default,
            title=bi_title,
            port=bi_port,
        )
    return build_api_dict(
        provider=platform.providers.api.default,
        title=api_title,
        port=api_port,
    )


@main.command()
@click.argument("product", required=False)
@click.option("--owner", default=None, help="Update metadata.owner.")
@click.option("--add-tag", "add_tags", multiple=True, help="Add metadata tag.")
@click.option("--remove-tag", "remove_tags", multiple=True, help="Remove metadata tag.")
@click.option(
    "--add-capability",
    "add_capabilities",
    type=click.Choice(["ingestion", "transformation", "export", "bi", "api"]),
    multiple=True,
    help="Enable a capability on the product.",
)
@click.option(
    "--remove-capability",
    "remove_capabilities",
    type=click.Choice(["ingestion", "transformation", "export", "bi", "api"]),
    multiple=True,
    help="Remove a capability from the product.",
)
@click.option("--add-consume", "add_consumes", multiple=True, help="Add upstream mart ref.")
@click.option(
    "--remove-consume",
    "remove_consumes",
    multiple=True,
    help="Remove upstream mart ref.",
)
@click.option(
    "--transform-engine",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core"]),
    default=None,
    help="Transformation engine when adding transformation.",
)
@click.option("--mart-name", default=None, help="Initial mart name when adding transformation.")
@click.option("--source-type", type=click.Choice(["custom", "verified"]), default="custom")
@click.option("--source-name", default=None)
@click.option("--resource", "resources", multiple=True)
@click.option(
    "--write-disposition",
    type=click.Choice(["merge", "append", "replace"]),
    default="merge",
)
@click.option("--primary-key", default="id")
@click.option("--no-primary-key", is_flag=True)
@click.option("--schedule", default=None, help="Set or update ingestion cron schedule.")
@click.option("--target-name", default=None)
@click.option("--from-mart", default=None)
@click.option(
    "--destination",
    type=click.Choice(["filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"]),
    default="filesystem",
)
@click.option(
    "--format",
    "export_format",
    type=click.Choice(["parquet", "jsonl", "table"]),
    default="parquet",
)
@click.option("--endpoint-env", default=None)
@click.option("--bi-title", default=None, help="Set or update BI dashboard title.")
@click.option("--bi-port", default=None, type=int, help="Set or update BI dashboard port.")
@click.option("--api-title", default=None, help="Set or update API title.")
@click.option("--api-port", default=None, type=int, help="Set or update API port.")
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@_with_lifecycle_sync_options(default_prune=True, include_install=True)
def update(
    product: str | None,
    owner: str | None,
    add_tags: tuple[str, ...],
    remove_tags: tuple[str, ...],
    add_capabilities: tuple[str, ...],
    remove_capabilities: tuple[str, ...],
    add_consumes: tuple[str, ...],
    remove_consumes: tuple[str, ...],
    transform_engine: str | None,
    mart_name: str | None,
    source_type: str,
    source_name: str | None,
    resources: tuple[str, ...],
    write_disposition: str,
    primary_key: str | None,
    no_primary_key: bool,
    schedule: str | None,
    target_name: str | None,
    from_mart: str | None,
    destination: str,
    export_format: str,
    endpoint_env: str | None,
    bi_title: str | None,
    bi_port: int | None,
    api_title: str | None,
    api_port: int | None,
    interactive: bool | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    install_deps: bool | None,
    output_format: OutputFormat,
) -> None:
    """Update metadata, capabilities, or consumed marts on an existing data product."""
    from dpf.lifecycle import (
        LifecycleError,
        discover_available_upstream_marts,
        load_workspace_and_product,
        update_product,
    )
    from dpf.ux import prompt_update_options

    root = root_dir.resolve()
    product_id = _resolve_product_arg(root, product, interactive, output_format=output_format)

    has_explicit_changes = any(
        [
            owner is not None,
            bool(add_tags),
            bool(remove_tags),
            bool(add_capabilities),
            bool(remove_capabilities),
            bool(add_consumes),
            bool(remove_consumes),
            schedule is not None,
            bi_title is not None,
            bi_port is not None,
            api_title is not None,
            api_port is not None,
        ]
    )

    try:
        platform, products, item, _ = load_workspace_and_product(root, product_id)
        if not has_explicit_changes:
            if not should_prompt(interactive, json_output=(output_format == "json")):
                raise click.ClickException(
                    "No updates specified. Pass update flags or run interactively."
                )
            available = discover_available_upstream_marts(products, exclude_product_id=product_id)
            opts = prompt_update_options(item, platform, available, console=_get_console())
            result = update_product(
                root,
                product_id,
                owner=opts["owner"],
                set_tags=opts["set_tags"],
                set_consumes=opts["set_consumes"],
                add_capabilities=opts["add_capabilities"],
                remove_capabilities=opts["remove_capabilities"],
                dry_run=dry_run,
            )
            added_any = bool(opts["add_capabilities"])
        else:
            existing_marts = (
                [m.name for m in item.manifest.capabilities.transformation.marts]
                if item.manifest.capabilities.transformation
                else []
            )
            add_caps_cfg: dict[str, dict[str, Any]] = {}
            for cap in add_capabilities:
                cfg = _build_capability_config_from_flags(
                    cap,
                    product_id=product_id,
                    platform=platform,
                    existing_marts=existing_marts,
                    transform_engine=transform_engine,
                    mart_name=mart_name,
                    source_type=source_type,
                    source_name=source_name,
                    resources=resources,
                    write_disposition=write_disposition,
                    primary_key=primary_key,
                    no_primary_key=no_primary_key,
                    schedule=schedule if schedule is not None else "0 * * * *",
                    target_name=target_name,
                    from_mart=from_mart,
                    destination=destination,
                    export_format=export_format,
                    endpoint_env=endpoint_env,
                    bi_title=bi_title,
                    bi_port=bi_port if bi_port is not None else 8501,
                    api_title=api_title,
                    api_port=api_port if api_port is not None else 8000,
                )
                add_caps_cfg[cap] = cfg
                if cap == "transformation":
                    existing_marts = [m["name"] for m in cfg["marts"]]

            cap_updates: dict[str, dict[str, Any]] = {}
            if schedule is not None and "ingestion" not in add_caps_cfg:
                cap_updates["ingestion"] = {"schedule": schedule or None}
            if (bi_title is not None or bi_port is not None) and "bi" not in add_caps_cfg:
                bi_patch: dict[str, Any] = {}
                if bi_title is not None:
                    bi_patch["title"] = bi_title or None
                if bi_port is not None:
                    bi_patch["port"] = bi_port
                cap_updates["bi"] = bi_patch
            if (api_title is not None or api_port is not None) and "api" not in add_caps_cfg:
                api_patch: dict[str, Any] = {}
                if api_title is not None:
                    api_patch["title"] = api_title or None
                if api_port is not None:
                    api_patch["port"] = api_port
                cap_updates["api"] = api_patch

            result = update_product(
                root,
                product_id,
                owner=owner,
                add_tags=list(add_tags),
                remove_tags=list(remove_tags),
                add_consumes=list(add_consumes),
                remove_consumes=list(remove_consumes),
                add_capabilities=add_caps_cfg,
                remove_capabilities=list(remove_capabilities),
                capability_updates=cap_updates,
                dry_run=dry_run,
            )
            added_any = bool(add_caps_cfg)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        install_deps=install_deps,
        interactive=interactive,
        prompt_install=added_any,
        output_format=output_format,
    )


@main.group()
def capability() -> None:
    """Add or remove capabilities on an existing data product."""


@capability.command("add")
@click.argument("product")
@click.argument(
    "capability_name",
    required=False,
    type=click.Choice(["ingestion", "transformation", "export", "bi", "api"]),
)
@click.option(
    "--transform-engine",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core"]),
    default=None,
)
@click.option("--mart-name", default=None, help="Initial mart name for transformation.")
@click.option("--source-type", type=click.Choice(["custom", "verified"]), default="custom")
@click.option("--source-name", default=None)
@click.option("--resource", "resources", multiple=True)
@click.option(
    "--write-disposition",
    type=click.Choice(["merge", "append", "replace"]),
    default="merge",
)
@click.option("--primary-key", default="id")
@click.option("--no-primary-key", is_flag=True)
@click.option("--schedule", default="0 * * * *", show_default=True)
@click.option("--target-name", default=None)
@click.option("--from-mart", default=None)
@click.option(
    "--destination",
    type=click.Choice(["filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"]),
    default="filesystem",
    show_default=True,
)
@click.option(
    "--format",
    "export_format",
    type=click.Choice(["parquet", "jsonl", "table"]),
    default="parquet",
    show_default=True,
)
@click.option("--endpoint-env", default=None)
@click.option("--bi-title", default=None)
@click.option("--bi-port", default=8501, show_default=True, type=int)
@click.option("--api-title", default=None)
@click.option("--api-port", default=8000, show_default=True, type=int)
@click.option("--interactive/--non-interactive", default=None)
@_with_lifecycle_sync_options(default_prune=False, include_install=True)
def capability_add(
    product: str,
    capability_name: str | None,
    transform_engine: str | None,
    mart_name: str | None,
    source_type: str,
    source_name: str | None,
    resources: tuple[str, ...],
    write_disposition: str,
    primary_key: str | None,
    no_primary_key: bool,
    schedule: str,
    target_name: str | None,
    from_mart: str | None,
    destination: str,
    export_format: str,
    endpoint_env: str | None,
    bi_title: str | None,
    bi_port: int,
    api_title: str | None,
    api_port: int,
    interactive: bool | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    install_deps: bool | None,
    output_format: OutputFormat,
) -> None:
    """Add a capability to an existing data product."""
    from dpf.lifecycle import (
        CAPABILITY_NAMES,
        LifecycleError,
        add_capability,
        load_workspace_and_product,
    )
    from dpf.ux import SelectOption, prompt_capability_config, select_one

    root = root_dir.resolve()
    try:
        platform, _, item, _ = load_workspace_and_product(root, product)
        existing_marts = (
            [m.name for m in item.manifest.capabilities.transformation.marts]
            if item.manifest.capabilities.transformation
            else []
        )
        chosen_interactively = False
        if capability_name is None:
            if not should_prompt(interactive, json_output=(output_format == "json")):
                raise click.ClickException(
                    "Missing argument 'CAPABILITY_NAME' in non-interactive mode."
                )
            available_caps = [
                cap
                for cap in CAPABILITY_NAMES
                if getattr(item.manifest.capabilities, cap) is None
            ]
            if not available_caps:
                raise LifecycleError(
                    f"All capabilities are already enabled on '{product}'."
                )
            capability_name = select_one(
                "Capability to add",
                [SelectOption(c, c) for c in available_caps],
                console=_get_console(),
            )
            chosen_interactively = True

        if chosen_interactively or interactive is True:
            cfg = prompt_capability_config(
                capability_name,
                product_id=product,
                platform=platform,
                existing_marts=existing_marts,
                console=_get_console(),
            )
        else:
            cfg = _build_capability_config_from_flags(
                capability_name,
                product_id=product,
                platform=platform,
                existing_marts=existing_marts,
                transform_engine=transform_engine,
                mart_name=mart_name,
                source_type=source_type,
                source_name=source_name,
                resources=resources,
                write_disposition=write_disposition,
                primary_key=primary_key,
                no_primary_key=no_primary_key,
                schedule=schedule,
                target_name=target_name,
                from_mart=from_mart,
                destination=destination,
                export_format=export_format,
                endpoint_env=endpoint_env,
                bi_title=bi_title,
                bi_port=bi_port,
                api_title=api_title,
                api_port=api_port,
            )

        result = add_capability(root, product, capability_name, cfg, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        install_deps=install_deps,
        interactive=interactive,
        prompt_install=True,
        output_format=output_format,
    )


@capability.command("remove")
@click.argument("product")
@click.argument(
    "capability_name",
    required=False,
    type=click.Choice(["ingestion", "transformation", "export", "bi", "api"]),
)
@click.option("--interactive/--non-interactive", default=None)
@_with_lifecycle_sync_options(default_prune=True)
def capability_remove(
    product: str,
    capability_name: str | None,
    interactive: bool | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove a capability from an existing data product."""
    from dpf.lifecycle import (
        CAPABILITY_NAMES,
        LifecycleError,
        load_workspace_and_product,
        remove_capability,
    )
    from dpf.ux import SelectOption, select_one

    root = root_dir.resolve()
    try:
        if capability_name is None:
            if not should_prompt(interactive, json_output=(output_format == "json")):
                raise click.ClickException(
                    "Missing argument 'CAPABILITY_NAME' in non-interactive mode."
                )
            _, _, item, _ = load_workspace_and_product(root, product)
            enabled_caps = [
                cap
                for cap in CAPABILITY_NAMES
                if getattr(item.manifest.capabilities, cap) is not None
            ]
            capability_name = select_one(
                "Capability to remove",
                [SelectOption(c, c) for c in enabled_caps],
                console=_get_console(),
            )
        result = remove_capability(root, product, capability_name, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@main.group()
def mart() -> None:
    """Add or remove contracted transformation marts on a data product."""


@mart.command("add")
@click.argument("product")
@click.argument("mart_name")
@click.option("--unique-key", "unique_keys", multiple=True, help="Unique key column(s).")
@click.option("--not-null", "not_nulls", multiple=True, help="Non-null column(s).")
@_with_lifecycle_sync_options(default_prune=False)
def mart_add(
    product: str,
    mart_name: str,
    unique_keys: tuple[str, ...],
    not_nulls: tuple[str, ...],
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Add a contracted mart to a product's transformation capability."""
    from dpf.lifecycle import LifecycleError, add_mart

    root = root_dir.resolve()
    try:
        result = add_mart(
            root,
            product,
            mart_name,
            unique_key=list(unique_keys) if unique_keys else None,
            not_null=list(not_nulls) if not_nulls else None,
            dry_run=dry_run,
        )
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@mart.command("remove")
@click.argument("product")
@click.argument("mart_name")
@_with_lifecycle_sync_options(default_prune=True)
def mart_remove(
    product: str,
    mart_name: str,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove a mart from a product's transformation capability."""
    from dpf.lifecycle import LifecycleError, remove_mart

    root = root_dir.resolve()
    try:
        result = remove_mart(root, product, mart_name, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@main.group()
def consume() -> None:
    """Add or remove upstream `<domain>/<name>.<mart>` consumes references."""


@consume.command("add")
@click.argument("product")
@click.argument("ref", required=False)
@click.option("--interactive/--non-interactive", default=None)
@_with_lifecycle_sync_options(default_prune=False)
def consume_add(
    product: str,
    ref: str | None,
    interactive: bool | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Add an upstream `<domain>/<name>.<mart>` dependency to a product."""
    from dpf.lifecycle import (
        LifecycleError,
        add_consume,
        discover_available_upstream_marts,
        load_workspace_and_product,
    )
    from dpf.ux import SelectOption, select_one

    root = root_dir.resolve()
    try:
        if ref is None:
            if not should_prompt(interactive, json_output=(output_format == "json")):
                raise click.ClickException("Missing argument 'REF' in non-interactive mode.")
            _, products, item, _ = load_workspace_and_product(root, product)
            available = [
                r
                for r in discover_available_upstream_marts(products, exclude_product_id=product)
                if r not in item.manifest.consumes
            ]
            if not available:
                raise LifecycleError(
                    f"No additional upstream marts available to consume for '{product}'."
                )
            ref = select_one(
                "Upstream mart to consume",
                [SelectOption(r, r) for r in available],
                console=_get_console(),
            )
        result = add_consume(root, product, ref, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@consume.command("remove")
@click.argument("product")
@click.argument("ref", required=False)
@click.option("--interactive/--non-interactive", default=None)
@_with_lifecycle_sync_options(default_prune=True)
def consume_remove(
    product: str,
    ref: str | None,
    interactive: bool | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove an upstream `<domain>/<name>.<mart>` dependency from a product."""
    from dpf.lifecycle import LifecycleError, load_workspace_and_product, remove_consume
    from dpf.ux import SelectOption, select_one

    root = root_dir.resolve()
    try:
        if ref is None:
            if not should_prompt(interactive, json_output=(output_format == "json")):
                raise click.ClickException("Missing argument 'REF' in non-interactive mode.")
            _, _, item, _ = load_workspace_and_product(root, product)
            if not item.manifest.consumes:
                raise LifecycleError(f"Product '{product}' does not consume any upstream marts.")
            ref = select_one(
                "Upstream mart to remove",
                [SelectOption(r, r) for r in item.manifest.consumes],
                console=_get_console(),
            )
        result = remove_consume(root, product, ref, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@main.group()
def source() -> None:
    """Manage ingestion sources and resources on a data product."""


@source.command("add")
@click.argument("product")
@click.argument("source_name")
@click.option("--type", "source_type", type=click.Choice(["custom", "verified"]), default="custom")
@click.option("--resource", "resources", multiple=True, help="Resource table name(s).")
@click.option(
    "--write-disposition",
    type=click.Choice(["merge", "append", "replace"]),
    default="merge",
    show_default=True,
)
@click.option("--primary-key", default="id", show_default=True)
@click.option("--no-primary-key", is_flag=True)
@_with_lifecycle_sync_options(default_prune=False)
def source_add(
    product: str,
    source_name: str,
    source_type: str,
    resources: tuple[str, ...],
    write_disposition: str,
    primary_key: str | None,
    no_primary_key: bool,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Add an ingestion source to an existing product."""
    from dpf.lifecycle import LifecycleError, add_ingestion_source, build_source_dict

    root = root_dir.resolve()
    pk = None if no_primary_key else (primary_key or None)
    src_dict = build_source_dict(
        source_name,
        source_type=source_type,
        resources=list(resources) if resources else [source_name],
        write_disposition=write_disposition,
        primary_key=pk,
    )
    try:
        result = add_ingestion_source(root, product, src_dict, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@source.command("remove")
@click.argument("product")
@click.argument("source_name")
@_with_lifecycle_sync_options(default_prune=True)
def source_remove(
    product: str,
    source_name: str,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove an ingestion source by name from a multi-source product."""
    from dpf.lifecycle import LifecycleError, remove_ingestion_source

    root = root_dir.resolve()
    try:
        result = remove_ingestion_source(root, product, source_name, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@source.command("add-resource")
@click.argument("product")
@click.argument("resource_name")
@click.option("--source", "source_name", default=None, help="Target ingestion source name.")
@_with_lifecycle_sync_options(default_prune=False)
def source_add_resource(
    product: str,
    resource_name: str,
    source_name: str | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Add a resource table to an ingestion source."""
    from dpf.lifecycle import LifecycleError, add_ingestion_resource

    root = root_dir.resolve()
    try:
        result = add_ingestion_resource(
            root, product, resource_name, source_name=source_name, dry_run=dry_run
        )
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@source.command("remove-resource")
@click.argument("product")
@click.argument("resource_name")
@click.option("--source", "source_name", default=None, help="Target ingestion source name.")
@_with_lifecycle_sync_options(default_prune=True)
def source_remove_resource(
    product: str,
    resource_name: str,
    source_name: str | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove a resource table from an ingestion source."""
    from dpf.lifecycle import LifecycleError, remove_ingestion_resource

    root = root_dir.resolve()
    try:
        result = remove_ingestion_resource(
            root, product, resource_name, source_name=source_name, dry_run=dry_run
        )
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@main.group("export-target")
def export_target() -> None:
    """Add or remove export targets on a data product."""


@export_target.command("add")
@click.argument("product")
@click.argument("target_name")
@click.option("--from-mart", required=True, help="Local transformation mart to export.")
@click.option(
    "--destination",
    type=click.Choice(["filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"]),
    default="filesystem",
    show_default=True,
)
@click.option(
    "--format",
    "export_format",
    type=click.Choice(["parquet", "jsonl", "table"]),
    default="parquet",
    show_default=True,
)
@click.option("--endpoint-env", default=None, help="Env var for webhook/custom sink URL.")
@_with_lifecycle_sync_options(default_prune=False)
def export_target_add(
    product: str,
    target_name: str,
    from_mart: str,
    destination: str,
    export_format: str,
    endpoint_env: str | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Add an export target to a product's export capability."""
    from dpf.lifecycle import LifecycleError, add_export_target, build_export_target_dict

    root = root_dir.resolve()
    target_dict = build_export_target_dict(
        target_name,
        from_mart=from_mart,
        destination=destination,
        fmt=export_format,
        endpoint_env=endpoint_env,
    )
    try:
        result = add_export_target(root, product, target_dict, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@export_target.command("remove")
@click.argument("product")
@click.argument("target_name")
@_with_lifecycle_sync_options(default_prune=True)
def export_target_remove(
    product: str,
    target_name: str,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove an export target from a product's export capability."""
    from dpf.lifecycle import LifecycleError, remove_export_target

    root = root_dir.resolve()
    try:
        result = remove_export_target(root, product, target_name, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@main.command()
@click.argument("product", required=False)
@click.option(
    "--delete-files",
    is_flag=True,
    help="Delete the entire product directory including user-owned domain code.",
)
@click.option("-y", "--yes", is_flag=True, help="Skip interactive confirmation prompt.")
@click.option("--interactive/--non-interactive", default=None)
@_with_lifecycle_sync_options(default_prune=True)
def remove(
    product: str | None,
    delete_files: bool,
    yes: bool,
    interactive: bool | None,
    root_dir: Path,
    dry_run: bool,
    show_diff: bool,
    do_sync: bool,
    prune: bool,
    output_format: OutputFormat,
) -> None:
    """Remove a data product from the monorepo (preserving user files by default)."""
    from dpf.lifecycle import LifecycleError, remove_product

    root = root_dir.resolve()
    product_id = _resolve_product_arg(root, product, interactive, output_format=output_format)

    if (
        not yes
        and not dry_run
        and should_prompt(interactive, json_output=(output_format == "json"))
    ):
        from dpf.ux import Confirm

        msg = (
            f"Remove '{product_id}' and DELETE all its files?"
            if delete_files
            else f"Remove '{product_id}' manifest and prune managed files?"
        )
        if not Confirm.ask(msg, default=False):
            _get_console().print("[yellow]Cancelled.[/yellow]")
            return

    try:
        result = remove_product(root, product_id, delete_files=delete_files, dry_run=dry_run)
    except LifecycleError as exc:
        _handle_lifecycle_error(exc, output_format)

    _finish_lifecycle_mutation(
        root,
        result,
        do_sync=do_sync,
        prune=prune,
        show_diff=show_diff,
        output_format=output_format,
    )


@main.command()
@click.argument("target_path", type=click.Path(path_type=Path))
@click.option(
    "--path",
    "root_dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Monorepo root containing platform.yaml (auto-detected if omitted).",
)
@click.option("--domain", default=None, help="Override inferred product domain.")
@click.option("--name", "product_name", default=None, help="Override inferred product name.")
@click.option("--owner", default="data-team@example.com", show_default=True)
@click.option("--tag", "tags", multiple=True, default=("adopted",))
@click.option(
    "--consume",
    "consumes",
    multiple=True,
    help="Upstream mart to consume (<domain>/<name>.<mart>).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite an existing data-product.yaml in TARGET_PATH.",
)
@click.option("--dry-run", is_flag=True, help="Preview manifest without writing files.")
@with_output_options
def adopt(
    target_path: Path,
    root_dir: Path | None,
    domain: str | None,
    product_name: str | None,
    owner: str,
    tags: tuple[str, ...],
    consumes: tuple[str, ...],
    force: bool,
    dry_run: bool,
    output_format: OutputFormat,
) -> None:
    """Adopt an existing dbt or SQLMesh project in-place with `managed: false`."""
    import yaml
    from pydantic import ValidationError

    from dpf.adopt import build_adopted_manifest
    from dpf.lifecycle import LifecycleError
    from dpf.models import (
        LoadedProduct,
        discover_products,
        load_platform_config,
        resolve_products_root,
    )
    from dpf.policy import validate_workspace

    if root_dir is not None:
        root = root_dir.resolve()
        candidate_target = root / target_path if not target_path.is_absolute() else target_path
        target_dir = (
            candidate_target.resolve() if candidate_target.exists() else target_path.resolve()
        )
    else:
        target_dir = target_path.resolve()
        detected_root = next(
            (p for p in (target_dir, *target_dir.parents) if (p / "platform.yaml").is_file()),
            None,
        )
        root = detected_root if detected_root is not None else Path.cwd().resolve()

    if not target_dir.is_dir():
        _handle_lifecycle_error(
            LifecycleError(
                f"Target directory not found: {target_dir}",
                exit_code=EXIT_RUNTIME_ERROR,
            ),
            output_format,
        )

    manifest_path = target_dir / "data-product.yaml"
    if manifest_path.exists() and not force:
        _handle_lifecycle_error(
            LifecycleError(
                f"Data product already exists at {manifest_path}",
                hint="Pass --force to overwrite the existing manifest.",
                exit_code=EXIT_RUNTIME_ERROR,
            ),
            output_format,
        )

    platform_path = root / "platform.yaml"
    platform = load_platform_config(root) if platform_path.is_file() else None
    products_dir = (
        Path(platform.defaults.products_dir) if platform is not None else Path("products")
    )

    try:
        manifest_data, candidate, detected, used_default_contracts = build_adopted_manifest(
            root,
            target_dir,
            products_dir=products_dir,
            domain=domain,
            name=product_name,
            owner=owner,
            tags=list(tags),
            consumes=list(consumes),
        )
    except (ValidationError, ValueError, yaml.YAMLError) as exc:
        _handle_lifecycle_error(
            LifecycleError(str(exc), exit_code=EXIT_RUNTIME_ERROR),
            output_format,
        )

    warnings: list[str] = []
    if used_default_contracts:
        warnings.append(
            "One or more detected marts lacked explicit unique/not_null constraints; "
            "scaffolded default uniqueKey: [id] (review data-product.yaml)."
        )

    if platform is not None:
        try:
            rel_path = target_dir.relative_to(root)
        except ValueError:
            rel_path = Path(target_dir.name)
        existing_products = discover_products(root, products_dir=platform.defaults.products_dir)
        filtered_existing = [p for p in existing_products if p.path != rel_path]
        candidate_products = [*filtered_existing, LoadedProduct(manifest=candidate, path=rel_path)]
        violations = validate_workspace(platform, candidate_products)
        if violations:
            _handle_lifecycle_error(
                LifecycleError(
                    "Policy validation failed",
                    violations=violations,
                    hint="Adjust --owner/--tag/--consume or platform.yaml and re-run `dpf adopt`.",
                    exit_code=EXIT_VALIDATION_ERROR,
                ),
                output_format,
            )
        search_root = resolve_products_root(root, platform.defaults.products_dir)
        if target_dir != search_root and search_root not in target_dir.parents:
            warnings.append(
                f"Adopted project is outside configured defaults.productsDir "
                f"('{platform.defaults.products_dir}'); set `defaults.productsDir: \".\"` "
                "in platform.yaml so `dpf check` discovers it."
            )
    else:
        warnings.append(
            f"No platform.yaml found under {root}; create a minimal platform.yaml "
            "(e.g. defaults.productsDir: \".\" and policies opt-outs) to run `dpf check`."
        )

    rendered = yaml.safe_dump(manifest_data, sort_keys=False)
    if not dry_run:
        manifest_path.write_text(rendered, encoding="utf-8")

    try:
        display_manifest = manifest_path.relative_to(root).as_posix()
    except ValueError:
        display_manifest = str(manifest_path)

    assert candidate.capabilities.transformation is not None
    marts_list = [m.name for m in candidate.capabilities.transformation.marts]
    if output_format == "json":
        emit_json(
            {
                "ok": True,
                "dry_run": dry_run,
                "product": candidate.qualified_id,
                "managed": False,
                "provider": detected.provider,
                "dialect": detected.dialect,
                "manifest_path": display_manifest,
                "marts": marts_list,
                "warnings": warnings,
            }
        )
        return

    if output_format == "txt":
        rows = [
            ["ADOPT", candidate.qualified_id, detected.provider, detected.dialect, display_manifest]
        ]
        rows.extend([["WARNING", w] for w in warnings])
        emit_txt(rows)
        return

    out = _get_console()
    prefix = "[yellow](dry-run)[/yellow] " if dry_run else ""
    out.print(
        f"{prefix}[green]✓[/green] Adopted [bold cyan]{candidate.qualified_id}[/bold cyan] "
        f"({detected.provider}/{detected.dialect}, {len(marts_list)} mart(s)) -> {display_manifest}"
    )
    if dry_run:
        out.print(rendered.rstrip())
    for warning in warnings:
        out.print(f"[yellow]Warning:[/yellow] {warning}")
    out.print(
        "[dim]Next: run[/dim] [cyan]dpf check[/cyan], [cyan]dpf lineage[/cyan], "
        "[dim]or[/dim] [cyan]dpf explore[/cyan]"
        "[dim] (no CI or packaging files were modified).[/dim]"
    )
