"""Shared CLI helpers, decorators, grouped help formatting, and error handling."""

from __future__ import annotations

import functools
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import click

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
    from dpf.models import PlatformConfig
    from dpf.synthesizer import SyncAction

_PRODUCT_ARG_RE = re.compile(r"^([a-z][a-z0-9_]*)/([a-z][a-z0-9_]*)$")

COMMAND_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Core", ("init", "sync", "check", "affected")),
    ("Product Lifecycle", ("product",)),
    ("Local Dev", ("dev",)),
    ("Inspect & Diagnose", ("status", "doctor")),
    ("Catalog & Lineage", ("lineage", "explore")),
    ("CLI Maintenance", ("plugins", "upgrade", "completion")),
)


class GroupedCommandGroup(click.Group):
    """Click command group that renders commands under logical sections."""

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Render top-level commands grouped by workflow section."""
        limit = formatter.width - 6 - max(len(c) for c in self.commands)
        for title, names in COMMAND_SECTIONS:
            rows = [
                (name, self.commands[name].get_short_help_str(limit=limit))
                for name in names
            ]
            with formatter.section(title):
                formatter.write_dl(rows)


def with_path_option(
    default: Path | None = Path("."),
    help_text: str = "Monorepo root directory.",
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Attach a consistent `--path` option with help text and default display."""
    return click.option(
        "--path",
        "root_dir",
        type=click.Path(path_type=Path),
        default=default,
        show_default=default is not None,
        help=help_text,
    )


