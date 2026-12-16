from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from conftest import DpfCli

from dpf.adopt import (
    build_adopted_manifest,
    detect_existing_project,
    infer_domain_and_name,
    slugify_identifier,
)
from dpf.cli import main
from dpf.ux import EXIT_RUNTIME_ERROR, EXIT_VALIDATION_ERROR


def _write_dbt_project(
    project_dir: Path,
    *,
    name: str = "jaffle_shop",
    with_profiles: bool = True,
    with_marts_dir: bool = True,
) -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "dbt_project.yml").write_text(
        yaml.safe_dump({"name": name, "model-paths": ["models"]}, sort_keys=False),
        encoding="utf-8",
    )
    if with_profiles:
        (project_dir / "profiles.yml").write_text(
            yaml.safe_dump(
                {
                    name: {
                        "target": "prod",
                        "outputs": {"prod": {"type": "postgres"}},
                    }
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
    models_dir = project_dir / "models"
    (models_dir / "staging").mkdir(parents=True, exist_ok=True)
    (models_dir / "staging" / "stg_orders.sql").write_text("SELECT 1 AS id\n", encoding="utf-8")
    if with_marts_dir:
        marts_dir = models_dir / "marts"
        marts_dir.mkdir(parents=True, exist_ok=True)
        (marts_dir / "orders.sql").write_text("SELECT 1 AS order_id\n", encoding="utf-8")
        (marts_dir / "customers.sql").write_text("SELECT 1 AS customer_id\n", encoding="utf-8")
        (marts_dir / "schema.yml").write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "models": [
                        {
                            "name": "orders",
                            "columns": [
                                {"name": "order_id", "data_tests": ["unique", "not_null"]},
                                {"name": "customer_id", "tests": [{"not_null": {"where": "1=1"}}]},
                            ],
                        }
                    ],
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )


def _write_sqlmesh_project(project_dir: Path, *, dialect: str = "duckdb") -> None:
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "config.yaml").write_text(
        yaml.safe_dump({"model_defaults": {"dialect": dialect}}, sort_keys=False),
        encoding="utf-8",
    )
    marts_dir = project_dir / "models" / "marts"
    marts_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "models" / "staging").mkdir(parents=True, exist_ok=True)
    (project_dir / "models" / "staging" / "stg_payments.sql").write_text(
        "MODEL (name analytics.stg_payments); SELECT 1 AS id;\n", encoding="utf-8"
    )
    (marts_dir / "mart_revenue.sql").write_text(
        "MODEL (\n"
        "  name finance.mart_revenue,\n"
        "  audits (\n"
        "    unique_values(columns := (revenue_id)),\n"
        "    not_null(columns := (revenue_id, amount))\n"
        "  )\n"
        ");\nSELECT 1 AS revenue_id, 100 AS amount;\n",
        encoding="utf-8",
    )
    (marts_dir / "mart_cohort.sql").write_text(
        "MODEL (\n"
        "  name finance.mart_cohort,\n"
        "  audits (unique_combination_of_columns(columns := (cohort_month, segment)))\n"
        ");\nSELECT '2026-01' AS cohort_month, 'b2b' AS segment;\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Jaffle-Shop", "jaffle_shop"),
        ("123_analytics", "p_123_analytics"),
        ("---", "product"),
        ("  sales.orders  ", "sales_orders"),
    ],
)
def test_slugify_identifier(raw: str, expected: str) -> None:
    assert slugify_identifier(raw) == expected


