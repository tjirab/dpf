"""Core workspace and maintenance CLI commands."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import click

from dpf.cli.shared import (
    _get_console,
    _run_sync,
    emit_cli_error,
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


@click.command()
@click.argument("name", default="data-platform")
@with_path_option(help_text="Directory to initialize.")
@click.option(
    "--prod-engine",
    type=click.Choice(["snowflake", "bigquery", "postgres", "motherduck", "databricks"]),
    default="snowflake",
    show_default=True,
    help="Production data warehouse engine.",
)
@click.option(
    "--prod-auth",
    type=click.Choice(["auto", "password", "key_pair", "oidc"]),
    default="auto",
    show_default=True,
    help="Production warehouse authentication mode.",
)
@click.option(
    "--secret-provider",
    type=click.Choice(["env", "aws_secrets_manager", "gcp_secret_manager", "vault"]),
    default="env",
    show_default=True,
    help="Production secret-provider hook backend.",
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
@with_output_options
def init(
    name: str,
    root_dir: Path,
    prod_engine: str,
    prod_auth: str,
    secret_provider: str,
    transform_engine: str,
    allow_transform_engines: tuple[str, ...],
    dpf_version: str | None,
    enable_tff: bool,
    tff_fail_under: int | None,
    interactive: bool | None,
    output_format: OutputFormat,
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

    root = root_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    platform_path = root / "platform.yaml"
    if platform_path.exists():
        emit_cli_error(f"{platform_path} already exists.", output_format)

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

    if should_prompt(interactive, output_format=output_format):
        opts = prompt_init_options(
            name,
            prod_engine,
            transform_engine=default_transform,
            allowed_transforms=allowed_transforms,
            enable_tff=enable_tff,
            console=_get_console(),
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
                "generate_contracts",
                "require_owner",
                "require_domain_tag",
                "require_mart_contracts",
            )
            if key in opts
        }

    config = PlatformConfig(
        metadata=PlatformMetadata(name=name),
        defaults=PlatformDefaults(
            prod_engine=prod_engine,  # type: ignore[arg-type]
            prod_auth=prod_auth,  # type: ignore[arg-type]
            secret_provider=secret_provider,  # type: ignore[arg-type]
            dpf_version=dpf_version,
        ),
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

    if output_format == "table":
        out = _get_console()
        out.print(f"Created {platform_path.relative_to(root)}")
        _run_sync(root, output_format="table", emit=True)
        render_init_next_steps(out, name, prod_engine, default_transform, allowed_transforms)
        return

    sync_payload = _run_sync(
        root,
        output_format=output_format,
        emit=False,
    )

    if output_format == "json":
        emit_json(
            {
                "ok": True,
                "platform": name,
                "path": str(root),
                "platform_file": platform_path.relative_to(root).as_posix(),
                "prod_engine": prod_engine,
                "default_transform": default_transform,
                "transform_engines": allowed_transforms,
                "sync": {k: v for k, v in sync_payload.items() if k != "_txt_rows"},
            }
        )
        return

    rows = [
        [
            "INIT",
            name,
            platform_path.relative_to(root).as_posix(),
            prod_engine,
            default_transform,
        ]
    ]
    rows.extend(sync_payload["_txt_rows"])
    emit_txt(rows)


@click.command()
@with_path_option()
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


@click.command()
@with_path_option()
@click.option("--diff", "show_diff", is_flag=True, help="Show unified diffs for drifted files.")
@click.option(
    "--strict",
    is_flag=True,
    help="Treat orphaned managed files as validation errors instead of warnings.",
)
@click.option(
    "--update-baseline",
    is_flag=True,
    help="Write current ratchet-mode policy violations to .dpf-baseline.json.",
)
@with_output_options
def check(
    root_dir: Path,
    show_diff: bool,
    strict: bool,
    update_baseline: bool,
    output_format: OutputFormat,
) -> None:
    """Validate manifests, platform policies, contracts, and managed-file drift."""
    import yaml

    from dpf.engine import resolve_workspace
    from dpf.models import discover_products, load_platform_config
    from dpf.policy import (
        BASELINE_FILENAME,
        blocking_violations,
        collect_ratchet_violations,
        resolve_enforcement_mode,
        validate_workspace,
        warning_violations,
        write_baseline,
    )
    from dpf.synthesizer import (
        check_managed_drift,
        compute_unified_diff,
        find_orphaned_managed_files,
    )

    root = root_dir.resolve()
    try:
        platform = load_platform_config(root)
        products = discover_products(root)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    ratchet_items = []
    if update_baseline:
        ratchet_items = collect_ratchet_violations(platform, products)
        write_baseline(root, ratchet_items)

    try:
        violations = validate_workspace(platform, products, root=root)
    except ValueError as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    errors = blocking_violations(violations)
    warnings = warning_violations(violations)
    wir, specs = resolve_workspace(platform, products, root=root)
    drift = check_managed_drift(root, specs)
    orphans = find_orphaned_managed_files(root, specs, unmanaged_paths=wir.unmanaged_files)
    managed_count = sum(1 for s in specs if s.ownership.value == "managed")
    ok = not errors and not drift and (not strict or not orphans)

    if output_format == "json":
        payload: dict[str, Any] = {
            "ok": ok,
            "products": len(products),
            "managed_files": managed_count,
            "policy_errors": len(errors),
            "policy_warnings": len(warnings),
            "policy_violations": [v.to_dict() for v in violations],
            "drift_issues": [
                {"path": d.relative_path.as_posix(), "reason": d.reason} for d in drift
            ],
            "orphaned_files": [
                {"path": o.relative_path.as_posix(), "reason": o.reason} for o in orphans
            ],
        }
        if update_baseline:
            payload["baseline_updated"] = True
            payload["baseline_file"] = BASELINE_FILENAME
            payload["baselined_count"] = len(ratchet_items)
        emit_json(payload)
        raise SystemExit(0 if ok else EXIT_VALIDATION_ERROR)

    if output_format == "txt":
        rows: list[list[str]] = []
        if update_baseline:
            rows.append(["BASELINE", BASELINE_FILENAME, f"entries={len(ratchet_items)}"])
        if ok:
            rows.append(["OK", f"products={len(products)}", f"managed={managed_count}"])
            rows.extend(
                [
                    [
                        "POLICY_WARN",
                        w.rule_id,
                        w.scope,
                        f"(baselined) {w.message}" if w.baselined else w.message,
                    ]
                    for w in warnings
                ]
            )
            rows.extend([["ORPHAN", o.relative_path.as_posix(), o.reason] for o in orphans])
            emit_txt(rows)
            return
        rows.extend([["POLICY", e.rule_id, e.scope, e.message] for e in errors])
        rows.extend(
            [
                [
                    "POLICY_WARN",
                    w.rule_id,
                    w.scope,
                    f"(baselined) {w.message}" if w.baselined else w.message,
                ]
                for w in warnings
            ]
        )
        rows.extend([["DRIFT", d.relative_path.as_posix(), d.reason] for d in drift])
        rows.extend([["ORPHAN", o.relative_path.as_posix(), o.reason] for o in orphans])
        emit_txt(rows)
        raise SystemExit(EXIT_VALIDATION_ERROR)

    from rich.markup import escape

    from dpf.ux import (
        render_diff,
        render_error_panel,
        render_policy_violations,
        render_warning_panel,
    )

    out = _get_console()
    if update_baseline:
        out.print(
            f"[cyan]Updated baseline[/cyan]: {BASELINE_FILENAME} "
            f"({len(ratchet_items)} ratchet violation(s))."
        )
    if violations:
        has_ratchet_errors = any(
            resolve_enforcement_mode(platform, e.rule_id) == "ratchet" for e in errors
        )
        render_policy_violations(out, violations, has_ratchet_errors=has_ratchet_errors)

    if drift:
        render_error_panel(
            out,
            f"Managed drift detected ({len(drift)})",
            [f"[{d.relative_path}] {d.reason}" for d in drift],
            "Run `dpf sync --force` to restore managed files, `dpf sync --dry-run --diff` to "
            "inspect, or `dpf product eject <domain>/<name> [--file <relpath>]` to opt out.",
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

    warn_suffix = f" ({len(warnings)} warning(s))" if warnings else ""
    out.print(
        f"[green]Check passed[/green]: {len(products)} data product(s), "
        f"{managed_count} managed file(s) verified{warn_suffix}."
    )


@click.command()
@with_path_option()
@click.option(
    "--base",
    "base_ref",
    default="origin/main",
    show_default=True,
    help="Base git ref used to compute changed files.",
)
@click.option("--changed-file", "changed_files", multiple=True, help="Explicit changed paths.")
@with_output_options
def affected(
    root_dir: Path,
    base_ref: str,
    changed_files: tuple[str, ...],
    output_format: OutputFormat,
) -> None:
    """List '<domain>/<name>' data products impacted by git diff or --changed-file."""
    import yaml

    from dpf.affected import compute_affected_products

    root = root_dir.resolve()
    try:
        products = compute_affected_products(
            root,
            changed_files=list(changed_files) if changed_files else None,
            base_ref=base_ref,
        )
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    if output_format == "json":
        emit_json({"ok": True, "products": products})
        return
    if output_format == "txt":
        emit_txt([[p] for p in products])
        return
    from dpf.ux import render_affected_table

    render_affected_table(_get_console(), products)


@click.command()
@click.argument("product", required=False)
@with_path_option()
@with_output_options
def lineage(product: str | None, root_dir: Path, output_format: OutputFormat) -> None:
    """Inspect workspace or single-product upstream/downstream lineage."""
    import yaml

    from dpf.explorer import build_lineage_view

    root = root_dir.resolve()
    try:
        view = build_lineage_view(root, product_id=product)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    if output_format == "json":
        emit_json({"ok": True, **view})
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


@click.command()
@with_path_option()
@click.option(
    "--out",
    "out_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Custom output path for the generated HTML explorer.",
)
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
@click.option(
    "--port",
    default=8765,
    show_default=True,
    type=int,
    help="HTTP port used with --serve.",
)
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


@click.command()
@with_output_options
def plugins(output_format: OutputFormat) -> None:
    """List registered product and horizontal workspace provider plugins."""
    from dpf.plugins import list_registered_providers

    items = list_registered_providers()
    if output_format == "json":
        emit_json(
            {
                "ok": True,
                "plugins": [
                    {"group": i.group, "name": i.name, "source": i.source} for i in items
                ],
            }
        )
        return
    if output_format == "txt":
        emit_txt([[i.group, i.name, i.source] for i in items])
        return
    from dpf.ux import render_plugins_table

    render_plugins_table(_get_console(), items)


@click.command()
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
    cli_mod = sys.modules["dpf.cli"]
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
        emit_cli_error(str(exc), output_format, exit_code=EXIT_VALIDATION_ERROR)
    except upgrade_error_cls as exc:
        emit_cli_error(
            str(exc),
            output_format,
            hint=exc.hint,
            exit_code=EXIT_RUNTIME_ERROR,
            title="Upgrade failed",
        )

    if result.upgraded:
        status = "upgraded"
    elif result.already_up_to_date:
        status = "up_to_date"
    elif dry_run:
        status = "dry_run"
    else:
        status = "update_available"

    if output_format == "json":
        payload: dict[str, Any] = {
            "ok": True,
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
        emit_json(payload)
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


@click.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion(shell: str) -> None:
    """Print shell completion script for bash, zsh, or fish."""
    from click.shell_completion import get_completion_class

    comp_cls = get_completion_class(shell)
    assert comp_cls is not None
    main_cmd = sys.modules["dpf.cli"].main
    comp = comp_cls(main_cmd, {}, "dpf", "_DPF_COMPLETE")
    click.echo(comp.source())