def with_lifecycle_sync_options(
    *,
    default_prune: bool = True,
    include_install: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Attach standard `--path`, `--dry-run`, `--diff`, `--sync`, `--prune`, and output options."""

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
        wrapped = with_path_option()(wrapped)
        return wrapped

    return _decorator


@functools.lru_cache(maxsize=1)
def _get_console() -> Console:
    from rich.console import Console

    return Console()


def emit_cli_error(
    message: str,
    output_format: OutputFormat,
    *,
    hint: str = "",
    exit_code: int = EXIT_RUNTIME_ERROR,
    policy_violations: list[Any] | None = None,
    title: str = "Error",
) -> NoReturn:
    """Emit an error cleanly in table, json, or txt mode and exit."""
    if output_format == "json":
        payload: dict[str, Any] = {"ok": False, "error": message}
        if policy_violations:
            payload["policy_violations"] = [v.to_dict() for v in policy_violations]
        if hint:
            payload["hint"] = hint
        emit_json(payload)
    elif output_format == "txt":
        if policy_violations:
            rows = [["POLICY", v.scope, v.message] for v in policy_violations]
        elif hint:
            rows = [["ERROR", message, hint]]
        else:
            rows = [["ERROR", message]]
        emit_txt(rows)
    elif policy_violations or hint or exit_code != EXIT_RUNTIME_ERROR:
        from rich.markup import escape

        from dpf.ux import render_error_panel

        lines = (
            [
                escape(
                    f"[{v.scope}] {v.message} [{v.rule_id}]"
                    if getattr(v, "rule_id", "")
                    else f"[{v.scope}] {v.message}"
                )
                for v in policy_violations
            ]
            if policy_violations
            else message.splitlines()
        )
        panel_title = message if policy_violations else title
        render_error_panel(_get_console(), panel_title, lines, hint)
    else:
        raise click.ClickException(message)
    raise SystemExit(exit_code)


def _install_workspace_deps(
    root: Path,
    *,
    verbose: bool = False,
    output_format: OutputFormat = "table",
    product_id: str | None = None,
) -> None:
    from dpf.runner import DevStepError, find_product, sync_workspace_dependencies

    sync_cmd = "uv sync"
    try:
        product = find_product(root, product_id) if product_id is not None else None
        if (
            product is not None
            and product.path != Path(".")
            and (root / product.path / "pyproject.toml").is_file()
        ):
            sync_cmd = f"uv sync --project {product.path.as_posix()}"
        sync_workspace_dependencies(root, verbose=verbose, product=product)
    except DevStepError as exc:
        hint = f"Run `{sync_cmd}` directly in {root} to inspect the full error."
        if output_format != "table":
            emit_cli_error(
                f"Dependency sync failed: {exc.step_name}",
                output_format,
                hint=hint,
                exit_code=EXIT_RUNTIME_ERROR,
            )
        from dpf.ux import render_error_panel

        tail = exc.output.splitlines()[-15:] if exc.output else ["(no output captured)"]
        render_error_panel(
            _get_console(),
            f"Dependency sync failed: {exc.step_name}",
            tail,
            hint,
        )
        raise SystemExit(EXIT_RUNTIME_ERROR) from exc
    except FileNotFoundError as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)


def _call_install_workspace_deps(
    root: Path,
    *,
    verbose: bool = False,
    output_format: OutputFormat = "table",
    product_id: str | None = None,
) -> None:
    cli_pkg = sys.modules.get("dpf.cli")
    hook = getattr(cli_pkg, "_install_workspace_deps", _install_workspace_deps)
    if hook is _install_workspace_deps:
        _install_workspace_deps(
            root,
            verbose=verbose,
            output_format=output_format,
            product_id=product_id,
        )
    else:
        hook(root)


def _build_conflict_hint(conflicts: list[SyncAction]) -> str:
    for conflict in conflicts:
        parts = conflict.relative_path.parts
        if len(parts) >= 4 and parts[0] == "products":
            product_id = f"{parts[1]}/{parts[2]}"
            rel = "/".join(parts[3:])
            return (
                f"Run `dpf sync --force` to overwrite local edits, or "
                f"`dpf product eject {product_id} --file {rel}` (or add to `unmanagedFiles` "
                "in data-product.yaml) to keep them."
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
    emit: bool = True,
) -> dict[str, Any]:
    import yaml

    from dpf.engine import resolve_workspace
    from dpf.models import discover_products, load_platform_config
    from dpf.policy import blocking_violations, validate_workspace
    from dpf.synthesizer import (
        SyncActionKind,
        apply_sync_plan,
        compute_sync_plan,
        compute_unified_diff,
        find_orphaned_managed_files,
    )

    try:
        platform = load_platform_config(root)
        products = discover_products(root)
        violations = validate_workspace(platform, products, root=root)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format, exit_code=EXIT_RUNTIME_ERROR)

    errors = blocking_violations(violations)
    if errors:
        emit_cli_error(
            "Policy validation failed",
            output_format,
            hint="Fix data-product.yaml or platform.yaml and re-run `dpf check`.",
            exit_code=EXIT_VALIDATION_ERROR,
            policy_violations=errors,
        )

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
    if emit and show_diff and output_format == "table":
        diffs = [
            compute_unified_diff(root, action.relative_path, action.rendered_content)
            for action in actions
            if action.kind != SyncActionKind.UNCHANGED
        ]
    counts = apply_sync_plan(root, actions, dry_run=dry_run)
    deps_synced = False
    if install_deps and not dry_run:
        if emit and output_format == "table":
            _get_console().print("[cyan]Syncing workspace dependencies[/cyan] via `uv sync`...")
        _call_install_workspace_deps(root, output_format=output_format)
        deps_synced = True

    sync_payload: dict[str, Any] = {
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
        sync_payload["conflicts"] = [c.relative_path.as_posix() for c in conflicts]
    if install_deps:
        sync_payload["deps_synced"] = deps_synced

    txt_rows = [
        [a.kind.value, a.ownership.value, a.relative_path.as_posix()]
        for a in actions
        if a.kind != SyncActionKind.UNCHANGED
    ]
    txt_rows.extend([["ORPHAN", "managed", o.relative_path.as_posix()] for o in orphans])
    txt_rows.append(
        [
            "SUMMARY",
            f"created={counts[SyncActionKind.CREATE]}",
            f"updated={counts[SyncActionKind.UPDATE]}",
            f"unchanged={counts[SyncActionKind.UNCHANGED]}",
            f"deleted={counts[SyncActionKind.DELETE]}",
        ]
    )
    sync_payload["_txt_rows"] = txt_rows

    if not emit:
        return sync_payload

    if output_format == "json":
        json_out = {"ok": True, **{k: v for k, v in sync_payload.items() if k != "_txt_rows"}}
        emit_json(json_out)
        return sync_payload

    if output_format == "txt":
        emit_txt(txt_rows)
        return sync_payload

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
    return sync_payload


def _handle_lifecycle_error(exc: LifecycleError, output_format: OutputFormat) -> NoReturn:
    emit_cli_error(
        exc.message,
        output_format,
        hint=exc.hint,
        exit_code=exc.exit_code,
        policy_violations=exc.violations or None,
        title="Lifecycle command failed",
    )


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
                and should_prompt(interactive, output_format=output_format)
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
                _call_install_workspace_deps(
                    root,
                    output_format=output_format,
                    product_id=result.product_id if result.action != "remove" else None,
                )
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
    if not should_prompt(interactive, output_format=output_format):
        emit_cli_error(
            "Missing argument 'PRODUCT' (<domain>/<name>) in non-interactive mode.",
            output_format,
        )

    import yaml

    from dpf.models import discover_products
    from dpf.ux import SelectOption, select_one

    try:
        products = discover_products(root)
    except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
        emit_cli_error(str(exc), output_format)
    if not products:
        emit_cli_error("No data products found in workspace.", output_format)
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
