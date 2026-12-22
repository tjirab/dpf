"""Workspace/product inspection (`dpf status`) and diagnostics (`dpf doctor`)."""

from __future__ import annotations

import os
import platform as platform_mod
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from dpf import __version__
from dpf.engine import resolve_workspace
from dpf.ir import FileOwnership, WorkspaceIR
from dpf.models import (
    LoadedProduct,
    PlatformConfig,
    discover_products,
    load_platform_config,
    resolve_products_root,
)
from dpf.plugins import list_registered_providers
from dpf.policy import (
    PolicyViolation,
    blocking_violations,
    validate_workspace,
    warning_violations,
)
from dpf.runner import (
    collect_doctor_checks,
    product_project_dir,
    required_packages_for_product,
)
from dpf.synthesizer import DriftIssue, check_managed_drift, find_orphaned_managed_files
from dpf.upgrade import detect_editable_install
from dpf.ux import EXIT_RUNTIME_ERROR, EXIT_VALIDATION_ERROR, build_status_rows

CheckStatus = Literal["ok", "warn", "fail"]
DoctorScope = Literal["all", "toolchain", "workspace", "product"]

_SENSITIVE_ENV_RE = re.compile(
    r"(?:SECRET|TOKEN|PASSWORD|PASSWD|KEY|CREDENTIAL|AUTH)", re.IGNORECASE
)
_TRANSFORM_BINARIES: dict[str, str] = {
    "sqlmesh": "sqlmesh",
    "dbt": "dbt",
}


@dataclass(frozen=True)
class DiagnosticCheck:
    """Single categorized diagnostic check produced by `dpf doctor`."""

    category: str
    name: str
    status: CheckStatus
    detail: str
    hint: str = ""


@dataclass(frozen=True)
class DoctorReport:
    """Structured diagnostic report produced by `dpf doctor`."""

    scope: DoctorScope
    environment: dict[str, Any]
    env_vars: dict[str, str]
    git: dict[str, Any]
    checks: list[DiagnosticCheck]
    workspace: dict[str, Any]
    product: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        """Return True when no check has status 'fail'."""
        return all(c.status != "fail" for c in self.checks)

    @property
    def exit_code(self) -> int:
        """Return 0 when healthy, 2 for pure policy/drift failures, 1 for runtime/toolchain."""
        if self.ok:
            return 0
        failing = [c for c in self.checks if c.status == "fail"]
        if all(
            c.category == "workspace" and c.name in {"policies", "managed drift"}
            for c in failing
        ):
            return EXIT_VALIDATION_ERROR
        return EXIT_RUNTIME_ERROR

    def to_dict(self, *, full: bool = False) -> dict[str, Any]:
        """Serialize the diagnostic report to a JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "ok": self.ok,
            "scope": self.scope,
            "workspace": self.workspace,
            "checks": [
                {
                    "category": c.category,
                    "name": c.name,
                    "status": c.status,
                    "detail": c.detail,
                    "hint": c.hint,
                }
                for c in self.checks
            ],
        }
        if self.product is not None:
            payload["product"] = self.product
        if full:
            payload["environment"] = self.environment
            payload["env_vars"] = self.env_vars
            payload["git"] = self.git
        return payload


def collect_environment_info(root: Path) -> dict[str, Any]:
    """Collect dpf installation, Python runtime, OS, and workspace venv details."""
    editable_url = detect_editable_install()
    venv_py = root / ".venv" / "bin" / "python"
    return {
        "dpf_version": __version__,
        "install_mode": "editable" if editable_url else "package",
        "install_source": editable_url or "installed",
        "dpf_executable": shutil.which("dpf") or "not on PATH",
        "python_version": (
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        ),
        "python_executable": sys.executable,
        "os": platform_mod.platform(),
        "workspace_root": str(root),
        "venv_path": str(venv_py),
        "venv_exists": venv_py.is_file(),
    }


def collect_safe_env_vars(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Collect sorted `DPF_*` environment variables with secret-like keys redacted."""
    source = os.environ if environ is None else environ
    result: dict[str, str] = {}
    for key in sorted(source):
        if not key.startswith("DPF_"):
            continue
        result[key] = "<redacted>" if _SENSITIVE_ENV_RE.search(key) else source[key]
    return result


