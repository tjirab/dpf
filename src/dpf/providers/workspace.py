"""Horizontal Pass 2 workspace providers (uv workspace, gitignore, GitHub Actions)."""

from __future__ import annotations

from pathlib import Path

from dpf.ir import FileOwnership, FileSpec, ProductIR, WorkspaceIR
from dpf.models import PlatformConfig
from dpf.templates import render_template


class CoreWorkspaceProvider:
    """Synthesizes root tooling pyproject.toml, isolated product pyproject.toml, and .gitignore."""

    name = "core_workspace"

    def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
        platform = workspace_ir.platform

        files: list[FileSpec] = []
        root_prod_deps: list[str] = []

        for product in workspace_ir.products:
            if not product.manifest.managed:
                continue

            custom_set = set(product.custom_dependencies)
            provider_deps = [d for d in product.dependencies if d not in custom_set]
            extra_custom = [
                d
                for d in product.manifest.dependencies
                if d not in provider_deps and d not in custom_set
            ]
            custom_deps = [*product.custom_dependencies, *extra_custom]
            prod_deps = list(dict.fromkeys(product.prod_dependencies))
            for dep in prod_deps:
                if dep not in root_prod_deps:
                    root_prod_deps.append(dep)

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

        if platform.policies.manage_root_pyproject:
            files.append(
                FileSpec(
                    relative_path=Path("pyproject.toml"),
                    content=render_template(
                        "workspace/root_pyproject.toml.j2",
                        workspace_name=platform.metadata.name,
                        python_version=platform.defaults.python,
                        dpf_dependency=platform.defaults.dpf_dependency,
                        prod_deps=root_prod_deps,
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


def _populate_warehouse_workflow_env(
    env: dict[str, str],
    *,
    prod_engine: str,
    prod_auth: str,
    has_ingestion: bool,
    has_export: bool,
    transformation_provider: str | None,
) -> None:
    """Populate GitHub Actions env mappings for the configured warehouse and auth mode."""
    if prod_engine == "snowflake":
        env.update(
            {
                "DPF_SNOWFLAKE_ACCOUNT": "${{ vars.DPF_SNOWFLAKE_ACCOUNT }}",
                "DPF_SNOWFLAKE_USER": "${{ secrets.DPF_SNOWFLAKE_USER }}",
                "DPF_SNOWFLAKE_WAREHOUSE": "${{ vars.DPF_SNOWFLAKE_WAREHOUSE }}",
                "DPF_SNOWFLAKE_DATABASE": "${{ vars.DPF_SNOWFLAKE_DATABASE }}",
                "DPF_SNOWFLAKE_ROLE": "${{ vars.DPF_SNOWFLAKE_ROLE }}",
            }
        )
        if prod_auth == "key_pair":
            env["DPF_SNOWFLAKE_PRIVATE_KEY_PATH"] = "${{ vars.DPF_SNOWFLAKE_PRIVATE_KEY_PATH }}"
            env["DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"] = (
                "${{ secrets.DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE }}"
            )
        elif prod_auth == "oidc":
            env["DPF_SNOWFLAKE_AUTHENTICATOR"] = (
                "${{ vars.DPF_SNOWFLAKE_AUTHENTICATOR || 'oauth' }}"
            )
            env["DPF_SNOWFLAKE_TOKEN"] = "${{ secrets.DPF_SNOWFLAKE_TOKEN }}"
        else:
            env["DPF_SNOWFLAKE_PASSWORD"] = "${{ secrets.DPF_SNOWFLAKE_PASSWORD }}"

        if has_ingestion:
            env.update(
                {
                    "DESTINATION__SNOWFLAKE__CREDENTIALS__HOST": (
                        "${{ vars.DPF_SNOWFLAKE_ACCOUNT }}"
                    ),
                    "DESTINATION__SNOWFLAKE__CREDENTIALS__USERNAME": (
                        "${{ secrets.DPF_SNOWFLAKE_USER }}"
                    ),
                    "DESTINATION__SNOWFLAKE__CREDENTIALS__WAREHOUSE": (
                        "${{ vars.DPF_SNOWFLAKE_WAREHOUSE }}"
                    ),
                    "DESTINATION__SNOWFLAKE__CREDENTIALS__DATABASE": (
                        "${{ vars.DPF_SNOWFLAKE_DATABASE }}"
                    ),
                    "DESTINATION__SNOWFLAKE__CREDENTIALS__ROLE": "${{ vars.DPF_SNOWFLAKE_ROLE }}",
                }
            )
            if prod_auth == "key_pair":
                env["DESTINATION__SNOWFLAKE__CREDENTIALS__PRIVATE_KEY"] = (
                    "${{ secrets.DPF_SNOWFLAKE_PRIVATE_KEY }}"
                )
                env["DESTINATION__SNOWFLAKE__CREDENTIALS__PRIVATE_KEY_PASSPHRASE"] = (
                    "${{ secrets.DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE }}"
                )
            elif prod_auth == "oidc":
                env["DESTINATION__SNOWFLAKE__CREDENTIALS__AUTHENTICATOR"] = (
                    "${{ vars.DPF_SNOWFLAKE_AUTHENTICATOR || 'oauth' }}"
                )
                env["DESTINATION__SNOWFLAKE__CREDENTIALS__TOKEN"] = (
                    "${{ secrets.DPF_SNOWFLAKE_TOKEN }}"
                )
            else:
                env["DESTINATION__SNOWFLAKE__CREDENTIALS__PASSWORD"] = (
                    "${{ secrets.DPF_SNOWFLAKE_PASSWORD }}"
                )
    elif prod_engine == "bigquery":
        if prod_auth == "key_pair":
            env["DPF_BQ_METHOD"] = "${{ vars.DPF_BQ_METHOD || 'service-account' }}"
            env["DPF_BQ_KEYFILE"] = "${{ vars.DPF_BQ_KEYFILE }}"
        else:
            env["DPF_BQ_METHOD"] = "${{ vars.DPF_BQ_METHOD || 'oauth' }}"
        env["DPF_BQ_PROJECT"] = "${{ vars.DPF_BQ_PROJECT }}"
        env["DPF_BQ_LOCATION"] = "${{ vars.DPF_BQ_LOCATION || 'US' }}"
        if has_ingestion or has_export:
            env.update(
                {
                    "DESTINATION__BIGQUERY__CREDENTIALS__PROJECT_ID": "${{ vars.DPF_BQ_PROJECT }}",
                    "DESTINATION__BIGQUERY__CREDENTIALS__CLIENT_EMAIL": (
                        "${{ secrets.DPF_BQ_CLIENT_EMAIL }}"
                    ),
                    "DESTINATION__BIGQUERY__CREDENTIALS__PRIVATE_KEY": (
                        "${{ secrets.DPF_BQ_PRIVATE_KEY }}"
                    ),
                    "DESTINATION__BIGQUERY__LOCATION": "${{ vars.DPF_BQ_LOCATION || 'US' }}",
                }
            )
    elif prod_engine == "postgres":
        env.update(
            {
                "DPF_PG_HOST": "${{ vars.DPF_PG_HOST }}",
                "DPF_PG_PORT": "${{ vars.DPF_PG_PORT || '5432' }}",
                "DPF_PG_USER": "${{ secrets.DPF_PG_USER }}",
                "DPF_PG_PASSWORD": "${{ secrets.DPF_PG_PASSWORD }}",
                "DPF_PG_DATABASE": "${{ vars.DPF_PG_DATABASE }}",
            }
        )
        if prod_auth == "oidc":
            env["DPF_PG_SSLMODE"] = "${{ vars.DPF_PG_SSLMODE || 'require' }}"
        if has_ingestion:
            env.update(
                {
                    "DESTINATION__POSTGRES__CREDENTIALS__HOST": "${{ vars.DPF_PG_HOST }}",
                    "DESTINATION__POSTGRES__CREDENTIALS__PORT": (
                        "${{ vars.DPF_PG_PORT || '5432' }}"
                    ),
                    "DESTINATION__POSTGRES__CREDENTIALS__USERNAME": "${{ secrets.DPF_PG_USER }}",
                    "DESTINATION__POSTGRES__CREDENTIALS__PASSWORD": (
                        "${{ secrets.DPF_PG_PASSWORD }}"
                    ),
                    "DESTINATION__POSTGRES__CREDENTIALS__DATABASE": "${{ vars.DPF_PG_DATABASE }}",
                }
            )
    elif prod_engine == "motherduck":
        env["DPF_MOTHERDUCK_DATABASE"] = (
            "${{ vars.DPF_MOTHERDUCK_DATABASE || 'md:analytics' }}"
        )
        env["DPF_MOTHERDUCK_TOKEN"] = "${{ secrets.DPF_MOTHERDUCK_TOKEN }}"
        if transformation_provider == "dbt":
            env["MOTHERDUCK_TOKEN"] = "${{ secrets.DPF_MOTHERDUCK_TOKEN }}"
        if has_ingestion:
            env["DESTINATION__MOTHERDUCK__CREDENTIALS__DATABASE"] = (
                "${{ vars.DPF_MOTHERDUCK_DATABASE || 'md:analytics' }}"
            )
            env["DESTINATION__MOTHERDUCK__CREDENTIALS__TOKEN"] = (
                "${{ secrets.DPF_MOTHERDUCK_TOKEN }}"
            )
    elif prod_engine == "databricks":
        env.update(
            {
                "DPF_DATABRICKS_HOST": "${{ vars.DPF_DATABRICKS_HOST }}",
                "DPF_DATABRICKS_HTTP_PATH": "${{ vars.DPF_DATABRICKS_HTTP_PATH }}",
                "DPF_DATABRICKS_CATALOG": "${{ vars.DPF_DATABRICKS_CATALOG || 'main' }}",
            }
        )
        if prod_auth == "password":
            env["DPF_DATABRICKS_TOKEN"] = "${{ secrets.DPF_DATABRICKS_TOKEN }}"
        else:
            if transformation_provider != "dbt" or has_export:
                env["DPF_DATABRICKS_AUTH_TYPE"] = (
                    "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'databricks-oauth' }}"
                )
            env["DPF_DATABRICKS_CLIENT_ID"] = "${{ secrets.DPF_DATABRICKS_CLIENT_ID }}"
            env["DPF_DATABRICKS_CLIENT_SECRET"] = "${{ secrets.DPF_DATABRICKS_CLIENT_SECRET }}"
            if prod_auth != "oidc":
                env["DPF_DATABRICKS_TOKEN"] = "${{ secrets.DPF_DATABRICKS_TOKEN }}"
        if has_ingestion:
            env.update(
                {
                    "DESTINATION__DATABRICKS__CREDENTIALS__SERVER_HOSTNAME": (
                        "${{ vars.DPF_DATABRICKS_HOST }}"
                    ),
                    "DESTINATION__DATABRICKS__CREDENTIALS__HTTP_PATH": (
                        "${{ vars.DPF_DATABRICKS_HTTP_PATH }}"
                    ),
                    "DESTINATION__DATABRICKS__CREDENTIALS__CATALOG": (
                        "${{ vars.DPF_DATABRICKS_CATALOG || 'main' }}"
                    ),
                }
            )
            if prod_auth == "password":
                env["DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN"] = (
                    "${{ secrets.DPF_DATABRICKS_TOKEN }}"
                )
            else:
                env["DESTINATION__DATABRICKS__CREDENTIALS__CLIENT_ID"] = (
                    "${{ secrets.DPF_DATABRICKS_CLIENT_ID }}"
                )
                env["DESTINATION__DATABRICKS__CREDENTIALS__CLIENT_SECRET"] = (
                    "${{ secrets.DPF_DATABRICKS_CLIENT_SECRET }}"
                )
                if prod_auth != "oidc":
                    env["DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN"] = (
                        "${{ secrets.DPF_DATABRICKS_TOKEN }}"
                    )


def _populate_secret_provider_env(env: dict[str, str], secret_provider: str) -> None:
    """Populate GitHub Actions env mappings for non-env secret provider backends."""
    if secret_provider == "env":
        return
    env["DPF_SECRET_PROVIDER"] = secret_provider
    if secret_provider == "aws_secrets_manager":
        env["DPF_AWS_SECRET_ID"] = "${{ vars.DPF_AWS_SECRET_ID }}"
        env["DPF_AWS_REGION"] = "${{ vars.DPF_AWS_REGION }}"
    elif secret_provider == "gcp_secret_manager":
        env["DPF_GCP_SECRET_NAME"] = "${{ vars.DPF_GCP_SECRET_NAME }}"
    elif secret_provider == "vault":
        env["VAULT_ADDR"] = "${{ vars.VAULT_ADDR }}"
        env["DPF_VAULT_SECRET_PATH"] = "${{ vars.DPF_VAULT_SECRET_PATH }}"
        env["VAULT_TOKEN"] = "${{ secrets.VAULT_TOKEN }}"


def _build_product_workflow_env(platform: PlatformConfig, product: ProductIR) -> dict[str, str]:
    """Build GitHub Actions `env` mappings for a product workflow running in prod."""
    prod_engine = platform.defaults.prod_engine
    prod_auth = platform.defaults.prod_auth
    secret_provider = platform.defaults.secret_provider
    caps = product.manifest.capabilities
    has_ingestion = caps.ingestion is not None
    has_transformation = caps.transformation is not None
    transformation_provider = caps.transformation.provider if caps.transformation else None
    export_targets = caps.export.targets if caps.export else []
    export_dests = {target.destination for target in export_targets}

    env: dict[str, str] = {
        "DPF_ENV": "prod",
        "DPF_PROD_ENGINE": prod_engine,
    }

    if has_ingestion or has_transformation or bool(export_targets):
        warehouse_env: dict[str, str] = {}
        _populate_warehouse_workflow_env(
            warehouse_env,
            prod_engine=prod_engine,
            prod_auth=prod_auth,
            has_ingestion=has_ingestion,
            has_export=bool(export_targets),
            transformation_provider=transformation_provider,
        )
        if secret_provider != "env":
            warehouse_env = {k: v for k, v in warehouse_env.items() if "secrets." not in v}
        env.update(warehouse_env)
        _populate_secret_provider_env(env, secret_provider)

    if has_transformation and transformation_provider != "dbt":
        env["DPF_SQLMESH_STATE_URL"] = "${{ secrets.DPF_SQLMESH_STATE_URL }}"

    if export_dests & {"filesystem", "s3", "gcs"}:
        env["DESTINATION__FILESYSTEM__BUCKET_URL"] = "${{ vars.DPF_EXPORT_BUCKET_URL }}"
    if "s3" in export_dests:
        env["DESTINATION__FILESYSTEM__CREDENTIALS__AWS_ACCESS_KEY_ID"] = (
            "${{ secrets.AWS_ACCESS_KEY_ID }}"
        )
        env["DESTINATION__FILESYSTEM__CREDENTIALS__AWS_SECRET_ACCESS_KEY"] = (
            "${{ secrets.AWS_SECRET_ACCESS_KEY }}"
        )
    if "gcs" in export_dests:
        env["DESTINATION__FILESYSTEM__CREDENTIALS__PROJECT_ID"] = "${{ vars.DPF_GCS_PROJECT_ID }}"
        env["DESTINATION__FILESYSTEM__CREDENTIALS__CLIENT_EMAIL"] = (
            "${{ secrets.DPF_GCS_CLIENT_EMAIL }}"
        )
        env["DESTINATION__FILESYSTEM__CREDENTIALS__PRIVATE_KEY"] = (
            "${{ secrets.DPF_GCS_PRIVATE_KEY }}"
        )
    if "postgres" in export_dests and "DESTINATION__POSTGRES__CREDENTIALS__HOST" not in env:
        env.update(
            {
                "DESTINATION__POSTGRES__CREDENTIALS__HOST": "${{ vars.DPF_PG_HOST }}",
                "DESTINATION__POSTGRES__CREDENTIALS__PORT": "${{ vars.DPF_PG_PORT || '5432' }}",
                "DESTINATION__POSTGRES__CREDENTIALS__USERNAME": "${{ secrets.DPF_PG_USER }}",
                "DESTINATION__POSTGRES__CREDENTIALS__PASSWORD": "${{ secrets.DPF_PG_PASSWORD }}",
                "DESTINATION__POSTGRES__CREDENTIALS__DATABASE": "${{ vars.DPF_PG_DATABASE }}",
            }
        )
    for target in export_targets:
        if target.destination in ("webhook", "custom"):
            endpoint_env = target.endpoint_env or "DPF_EXPORT_WEBHOOK_URL"
            env[endpoint_env] = f"${{{{ secrets.{endpoint_env} }}}}"

    return env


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

        prod_environment = workspace_ir.platform.defaults.prod_environment
        prod_engine = workspace_ir.platform.defaults.prod_engine
        prod_auth = workspace_ir.platform.defaults.prod_auth
        for product in workspace_ir.products:
            dp = product.manifest
            if not dp.managed:
                continue
            caps = dp.capabilities
            schedule = caps.ingestion.schedule if caps.ingestion else None
            workflow_name = f"product-{dp.metadata.domain}-{dp.metadata.name}.yml"
            transformation_provider = (
                caps.transformation.provider if caps.transformation else None
            )
            dbt_step_env: dict[str, str] = {}
            if (
                transformation_provider == "dbt"
                and prod_engine == "databricks"
                and prod_auth != "password"
            ):
                dbt_step_env["DPF_DATABRICKS_AUTH_TYPE"] = (
                    "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'oauth' }}"
                )
            files.append(
                FileSpec(
                    relative_path=Path(".github/workflows") / workflow_name,
                    content=render_template(
                        "workspace/product_workflow.yml.j2",
                        qualified_id=dp.qualified_id,
                        product_path=product.product_path.as_posix(),
                        schedule=schedule,
                        prod_environment=prod_environment,
                        has_prod_deps=bool(product.prod_dependencies),
                        workflow_env=_build_product_workflow_env(workspace_ir.platform, product),
                        dbt_step_env=dbt_step_env,
                        has_ingestion=caps.ingestion is not None,
                        has_transformation=caps.transformation is not None,
                        transformation_provider=transformation_provider,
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
