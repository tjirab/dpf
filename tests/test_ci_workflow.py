from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf import __version__
from dpf.cli import main
from dpf.models import PlatformDefaults


@pytest.mark.parametrize(
    ("raw_version", "expected"),
    [
        (f">={__version__}", f"dpf>={__version__}"),
        ("==0.1.0", "dpf==0.1.0"),
        ("0.1.0", "dpf==0.1.0"),
        ("dpf>=0.2.0,<0.3.0", "dpf>=0.2.0,<0.3.0"),
        ("dpf @ git+https://github.com/tjirab/dpf.git", "dpf @ git+https://github.com/tjirab/dpf.git"),
        ("git+https://github.com/tjirab/dpf.git", "dpf @ git+https://github.com/tjirab/dpf.git"),
        ("file:///tmp/dpf", "dpf @ file:///tmp/dpf"),
        (None, None),
        ("   ", None),
    ],
)
def test_platform_defaults_dpf_dependency_normalization(
    raw_version: str | None, expected: str | None
) -> None:
    defaults = PlatformDefaults(dpf_version=raw_version)
    assert defaults.dpf_dependency == expected


def test_platform_defaults_dpf_dependency_local_path_and_validation(tmp_path: Path) -> None:
    local_dir = tmp_path / "dpf-src"
    defaults = PlatformDefaults(dpf_version=str(local_dir))
    assert defaults.dpf_dependency == f"dpf @ {local_dir.resolve().as_uri()}"

    with pytest.raises(ValueError, match="single-line dependency specifier"):
        PlatformDefaults(dpf_version='dpf>=0.1.0"\n')