def test_detect_dbt_variants_and_edge_cases(tmp_path: Path) -> None:
    # Nested under transform/ without profiles.yml and with non-staging root SQL + junk YAML
    nested = tmp_path / "nested"
    transform_dir = nested / "transform"
    _write_dbt_project(transform_dir, name="My-Shop", with_profiles=False, with_marts_dir=False)
    (transform_dir / "models" / "dim_users.sql").write_text("SELECT 1 AS id\n", encoding="utf-8")
    (transform_dir / "models" / "junk.yml").write_text("- not-a-mapping\n", encoding="utf-8")
    (transform_dir / "models" / "weird.yaml").write_text(
        yaml.safe_dump(
            {
                "models": [
                    "bad-entry",
                    {
                        "name": "dim_users",
                        "columns": [
                            "bad-col",
                            {"name": "id", "tests": ["unique", 123]},
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    detected = detect_existing_project(nested)
    assert detected.provider == "dbt"
    assert detected.dialect == "duckdb"
    assert detected.project_name == "My-Shop"
    assert [(m.name, m.unique_key, m.not_null) for m in detected.marts] == [
        ("dim_users", ["id"], [])
    ]

    # Schema-only dbt project (no .sql files, contracts only) + malformed profiles.yml
    schema_only = tmp_path / "schema_only"
    _write_dbt_project(schema_only, with_profiles=False, with_marts_dir=False)
    (schema_only / "models" / "staging" / "stg_orders.sql").unlink()
    (schema_only / "models" / "schema.yml").write_text(
        yaml.safe_dump(
            {
                "models": [
                    {
                        "name": "fct_sales",
                        "columns": [{"name": "sale_id", "data_tests": ["unique", "not_null"]}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (schema_only / "profiles.yml").write_text(
        yaml.safe_dump(
            {
                "bad": "not-dict",
                "empty": {"outputs": {}},
                "no_type": {"outputs": {"dev": {}}},
            }
        ),
        encoding="utf-8",
    )
    detected_schema = detect_existing_project(schema_only)
    assert detected_schema.dialect == "duckdb"
    assert [m.name for m in detected_schema.marts] == ["fct_sales"]

    # Invalid dbt_project.yml non-mapping
    bad_dbt = tmp_path / "bad_dbt"
    bad_dbt.mkdir()
    (bad_dbt / "dbt_project.yml").write_text("- list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Expected YAML mapping"):
        detect_existing_project(bad_dbt)

    # dbt project without models/ directory falls back cleanly
    no_models_dbt = tmp_path / "no_models_dbt"
    no_models_dbt.mkdir()
    (no_models_dbt / "dbt_project.yml").write_text(
        yaml.safe_dump({"name": "bare_dbt"}), encoding="utf-8"
    )
    detected_bare = detect_existing_project(no_models_dbt)
    assert detected_bare.marts == []

    # dbt model-paths traversal (parent escape, absolute path, symlink escape) is rejected
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    (outside_dir / "secret.sql").write_text("SELECT 1;\n", encoding="utf-8")

    for bad_path in ("../../outside_secret", str(outside_dir)):
        trav_dbt = tmp_path / "trav_dbt"
        trav_dbt.mkdir(exist_ok=True)
        (trav_dbt / "dbt_project.yml").write_text(
            yaml.safe_dump({"name": "trav", "model-paths": [bad_path]}), encoding="utf-8"
        )
        with pytest.raises(ValueError, match="escapes project root"):
            detect_existing_project(trav_dbt)

    sym_escape_dbt = tmp_path / "sym_escape_dbt"
    sym_escape_dbt.mkdir()
    (sym_escape_dbt / "dbt_project.yml").write_text(
        yaml.safe_dump({"name": "sym_escape", "model-paths": ["linked_models"]}), encoding="utf-8"
    )
    (sym_escape_dbt / "linked_models").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="escapes project root"):
        detect_existing_project(sym_escape_dbt)

    # Symlinks and ignored dirs inside models/ are skipped cleanly
    safe_dbt = tmp_path / "safe_dbt"
    _write_dbt_project(safe_dbt, with_profiles=False)
    models_marts = safe_dbt / "models" / "marts"
    (models_marts / "sym_model.sql").symlink_to(outside_dir / "secret.sql")
    (models_marts / "sym_dir").symlink_to(outside_dir)
    (models_marts / "other.txt").write_text("ignored\n", encoding="utf-8")
    ignored_pkg = safe_dbt / "models" / "dbt_packages" / "pkg"
    ignored_pkg.mkdir(parents=True)
    (ignored_pkg / "pkg_model.sql").write_text("SELECT 1;\n", encoding="utf-8")
    detected_safe = detect_existing_project(safe_dbt)
    assert [m.name for m in detected_safe.marts] == ["customers", "orders"]

    # Symlinked models/ directory itself is skipped without error
    sym_models_dbt = tmp_path / "sym_models_dbt"
    sym_models_dbt.mkdir()
    (sym_models_dbt / "internal_target").mkdir()
    (sym_models_dbt / "internal_target" / "x.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (sym_models_dbt / "models").symlink_to(sym_models_dbt / "internal_target")
    (sym_models_dbt / "dbt_project.yml").write_text(
        yaml.safe_dump({"name": "sym_models"}), encoding="utf-8"
    )
    assert detect_existing_project(sym_models_dbt).marts == []


def test_detect_sqlmesh_variants_and_missing_project(tmp_path: Path) -> None:
    # SQLMesh via config.py + models/ without MODEL() header and without config.yaml
    py_proj = tmp_path / "py_sqlmesh"
    (py_proj / "models").mkdir(parents=True)
    (py_proj / "config.py").write_text("config = {}\n", encoding="utf-8")
    (py_proj / "models" / "stg_raw.sql").write_text("SELECT 1;\n", encoding="utf-8")
    detected_py = detect_existing_project(py_proj)
    assert detected_py.provider == "sqlmesh"
    assert detected_py.dialect == "duckdb"
    assert [m.name for m in detected_py.marts] == ["stg_raw"]

    # SQLMesh via config.yml with dialect normalization (comma options)
    yml_proj = tmp_path / "yml_sqlmesh"
    (yml_proj / "models").mkdir(parents=True)
    (yml_proj / "config.yml").write_text(
        yaml.safe_dump(
            {"model_defaults": {"dialect": "Snowflake,normalization_strategy=lowercase"}}
        ),
        encoding="utf-8",
    )
    detected_yml = detect_existing_project(yml_proj)
    assert detected_yml.dialect == "snowflake"
    assert detected_yml.marts == []

    # Empty folder fails detection
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="No dbt .* or SQLMesh .* project found"):
        detect_existing_project(empty)


def test_infer_domain_and_name_and_build_adopted_manifest(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    assert infer_domain_and_name(
        root,
        root / "products" / "billing" / "invoices",
        products_dir=Path("products"),
        project_name=None,
    ) == ("billing", "invoices")
    assert infer_domain_and_name(
        root, root / "jaffle_shop", products_dir=Path("."), project_name="Jaffle-Shop"
    ) == ("core", "jaffle_shop")
    assert infer_domain_and_name(
        root, root, products_dir=Path("."), project_name="root_proj"
    ) == ("core", "root_proj")
    assert infer_domain_and_name(
        root, tmp_path / "external_proj", products_dir=Path("products"), project_name=None
    ) == ("core", "external_proj")

    # Duplicate mart names are deduplicated and empty marts fall back to mart_<name>
    proj = root / "dup_proj"
    _write_sqlmesh_project(proj)
    (proj / "models" / "marts" / "z_dup_revenue.sql").write_text(
        "MODEL (name finance.mart_revenue); SELECT 1 AS id;\n", encoding="utf-8"
    )
    data, manifest, _, used_defaults = build_adopted_manifest(
        root, proj, products_dir=Path(".")
    )
    assert data["managed"] is False
    assert manifest.managed is False
    assert used_defaults is False
    mart_names = [m.name for m in manifest.capabilities.transformation.marts]  # type: ignore[union-attr]
    assert mart_names == ["mart_cohort", "mart_revenue"]

    empty_marts_proj = root / "empty_marts"
    (empty_marts_proj / "models").mkdir(parents=True)
    (empty_marts_proj / "config.yaml").write_text("gateways: {}\n", encoding="utf-8")
    _, fallback_manifest, _, fallback_used = build_adopted_manifest(
        root, empty_marts_proj, products_dir=Path(".")
    )
    assert fallback_used is True
    assert [m.name for m in fallback_manifest.capabilities.transformation.marts] == [  # type: ignore[union-attr]
        "mart_empty_marts"
    ]


def test_brownfield_opt_out_and_adopt_end_to_end(tmp_path: Path, cli_runner: CliRunner) -> None:
    repo = tmp_path / "brownfield"
    repo.mkdir()
    existing_pyproject = '[project]\nname = "legacy-monorepo"\nversion = "0.1.0"\n'
    existing_gitignore = "*.local\n"
    (repo / "pyproject.toml").write_text(existing_pyproject, encoding="utf-8")
    (repo / ".gitignore").write_text(existing_gitignore, encoding="utf-8")

    # Existing dbt project at repo root/dbt_warehouse and existing SQLMesh project at analytics/rev
    dbt_dir = repo / "dbt_warehouse"
    _write_dbt_project(dbt_dir, name="warehouse_dbt")
    sqlmesh_dir = repo / "analytics" / "rev"
    _write_sqlmesh_project(sqlmesh_dir, dialect="snowflake")

    (repo / "platform.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "dpf.dev/v1alpha1",
                "kind": "PlatformConfig",
                "metadata": {"name": "legacy-platform"},
                "defaults": {"productsDir": "."},
                "providers": {
                    "transformation": {"allowed": ["sqlmesh", "dbt"], "default": "sqlmesh"}
                },
                "policies": {
                    "manageRootPyproject": False,
                    "manageGitignore": False,
                    "generateCiWorkflow": False,
                    "generateProductWorkflows": False,
                    "generateCodeowners": False,
                    "enforceManagedCheckInCI": False,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    cli = DpfCli(runner=cli_runner, repo=repo)

    # Dry-run previews without writing
    dry_res = cli.run("product", "adopt", "dbt_warehouse", "--dry-run", "--owner", "@data/core")
    assert "(dry-run)" in dry_res.output
    assert "managed: false" in dry_res.output
    assert not (dbt_dir / "data-product.yaml").exists()

    # Adopt dbt project in-place
    adopt_dbt = cli.run_json("product", "adopt", "dbt_warehouse", "--owner", "@data/core")
    assert adopt_dbt["ok"] is True
    assert adopt_dbt["managed"] is False
    assert adopt_dbt["provider"] == "dbt"
    assert adopt_dbt["dialect"] == "postgres"
    assert adopt_dbt["marts"] == ["customers", "orders"]
    assert adopt_dbt["warnings"]  # customers lacked explicit tests -> default contract warning

    # Adopt SQLMesh project in-place consuming dbt orders mart (auto-detecting root without --path)
    adopt_sqlmesh = cli_runner.invoke(
        main,
        [
            "product",
            "adopt",
            str(sqlmesh_dir),
            "--owner",
            "@data/analytics",
            "--consume",
            "core/warehouse_dbt.orders",
            "-o",
            "txt",
        ],
    )
    assert adopt_sqlmesh.exit_code == 0, adopt_sqlmesh.output
    assert "ADOPT\tanalytics/rev\tsqlmesh\tsnowflake" in adopt_sqlmesh.output

    # dpf sync / check do NOT synthesize root pyproject, .gitignore, or workflows
    sync_payload = cli.run_json("sync")
    assert sync_payload["counts"]["create"] == 0
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == existing_pyproject
    assert (repo / ".gitignore").read_text(encoding="utf-8") == existing_gitignore
    assert not (repo / ".github").exists()

    check_payload = cli.run_json("check", "--strict")
    assert check_payload["ok"] is True
    assert check_payload["products"] == 2
    assert check_payload["managed_files"] == 0

    lineage_payload = cli.run_json("lineage")
    assert len(lineage_payload["products"]) == 2
    assert lineage_payload["edges"] == [
        {"from": "core/warehouse_dbt", "to": "analytics/rev", "mart": "orders"}
    ]

    explore_res = cli.run("explore")
    assert explore_res.exit_code == 0
    explorer_html = (repo / ".dpf" / "explorer.html").read_text(encoding="utf-8")
    assert "core/warehouse_dbt" in explorer_html
    assert "analytics/rev" in explorer_html

    affected_res = cli.run_json(
        "affected", "--changed-file", "dbt_warehouse/models/marts/orders.sql"
    )
    assert affected_res["products"] == ["analytics/rev", "core/warehouse_dbt"]

    status_res = cli.run_json("status")
    assert {r["product"]: r["managed"] for r in status_res["products"]} == {
        "core/warehouse_dbt": False,
        "analytics/rev": False,
    }
    info_res = cli.run_json("status", "core/warehouse_dbt")
    assert info_res["managed"] is False
    assert info_res["files"]["drift_count"] == 0
    assert [m["name"] for m in info_res["exposed_marts"]] == ["customers", "orders"]


def test_adopt_root_repo_and_cli_error_and_warning_paths(
    tmp_path: Path, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Root-level dbt repo (productsDir: ".")
    root_repo = tmp_path / "single_dbt_repo"
    _write_dbt_project(root_repo, name="core_analytics")
    (root_repo / "platform.yaml").write_text(
        yaml.safe_dump(
            {
                "metadata": {"name": "single-dbt"},
                "defaults": {"productsDir": "."},
                "providers": {"transformation": {"allowed": ["dbt"], "default": "dbt"}},
                "policies": {
                    "manageRootPyproject": False,
                    "manageGitignore": False,
                    "generateCiWorkflow": False,
                    "generateProductWorkflows": False,
                    "generateCodeowners": False,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    cli = DpfCli(runner=cli_runner, repo=root_repo)
    cli.run("product", "adopt", ".", "--owner", "@team/dbt")
    assert cli.run_json("check")["ok"] is True
    assert cli.run_json("affected", "--changed-file", "models/marts/orders.sql")["products"] == [
        "core/core_analytics"
    ]

    # Re-adopt without --force fails; with --force succeeds
    dup_err = cli.run("product", "adopt", ".", "--json", expect=EXIT_RUNTIME_ERROR)
    assert json.loads(dup_err.output)["ok"] is False
    force_res = cli.run_json(
        "product", "adopt", ".", "--force", "--domain", "finance", "--name", "core_fin"
    )
    assert force_res["product"] == "finance/core_fin"

    # Policy violation (e.g. disallowed transformation provider) exits with EXIT_VALIDATION_ERROR
    strict_repo = tmp_path / "strict_repo"
    strict_repo.mkdir()
    (strict_repo / "platform.yaml").write_text(
        yaml.safe_dump(
            {
                "metadata": {"name": "strict"},
                "providers": {"transformation": {"allowed": ["sqlmesh"], "default": "sqlmesh"}},
            }
        ),
        encoding="utf-8",
    )
    _write_dbt_project(strict_repo / "legacy_dbt", name="legacy_dbt")
    pol_res = cli_runner.invoke(
        main,
        ["product", "adopt", str(strict_repo / "legacy_dbt"), "--path", str(strict_repo), "--json"],
    )
    assert pol_res.exit_code == EXIT_VALIDATION_ERROR
    assert json.loads(pol_res.output)["policy_violations"]

    # Warning when project is outside configured productsDir ("products")
    (strict_repo / "platform.yaml").write_text(
        yaml.safe_dump(
            {
                "metadata": {"name": "strict"},
                "providers": {
                    "transformation": {"allowed": ["sqlmesh", "dbt"], "default": "sqlmesh"}
                },
            }
        ),
        encoding="utf-8",
    )
    warn_outside = cli_runner.invoke(
        main,
        [
            "product",
            "adopt",
            "legacy_dbt",
            "--path",
            str(strict_repo),
            "--owner",
            "@team/data",
            "--json",
        ],
    )
    assert warn_outside.exit_code == 0, warn_outside.output
    warn_list = json.loads(warn_outside.output)["warnings"]
    assert any("outside configured defaults.productsDir" in w for w in warn_list)

    # Adopting outside root_dir exercises relative_to ValueError fallbacks
    external_dbt = tmp_path / "external_dbt"
    _write_dbt_project(external_dbt, name="external_dbt")
    ext_res = cli_runner.invoke(
        main,
        [
            "product",
            "adopt",
            str(external_dbt),
            "--path",
            str(strict_repo),
            "--owner",
            "@team/data",
            "--json",
        ],
    )
    assert ext_res.exit_code == 0, ext_res.output
    assert json.loads(ext_res.output)["manifest_path"] == str(external_dbt / "data-product.yaml")

    # Standalone adopt without platform.yaml emits guidance warning in table mode
    standalone = tmp_path / "standalone_sqlmesh"
    _write_sqlmesh_project(standalone)
    monkeypatch.chdir(tmp_path)
    standalone_res = cli_runner.invoke(
        main, ["product", "adopt", str(standalone), "--owner", "@team/sqlmesh"]
    )
    assert standalone_res.exit_code == 0, standalone_res.output
    assert "No platform.yaml found" in standalone_res.output

    # Missing dir and non-project error paths
    missing_res = cli_runner.invoke(
        main, ["product", "adopt", str(tmp_path / "does_not_exist"), "-o", "txt"]
    )
    assert missing_res.exit_code == EXIT_RUNTIME_ERROR
    assert missing_res.output.startswith("ERROR\t")

    not_a_proj = tmp_path / "plain_dir"
    not_a_proj.mkdir()
    bad_res = cli_runner.invoke(main, ["product", "adopt", str(not_a_proj)])
    assert bad_res.exit_code == EXIT_RUNTIME_ERROR
    assert "No dbt" in bad_res.output

    # Invalid platform.yaml fails cleanly
    bad_plat_dir = tmp_path / "bad_plat_adopt"
    _write_dbt_project(bad_plat_dir / "proj", name="proj")
    (bad_plat_dir / "platform.yaml").write_text("not: [valid: yaml", encoding="utf-8")
    bad_plat_res = cli_runner.invoke(
        main,
        ["product", "adopt", str(bad_plat_dir / "proj"), "--path", str(bad_plat_dir), "--json"],
    )
    assert bad_plat_res.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(bad_plat_res.output)["ok"] is False
