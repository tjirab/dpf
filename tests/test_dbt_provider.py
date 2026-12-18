from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.engine import resolve_workspace
from dpf.ir import ExposedDataset, ExposedMart, ProductIR
from dpf.models import DataProduct, LoadedProduct, PlatformConfig, PlatformMetadata
from dpf.providers.dbt import DbtTransformationProvider
from dpf.runner import collect_doctor_checks, run_product_dev
from dpf.ux import EXIT_VALIDATION_ERROR, normalize_transform_engine


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def test_plugins_lists_dbt_and_normalize_helper() -> None:
    assert normalize_transform_engine("dbt-core") == "dbt"
    assert normalize_transform_engine(" SQLMesh ") == "sqlmesh"

    runner = CliRunner()
    res = runner.invoke(main, ["plugins", "--json"])
    assert res.exit_code == 0, res.output
    plugins = json.loads(res.output)["plugins"]
    assert any(
        p["group"] == "dpf.providers.transformation" and p["name"] == "dbt"
        for p in plugins
    )


def test_dbt_provider_edge_cases_and_all_prod_engines() -> None:
    provider = DbtTransformationProvider()
    platform = PlatformConfig(metadata=PlatformMetadata(name="acme"))

    # No transformation capability -> []
    no_transform = DataProduct.model_validate(
        {
            "metadata": {"name": "raw", "domain": "ops", "owner": "a@b.c", "tags": ["core"]},
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "s", "resources": ["events"]},
                }
            },
        }
    )
    assert provider.resolve(platform, ProductIR(no_transform, Path("products/ops/raw"))) == []

    # Different transformation provider -> []
    sqlmesh_dp = DataProduct.model_validate(
        {
            "metadata": {"name": "sm", "domain": "ops", "owner": "a@b.c", "tags": ["core"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_sm", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        }
    )
    assert provider.resolve(platform, ProductIR(sqlmesh_dp, Path("products/ops/sm"))) == []

    # Standalone dbt transform (no ingestion, no consumes) -> inline seed & no unit_tests.yml
    standalone_dbt = DataProduct.model_validate(
        {
            "metadata": {"name": "seed", "domain": "ops", "owner": "a@b.c", "tags": ["core"]},
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [
                        {
                            "name": "mart_seed",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                }
            },
        }
    )
    standalone_files = {
        f.relative_path.as_posix(): f.content
        for f in provider.resolve(platform, ProductIR(standalone_dbt, Path("products/ops/seed")))
    }
    assert "sources: []" in standalone_files["products/ops/seed/transform/models/sources.yml"]
    assert "_seed" in standalone_files["products/ops/seed/transform/models/marts/mart_seed.sql"]
    assert "products/ops/seed/transform/models/marts/unit_tests.yml" not in standalone_files

    # All 5 prod engines + composite uniqueKey + raw_schemas + consumed_marts
    for engine, expected_adapter in (
        ("snowflake", "type: snowflake"),
        ("bigquery", "type: bigquery"),
        ("postgres", "type: postgres"),
        ("motherduck", "md:analytics"),
        ("databricks", "type: databricks"),
    ):
        eng_platform = PlatformConfig.model_validate(
            {
                "metadata": {"name": "acme"},
                "defaults": {"prodEngine": engine},
                "providers": {"transformation": {"allowed": ["dbt"], "default": "dbt"}},
            }
        )
        dp = DataProduct.model_validate(
            {
                "metadata": {
                    "name": "rev",
                    "domain": "fin",
                    "owner": "fin@acme.com",
                    "tags": ["core"],
                },
                "capabilities": {
                    "transformation": {
                        "provider": "dbt",
                        "marts": [
                            {
                                "name": "mart_rev",
                                "contract": {
                                    "uniqueKey": ["month", "currency"],
                                    "notNull": ["month", "gross_revenue"],
                                },
                            }
                        ],
                    }
                },
            }
        )
        pir = ProductIR(
            manifest=dp,
            product_path=Path("products/fin/rev"),
            exposed_datasets=[
                ExposedDataset(
                    schema_name="raw_fin_rev",
                    table_names=["invoices"],
                    table_columns={"invoices": {"id": "TEXT", "amount": "BIGINT"}},
                )
            ],
        )
        by_path = {f.relative_path.as_posix(): f for f in provider.resolve(eng_platform, pir)}
        # Deduplicated dependencies
        assert pir.dependencies == [
            "dbt-core>=1.8.0",
            "dbt-duckdb>=1.8.0",
            "duckdb>=1.3.2,<2.0",
        ]
        assert expected_adapter in by_path["products/fin/rev/transform/profiles.yml"].content
        sources_yml = by_path["products/fin/rev/transform/models/sources.yml"].content
        assert "data_type: BIGINT" in sources_yml
        assert (
            "GROUP BY month, currency"
            in by_path["products/fin/rev/transform/tests/assert_mart_rev_unique_key.sql"].content
        )
        schema_doc = yaml.safe_load(
            by_path["products/fin/rev/transform/models/marts/schema.yml"].content
        )
        cols = {c["name"]: c for c in schema_doc["models"][0]["columns"]}
        assert cols["month"]["data_tests"] == ["not_null"]
        assert cols["gross_revenue"]["data_tests"] == ["not_null"]
        assert "tests" not in cols["currency"]

    # Consumed mart wiring without ingestion (with columns + without columns fallback)
    consumer_dp = DataProduct.model_validate(
        {
            "metadata": {"name": "kpi", "domain": "exec", "owner": "e@a.c", "tags": ["bi"]},
            "consumes": ["fin/rev.mart_rev"],
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [{"name": "mart_kpi", "contract": {"uniqueKey": ["month"]}}],
                }
            },
        }
    )
    consumer_pir = ProductIR(
        manifest=consumer_dp,
        product_path=Path("products/exec/kpi"),
        consumed_marts=[
            ExposedMart(
                schema_name="fin_rev",
                name="mart_rev",
                columns={"month": "TEXT", "gross_revenue": "BIGINT"},
            )
        ],
    )
    c_files = {
        f.relative_path.as_posix(): f.content for f in provider.resolve(platform, consumer_pir)
    }
    assert "{{ source('fin_rev', 'mart_rev') }}" in c_files[
        "products/exec/kpi/transform/models/marts/mart_kpi.sql"
    ]
    assert "input: source('fin_rev', 'mart_rev')" in c_files[
        "products/exec/kpi/transform/models/marts/unit_tests.yml"
    ]

    # Consumed mart with empty columns falls back to default sample row
    consumer_pir_empty_cols = ProductIR(
        manifest=consumer_dp,
        product_path=Path("products/exec/kpi"),
        consumed_marts=[ExposedMart(schema_name="fin_rev", name="mart_rev")],
    )
    c_empty_files = {
        f.relative_path.as_posix(): f.content
        for f in provider.resolve(platform, consumer_pir_empty_cols)
    }
    assert "id," in c_empty_files["products/exec/kpi/transform/models/marts/mart_kpi.sql"]


def test_init_onboarding_and_cli_flags_for_dbt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()

    # 1. Interactive onboarding choosing "both" and defaulting to "dbt"
    repo_both = tmp_path / "both_repo"
    init_prompts = iter(
        [
            "acme-both",
            "snowflake",
            "sqlmesh,dbt",
            "dbt",
            "generate_codeowners,require_owner,require_domain_tag,require_mart_contracts",
        ]
    )
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(init_prompts))

    res_init = runner.invoke(main, ["init", "--interactive", "--path", str(repo_both)])
    assert res_init.exit_code == 0, res_init.output
    assert "Transformation engines" in res_init.output
    assert "Platform initialized" in res_init.output
    plat_both = yaml.safe_load((repo_both / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_both["providers"]["transformation"] == {
        "allowed": ["sqlmesh", "dbt"],
        "default": "dbt",
    }

    # Interactive add on multi-engine platform prompts for engine choice
    add_prompts = iter(
        ["billing/invoices", "@acme/bill", "core", "custom", "s", "invoices", "", "dbt"]
    )
    add_confirms = iter([True, True, True, False, False, False])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(add_prompts))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: next(add_confirms))
    res_add = runner.invoke(main, ["product", "add", "--interactive", "--path", str(repo_both)])
    assert res_add.exit_code == 0, res_add.output
    dp_both = yaml.safe_load(
        (repo_both / "products" / "billing" / "invoices" / "data-product.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert dp_both["capabilities"]["transformation"]["provider"] == "dbt"

    # 2. Non-interactive init with --transform-engine dbt-core and --allow-transform-engine
    repo_flags = tmp_path / "flags_repo"
    res_flags = runner.invoke(
        main,
        [
            "init",
            "acme-dbt",
            "--path",
            str(repo_flags),
            "--prod-engine",
            "bigquery",
            "--transform-engine",
            "dbt-core",
            "--allow-transform-engine",
            "sqlmesh",
        ],
    )
    assert res_flags.exit_code == 0, res_flags.output
    plat_flags = yaml.safe_load((repo_flags / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_flags["providers"]["transformation"] == {
        "allowed": ["dbt", "sqlmesh"],
        "default": "dbt",
    }

    # 3. Non-interactive init with --transform-engine both
    repo_both_flag = tmp_path / "both_flag_repo"
    res_both_flag = runner.invoke(
        main,
        ["init", "acme-b", "--path", str(repo_both_flag), "--transform-engine", "both"],
    )
    assert res_both_flag.exit_code == 0, res_both_flag.output
    plat_bf = yaml.safe_load((repo_both_flag / "platform.yaml").read_text(encoding="utf-8"))
    assert plat_bf["providers"]["transformation"] == {
        "allowed": ["sqlmesh", "dbt"],
        "default": "sqlmesh",
    }


def test_dbt_end_to_end_synthesis_ci_dagster_doctor_and_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"

    assert (
        runner.invoke(
            main,
            [
                "init",
                "acme-dbt",
                "--path",
                str(repo),
                "--prod-engine",
                "snowflake",
                "--transform-engine",
                "dbt",
            ],
        ).exit_code
        == 0
    )

    # Enable Dagster to verify dbt command generation in dagster_definitions.py
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["generateDagster"] = True
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    res_add = runner.invoke(
        main,
        ["product", "add", "billing/invoices", "--owner", "@acme/billing", "--path", str(repo)],
    )
    assert res_add.exit_code == 0, res_add.output

    # Policy check rejects disallowed sqlmesh on dbt-only platform
    res_bad = runner.invoke(
        main,
        [
            "product",
            "add",
            "sales/orders",
            "--transform-engine",
            "sqlmesh",
            "--path",
            str(repo),
        ],
    )
    assert res_bad.exit_code == EXIT_VALIDATION_ERROR
    assert not (repo / "products" / "sales" / "orders" / "data-product.yaml").exists()

    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0

    prod_dir = repo / "products" / "billing" / "invoices"
    assert (prod_dir / "transform" / "dbt_project.yml").is_file()
    assert (prod_dir / "transform" / "profiles.yml").is_file()
    assert (prod_dir / "transform" / "models" / "sources.yml").is_file()
    assert (prod_dir / "transform" / "models" / "staging" / "stg_invoices.sql").is_file()
    assert (prod_dir / "transform" / "models" / "marts" / "mart_invoices.sql").is_file()
    assert (prod_dir / "transform" / "models" / "marts" / "schema.yml").is_file()
    assert (prod_dir / "transform" / "models" / "marts" / "unit_tests.yml").is_file()

    # pyproject.toml has dbt-core, dbt-duckdb, and snowflake [prod] extra
    prod_toml = tomllib.loads((prod_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert "dbt-core>=1.8.0" in prod_toml["project"]["dependencies"]
    assert "dbt-duckdb>=1.8.0" in prod_toml["project"]["dependencies"]
    assert "dbt-snowflake>=1.8.0" in prod_toml["project"]["optional-dependencies"]["prod"]

    # Product CI workflow and Dagster definitions invoke dbt build
    wf = (repo / ".github" / "workflows" / "product-billing-invoices.yml").read_text(
        encoding="utf-8"
    )
    assert (
        "uv run --no-sync --project products/billing/invoices dbt build "
        "--project-dir products/billing/invoices/transform" in wf
    )

    dagster_py = (repo / "orchestration" / "dagster_definitions.py").read_text(encoding="utf-8")
    assert '"dbt"' in dagster_py
    assert '"build"' in dagster_py

    # Ignored dbt build dirs (target/, dbt_packages/) do not trigger orphan warnings
    (prod_dir / "transform" / "target").mkdir(parents=True, exist_ok=True)
    (prod_dir / "transform" / "target" / "manifest.json").write_text("{}", encoding="utf-8")
    (prod_dir / "transform" / "dbt_packages").mkdir(parents=True, exist_ok=True)
    (prod_dir / "transform" / "dbt_packages" / "pkg.yml").write_text("x: 1", encoding="utf-8")
    strict_check = runner.invoke(main, ["check", "--strict", "--path", str(repo)])
    assert strict_check.exit_code == 0, strict_check.output

    # Verify runner invokes dbt build and dbt test (--test-only) from product .venv
    venv_py = prod_dir / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if len(cmd) >= 3 and cmd[1] == "-c" and "importlib.metadata" in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]\n", stderr="")
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_run)
    res_full = run_product_dev(repo, "billing/invoices", skip_ingest=True, skip_export=True)
    assert [s.name for s in res_full.steps] == ["dbt build"]
    assert commands[-1][1:3] == ["build", "--project-dir"]

    res_test = run_product_dev(repo, "billing/invoices", test_only=True)
    assert [s.name for s in res_test.steps] == ["dbt tests"]
    assert commands[-1][1:3] == ["test", "--project-dir"]

    # Verify doctor checks dbt-core and dbt-duckdb for dbt platform
    checked_pkgs: list[str] = []

    def fake_doc_run(cmd, **kwargs):
        if len(cmd) >= 3 and cmd[1] == "-c" and "importlib.metadata" in cmd[2]:
            checked_pkgs.append(cmd[2])
            return subprocess.CompletedProcess(cmd, 0, stdout="1.11.0\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_doc_run)
    checks = collect_doctor_checks(repo)
    check_names = {c.name for c in checks}
    assert {
        "billing/invoices .venv",
        "billing/invoices:dlt",
        "billing/invoices:dbt-core",
        "billing/invoices:dbt-duckdb",
        "billing/invoices:duckdb",
    } <= check_names
    assert "billing/invoices:sqlmesh" not in check_names

    # Eject strips managed headers cleanly from dbt files
    assert (
        runner.invoke(main, ["product", "eject", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    schema_text = (prod_dir / "transform" / "models" / "marts" / "schema.yml").read_text(
        encoding="utf-8"
    )
    assert "DO NOT EDIT - Managed by dpf" not in schema_text


def test_doctor_fallback_when_allowed_engines_custom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "custom_repo"
    repo.mkdir()
    (repo / "platform.yaml").write_text(
        yaml.safe_dump(
            {
                "metadata": {"name": "custom"},
                "providers": {
                    "transformation": {
                        "allowed": ["custom_engine"],
                        "default": "custom_engine",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    _write_manifest(
        repo,
        "core",
        "custom",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "managed": False,
            "metadata": {"name": "custom", "domain": "core", "owner": "a@b", "tags": ["c"]},
            "capabilities": {
                "transformation": {
                    "provider": "custom_engine",
                    "marts": [{"name": "mart_custom", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        },
    )
    venv_py = repo / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="1.0.0\n", stderr=""),
    )
    checks = collect_doctor_checks(repo)
    assert "duckdb" in {c.name for c in checks}
    assert "sqlmesh" not in {c.name for c in checks}


def test_resolve_workspace_wires_mixed_sqlmesh_and_dbt_products() -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {
                "transformation": {"allowed": ["sqlmesh", "dbt"], "default": "sqlmesh"}
            },
        }
    )
    upstream_sqlmesh = DataProduct.model_validate(
        {
            "metadata": {"name": "invoices", "domain": "billing", "owner": "a@b", "tags": ["c"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_invoices",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                }
            },
        }
    )
    downstream_dbt = DataProduct.model_validate(
        {
            "metadata": {"name": "rev", "domain": "fin", "owner": "a@b", "tags": ["c"]},
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [
                        {
                            "name": "mart_rev",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                }
            },
        }
    )
    _, specs = resolve_workspace(
        platform,
        [
            LoadedProduct(manifest=downstream_dbt, path=Path("products/fin/rev")),
            LoadedProduct(manifest=upstream_sqlmesh, path=Path("products/billing/invoices")),
        ],
    )
    by_path = {s.relative_path.as_posix(): s.content for s in specs}
    assert "billing_invoices" in by_path["products/fin/rev/transform/models/sources.yml"]
    assert "mart_invoices" in by_path["products/fin/rev/transform/models/sources.yml"]


def test_add_missing_platform_and_runner_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dpf.runner import _safe_env

    # dpf product add without platform.yaml raises cleanly
    runner = CliRunner()
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    res_missing = runner.invoke(
        main, ["product", "add", "billing/invoices", "--path", str(empty_repo)]
    )
    assert res_missing.exit_code != 0

    # _safe_env PermissionError fallback when checking ~/.dbt
    orig_exists = Path.exists

    def _deny_home_dbt(self: Path) -> bool:
        if self.name == ".dbt":
            raise PermissionError("blocked")
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", _deny_home_dbt)
    env = _safe_env(tmp_path, tmp_path / "local_data" / "warehouse.duckdb")
    assert env["HOME"] == str(tmp_path / "local_data" / ".home")
    monkeypatch.undo()

    # doctor checks dbt product in root fallback when product has no pyproject.toml,
    # and in isolated product .venv once synced
    repo = tmp_path / "mixed_doc"
    repo.mkdir()
    (repo / "platform.yaml").write_text(
        yaml.safe_dump({"metadata": {"name": "m"}}),
        encoding="utf-8",
    )
    _write_manifest(
        repo,
        "fin",
        "rev",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "rev", "domain": "fin", "owner": "a@b", "tags": ["c"]},
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [{"name": "mart_rev", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        },
    )
    venv_py = repo / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="1.0.0\n", stderr=""),
    )
    names_mixed = {c.name for c in collect_doctor_checks(repo)}
    assert {"dbt-core", "dbt-duckdb", "duckdb"} <= names_mixed

    # doctor handles invalid platform.yaml cleanly
    (repo / "platform.yaml").write_text("not: [valid", encoding="utf-8")
    names_invalid = {c.name for c in collect_doctor_checks(repo)}
    assert "workspace .venv" in names_invalid