def test_synthesized_pyproject_and_ci_workflow_respect_dpf_version_config(tmp_path: Path) -> None:
    runner = CliRunner()
    default_repo = tmp_path / "default-monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(default_repo)]).exit_code == 0

    # Default omits dpf from [dependency-groups].dev (so uv sync does not require PyPI dpf)
    # and adds uv tool install fallback in CI
    default_toml = tomllib.loads((default_repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any(dep.startswith("dpf") for dep in default_toml["dependency-groups"]["dev"])
    default_plat = yaml.safe_load((default_repo / "platform.yaml").read_text(encoding="utf-8"))
    assert default_plat["defaults"]["dpfVersion"] is None

    default_workflow = yaml.safe_load(
        (default_repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    )
    default_check_runs = [s.get("run", "") for s in default_workflow["jobs"]["check"]["steps"]]
    default_affected_runs = [
        s.get("run", "") for s in default_workflow["jobs"]["test-affected"]["steps"]
    ]
    assert any("uv tool install dpf" in cmd for cmd in default_check_runs)
    assert any("uv tool install dpf" in cmd for cmd in default_affected_runs)
    assert runner.invoke(main, ["check", "--path", str(default_repo)]).exit_code == 0

    # Passing --dpf-version includes dpf in [dependency-groups].dev and omits uv tool install
    repo = tmp_path / "monorepo"
    assert (
        runner.invoke(
            main, ["init", "acme", "--dpf-version", f">={__version__}", "--path", str(repo)]
        ).exit_code
        == 0
    )

    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    dev_deps = pyproject["dependency-groups"]["dev"]
    assert f"dpf>={__version__}" in dev_deps

    workflow_text = (repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    assert "check" in workflow["jobs"]
    assert "test-affected" in workflow["jobs"]
    assert "uv tool install" not in workflow_text

    # Pinning dpfVersion in platform.yaml updates pyproject.toml via dpf sync
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["dpfVersion"] = "0.1.0"
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    pinned_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert "dpf==0.1.0" in pinned_toml["dependency-groups"]["dev"]
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0

    # Disabling dpfVersion (null) omits dpf from dev group and adds uv tool install in CI
    plat["defaults"]["dpfVersion"] = None
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    no_dpf_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert not any(dep.startswith("dpf") for dep in no_dpf_toml["dependency-groups"]["dev"])

    fallback_workflow_text = (repo / ".github" / "workflows" / "dpf-check.yml").read_text(
        encoding="utf-8"
    )
    fallback_workflow = yaml.safe_load(fallback_workflow_text)
    check_runs = [s.get("run", "") for s in fallback_workflow["jobs"]["check"]["steps"]]
    affected_runs = [
        s.get("run", "") for s in fallback_workflow["jobs"]["test-affected"]["steps"]
    ]
    assert any("uv tool install dpf" in cmd for cmd in check_runs)
    assert any("uv tool install dpf" in cmd for cmd in affected_runs)
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0


def test_ci_workflow_dpf_check_and_affected_in_fresh_synthesized_workspace(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "fresh-monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    # Point synthesized workspace's dev dependency at the local dpf repository for offline uv sync
    dpf_repo_uri = Path(__file__).resolve().parents[1].as_uri()
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["dpfVersion"] = dpf_repo_uri
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    pyproject = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert f"dpf @ {dpf_repo_uri}" in pyproject["dependency-groups"]["dev"]

    # Initialize git repository with origin/main baseline so `dpf affected` exercises real git diff
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "ci@acme.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: initial platform"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # Install workspace dependencies (including dpf) and run CI workflow commands via `uv run`
    clean_env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    sync_proc = subprocess.run(
        ["uv", "sync", "--offline", "--reinstall-package", "dpf"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    if sync_proc.returncode != 0:
        sync_proc = subprocess.run(
            ["uv", "sync", "--reinstall-package", "dpf"],
            cwd=repo,
            env=clean_env,
            capture_output=True,
            text=True,
        )
    assert sync_proc.returncode == 0, sync_proc.stderr

    check_proc = subprocess.run(
        ["uv", "run", "--frozen", "--offline", "dpf", "check"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert check_proc.returncode == 0, check_proc.stdout + check_proc.stderr
    assert "Check passed" in check_proc.stdout

    affected_empty = subprocess.run(
        ["uv", "run", "--frozen", "--offline", "dpf", "affected", "--json"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert affected_empty.returncode == 0, affected_empty.stderr
    assert json.loads(affected_empty.stdout) == {"ok": True, "products": []}

    # Add a data product inside the fresh workspace and verify check + affected on git diff
    add_proc = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "dpf",
            "product",
            "add",
            "billing/invoices",
            "--owner",
            "@acme/billing",
        ],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert add_proc.returncode == 0, add_proc.stdout + add_proc.stderr

    check_with_product = subprocess.run(
        ["uv", "run", "--no-sync", "dpf", "check"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert check_with_product.returncode == 0, check_with_product.stdout + check_with_product.stderr

    subprocess.run(
        ["git", "add", "products/billing/invoices"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "feat: add billing/invoices"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    affected_product = subprocess.run(
        ["uv", "run", "--no-sync", "dpf", "affected", "--json"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert affected_product.returncode == 0, affected_product.stderr
    assert json.loads(affected_product.stdout) == {"ok": True, "products": ["billing/invoices"]}


def test_workspace_provider_toggles_and_custom_products_dir(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "custom-monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["productsDir"] = "data_products"
    plat["policies"]["enforceManagedCheckInCI"] = False
    plat["policies"]["fitnessFunctions"] = {"enabled": True, "failUnder": 80}
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    # dpf product add uses configured productsDir
    assert (
        runner.invoke(
            main,
            ["product", "add", "billing/invoices", "--owner", "@acme/billing", "--path", str(repo)],
        ).exit_code
        == 0
    )
    assert (repo / "data_products" / "billing" / "invoices" / "data-product.yaml").is_file()

    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert root_toml["project"]["dependencies"] == []
    assert "workspace" not in root_toml.get("tool", {}).get("uv", {})
    assert (repo / "data_products" / "billing" / "invoices" / "pyproject.toml").is_file()

    wf_text = (repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    assert "uv run dpf check" not in wf_text
    assert "data_products/${{ matrix.product }}/transform" in wf_text

    # Disabling horizontal providers omits root pyproject.toml, .gitignore, and workflows
    plat["policies"]["manageRootPyproject"] = False
    plat["policies"]["manageGitignore"] = False
    plat["policies"]["generateCiWorkflow"] = False
    plat["policies"]["generateProductWorkflows"] = False
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--prune", "--path", str(repo)]).exit_code == 0
    assert not (repo / "pyproject.toml").exists()
    assert not (repo / ".gitignore").exists()
    assert not (repo / ".github" / "workflows" / "dpf-check.yml").exists()
    assert not (repo / ".github" / "workflows" / "product-billing-invoices.yml").exists()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0


def _render_product_workflow_doc(
    *,
    prod_engine: str = "snowflake",
    prod_environment: str = "prod",
    prod_auth: str = "auto",
    secret_provider: str = "env",
    schedule: str | None = "0 * * * *",
    has_ingestion: bool = True,
    has_transformation: bool = True,
    transformation_provider: str = "sqlmesh",
    export_targets: list[dict[str, str]] | None = None,
    has_bi: bool = False,
) -> tuple[str, dict[str, object]]:
    from dpf.engine import resolve_workspace
    from dpf.models import DataProduct, LoadedProduct, PlatformConfig

    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "defaults": {
                "prodEngine": prod_engine,
                "prodEnvironment": prod_environment,
                "prodAuth": prod_auth,
                "secretProvider": secret_provider,
            },
            "providers": {
                "transformation": {"allowed": ["sqlmesh", "dbt"], "default": "sqlmesh"}
            },
        }
    )
    caps: dict[str, object] = {}
    if has_ingestion:
        ing: dict[str, object] = {
            "provider": "dlt",
            "source": {"type": "custom", "name": "src", "resources": ["invoices"]},
        }
        if schedule is not None:
            ing["schedule"] = schedule
        caps["ingestion"] = ing
    if has_transformation:
        caps["transformation"] = {
            "provider": transformation_provider,
            "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}],
        }
    if export_targets:
        caps["export"] = {"provider": "dlt", "targets": export_targets}
    if has_bi:
        caps["bi"] = {"provider": "streamlit", "title": "Billing"}

    dp = DataProduct.model_validate(
        {
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "@acme/billing",
                "tags": ["billing"],
            },
            "consumes": ["core/customers.dim_customers"] if not has_transformation else [],
            "capabilities": caps,
        }
    )
    _, specs = resolve_workspace(
        platform,
        [LoadedProduct(manifest=dp, path=Path("products/billing/invoices"))],
    )
    by_path = {s.relative_path.as_posix(): s.content for s in specs}
    raw = by_path[".github/workflows/product-billing-invoices.yml"]
    return raw, yaml.safe_load(raw)


@pytest.mark.parametrize(
    ("schedule", "transformation_provider", "expect_run_step"),
    [
        ("0 * * * *", "sqlmesh", True),
        (None, "sqlmesh", False),
        ("0 * * * *", "dbt", False),
    ],
)
def test_product_workflow_schedule_vs_unscheduled_and_dbt(
    schedule: str | None,
    transformation_provider: str,
    expect_run_step: bool,
) -> None:
    raw, wf = _render_product_workflow_doc(
        prod_engine="snowflake",
        schedule=schedule,
        transformation_provider=transformation_provider,
    )
    assert "DPF_LOCAL_DUCKDB_PATH" not in raw
    assert "dpf " not in raw

    triggers = wf[True]  # PyYAML 1.1 parses top-level `on:` as boolean True
    if schedule:
        assert triggers["schedule"] == [{"cron": schedule}]
    else:
        assert "schedule" not in triggers

    job = wf["jobs"]["run-product"]
    assert job["environment"] == "prod"
    assert job["env"]["DPF_ENV"] == "prod"
    assert job["env"]["DPF_PROD_ENGINE"] == "snowflake"

    step_names = [s.get("name", "") for s in job["steps"]]
    step_runs = "\n".join(s.get("run", "") for s in job["steps"])
    assert "uv sync --frozen --project products/billing/invoices --extra prod" in step_runs
    assert (
        "uv run --no-sync --project products/billing/invoices "
        "python products/billing/invoices/ingest/pipeline.py" in step_runs
    )

    if transformation_provider == "dbt":
        assert "MOTHERDUCK_TOKEN" not in job["env"]
        assert "DPF_SQLMESH_STATE_URL" not in job["env"]
        assert "Transform with dbt (billing/invoices)" in step_names
        assert "sqlmesh" not in step_runs
        assert "inputs" not in (triggers.get("workflow_dispatch") or {})
    elif expect_run_step:
        assert job["env"]["DPF_SQLMESH_STATE_URL"] == "${{ secrets.DPF_SQLMESH_STATE_URL }}"
        assert triggers["workflow_dispatch"]["inputs"]["mode"]["default"] == "run"
        plan_step = next(
            s
            for s in job["steps"]
            if s.get("name") == "Deploy SQLMesh plan (billing/invoices)"
        )
        run_step = next(
            s
            for s in job["steps"]
            if s.get("name") == "Run SQLMesh schedule (billing/invoices)"
        )
        assert "github.event_name == 'push'" in plan_step["if"]
        assert "inputs.mode == 'plan'" in plan_step["if"]
        assert "sqlmesh -p products/billing/invoices/transform test" in plan_step["run"]
        assert (
            "sqlmesh -p products/billing/invoices/transform plan --no-prompts --auto-apply"
            in plan_step["run"]
        )
        assert "github.event_name == 'schedule'" in run_step["if"]
        assert "inputs.mode != 'plan'" in run_step["if"]
        assert "sqlmesh -p products/billing/invoices/transform run" in run_step["run"]
    else:
        assert job["env"]["DPF_SQLMESH_STATE_URL"] == "${{ secrets.DPF_SQLMESH_STATE_URL }}"
        assert triggers["workflow_dispatch"] is None
        plan_step = next(
            s
            for s in job["steps"]
            if s.get("name") == "Deploy SQLMesh plan (billing/invoices)"
        )
        assert "if" not in plan_step
        assert "sqlmesh -p products/billing/invoices/transform run" not in step_runs


@pytest.mark.parametrize(
    ("prod_engine", "prod_auth", "expected_keys", "absent_keys", "expect_extra_prod"),
    [
        (
            "snowflake",
            "auto",
            {
                "DPF_SNOWFLAKE_ACCOUNT": "${{ vars.DPF_SNOWFLAKE_ACCOUNT }}",
                "DPF_SNOWFLAKE_PASSWORD": "${{ secrets.DPF_SNOWFLAKE_PASSWORD }}",
                "DESTINATION__SNOWFLAKE__CREDENTIALS__HOST": "${{ vars.DPF_SNOWFLAKE_ACCOUNT }}",
                "DESTINATION__SNOWFLAKE__CREDENTIALS__PASSWORD": (
                    "${{ secrets.DPF_SNOWFLAKE_PASSWORD }}"
                ),
            },
            {"DPF_SNOWFLAKE_PRIVATE_KEY_PATH", "DPF_SNOWFLAKE_TOKEN"},
            True,
        ),
        (
            "snowflake",
            "key_pair",
            {
                "DPF_SNOWFLAKE_PRIVATE_KEY_PATH": "${{ vars.DPF_SNOWFLAKE_PRIVATE_KEY_PATH }}",
                "DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": (
                    "${{ secrets.DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE }}"
                ),
                "DESTINATION__SNOWFLAKE__CREDENTIALS__PRIVATE_KEY": (
                    "${{ secrets.DPF_SNOWFLAKE_PRIVATE_KEY }}"
                ),
            },
            {"DPF_SNOWFLAKE_PASSWORD", "DESTINATION__SNOWFLAKE__CREDENTIALS__PASSWORD"},
            True,
        ),
        (
            "snowflake",
            "oidc",
            {
                "DPF_SNOWFLAKE_AUTHENTICATOR": (
                    "${{ vars.DPF_SNOWFLAKE_AUTHENTICATOR || 'oauth' }}"
                ),
                "DPF_SNOWFLAKE_TOKEN": "${{ secrets.DPF_SNOWFLAKE_TOKEN }}",
                "DESTINATION__SNOWFLAKE__CREDENTIALS__AUTHENTICATOR": (
                    "${{ vars.DPF_SNOWFLAKE_AUTHENTICATOR || 'oauth' }}"
                ),
                "DESTINATION__SNOWFLAKE__CREDENTIALS__TOKEN": "${{ secrets.DPF_SNOWFLAKE_TOKEN }}",
            },
            {"DPF_SNOWFLAKE_PASSWORD", "DPF_SNOWFLAKE_PRIVATE_KEY_PATH"},
            True,
        ),
        (
            "bigquery",
            "auto",
            {
                "DPF_BQ_METHOD": "${{ vars.DPF_BQ_METHOD || 'oauth' }}",
                "DPF_BQ_PROJECT": "${{ vars.DPF_BQ_PROJECT }}",
                "DPF_BQ_LOCATION": "${{ vars.DPF_BQ_LOCATION || 'US' }}",
                "DESTINATION__BIGQUERY__CREDENTIALS__CLIENT_EMAIL": (
                    "${{ secrets.DPF_BQ_CLIENT_EMAIL }}"
                ),
            },
            {"DPF_BQ_KEYFILE"},
            True,
        ),
        (
            "bigquery",
            "key_pair",
            {
                "DPF_BQ_METHOD": "${{ vars.DPF_BQ_METHOD || 'service-account' }}",
                "DPF_BQ_KEYFILE": "${{ vars.DPF_BQ_KEYFILE }}",
                "DESTINATION__BIGQUERY__CREDENTIALS__PRIVATE_KEY": (
                    "${{ secrets.DPF_BQ_PRIVATE_KEY }}"
                ),
            },
            set(),
            True,
        ),
        (
            "postgres",
            "oidc",
            {
                "DPF_PG_HOST": "${{ vars.DPF_PG_HOST }}",
                "DPF_PG_PORT": "${{ vars.DPF_PG_PORT || '5432' }}",
                "DPF_PG_SSLMODE": "${{ vars.DPF_PG_SSLMODE || 'require' }}",
                "DESTINATION__POSTGRES__CREDENTIALS__HOST": "${{ vars.DPF_PG_HOST }}",
            },
            set(),
            True,
        ),
        (
            "motherduck",
            "auto",
            {
                "DPF_MOTHERDUCK_DATABASE": "${{ vars.DPF_MOTHERDUCK_DATABASE || 'md:analytics' }}",
                "DPF_MOTHERDUCK_TOKEN": "${{ secrets.DPF_MOTHERDUCK_TOKEN }}",
                "DESTINATION__MOTHERDUCK__CREDENTIALS__TOKEN": (
                    "${{ secrets.DPF_MOTHERDUCK_TOKEN }}"
                ),
            },
            {"MOTHERDUCK_TOKEN"},
            False,
        ),
        (
            "databricks",
            "password",
            {
                "DPF_DATABRICKS_HOST": "${{ vars.DPF_DATABRICKS_HOST }}",
                "DPF_DATABRICKS_HTTP_PATH": "${{ vars.DPF_DATABRICKS_HTTP_PATH }}",
                "DPF_DATABRICKS_CATALOG": "${{ vars.DPF_DATABRICKS_CATALOG || 'main' }}",
                "DPF_DATABRICKS_TOKEN": "${{ secrets.DPF_DATABRICKS_TOKEN }}",
                "DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN": (
                    "${{ secrets.DPF_DATABRICKS_TOKEN }}"
                ),
            },
            {"DPF_DATABRICKS_CLIENT_ID", "DESTINATION__DATABRICKS__CREDENTIALS__CLIENT_ID"},
            True,
        ),
        (
            "databricks",
            "auto",
            {
                "DPF_DATABRICKS_AUTH_TYPE": (
                    "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'databricks-oauth' }}"
                ),
                "DPF_DATABRICKS_CLIENT_ID": "${{ secrets.DPF_DATABRICKS_CLIENT_ID }}",
                "DPF_DATABRICKS_CLIENT_SECRET": "${{ secrets.DPF_DATABRICKS_CLIENT_SECRET }}",
                "DPF_DATABRICKS_TOKEN": "${{ secrets.DPF_DATABRICKS_TOKEN }}",
                "DESTINATION__DATABRICKS__CREDENTIALS__CLIENT_ID": (
                    "${{ secrets.DPF_DATABRICKS_CLIENT_ID }}"
                ),
                "DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN": (
                    "${{ secrets.DPF_DATABRICKS_TOKEN }}"
                ),
            },
            set(),
            True,
        ),
        (
            "databricks",
            "oidc",
            {
                "DPF_DATABRICKS_AUTH_TYPE": (
                    "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'databricks-oauth' }}"
                ),
                "DPF_DATABRICKS_CLIENT_ID": "${{ secrets.DPF_DATABRICKS_CLIENT_ID }}",
                "DESTINATION__DATABRICKS__CREDENTIALS__CLIENT_SECRET": (
                    "${{ secrets.DPF_DATABRICKS_CLIENT_SECRET }}"
                ),
            },
            {"DPF_DATABRICKS_TOKEN", "DESTINATION__DATABRICKS__CREDENTIALS__ACCESS_TOKEN"},
            True,
        ),
    ],
)
def test_product_workflow_engines_and_auth_modes(
    prod_engine: str,
    prod_auth: str,
    expected_keys: dict[str, str],
    absent_keys: set[str],
    expect_extra_prod: bool,
) -> None:
    raw, wf = _render_product_workflow_doc(prod_engine=prod_engine, prod_auth=prod_auth)
    env = wf["jobs"]["run-product"]["env"]
    for key, val in expected_keys.items():
        assert env[key] == val
    for key in absent_keys:
        assert key not in env
    assert ("--extra prod" in raw) is expect_extra_prod


def test_product_workflow_motherduck_dbt_and_secret_providers() -> None:
    _, md_dbt_wf = _render_product_workflow_doc(
        prod_engine="motherduck",
        transformation_provider="dbt",
    )
    md_env = md_dbt_wf["jobs"]["run-product"]["env"]
    assert md_env["MOTHERDUCK_TOKEN"] == "${{ secrets.DPF_MOTHERDUCK_TOKEN }}"
    assert "DPF_SQLMESH_STATE_URL" not in md_env

    for secret_provider, expected in (
        (
            "aws_secrets_manager",
            {
                "DPF_SECRET_PROVIDER": "aws_secrets_manager",
                "DPF_AWS_SECRET_ID": "${{ vars.DPF_AWS_SECRET_ID }}",
                "DPF_AWS_REGION": "${{ vars.DPF_AWS_REGION }}",
            },
        ),
        (
            "gcp_secret_manager",
            {
                "DPF_SECRET_PROVIDER": "gcp_secret_manager",
                "DPF_GCP_SECRET_NAME": "${{ vars.DPF_GCP_SECRET_NAME }}",
            },
        ),
        (
            "vault",
            {
                "DPF_SECRET_PROVIDER": "vault",
                "VAULT_ADDR": "${{ vars.VAULT_ADDR }}",
                "DPF_VAULT_SECRET_PATH": "${{ vars.DPF_VAULT_SECRET_PATH }}",
                "VAULT_TOKEN": "${{ secrets.VAULT_TOKEN }}",
            },
        ),
    ):
        raw, wf = _render_product_workflow_doc(
            prod_engine="motherduck",
            secret_provider=secret_provider,
        )
        env = wf["jobs"]["run-product"]["env"]
        for key, val in expected.items():
            assert env[key] == val
        assert (
            env["DPF_MOTHERDUCK_DATABASE"]
            == "${{ vars.DPF_MOTHERDUCK_DATABASE || 'md:analytics' }}"
        )
        assert "DPF_MOTHERDUCK_TOKEN" not in env
        assert "DESTINATION__MOTHERDUCK__CREDENTIALS__TOKEN" not in env
        assert "--extra prod" in raw

    _, sf_aws_wf = _render_product_workflow_doc(
        prod_engine="snowflake",
        secret_provider="aws_secrets_manager",
    )
    sf_aws_env = sf_aws_wf["jobs"]["run-product"]["env"]
    assert sf_aws_env["DPF_SNOWFLAKE_ACCOUNT"] == "${{ vars.DPF_SNOWFLAKE_ACCOUNT }}"
    assert sf_aws_env["DPF_SECRET_PROVIDER"] == "aws_secrets_manager"
    assert "DPF_SNOWFLAKE_USER" not in sf_aws_env
    assert "DPF_SNOWFLAKE_PASSWORD" not in sf_aws_env


def test_product_workflow_export_destinations_and_bi_only() -> None:
    _, exp_wf = _render_product_workflow_doc(
        prod_engine="snowflake",
        has_ingestion=False,
        export_targets=[
            {"name": "lake_s3", "fromMart": "mart_invoices", "destination": "s3"},
            {"name": "lake_gcs", "fromMart": "mart_invoices", "destination": "gcs"},
            {"name": "pg_out", "fromMart": "mart_invoices", "destination": "postgres"},
            {"name": "hook_default", "fromMart": "mart_invoices", "destination": "webhook"},
            {
                "name": "hook_custom",
                "fromMart": "mart_invoices",
                "destination": "custom",
                "endpointEnv": "LEDGER_HOOK_URL",
            },
        ],
    )
    exp_env = exp_wf["jobs"]["run-product"]["env"]
    assert exp_env["DESTINATION__FILESYSTEM__BUCKET_URL"] == "${{ vars.DPF_EXPORT_BUCKET_URL }}"
    assert (
        exp_env["DESTINATION__FILESYSTEM__CREDENTIALS__AWS_ACCESS_KEY_ID"]
        == "${{ secrets.AWS_ACCESS_KEY_ID }}"
    )
    assert (
        exp_env["DESTINATION__FILESYSTEM__CREDENTIALS__AWS_SECRET_ACCESS_KEY"]
        == "${{ secrets.AWS_SECRET_ACCESS_KEY }}"
    )
    assert (
        exp_env["DESTINATION__FILESYSTEM__CREDENTIALS__PROJECT_ID"]
        == "${{ vars.DPF_GCS_PROJECT_ID }}"
    )
    assert (
        exp_env["DESTINATION__FILESYSTEM__CREDENTIALS__CLIENT_EMAIL"]
        == "${{ secrets.DPF_GCS_CLIENT_EMAIL }}"
    )
    assert (
        exp_env["DESTINATION__FILESYSTEM__CREDENTIALS__PRIVATE_KEY"]
        == "${{ secrets.DPF_GCS_PRIVATE_KEY }}"
    )
    assert exp_env["DESTINATION__POSTGRES__CREDENTIALS__HOST"] == "${{ vars.DPF_PG_HOST }}"
    assert (
        exp_env["DESTINATION__POSTGRES__CREDENTIALS__PORT"] == "${{ vars.DPF_PG_PORT || '5432' }}"
    )
    assert exp_env["DPF_EXPORT_WEBHOOK_URL"] == "${{ secrets.DPF_EXPORT_WEBHOOK_URL }}"
    assert exp_env["LEDGER_HOOK_URL"] == "${{ secrets.LEDGER_HOOK_URL }}"
    export_step = next(
        s
        for s in exp_wf["jobs"]["run-product"]["steps"]
        if s.get("name") == "Export (billing/invoices)"
    )
    assert (
        export_step["run"]
        == "uv run --no-sync --project products/billing/invoices "
        "python products/billing/invoices/export/pipeline.py"
    )

    # BI-only product: minimal env, no warehouse secrets, no --extra prod
    bi_raw, bi_wf = _render_product_workflow_doc(
        prod_engine="snowflake",
        has_ingestion=False,
        has_transformation=False,
        export_targets=None,
        has_bi=True,
    )
    assert bi_wf["jobs"]["run-product"]["env"] == {
        "DPF_ENV": "prod",
        "DPF_PROD_ENGINE": "snowflake",
    }
    assert "--extra prod" not in bi_raw


def test_custom_prod_environment_status_and_dpf_check_no_drift(dpf_repo) -> None:
    dpf_repo.edit_yaml(
        "platform.yaml",
        lambda p: p["defaults"].__setitem__("prodEnvironment", "production"),
    )
    dpf_repo.add("billing/invoices", "--owner", "@acme/billing")

    wf = yaml.safe_load(
        (dpf_repo.repo / ".github" / "workflows" / "product-billing-invoices.yml").read_text(
            encoding="utf-8"
        )
    )
    assert wf["jobs"]["run-product"]["environment"] == "production"

    # dpf-check.yml stays local (runs `dpf dev`, no `environment: prod`)
    dpf_check_wf = yaml.safe_load(
        (dpf_repo.repo / ".github" / "workflows" / "dpf-check.yml").read_text(encoding="utf-8")
    )
    assert "environment" not in dpf_check_wf["jobs"]["test-affected"]

    dpf_repo.run("check")

    status_json = dpf_repo.run_json("status", "--platform")
    assert status_json["defaults"]["prod_environment"] == "production"

    status_table = dpf_repo.run("status", "--platform")
    assert "Production environment" in status_table.output
    assert "production" in status_table.output


@pytest.mark.parametrize(
    "env_name",
    [
        "prod:us",
        "prod#1",
        "{name: prod}",
        "true",
    ],
)
def test_product_workflow_quotes_environment_safely(env_name: str) -> None:
    _, wf = _render_product_workflow_doc(prod_environment=env_name)
    rendered_env = wf["jobs"]["run-product"]["environment"]
    assert isinstance(rendered_env, str)
    assert rendered_env == env_name


def test_product_workflow_databricks_dbt_auth_type_scoping() -> None:
    # dbt-only Databricks workflow scopes DPF_DATABRICKS_AUTH_TYPE='oauth' on the dbt step
    _, dbt_only_wf = _render_product_workflow_doc(
        prod_engine="databricks",
        prod_auth="auto",
        transformation_provider="dbt",
    )
    dbt_only_job = dbt_only_wf["jobs"]["run-product"]
    assert "DPF_DATABRICKS_AUTH_TYPE" not in dbt_only_job["env"]
    dbt_step = next(
        s
        for s in dbt_only_job["steps"]
        if s.get("name") == "Transform with dbt (billing/invoices)"
    )
    assert dbt_step["env"] == {
        "DPF_DATABRICKS_AUTH_TYPE": "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'oauth' }}"
    }

    # Mixed dbt + export keeps job-level 'databricks-oauth' for export, while dbt overrides 'oauth'
    _, dbt_export_wf = _render_product_workflow_doc(
        prod_engine="databricks",
        prod_auth="oidc",
        transformation_provider="dbt",
        export_targets=[{"name": "out", "fromMart": "mart_invoices", "destination": "s3"}],
    )
    dbt_export_job = dbt_export_wf["jobs"]["run-product"]
    assert (
        dbt_export_job["env"]["DPF_DATABRICKS_AUTH_TYPE"]
        == "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'databricks-oauth' }}"
    )
    dbt_export_step = next(
        s
        for s in dbt_export_job["steps"]
        if s.get("name") == "Transform with dbt (billing/invoices)"
    )
    assert dbt_export_step["env"] == {
        "DPF_DATABRICKS_AUTH_TYPE": "${{ vars.DPF_DATABRICKS_AUTH_TYPE || 'oauth' }}"
    }

    # Password auth omits DPF_DATABRICKS_AUTH_TYPE from both job and dbt step
    _, dbt_pw_wf = _render_product_workflow_doc(
        prod_engine="databricks",
        prod_auth="password",
        transformation_provider="dbt",
    )
    dbt_pw_job = dbt_pw_wf["jobs"]["run-product"]
    assert "DPF_DATABRICKS_AUTH_TYPE" not in dbt_pw_job["env"]
    dbt_pw_step = next(
        s
        for s in dbt_pw_job["steps"]
        if s.get("name") == "Transform with dbt (billing/invoices)"
    )
    assert "env" not in dbt_pw_step


@pytest.mark.parametrize("products_dir", ["products", "data_products", "."])
@pytest.mark.parametrize("tff_enabled", [False, True])
def test_dpf_check_workflow_full_checkout_and_safe_env_binding(
    products_dir: str,
    tff_enabled: bool,
) -> None:
    from dpf.engine import resolve_workspace
    from dpf.models import PlatformConfig

    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "defaults": {"productsDir": products_dir},
            "policies": {"fitnessFunctions": {"enabled": tff_enabled}},
        }
    )
    _, specs = resolve_workspace(platform, [])
    by_path = {s.relative_path.as_posix(): s.content for s in specs}
    workflow = yaml.safe_load(by_path[".github/workflows/dpf-check.yml"])

    for job_name in ("check", "test-affected"):
        steps = workflow["jobs"][job_name]["steps"]
        checkout_step = next(s for s in steps if s.get("uses") == "actions/checkout@v4")
        assert checkout_step.get("with") == {"fetch-depth": 0}
        for step in steps:
            assert "${{" not in step.get("run", "")

    affected_steps = workflow["jobs"]["test-affected"]["steps"]
    dev_step = next(
        s for s in affected_steps if s.get("name", "").startswith("Run local dev verification")
    )
    assert dev_step["env"] == {"PRODUCT": "${{ matrix.product }}"}
    assert dev_step["run"] == 'uv run dpf dev "$PRODUCT"'

    expected_prefix = "" if products_dir == "." else f"{products_dir}/"
    tff_check_steps = [s for s in affected_steps if s.get("id") == "tff-check"]
    tff_action_steps = [s for s in affected_steps if s.get("uses") == "tjirab/tff@v1"]
    if tff_enabled:
        assert len(tff_check_steps) == 1
        assert tff_check_steps[0]["env"] == {"PRODUCT": "${{ matrix.product }}"}
        assert (
            f'"{expected_prefix}$PRODUCT/transform/fitness_functions.yaml"'
            in tff_check_steps[0]["run"]
        )
        assert len(tff_action_steps) == 1
        assert (
            tff_action_steps[0]["with"]["project"]
            == f"{expected_prefix}${{{{ matrix.product }}}}/transform"
        )
    else:
        assert tff_check_steps == []
        assert tff_action_steps == []