def collect_git_info(root: Path) -> dict[str, Any]:
    """Collect git branch, short commit, and dirty file count for `root`."""
    git_exe = shutil.which("git")
    if not git_exe:
        return {"available": False}

    inside = subprocess.run(
        [git_exe, "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if inside.returncode != 0:
        return {"available": False}

    branch_proc = subprocess.run(
        [git_exe, "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
    )
    commit_proc = subprocess.run(
        [git_exe, "-C", str(root), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
    )
    status_proc = subprocess.run(
        [git_exe, "-C", str(root), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    dirty_files = len([line for line in status_proc.stdout.splitlines() if line.strip()])
    return {
        "available": True,
        "branch": branch_proc.stdout.strip() if branch_proc.returncode == 0 else "unborn",
        "commit": commit_proc.stdout.strip() if commit_proc.returncode == 0 else "",
        "dirty": dirty_files > 0,
        "dirty_files": dirty_files,
    }


def _build_workspace_metadata(
    root: Path, platform: PlatformConfig, products: list[LoadedProduct]
) -> dict[str, Any]:
    managed_count = sum(1 for p in products if p.manifest.managed)
    return {
        "initialized": True,
        "root": str(root),
        "name": platform.metadata.name,
        "api_version": platform.api_version,
        "defaults": {
            "prod_engine": platform.defaults.prod_engine,
            "prod_environment": platform.defaults.prod_environment,
            "prod_auth": platform.defaults.prod_auth,
            "secret_provider": platform.defaults.secret_provider,
            "sqlmesh_state_backend": platform.defaults.sqlmesh_state_backend,
            "sqlmesh_state_schema": platform.defaults.sqlmesh_state_schema,
            "local_engine": platform.defaults.local_engine,
            "python": platform.defaults.python,
            "package_manager": platform.defaults.package_manager,
            "dpf_version": platform.defaults.dpf_version,
            "products_dir": platform.defaults.products_dir,
        },
        "providers": {
            "ingestion": {
                "default": platform.providers.ingestion.default,
                "allowed": list(platform.providers.ingestion.allowed),
            },
            "transformation": {
                "default": platform.providers.transformation.default,
                "allowed": list(platform.providers.transformation.allowed),
            },
            "export": {
                "default": platform.providers.export.default,
                "allowed": list(platform.providers.export.allowed),
            },
            "bi": {
                "default": platform.providers.bi.default,
                "allowed": list(platform.providers.bi.allowed),
            },
            "api": {
                "default": platform.providers.api.default,
                "allowed": list(platform.providers.api.allowed),
            },
        },
        "policies": {
            "require_owner": platform.policies.require_owner,
            "require_domain_tag": platform.policies.require_domain_tag,
            "enforce_managed_check_in_ci": platform.policies.enforce_managed_check_in_ci,
            "require_mart_contracts": platform.policies.require_mart_contracts,
            "manage_root_pyproject": platform.policies.manage_root_pyproject,
            "manage_gitignore": platform.policies.manage_gitignore,
            "generate_ci_workflow": platform.policies.generate_ci_workflow,
            "generate_product_workflows": platform.policies.generate_product_workflows,
            "generate_codeowners": platform.policies.generate_codeowners,
            "generate_dagster": platform.policies.generate_dagster,
            "generate_catalog": platform.policies.generate_catalog,
            "generate_contracts": platform.policies.generate_contracts,
            "fitness_functions": {
                "enabled": platform.policies.fitness_functions.enabled,
                "fail_under": platform.policies.fitness_functions.fail_under,
            },
            "require_merge_primary_key": platform.policies.require_merge_primary_key,
            "allow_custom_ingestion": platform.policies.allow_custom_ingestion,
            "max_consumes_depth": platform.policies.max_consumes_depth,
            "enforce_consumer_separation": platform.policies.enforce_consumer_separation,
            "allowed_export_destinations": platform.policies.allowed_export_destinations,
            "enforcement": dict(platform.policies.enforcement),
        },
        "waivers": [
            {
                "rule": w.rule,
                "scope": w.scope,
                "reason": w.reason,
                "expires": w.expires.isoformat(),
            }
            for w in platform.waivers
        ],
        "product_counts": {
            "total": len(products),
            "managed": managed_count,
            "ejected": len(products) - managed_count,
        },
        "products": [p.manifest.qualified_id for p in products],
    }


def collect_workspace_info(root: Path) -> dict[str, Any]:
    """Collect dpf environment, registered plugins, and workspace platform metadata."""
    plugins = [
        {"group": item.group, "name": item.name, "source": item.source}
        for item in list_registered_providers()
    ]
    info: dict[str, Any] = {
        "environment": collect_environment_info(root),
        "plugins": plugins,
    }

    if not (root / "platform.yaml").is_file():
        info["workspace"] = {"initialized": False, "root": str(root)}
        return info

    platform = load_platform_config(root)
    products = discover_products(root)
    info["workspace"] = _build_workspace_metadata(root, platform, products)
    return info


def collect_workspace_status(root: Path, *, include_platform: bool = False) -> dict[str, Any]:
    """Collect workspace fleet summary, orphan count, and optional platform metadata."""
    platform = load_platform_config(root)
    products = discover_products(root)
    violations = validate_workspace(platform, products, root=root)
    wir, specs = resolve_workspace(platform, products, root=root)
    drift_issues = check_managed_drift(root, specs)
    orphans = find_orphaned_managed_files(root, specs, unmanaged_paths=wir.unmanaged_files)
    rows = build_status_rows(
        root,
        platform,
        products,
        violations=violations,
        drift_issues=drift_issues,
    )

    payload: dict[str, Any] = {
        "ok": True,
        "dpf_version": __version__,
        "platform": platform.metadata.name,
        "prod_engine": platform.defaults.prod_engine,
        "orphaned_files_count": len(orphans),
        "products": rows,
    }
    if include_platform:
        ws_meta = _build_workspace_metadata(root, platform, products)
        payload["api_version"] = ws_meta["api_version"]
        payload["defaults"] = ws_meta["defaults"]
        payload["providers"] = ws_meta["providers"]
        payload["policies"] = ws_meta["policies"]
        payload["waivers"] = ws_meta["waivers"]
        payload["product_counts"] = ws_meta["product_counts"]
        payload["plugins"] = [
            {"group": item.group, "name": item.name, "source": item.source}
            for item in list_registered_providers()
        ]
        payload["environment"] = collect_environment_info(root)
    return payload


def _build_product_info(
    root: Path,
    platform: PlatformConfig,
    target: LoadedProduct,
    wir: WorkspaceIR,
    violations: list[PolicyViolation],
    drift_issues: list[DriftIssue],
) -> dict[str, Any]:
    """Assemble detailed metadata, IR contracts, local state, and health for one product."""
    dp = target.manifest
    pir = next(p for p in wir.products if p.manifest.qualified_id == dp.qualified_id)
    caps = dp.capabilities

    cap_summary: dict[str, Any] = {
        "ingestion": None,
        "transformation": None,
        "export": None,
        "bi": None,
        "api": None,
    }
    if caps.ingestion is not None:
        all_sources = caps.ingestion.all_sources
        first_src = all_sources[0]
        cap_summary["ingestion"] = {
            "provider": caps.ingestion.provider,
            "source_type": first_src.type,
            "source_name": first_src.name,
            "resources": caps.ingestion.all_resources,
            "write_disposition": first_src.write_disposition,
            "primary_key": first_src.primary_key,
            "sources": [
                {
                    "type": s.type,
                    "name": s.name,
                    "resources": list(s.resources),
                    "write_disposition": s.write_disposition,
                    "primary_key": s.primary_key,
                }
                for s in all_sources
            ],
            "schedule": caps.ingestion.schedule,
        }
    if caps.transformation is not None:
        cap_summary["transformation"] = {
            "provider": caps.transformation.provider,
            "dialect": caps.transformation.dialect,
            "marts": [
                {
                    "name": mart.name,
                    "unique_key": list(mart.contract.unique_key),
                    "not_null": list(mart.contract.not_null),
                }
                for mart in caps.transformation.marts
            ],
        }
    if caps.export is not None:
        cap_summary["export"] = {
            "provider": caps.export.provider,
            "targets": [
                {
                    "name": t.name,
                    "from_mart": t.from_mart,
                    "destination": t.destination,
                    "format": t.format,
                }
                for t in caps.export.targets
            ],
        }
    if caps.bi is not None:
        cap_summary["bi"] = {
            "provider": caps.bi.provider,
            "title": caps.bi.title,
            "port": caps.bi.port,
        }
    if caps.api is not None:
        cap_summary["api"] = {
            "provider": caps.api.provider,
            "title": caps.api.title,
            "port": caps.api.port,
        }

    product_dir = root / target.path
    db_path = product_dir / "local_data" / "warehouse.duckdb"
    duckdb_exists = db_path.is_file()
    duckdb_size_bytes = db_path.stat().st_size if duckdb_exists else 0
    raw_schema_exists = (product_dir / "schemas" / "raw.yaml").is_file()
    secrets_present = (product_dir / ".dlt" / "secrets.toml").is_file()

    if not dp.managed:
        drift_count = 0
    else:
        product_prefix = f"{target.path.as_posix()}/"
        drift_count = sum(
            1 for d in drift_issues if d.relative_path.as_posix().startswith(product_prefix)
        )
    policy_violation_count = sum(
        1 for v in violations if v.is_blocking and v.scope == dp.qualified_id
    )

    return {
        "platform": platform.metadata.name,
        "prod_engine": platform.defaults.prod_engine,
        "product": dp.qualified_id,
        "path": target.path.as_posix(),
        "package_name": pir.package_name,
        "managed": dp.managed,
        "owner": dp.metadata.owner or "-",
        "tags": list(dp.metadata.tags),
        "consumes": list(dp.consumes),
        "capabilities": cap_summary,
        "dependencies": list(pir.dependencies),
        "required_packages": list(required_packages_for_product(target)),
        "exposed_datasets": [
            {
                "schema_name": ds.schema_name,
                "table_names": list(ds.table_names),
                "captured_tables": sorted(ds.table_columns),
            }
            for ds in pir.exposed_datasets
        ],
        "exposed_marts": [
            {
                "schema_name": mart.schema_name,
                "name": mart.name,
                "unique_key": list(mart.unique_key),
                "not_null": list(mart.not_null),
            }
            for mart in pir.exposed_marts
        ],
        "consumed_marts": [
            {"schema_name": mart.schema_name, "name": mart.name}
            for mart in pir.consumed_marts
        ],
        "local_state": {
            "duckdb_path": db_path.relative_to(root).as_posix(),
            "duckdb_exists": duckdb_exists,
            "duckdb_size_bytes": duckdb_size_bytes,
            "raw_schema_captured": raw_schema_exists,
            "raw_schema_tables": sorted(pir.raw_schemas),
            "secrets_file_present": secrets_present,
        },
        "files": {
            "managed": sum(1 for f in pir.files if f.ownership == FileOwnership.MANAGED),
            "scaffold": sum(1 for f in pir.files if f.ownership == FileOwnership.SCAFFOLD),
            "drift_count": drift_count,
            "policy_violation_count": policy_violation_count,
        },
    }


def collect_product_info(root: Path, product_id: str) -> dict[str, Any]:
    """Collect detailed configuration, IR wiring, and local state for `<domain>/<name>`."""
    platform = load_platform_config(root)
    products = discover_products(root)
    target = next((p for p in products if p.manifest.qualified_id == product_id), None)
    if target is None:
        raise FileNotFoundError(
            f"Data product '{product_id}' not found under "
            f"{resolve_products_root(root, platform.defaults.products_dir)}"
        )

    violations = validate_workspace(platform, products, root=root)
    wir, specs = resolve_workspace(platform, products, root=root)
    drift_issues = check_managed_drift(root, specs)
    return _build_product_info(root, platform, target, wir, violations, drift_issues)


def collect_doctor_report(
    root: Path,
    *,
    product_id: str | None = None,
    scope: DoctorScope = "all",
    python_bin: str | None = None,
) -> DoctorReport:
    """Run toolchain, workspace, and optional product diagnostics without leaking secrets."""
    if scope == "product" and product_id is None:
        raise ValueError("Specify PRODUCT (<domain>/<name>) when using --scope product.")

    environment = collect_environment_info(root)
    env_vars = collect_safe_env_vars()
    git_info = collect_git_info(root)
    checks: list[DiagnosticCheck] = []

    if scope in ("all", "toolchain"):
        checks.extend(
            DiagnosticCheck(
                category="toolchain",
                name=chk.name,
                status="ok" if chk.ok else "fail",
                detail=chk.detail,
                hint=chk.hint,
            )
            for chk in collect_doctor_checks(root, python_bin=python_bin)
        )

    platform_path = root / "platform.yaml"
    if scope == "toolchain":
        return DoctorReport(
            scope=scope,
            environment=environment,
            env_vars=env_vars,
            git=git_info,
            checks=checks,
            workspace={"initialized": platform_path.is_file(), "root": str(root)},
        )

    if not platform_path.is_file():
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="platform.yaml",
                status="fail" if (product_id is not None or scope == "product") else "warn",
                detail=f"not found at {platform_path}",
                hint="Run `dpf init` in this directory or pass `--path <monorepo-root>`.",
            )
        )
        return DoctorReport(
            scope=scope,
            environment=environment,
            env_vars=env_vars,
            git=git_info,
            checks=checks,
            workspace={"initialized": False, "root": str(root)},
        )

    try:
        platform = load_platform_config(root)
    except (ValueError, yaml.YAMLError) as exc:
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="platform.yaml",
                status="fail",
                detail=str(exc),
                hint="Fix syntax/schema errors in platform.yaml.",
            )
        )
        return DoctorReport(
            scope=scope,
            environment=environment,
            env_vars=env_vars,
            git=git_info,
            checks=checks,
            workspace={"initialized": True, "valid": False, "error": str(exc)},
        )

    if scope in ("all", "workspace"):
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="platform.yaml",
                status="ok",
                detail=f"{platform.metadata.name} (prodEngine={platform.defaults.prod_engine})",
            )
        )

    check_name = "manifests"
    hint = "Fix invalid data-product.yaml manifest(s)."
    try:
        products = discover_products(root)
        check_name = "policies"
        hint = "Repair .dpf-baseline.json or regenerate it with dpf check --update-baseline."
        violations = validate_workspace(platform, products, root=root)
    except (ValueError, yaml.YAMLError) as exc:
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name=check_name,
                status="fail",
                detail=str(exc),
                hint=hint,
            )
        )
        return DoctorReport(
            scope=scope,
            environment=environment,
            env_vars=env_vars,
            git=git_info,
            checks=checks,
            workspace={
                "initialized": True,
                "valid": False,
                "name": platform.metadata.name,
                "error": str(exc),
            },
        )

    if scope in ("all", "workspace"):
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="manifests",
                status="ok",
                detail=f"{len(products)} data product(s) discovered",
            )
        )

    wir, specs = resolve_workspace(platform, products, root=root)
    drift_issues = check_managed_drift(root, specs)
    orphans = find_orphaned_managed_files(root, specs, unmanaged_paths=wir.unmanaged_files)
    plugins = list_registered_providers()

    if scope in ("all", "workspace"):
        errors = blocking_violations(violations)
        warnings = warning_violations(violations)
        if errors:
            policy_status: CheckStatus = "fail"
            policy_detail = (
                f"{len(errors)} error(s)"
                + (f", {len(warnings)} warning(s)" if warnings else "")
                + ": "
                + "; ".join(f"[{v.scope}] {v.message}" for v in errors[:3])
            )
        elif warnings:
            policy_status = "warn"
            policy_detail = (
                f"0 error(s), {len(warnings)} warning(s): "
                + "; ".join(f"[{v.scope}] {v.message}" for v in warnings[:3])
            )
        else:
            policy_status = "ok"
            policy_detail = "0 violation(s)"
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="policies",
                status=policy_status,
                detail=policy_detail,
                hint="" if not violations else "Run `dpf check` for full policy details.",
            )
        )
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="managed drift",
                status="ok" if not drift_issues else "fail",
                detail=(
                    "clean"
                    if not drift_issues
                    else f"{len(drift_issues)} drifted file(s): "
                    + ", ".join(d.relative_path.as_posix() for d in drift_issues[:3])
                ),
                hint="" if not drift_issues else "Run `dpf sync` or `dpf check --diff`.",
            )
        )
        checks.append(
            DiagnosticCheck(
                category="workspace",
                name="orphaned files",
                status="ok" if not orphans else "warn",
                detail=(
                    "none"
                    if not orphans
                    else f"{len(orphans)} orphaned file(s): "
                    + ", ".join(o.relative_path.as_posix() for o in orphans[:3])
                ),
                hint="" if not orphans else "Run `dpf sync --prune` to clean up.",
            )
        )

    workspace_summary = {
        "initialized": True,
        "valid": True,
        "name": platform.metadata.name,
        "prod_engine": platform.defaults.prod_engine,
        "product_count": len(products),
        "plugin_count": len(plugins),
        "policy_violations": [v.to_dict() for v in violations],
        "drift_issues": [
            {"path": d.relative_path.as_posix(), "reason": d.reason} for d in drift_issues
        ],
        "orphaned_files": [
            {"path": o.relative_path.as_posix(), "reason": o.reason} for o in orphans
        ],
    }

    product_info: dict[str, Any] | None = None
    if product_id is not None and scope in ("all", "product"):
        target = next((p for p in products if p.manifest.qualified_id == product_id), None)
        if target is None:
            products_root = resolve_products_root(root, platform.defaults.products_dir)
            checks.append(
                DiagnosticCheck(
                    category="product",
                    name=f"product:{product_id}",
                    status="fail",
                    detail=f"not found under {products_root}",
                    hint="Run `dpf status` to list available products.",
                )
            )
            return DoctorReport(
                scope=scope,
                environment=environment,
                env_vars=env_vars,
                git=git_info,
                checks=checks,
                workspace=workspace_summary,
                product=None,
            )

        product_info = _build_product_info(
            root, platform, target, wir, violations, drift_issues
        )
        dp = target.manifest
        local_state = product_info["local_state"]

        checks.append(
            DiagnosticCheck(
                category="product",
                name="product manifest",
                status="ok",
                detail=f"{dp.qualified_id} ({'managed' if dp.managed else 'ejected'})",
            )
        )
        checks.append(
            DiagnosticCheck(
                category="product",
                name="local duckdb",
                status="ok" if local_state["duckdb_exists"] else "warn",
                detail=(
                    f"{local_state['duckdb_path']} ({local_state['duckdb_size_bytes']} bytes)"
                    if local_state["duckdb_exists"]
                    else f"not built ({local_state['duckdb_path']})"
                ),
                hint=(
                    ""
                    if local_state["duckdb_exists"]
                    else f"Run `dpf dev {product_id}` to build local DuckDB state."
                ),
            )
        )
        if dp.capabilities.ingestion is not None:
            table_count = len(local_state["raw_schema_tables"])
            checks.append(
                DiagnosticCheck(
                    category="product",
                    name="raw schema",
                    status="ok" if local_state["raw_schema_captured"] else "warn",
                    detail=(
                        f"captured ({table_count} table(s))"
                        if local_state["raw_schema_captured"]
                        else "not captured (schemas/raw.yaml missing)"
                    ),
                    hint=(
                        ""
                        if local_state["raw_schema_captured"]
                        else (
                            f"Run `dpf dev {product_id}` or "
                            f"`dpf dev {product_id} --capture-schema-only`."
                        )
                    ),
                )
            )

        project_dir = product_project_dir(root, target)
        venv_py = project_dir / ".venv" / "bin" / "python"
        target_py = python_bin or (str(venv_py) if venv_py.is_file() else "")
        sync_cmd = (
            f"uv sync --project {target.path.as_posix()}" if project_dir != root else "uv sync"
        )
        if dp.capabilities.transformation is not None and target_py:
            provider = dp.capabilities.transformation.provider
            bin_name = _TRANSFORM_BINARIES.get(provider)
            if bin_name is not None:
                bin_path = Path(target_py).parent / bin_name
                checks.append(
                    DiagnosticCheck(
                        category="product",
                        name="transform binary",
                        status="ok" if bin_path.is_file() else "fail",
                        detail=(
                            str(bin_path)
                            if bin_path.is_file()
                            else f"{bin_name} missing in .venv"
                        ),
                        hint=(
                            ""
                            if bin_path.is_file()
                            else f"Run `{sync_cmd}` in the monorepo root."
                        ),
                    )
                )

        if dp.capabilities.ingestion is not None or dp.capabilities.export is not None:
            checks.append(
                DiagnosticCheck(
                    category="product",
                    name="dlt secrets",
                    status="ok" if local_state["secrets_file_present"] else "warn",
                    detail=(
                        "present (contents not inspected)"
                        if local_state["secrets_file_present"]
                        else "not present (optional for local dev)"
                    ),
                    hint=(
                        ""
                        if local_state["secrets_file_present"]
                        else "Copy .dlt/secrets.toml.example to .dlt/secrets.toml "
                        "for prod credentials."
                    ),
                )
            )

    return DoctorReport(
        scope=scope,
        environment=environment,
        env_vars=env_vars,
        git=git_info,
        checks=checks,
        workspace=workspace_summary,
        product=product_info,
    )
