"""Product lifecycle CLI command group (`dpf product ...`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from dpf.cli.shared import (
    _PRODUCT_ARG_RE,
    _build_capability_config_from_flags,
    _call_install_workspace_deps,
    _finish_lifecycle_mutation,
    _get_console,
    _handle_lifecycle_error,
    _resolve_product_arg,
    _run_sync,
    emit_cli_error,
    with_lifecycle_sync_options,
    with_path_option,
)
from dpf.ux import (
    EXIT_RUNTIME_ERROR,
    EXIT_VALIDATION_ERROR,
    OutputFormat,
    emit_json,
    emit_txt,
    should_prompt,
    with_output_options,
)


@click.group("product")
def product() -> None:
    """Manage data product manifests, capabilities, contracts, and lifecycle."""


@product.command("add")
@click.argument("product_id", metavar="[PRODUCT]", required=False)
@with_path_option()
@click.option(
    "--owner",
    default="data-team@example.com",
    show_default=True,
    help="Product owner email or @team handle.",
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    default=("core",),
    show_default=True,
    help="Metadata tag (repeatable).",
)
@click.option(
    "--ingest/--no-ingest",
    default=True,
    show_default=True,
    help="Enable or disable dlt ingestion capability.",
)
@click.option(
    "--transform/--no-transform",
    default=True,
    show_default=True,
    help="Enable or disable transformation capability.",
)
@click.option(
    "--transform-engine",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core"]),
    default=None,
    help="Transformation engine (defaults to platform.yaml providers.transformation.default).",
)
@click.option(
    "--export/--no-export",
    "with_export",
    default=True,
    show_default=True,
    help="Enable or disable dlt export capability.",
)
@click.option(
    "--bi/--no-bi",
    "with_bi",
    default=False,
    show_default=True,
    help="Enable or disable Streamlit BI dashboard capability.",
)
@click.option("--bi-title", default=None, help="Optional BI dashboard title.")
@click.option("--bi-port", default=8501, show_default=True, type=int, help="BI dashboard port.")
@click.option(
    "--api/--no-api",
    "with_api",
    default=False,
    show_default=True,
    help="Enable or disable FastAPI serving capability.",
)
@click.option("--api-title", default=None, help="Optional FastAPI title.")
@click.option("--api-port", default=8000, show_default=True, type=int, help="API server port.")
@click.option(
    "--consume",
    "consumes",
    multiple=True,
    help="Upstream mart to consume (<domain>/<name>.<mart>).",
)
@click.option(
    "--sync/--no-sync",
    "do_sync",
    default=True,
    show_default=True,
    help="Synthesize workspace files after creating data-product.yaml.",
)
@click.option(
    "--install/--no-install",
    "install_deps",
    default=None,
    help="Run `uv sync` immediately after synthesizing workspace files.",
)
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_output_options
def product_add(
    product_id: str | None,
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
    output_format: OutputFormat,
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
    from dpf.policy import blocking_violations, validate_workspace
    from dpf.ux import normalize_transform_engine, prompt_add_options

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
    except (ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    chosen_transform_provider = (
        normalize_transform_engine(transform_engine)
        if transform_engine is not None
        else default_transform
    )

    prompt_needed = (product_id is None) or (interactive is True)
    if prompt_needed:
        if not should_prompt(interactive, output_format=output_format):
            if product_id is None:
                emit_cli_error(
                    "Missing argument 'PRODUCT' (<domain>/<name>) in non-interactive mode.",
                    output_format,
                )
        else:
            opts = prompt_add_options(
                product_id,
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
            product_id = opts["product"]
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

    assert product_id is not None
    match = _PRODUCT_ARG_RE.match(product_id)
    if not match:
        emit_cli_error(
            "Product must match '<domain>/<name>' (lowercase snake_case).",
            output_format,
            exit_code=EXIT_RUNTIME_ERROR,
        )
    domain, name = match.groups()
    if not any([ingest, transform, with_export, with_bi, with_api]):
        emit_cli_error(
            "Select at least one capability (--ingest/--transform/--export/--bi/--api).",
            output_format,
            exit_code=EXIT_RUNTIME_ERROR,
        )

    if platform is None:
        try:
            platform = load_platform_config(root)
        except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
            emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    products_root = Path(platform.defaults.products_dir)
    product_rel = (
        Path(domain) / name if products_root == Path(".") else products_root / domain / name
    )
    product_dir = root / product_rel
    manifest_path = product_dir / "data-product.yaml"
    if manifest_path.exists():
        emit_cli_error(
            f"Data product already exists at {manifest_path}",
            output_format,
            exit_code=EXIT_RUNTIME_ERROR,
        )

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
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    candidate_products = [
        *existing_products,
        LoadedProduct(manifest=candidate, path=product_rel),
    ]
    try:
        errors = blocking_violations(validate_workspace(platform, candidate_products, root=root))
    except ValueError as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)
    if errors:
        emit_cli_error(
            "Policy validation failed",
            output_format,
            hint="Adjust options or platform.yaml and re-run `dpf product add`.",
            exit_code=EXIT_VALIDATION_ERROR,
            policy_violations=errors,
        )

    product_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(yaml.safe_dump(manifest_data, sort_keys=False), encoding="utf-8")
    manifest_rel = manifest_path.relative_to(root).as_posix()

    if output_format == "table":
        out = _get_console()
        out.print(f"Created {manifest_rel}")
        if do_sync:
            _run_sync(root, output_format="table", emit=True)
            if (
                install_deps is None
                and should_prompt(interactive, output_format=output_format)
                and shutil.which("uv")
            ):
                from dpf.ux import Confirm

                install_deps = Confirm.ask(
                    "Install/sync workspace dependencies now with `uv sync`?",
                    default=True,
                )
            if install_deps:
                out.print("[cyan]Installing workspace dependencies[/cyan] via `uv sync`...")
                _call_install_workspace_deps(
                    root,
                    output_format=output_format,
                    product_id=f"{domain}/{name}",
                )
                out.print("  [green]✓[/green] Workspace dependencies synced.")
            elif not (manifest_path.parent / ".venv" / "bin" / "python").is_file():
                product_rel = manifest_path.parent.relative_to(root).as_posix()
                out.print(
                    f"[dim]Next: run[/dim] [cyan]uv sync --project {product_rel}[/cyan] "
                    f"[dim](or[/dim] [cyan]dpf sync --install[/cyan][dim]) to install "
                    f"dependencies, then[/dim] [cyan]dpf dev {domain}/{name}[/cyan][dim].[/dim]"
                )
        return

    sync_payload: dict[str, Any] | None = None
    deps_synced = False
    if do_sync:
        sync_payload = _run_sync(root, output_format=output_format, emit=False)
        if install_deps:
            _call_install_workspace_deps(
                root,
                output_format=output_format,
                product_id=f"{domain}/{name}",
            )
            deps_synced = True

    if output_format == "json":
        payload_out: dict[str, Any] = {
            "ok": True,
            "action": "add",
            "product": f"{domain}/{name}",
            "manifest_path": manifest_rel,
            "deps_synced": deps_synced,
        }
        if sync_payload is not None:
            payload_out["sync"] = {
                k: v for k, v in sync_payload.items() if k != "_txt_rows"
            }
        emit_json(payload_out)
        return

    rows = [["ADD", f"{domain}/{name}", manifest_rel]]
    if sync_payload is not None:
        rows.extend(sync_payload["_txt_rows"])
    emit_txt(rows)


@product.command("adopt")
@click.argument("target_path", type=click.Path(path_type=Path))
@with_path_option(
    default=None,
    help_text="Monorepo root containing platform.yaml (auto-detected if omitted).",
)
@click.option("--domain", default=None, help="Override inferred product domain.")
@click.option("--name", "product_name", default=None, help="Override inferred product name.")
@click.option(
    "--owner",
    default="data-team@example.com",
    show_default=True,
    help="Product owner email or @team handle.",
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    default=("adopted",),
    show_default=True,
    help="Metadata tag (repeatable).",
)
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
def product_adopt(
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
    from dpf.policy import blocking_violations, validate_workspace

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
    try:
        platform = load_platform_config(root) if platform_path.is_file() else None
    except (ValueError, yaml.YAMLError) as exc:
        _handle_lifecycle_error(
            LifecycleError(str(exc), exit_code=EXIT_RUNTIME_ERROR),
            output_format,
        )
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
        try:
            errors = blocking_violations(
                validate_workspace(platform, candidate_products, root=root)
            )
        except ValueError as exc:
            emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)
        if errors:
            _handle_lifecycle_error(
                LifecycleError(
                    "Policy validation failed",
                    violations=errors,
                    hint=(
                        "Adjust --owner/--tag/--consume or platform.yaml "
                        "and re-run `dpf product adopt`."
                    ),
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


@product.command("update")
@click.argument("product_id", metavar="[PRODUCT]", required=False)
@click.option("--owner", default=None, help="Update metadata.owner.")
@click.option("--add-tag", "add_tags", multiple=True, help="Add metadata tag.")
@click.option("--remove-tag", "remove_tags", multiple=True, help="Remove metadata tag.")
@click.option("--schedule", default=None, help="Set or update ingestion cron schedule.")
@click.option("--bi-title", default=None, help="Set or update BI dashboard title.")
@click.option("--bi-port", default=None, type=int, help="Set or update BI dashboard port.")
@click.option("--api-title", default=None, help="Set or update API title.")
@click.option("--api-port", default=None, type=int, help="Set or update API port.")
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_lifecycle_sync_options(default_prune=True, include_install=False)
def product_update(
    product_id: str | None,
    owner: str | None,
    add_tags: tuple[str, ...],
    remove_tags: tuple[str, ...],
    schedule: str | None,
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
    output_format: OutputFormat,
) -> None:
    """Update metadata and existing capability settings on a data product."""
    from dpf.lifecycle import (
        LifecycleError,
        load_workspace_and_product,
        update_product,
    )
    from dpf.ux import prompt_update_options

    root = root_dir.resolve()
    resolved_id = _resolve_product_arg(root, product_id, interactive, output_format=output_format)

    has_explicit_changes = any(
        [
            owner is not None,
            bool(add_tags),
            bool(remove_tags),
            schedule is not None,
            bi_title is not None,
            bi_port is not None,
            api_title is not None,
            api_port is not None,
        ]
    )

    try:
        _, _, item, _ = load_workspace_and_product(root, resolved_id)
        if not has_explicit_changes:
            if not should_prompt(interactive, output_format=output_format):
                raise LifecycleError(
                    "No updates specified in non-interactive mode.",
                    hint=(
                        "Pass --owner/--add-tag/--schedule/--bi-port/--api-port, "
                        "or use `dpf product capability` / `dpf product consume`."
                    ),
                )
            opts = prompt_update_options(item, console=_get_console())
            result = update_product(
                root,
                resolved_id,
                owner=opts["owner"],
                set_tags=opts["set_tags"],
                capability_updates=opts["capability_updates"],
                dry_run=dry_run,
            )
        else:
            cap_updates: dict[str, dict[str, Any]] = {}
            if schedule is not None:
                cap_updates["ingestion"] = {"schedule": schedule or None}
            if bi_title is not None or bi_port is not None:
                bi_patch: dict[str, Any] = {}
                if bi_title is not None:
                    bi_patch["title"] = bi_title or None
                if bi_port is not None:
                    bi_patch["port"] = bi_port
                cap_updates["bi"] = bi_patch
            if api_title is not None or api_port is not None:
                api_patch: dict[str, Any] = {}
                if api_title is not None:
                    api_patch["title"] = api_title or None
                if api_port is not None:
                    api_patch["port"] = api_port
                cap_updates["api"] = api_patch

            result = update_product(
                root,
                resolved_id,
                owner=owner,
                add_tags=list(add_tags),
                remove_tags=list(remove_tags),
                capability_updates=cap_updates,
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


@product.command("remove")
@click.argument("product_id", metavar="[PRODUCT]", required=False)
@click.option(
    "--delete-files",
    is_flag=True,
    help="Delete the entire product directory including user-owned domain code.",
)
@click.option("-y", "--yes", is_flag=True, help="Skip interactive confirmation prompt.")
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_lifecycle_sync_options(default_prune=True)
def product_remove(
    product_id: str | None,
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
    resolved_id = _resolve_product_arg(root, product_id, interactive, output_format=output_format)

    if not yes and not dry_run and should_prompt(interactive, output_format=output_format):
        from dpf.ux import Confirm

        msg = (
            f"Remove '{resolved_id}' and DELETE all its files?"
            if delete_files
            else f"Remove '{resolved_id}' manifest and prune managed files?"
        )
        if not Confirm.ask(msg, default=False):
            _get_console().print("[yellow]Cancelled.[/yellow]")
            return

    try:
        result = remove_product(root, resolved_id, delete_files=delete_files, dry_run=dry_run)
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


@product.command("eject")
@click.argument("product_id", metavar="PRODUCT")
@with_path_option()
@click.option(
    "--file",
    "files",
    multiple=True,
    help="Opt out specific managed file(s) relative to the product directory (repeatable).",
)
@with_output_options
def product_eject(
    product_id: str,
    root_dir: Path,
    files: tuple[str, ...],
    output_format: OutputFormat,
) -> None:
    """Disconnect <domain>/<name> (or specific files via --file) from dpf sync/check."""
    import yaml

    from dpf.runner import eject_product, eject_product_files

    root = root_dir.resolve()
    try:
        if files:
            opted_out, stripped = eject_product_files(root, product_id, files)
            mode = "files"
        else:
            opted_out = []
            stripped = eject_product(root, product_id)
            mode = "product"
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    stripped_paths = [p.as_posix() for p in stripped]
    if output_format == "json":
        emit_json(
            {
                "ok": True,
                "action": "eject",
                "product": product_id,
                "mode": mode,
                "files": opted_out,
                "stripped_files": stripped_paths,
            }
        )
        return

    if output_format == "txt":
        rows = [["EJECT", product_id, mode, f"stripped={len(stripped_paths)}"]]
        rows.extend([["FILE", rel] for rel in opted_out])
        emit_txt(rows)
        return

    if files:
        _get_console().print(
            f"[yellow]Ejected file(s)[/yellow] from {product_id}: "
            f"{', '.join(opted_out)} (stripped {len(stripped)} managed header(s); "
            "added to unmanagedFiles in data-product.yaml)."
        )
        return
    _get_console().print(
        f"[yellow]Ejected[/yellow] {product_id}: stripped {len(stripped)} managed header(s); "
        "set managed: false in data-product.yaml."
    )


@product.group("capability")
def product_capability() -> None:
    """Add or remove capabilities on an existing data product."""


@product_capability.command("add")
@click.argument("product_id", metavar="PRODUCT")
@click.argument(
    "capability_name",
    required=False,
    type=click.Choice(["ingestion", "transformation", "export", "bi", "api"]),
)
@click.option(
    "--transform-engine",
    type=click.Choice(["sqlmesh", "dbt", "dbt-core"]),
    default=None,
    help="Transformation engine provider.",
)
@click.option("--mart-name", default=None, help="Initial mart name for transformation.")
@click.option(
    "--source-type",
    type=click.Choice(["custom", "verified"]),
    default="custom",
    show_default=True,
    help="Ingestion source type.",
)
@click.option("--source-name", default=None, help="Ingestion source name.")
@click.option("--resource", "resources", multiple=True, help="Ingestion resource table name.")
@click.option(
    "--write-disposition",
    type=click.Choice(["merge", "append", "replace"]),
    default="merge",
    show_default=True,
    help="dlt write disposition for ingestion resources.",
)
@click.option("--primary-key", default="id", show_default=True, help="Primary key column.")
@click.option("--no-primary-key", is_flag=True, help="Omit primary key for append/replace.")
@click.option("--schedule", default="0 * * * *", show_default=True, help="Ingestion cron schedule.")
@click.option("--target-name", default=None, help="Initial export target name.")
@click.option("--from-mart", default=None, help="Source mart for initial export target.")
@click.option(
    "--destination",
    type=click.Choice(["filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"]),
    default="filesystem",
    show_default=True,
    help="Export destination type.",
)
@click.option(
    "--format",
    "export_format",
    type=click.Choice(["parquet", "jsonl", "table"]),
    default="parquet",
    show_default=True,
    help="Export output format.",
)
@click.option("--endpoint-env", default=None, help="Env var for webhook/custom sink URL.")
@click.option("--bi-title", default=None, help="Optional BI dashboard title.")
@click.option("--bi-port", default=8501, show_default=True, type=int, help="BI dashboard port.")
@click.option("--api-title", default=None, help="Optional FastAPI title.")
@click.option("--api-port", default=8000, show_default=True, type=int, help="API server port.")
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_lifecycle_sync_options(default_prune=False, include_install=True)
def product_capability_add(
    product_id: str,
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
        platform, _, item, _ = load_workspace_and_product(root, product_id)
        existing_marts = (
            [m.name for m in item.manifest.capabilities.transformation.marts]
            if item.manifest.capabilities.transformation
            else []
        )
        chosen_interactively = False
        if capability_name is None:
            if not should_prompt(interactive, output_format=output_format):
                emit_cli_error(
                    "Missing argument 'CAPABILITY_NAME' in non-interactive mode.",
                    output_format,
                )
            available_caps = [
                cap
                for cap in CAPABILITY_NAMES
                if getattr(item.manifest.capabilities, cap) is None
            ]
            if not available_caps:
                raise LifecycleError(
                    f"All capabilities are already enabled on '{product_id}'."
                )
            capability_name = select_one(
                "Capability to add",
                [SelectOption(c, c) for c in available_caps],
                console=_get_console(),
            )
            chosen_interactively = True

        if (chosen_interactively or interactive is True) and should_prompt(
            interactive, output_format=output_format
        ):
            cfg = prompt_capability_config(
                capability_name,
                product_id=product_id,
                platform=platform,
                existing_marts=existing_marts,
                console=_get_console(),
            )
        else:
            cfg = _build_capability_config_from_flags(
                capability_name,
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

        result = add_capability(root, product_id, capability_name, cfg, dry_run=dry_run)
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


@product_capability.command("remove")
@click.argument("product_id", metavar="PRODUCT")
@click.argument(
    "capability_name",
    required=False,
    type=click.Choice(["ingestion", "transformation", "export", "bi", "api"]),
)
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_lifecycle_sync_options(default_prune=True)
def product_capability_remove(
    product_id: str,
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
            if not should_prompt(interactive, output_format=output_format):
                emit_cli_error(
                    "Missing argument 'CAPABILITY_NAME' in non-interactive mode.",
                    output_format,
                )
            _, _, item, _ = load_workspace_and_product(root, product_id)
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
        result = remove_capability(root, product_id, capability_name, dry_run=dry_run)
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


@product.group("mart")
def product_mart() -> None:
    """Add or remove contracted transformation marts on a data product."""


@product_mart.command("add")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("mart_name")
@click.option("--unique-key", "unique_keys", multiple=True, help="Unique key column(s).")
@click.option("--not-null", "not_nulls", multiple=True, help="Non-null column(s).")
@with_lifecycle_sync_options(default_prune=False)
def product_mart_add(
    product_id: str,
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
            product_id,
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


@product_mart.command("remove")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("mart_name")
@with_lifecycle_sync_options(default_prune=True)
def product_mart_remove(
    product_id: str,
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
        result = remove_mart(root, product_id, mart_name, dry_run=dry_run)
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


@product.group("consume")
def product_consume() -> None:
    """Add or remove upstream `<domain>/<name>.<mart>` consumes references."""


@product_consume.command("add")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("ref", required=False)
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_lifecycle_sync_options(default_prune=False)
def product_consume_add(
    product_id: str,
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
            if not should_prompt(interactive, output_format=output_format):
                emit_cli_error("Missing argument 'REF' in non-interactive mode.", output_format)
            _, products, item, _ = load_workspace_and_product(root, product_id)
            available = [
                r
                for r in discover_available_upstream_marts(products, exclude_product_id=product_id)
                if r not in item.manifest.consumes
            ]
            if not available:
                raise LifecycleError(
                    f"No additional upstream marts available to consume for '{product_id}'."
                )
            ref = select_one(
                "Upstream mart to consume",
                [SelectOption(r, r) for r in available],
                console=_get_console(),
            )
        result = add_consume(root, product_id, ref, dry_run=dry_run)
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


@product_consume.command("remove")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("ref", required=False)
@click.option(
    "--interactive/--non-interactive",
    default=None,
    help="Force or disable interactive prompts.",
)
@with_lifecycle_sync_options(default_prune=True)
def product_consume_remove(
    product_id: str,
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
            if not should_prompt(interactive, output_format=output_format):
                emit_cli_error("Missing argument 'REF' in non-interactive mode.", output_format)
            _, _, item, _ = load_workspace_and_product(root, product_id)
            if not item.manifest.consumes:
                raise LifecycleError(f"Product '{product_id}' does not consume any upstream marts.")
            ref = select_one(
                "Upstream mart to remove",
                [SelectOption(r, r) for r in item.manifest.consumes],
                console=_get_console(),
            )
        result = remove_consume(root, product_id, ref, dry_run=dry_run)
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


@product.group("source")
def product_source() -> None:
    """Manage ingestion sources and resources on a data product."""


@product_source.command("add")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("source_name")
@click.option(
    "--type",
    "source_type",
    type=click.Choice(["custom", "verified"]),
    default="custom",
    show_default=True,
    help="Ingestion source type.",
)
@click.option("--resource", "resources", multiple=True, help="Resource table name(s).")
@click.option(
    "--write-disposition",
    type=click.Choice(["merge", "append", "replace"]),
    default="merge",
    show_default=True,
    help="dlt write disposition for ingestion resources.",
)
@click.option(
    "--primary-key",
    default="id",
    show_default=True,
    help="Primary key column for merge disposition.",
)
@click.option("--no-primary-key", is_flag=True, help="Omit primary key for append/replace.")
@with_lifecycle_sync_options(default_prune=False)
def product_source_add(
    product_id: str,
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
        result = add_ingestion_source(root, product_id, src_dict, dry_run=dry_run)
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


@product_source.command("remove")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("source_name")
@with_lifecycle_sync_options(default_prune=True)
def product_source_remove(
    product_id: str,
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
        result = remove_ingestion_source(root, product_id, source_name, dry_run=dry_run)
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


@product_source.command("add-resource")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("resource_name")
@click.option("--source", "source_name", default=None, help="Target ingestion source name.")
@with_lifecycle_sync_options(default_prune=False)
def product_source_add_resource(
    product_id: str,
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
            root, product_id, resource_name, source_name=source_name, dry_run=dry_run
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


@product_source.command("remove-resource")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("resource_name")
@click.option("--source", "source_name", default=None, help="Target ingestion source name.")
@with_lifecycle_sync_options(default_prune=True)
def product_source_remove_resource(
    product_id: str,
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
            root, product_id, resource_name, source_name=source_name, dry_run=dry_run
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


@product.group("export-target")
def product_export_target() -> None:
    """Add or remove export targets on a data product."""


@product_export_target.command("add")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("target_name")
@click.option("--from-mart", required=True, help="Local transformation mart to export.")
@click.option(
    "--destination",
    type=click.Choice(["filesystem", "duckdb", "postgres", "s3", "gcs", "webhook", "custom"]),
    default="filesystem",
    show_default=True,
    help="Export destination type.",
)
@click.option(
    "--format",
    "export_format",
    type=click.Choice(["parquet", "jsonl", "table"]),
    default="parquet",
    show_default=True,
    help="Export output format.",
)
@click.option("--endpoint-env", default=None, help="Env var for webhook/custom sink URL.")
@with_lifecycle_sync_options(default_prune=False)
def product_export_target_add(
    product_id: str,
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
        result = add_export_target(root, product_id, target_dict, dry_run=dry_run)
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


@product_export_target.command("remove")
@click.argument("product_id", metavar="PRODUCT")
@click.argument("target_name")
@with_lifecycle_sync_options(default_prune=True)
def product_export_target_remove(
    product_id: str,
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
        result = remove_export_target(root, product_id, target_name, dry_run=dry_run)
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
