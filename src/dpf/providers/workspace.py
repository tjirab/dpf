"""Horizontal Pass 2 workspace providers (uv workspace, gitignore, GitHub Actions)."""

from __future__ import annotations

from pathlib import Path

from dpf.ir import FileOwnership, FileSpec, WorkspaceIR
from dpf.templates import render_template


class CoreWorkspaceProvider:
    """Synthesizes shared uv workspace pyproject.toml, member pyproject.toml, and .gitignore."""

    name = "core_workspace"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        platform = workspace_ir.platform
        prod_engine = platform.defaults.prod_engine
        prod_extra = prod_engine if prod_engine != "motherduck" else None

        files: list[FileSpec] = []
        shared_deps: list[str] = ["duckdb>=1.3.2,<2.0"]
        member_packages: list[str] = []

        for product in workspace_ir.products:
            member_packages.append(product.package_name)
            custom_set = set(product.custom_dependencies)
            provider_deps = [d for d in product.dependencies if d not in custom_set]
            extra_custom = [
                d
                for d in product.manifest.dependencies
                if d not in provider_deps and d not in custom_set
            ]
            custom_deps = [*product.custom_dependencies, *extra_custom]
            for dep in [*provider_deps, *custom_deps]:
                if dep not in shared_deps:
                    shared_deps.append(dep)

            if not product.manifest.managed:
                continue

            prod_deps: list[str] = []
            if prod_extra is not None:
                caps = product.manifest.capabilities
                if caps.ingestion is not None or caps.export is not None:
                    prod_deps.append(f"dlt[{prod_extra}]>=1.4.0")
                if caps.transformation is not None:
                    if caps.transformation.provider == "dbt":
                        prod_deps.append(f"dbt-{prod_extra}>=1.8.0")
                    elif caps.transformation.provider == "sqlmesh":
                        prod_deps.append(f"sqlmesh[{prod_extra}]>=0.140.0")

            files.append(
                FileSpec(
                    relative_path=product.product_path / "pyproject.toml",
                    content=render_template(
                        "workspace/product_pyproject.toml.j2",
                        package_name=product.package_name,
                        qualified_id=product.manifest.qualified_id,
                        python_version=platform.defaults.python,
                        dependencies=provider_deps,
                        custom_dependencies=custom_deps,
                        prod_deps=prod_deps,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )

        products_dir = platform.defaults.products_dir
        products_workspace_glob = "*/*" if products_dir == "." else f"{products_dir}/*/*"
        if platform.policies.manage_root_pyproject:
            files.append(
                FileSpec(
                    relative_path=Path("pyproject.toml"),
                    content=render_template(
                        "workspace/root_pyproject.toml.j2",
                        workspace_name=platform.metadata.name,
                        python_version=platform.defaults.python,
                        shared_dependencies=shared_deps,
                        member_packages=member_packages,
                        dpf_dependency=platform.defaults.dpf_dependency,
                        products_workspace_glob=products_workspace_glob,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )
        if platform.policies.manage_gitignore:
            files.append(
                FileSpec(
                    relative_path=Path(".gitignore"),
                    content=render_template("workspace/gitignore.j2"),
                    ownership=FileOwnership.MANAGED,
                )
            )
        return files


class GitHubActionsWorkspaceProvider:
    """Synthesizes root dpf-check workflow and per-product cron/CI workflows."""

    name = "github_actions"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        policies = workspace_ir.platform.policies
        dpf_in_dev = workspace_ir.platform.defaults.dpf_dependency is not None
        tff_policy = policies.fitness_functions
        products_dir = workspace_ir.platform.defaults.products_dir
        products_prefix = "" if products_dir == "." else f"{products_dir}/"

        files: list[FileSpec] = []
        if policies.generate_ci_workflow:
            files.append(
                FileSpec(
                    relative_path=Path(".github/workflows/dpf-check.yml"),
                    content=render_template(
                        "workspace/dpf_check_workflow.yml.j2",
                        dpf_in_dev=dpf_in_dev,
                        enforce_managed_check_in_ci=policies.enforce_managed_check_in_ci,
                        tff_enabled=tff_policy.enabled,
                        tff_fail_under=tff_policy.fail_under,
                        products_prefix=products_prefix,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )

        if not policies.generate_product_workflows:
            return files

        for product in workspace_ir.products:
            dp = product.manifest
            if not dp.managed:
                continue
            caps = dp.capabilities
            schedule = caps.ingestion.schedule if caps.ingestion else None
            workflow_name = f"product-{dp.metadata.domain}-{dp.metadata.name}.yml"
            files.append(
                FileSpec(
                    relative_path=Path(".github/workflows") / workflow_name,
                    content=render_template(
                        "workspace/product_workflow.yml.j2",
                        qualified_id=dp.qualified_id,
                        product_path=product.product_path.as_posix(),
                        schedule=schedule,
                        has_ingestion=caps.ingestion is not None,
                        has_transformation=caps.transformation is not None,
                        transformation_provider=(
                            caps.transformation.provider if caps.transformation else None
                        ),
                        has_export=caps.export is not None,
                    ),
                    ownership=FileOwnership.MANAGED,
                )
            )

        return files


class CodeownersWorkspaceProvider:
    """Horizontal governance provider generating .github/CODEOWNERS from product owners."""

    name = "codeowners"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        if not workspace_ir.platform.policies.generate_codeowners:
            return []

        lines: list[str] = []
        for product in workspace_ir.products:
            owner = product.manifest.metadata.owner.strip()
            if not owner:
                continue
            rel = product.product_path.as_posix()
            pattern = "*" if rel == "." else f"/{rel}/"
            lines.append(f"{pattern} {owner}")
        if not lines:
            return []

        return [
            FileSpec(
                relative_path=Path(".github/CODEOWNERS"),
                content="\n".join(lines),
                ownership=FileOwnership.MANAGED,
            )
        ]
