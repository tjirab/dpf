from __future__ import annotations

import ast
import os
import sys
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.engine import resolve_workspace
from dpf.ir import ProductIR
from dpf.models import (
    DataProduct,
    LoadedProduct,
    PlatformConfig,
    PlatformMetadata,
)
from dpf.providers.dbt import DbtTransformationProvider
from dpf.providers.dlt import (
    DltExportProvider,
    DltIngestionProvider,
    dlt_prod_dependencies,
    secret_provider_dependencies,
)
from dpf.providers.sqlmesh import SqlmeshTransformationProvider, sqlmesh_prod_dependencies


def _write_manifest(repo: Path, domain: str, name: str, payload: dict[str, Any]) -> Path:
    product_dir = repo / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = product_dir / "data-product.yaml"
    manifest_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return product_dir


def _set_platform_fields(
    repo: Path,
    *,
    prod_engine: str | None = None,
    allowed_export_destinations: list[str] | None = None,
    allowed_ingestion: list[str] | None = None,
    allowed_export: list[str] | None = None,
) -> None:
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    if prod_engine is not None:
        plat["defaults"]["prodEngine"] = prod_engine
    if allowed_export_destinations is not None:
        plat["policies"]["allowedExportDestinations"] = allowed_export_destinations
    if allowed_ingestion is not None:
        plat["providers"]["ingestion"]["allowed"] = allowed_ingestion
    if allowed_export is not None:
        plat["providers"]["export"]["allowed"] = allowed_export
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")


def test_dlt_prod_dependencies_and_provider_unit() -> None:
    assert dlt_prod_dependencies("motherduck") == []
    assert dlt_prod_dependencies("snowflake") == ["dlt[snowflake]>=1.4.0"]
    assert dlt_prod_dependencies("bigquery") == ["dlt[bigquery]>=1.4.0"]
    assert dlt_prod_dependencies("databricks") == ["dlt[databricks]>=1.4.0"]
    assert dlt_prod_dependencies("postgres", ["postgres", "s3", "gcs", "filesystem"]) == [
        "dlt[postgres]>=1.4.0",
        "dlt[s3]>=1.4.0",
        "dlt[gs]>=1.4.0",
    ]
    assert dlt_prod_dependencies("motherduck", ["s3", "gcs", "webhook", "custom"]) == [
        "dlt[s3]>=1.4.0",
        "dlt[gs]>=1.4.0",
    ]
    assert secret_provider_dependencies("env") == []
    assert secret_provider_dependencies("aws_secrets_manager") == ["boto3>=1.34.0"]
    assert secret_provider_dependencies("gcp_secret_manager") == [
        "google-cloud-secret-manager>=2.20.0"
    ]
    assert secret_provider_dependencies("vault") == ["hvac>=2.1.0"]
    assert dlt_prod_dependencies("databricks", secret_provider="vault") == [
        "dlt[databricks]>=1.4.0",
        "hvac>=2.1.0",
    ]

    # Non-matching or absent capabilities return [] without mutating prod_dependencies
    custom_dp = DataProduct.model_validate(
        {
            "metadata": {"name": "orders", "domain": "sales", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "ingestion": {
                    "provider": "airbyte",
                    "source": {"name": "s", "resources": ["r"]},
                },
                "export": {
                    "provider": "census",
                    "targets": [{"name": "t", "fromMart": "m"}],
                },
            },
        }
    )
    platform_sf = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "defaults": {"prodEngine": "snowflake"},
        }
    )
    pir_custom = ProductIR(manifest=custom_dp, product_path=Path("products/sales/orders"))
    assert DltIngestionProvider().resolve(platform_sf, pir_custom) == []
    assert DltExportProvider().resolve(platform_sf, pir_custom) == []
    assert pir_custom.prod_dependencies == []

    # SQLMesh and dbt providers register and deduplicate engine prod_dependencies
    sm_dp = DataProduct.model_validate(
        {
            "metadata": {"name": "orders", "domain": "sales", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_orders", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        }
    )
    pir_sm = ProductIR(
        manifest=sm_dp,
        product_path=Path("products/sales/orders"),
        prod_dependencies=["sqlmesh[snowflake]>=0.140.0"],
    )
    SqlmeshTransformationProvider().resolve(platform_sf, pir_sm)
    assert pir_sm.prod_dependencies == ["sqlmesh[snowflake]>=0.140.0"]

    dbt_dp = DataProduct.model_validate(
        {
            "metadata": {"name": "orders", "domain": "sales", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "provider": "dbt",
                    "marts": [{"name": "mart_orders", "contract": {"uniqueKey": ["id"]}}],
                }
            },
        }
    )
    pir_dbt = ProductIR(
        manifest=dbt_dp,
        product_path=Path("products/sales/orders"),
        prod_dependencies=["dbt-snowflake>=1.8.0"],
    )
    DbtTransformationProvider().resolve(platform_sf, pir_dbt)
    assert pir_dbt.prod_dependencies == ["dbt-snowflake>=1.8.0"]


def test_prod_extras_across_engines_transform_and_export_destinations(
    tmp_path: Path, cli_runner: CliRunner
) -> None:
    for engine in ("snowflake", "bigquery", "postgres", "motherduck", "databricks"):
        for transform_provider in ("sqlmesh", "dbt"):
            repo = tmp_path / f"{engine}_{transform_provider}"
            assert (
                cli_runner.invoke(
                    main,
                    [
                        "init",
                        "acme",
                        "--path",
                        str(repo),
                        "--prod-engine",
                        engine,
                        "--transform-engine",
                        transform_provider,
                    ],
                ).exit_code
                == 0
            )
            assert (
                cli_runner.invoke(
                    main, ["product", "add", "billing/invoices", "--path", str(repo)]
                ).exit_code
                == 0
            )
            prod_toml = tomllib.loads(
                (repo / "products" / "billing" / "invoices" / "pyproject.toml").read_text(
                    encoding="utf-8"
                )
            )
            if engine == "motherduck":
                assert "optional-dependencies" not in prod_toml["project"]
            else:
                prod_deps = prod_toml["project"]["optional-dependencies"]["prod"]
                assert f"dlt[{engine}]>=1.4.0" in prod_deps
                expected_tx = (
                    f"sqlmesh[{engine}]>=0.140.0"
                    if transform_provider == "sqlmesh"
                    else f"dbt-{engine}>=1.8.0"
                )
                assert expected_tx in prod_deps
                assert len(prod_deps) == len(set(prod_deps))

    # Export destinations add destination-specific dlt extras under motherduck & snowflake
    repo_dests = tmp_path / "export_dests"
    assert (
        cli_runner.invoke(
            main, ["init", "acme", "--path", str(repo_dests), "--prod-engine", "motherduck"]
        ).exit_code
        == 0
    )
    _set_platform_fields(
        repo_dests,
        allowed_export_destinations=["filesystem", "s3", "gcs", "postgres"],
    )
    _write_manifest(
        repo_dests,
        "billing",
        "invoices",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "invoices", "domain": "billing", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "dlt",
                    "targets": [
                        {"name": "s3_out", "fromMart": "mart_invoices", "destination": "s3"},
                        {"name": "gcs_out", "fromMart": "mart_invoices", "destination": "gcs"},
                        {"name": "pg_out", "fromMart": "mart_invoices", "destination": "postgres"},
                    ],
                },
            },
        },
    )
    assert cli_runner.invoke(main, ["sync", "--path", str(repo_dests)]).exit_code == 0
    md_toml = tomllib.loads(
        (repo_dests / "products" / "billing" / "invoices" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    assert md_toml["project"]["optional-dependencies"]["prod"] == [
        "dlt[s3]>=1.4.0",
        "dlt[gs]>=1.4.0",
        "dlt[postgres]>=1.4.0",
    ]

    _set_platform_fields(repo_dests, prod_engine="snowflake")
    assert cli_runner.invoke(main, ["sync", "--path", str(repo_dests)]).exit_code == 0
    sf_toml = tomllib.loads(
        (repo_dests / "products" / "billing" / "invoices" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    assert sf_toml["project"]["optional-dependencies"]["prod"] == [
        "sqlmesh[snowflake]>=0.140.0",
        "dlt[snowflake]>=1.4.0",
        "dlt[s3]>=1.4.0",
        "dlt[gs]>=1.4.0",
        "dlt[postgres]>=1.4.0",
    ]

    # Custom non-dlt ingestion/export providers must NOT inject dlt extras
    repo_custom = tmp_path / "custom_providers"
    assert (
        cli_runner.invoke(
            main, ["init", "acme", "--path", str(repo_custom), "--prod-engine", "snowflake"]
        ).exit_code
        == 0
    )
    _set_platform_fields(
        repo_custom,
        allowed_ingestion=["dlt", "custom_ing"],
        allowed_export=["dlt", "custom_exp"],
    )
    _write_manifest(
        repo_custom,
        "sales",
        "orders",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "orders", "domain": "sales", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "ingestion": {
                    "provider": "custom_ing",
                    "source": {"name": "src", "resources": ["orders"]},
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_orders", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "custom_exp",
                    "targets": [{"name": "out", "fromMart": "mart_orders"}],
                },
            },
        },
    )
    assert cli_runner.invoke(main, ["sync", "--path", str(repo_custom)]).exit_code == 0
    custom_toml = tomllib.loads(
        (repo_custom / "products" / "sales" / "orders" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    assert custom_toml["project"]["optional-dependencies"]["prod"] == [
        "sqlmesh[snowflake]>=0.140.0"
    ]


def test_export_only_and_combined_dlt_secrets_examples(
    tmp_path: Path, cli_runner: CliRunner
) -> None:
    repo = tmp_path / "monorepo"
    assert (
        cli_runner.invoke(
            main, ["init", "acme", "--path", str(repo), "--prod-engine", "snowflake"]
        ).exit_code
        == 0
    )
    _set_platform_fields(
        repo,
        allowed_export_destinations=["filesystem", "s3", "gcs", "postgres", "webhook"],
    )

    # 1. Export-only product (no ingestion) receives .dlt/config.toml & .dlt/secrets.toml.example
    export_only_dir = _write_manifest(
        repo,
        "finance",
        "ledger_out",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "ledger_out", "domain": "finance", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_ledger", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "dlt",
                    "targets": [
                        {"name": "s3_dump", "fromMart": "mart_ledger", "destination": "s3"},
                        {"name": "pg_dump", "fromMart": "mart_ledger", "destination": "postgres"},
                        {
                            "name": "hook_1",
                            "fromMart": "mart_ledger",
                            "destination": "webhook",
                            "endpointEnv": "LEDGER_HOOK_URL",
                        },
                        {
                            "name": "hook_2",
                            "fromMart": "mart_ledger",
                            "destination": "webhook",
                            "endpointEnv": "LEDGER_HOOK_URL",
                        },
                    ],
                },
            },
        },
    )
    assert cli_runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert cli_runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    assert (export_only_dir / ".dlt" / "config.toml").is_file()
    secrets_ex = (export_only_dir / ".dlt" / "secrets.toml.example").read_text(encoding="utf-8")
    assert "[destination.snowflake.credentials]" in secrets_ex
    assert "[destination.filesystem]" in secrets_ex
    assert 'bucket_url = "s3://my-bucket/exports"' in secrets_ex
    assert "[destination.postgres.credentials]" in secrets_ex
    assert secrets_ex.count("LEDGER_HOOK_URL") == 1

    # 2. Export-only product with GCS destination documents gs:// bucket_url
    gcs_dir = _write_manifest(
        repo,
        "finance",
        "gcs_out",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "gcs_out", "domain": "finance", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_gcs", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "dlt",
                    "targets": [
                        {"name": "gcs_dump", "fromMart": "mart_gcs", "destination": "gcs"},
                    ],
                },
            },
        },
    )
    assert cli_runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    gcs_secrets = (gcs_dir / ".dlt" / "secrets.toml.example").read_text(encoding="utf-8")
    assert 'bucket_url = "gs://my-bucket/exports"' in gcs_secrets

    # 3. Combined ingestion + export emits .dlt/config.toml & secrets.toml.example exactly once
    dp_both = DataProduct.model_validate(
        {
            "metadata": {"name": "invoices", "domain": "billing", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "stripe", "resources": ["invoices"]},
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "dlt",
                    "targets": [
                        {
                            "name": "fs_out",
                            "fromMart": "mart_invoices",
                            "destination": "filesystem",
                        },
                        {"name": "pg_out", "fromMart": "mart_invoices", "destination": "postgres"},
                    ],
                },
            },
        }
    )
    pg_platform = PlatformConfig(
        metadata=PlatformMetadata(name="acme"),
        defaults={"prodEngine": "postgres"},
    )
    _, specs = resolve_workspace(
        pg_platform,
        [LoadedProduct(manifest=dp_both, path=Path("products/billing/invoices"))],
    )
    rel_paths = [s.relative_path.as_posix() for s in specs]
    assert rel_paths.count("products/billing/invoices/.dlt/config.toml") == 1
    assert rel_paths.count("products/billing/invoices/.dlt/secrets.toml.example") == 1
    by_path = {s.relative_path.as_posix(): s.content for s in specs}
    pg_secrets = by_path["products/billing/invoices/.dlt/secrets.toml.example"]
    assert pg_secrets.count("# [destination.postgres.credentials]") == 1
    assert "DESTINATION__FILESYSTEM__BUCKET_URL" in pg_secrets


def _build_export_pipeline_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    prod_engine: str,
    targets: list[dict[str, Any]],
) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
    runner = CliRunner()
    repo = tmp_path / f"repo_{prod_engine}"
    assert (
        runner.invoke(main, ["init", "acme", "--path", str(repo), "--prod-engine", prod_engine])
        .exit_code
        == 0
    )
    _set_platform_fields(
        repo,
        allowed_export_destinations=["filesystem", "duckdb", "postgres", "s3", "gcs"],
    )
    prod_dir = _write_manifest(
        repo,
        "billing",
        "invoices",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {"name": "invoices", "domain": "billing", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}],
                },
                "export": {
                    "provider": "dlt",
                    "targets": targets,
                },
            },
        },
    )
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    pipeline_py = prod_dir / "export" / "pipeline.py"
    code = pipeline_py.read_text(encoding="utf-8")
    ast.parse(code, filename=str(pipeline_py))

    state: dict[str, Any] = {
        "duckdb_connects": [],
        "pipeline_calls": [],
        "secrets_dict": {},
        "raise_secrets": False,
        "rows": [("inv_1", 42)],
        "cols": ["id", "sample_value"],
        "fetchmany_sizes": [],
    }

    class _FakeRel:
        def __init__(self) -> None:
            self.description = [(c,) for c in state["cols"]]
            self._idx = 0

        def fetchmany(self, size: int = 10000) -> list[tuple[Any, ...]]:
            state["fetchmany_sizes"].append(size)
            chunk = state["rows"][self._idx : self._idx + size]
            self._idx += len(chunk)
            return list(chunk)

    class _FakeDuckConn:
        def __enter__(self) -> _FakeDuckConn:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> _FakeRel:
            state["last_query"] = query
            return _FakeRel()

    fake_duckdb = types.ModuleType("duckdb")

    def _duckdb_connect(db: str, **kwargs: Any) -> _FakeDuckConn:
        state["duckdb_connects"].append((db, kwargs))
        return _FakeDuckConn()

    fake_duckdb.connect = _duckdb_connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "duckdb", fake_duckdb)

    class _FakeLoadInfo:
        def raise_on_failed_jobs(self) -> None:
            return None

    class _FakePipeline:
        def run(self, data: Any, **kwargs: Any) -> _FakeLoadInfo:
            state["exported_rows"] = list(data)
            state["run_kwargs"] = kwargs
            return _FakeLoadInfo()

    class _FakeSecrets:
        def get(self, key: str) -> Any:
            if state["raise_secrets"]:
                raise KeyError(key)
            return state["secrets_dict"].get(key)

    fake_dlt = types.ModuleType("dlt")
    fake_dlt.resource = lambda **kw: (lambda fn: fn)  # type: ignore[attr-defined]
    fake_dlt.secrets = _FakeSecrets()  # type: ignore[attr-defined]
    fake_dlt.destinations = types.SimpleNamespace(  # type: ignore[attr-defined]
        filesystem=lambda bucket_url: f"fs:{bucket_url}",
        duckdb=lambda path: f"duck:{path}",
    )

    def _dlt_pipeline(**kwargs: Any) -> _FakePipeline:
        state["pipeline_calls"].append(kwargs)
        return _FakePipeline()

    fake_dlt.pipeline = _dlt_pipeline  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dlt", fake_dlt)

    ns: dict[str, Any] = {"__file__": str(pipeline_py), "__name__": "export_pipeline_test"}
    exec(compile(code, str(pipeline_py), "exec"), ns)
    return prod_dir, pipeline_py, ns, state


def test_export_pipeline_runtime_local_and_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod_dir, _, ns, state = _build_export_pipeline_module(
        tmp_path,
        monkeypatch,
        prod_engine="postgres",
        targets=[{"name": "s3_out", "fromMart": "mart_invoices", "destination": "s3"}],
    )

    # Local mode: missing DuckDB raises FileNotFoundError
    monkeypatch.setenv("DPF_ENV", "local")
    missing_db = tmp_path / "missing.duckdb"
    monkeypatch.setenv("DPF_LOCAL_DUCKDB_PATH", str(missing_db))
    with pytest.raises(FileNotFoundError):
        list(ns["read_mart_invoices"]())

    # Local mode: existing DuckDB file reads rows
    missing_db.write_text("stub", encoding="utf-8")
    assert list(ns["read_mart_invoices"]()) == [{"id": "inv_1", "sample_value": 42}]
    assert state["duckdb_connects"][-1] == (str(missing_db), {"read_only": True})

    # Prod Postgres mode with fake psycopg2
    pg_calls: list[dict[str, Any]] = []

    class _FakePgCursor:
        def __init__(self) -> None:
            self.description = [("id",), ("sample_value",)]
            self._rows = [("pg_1", 99)]
            self._idx = 0

        def __enter__(self) -> _FakePgCursor:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> None:
            state["pg_query"] = query

        def fetchmany(self, size: int = 10000) -> list[tuple[Any, ...]]:
            chunk = self._rows[self._idx : self._idx + size]
            self._idx += len(chunk)
            return chunk

    class _FakePgConn:
        def __enter__(self) -> _FakePgConn:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def cursor(self) -> _FakePgCursor:
            return _FakePgCursor()

    fake_psycopg2 = types.ModuleType("psycopg2")

    def _pg_connect(**kwargs: Any) -> _FakePgConn:
        pg_calls.append(kwargs)
        return _FakePgConn()

    fake_psycopg2.connect = _pg_connect  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psycopg2", fake_psycopg2)

    monkeypatch.setenv("DPF_ENV", "prod")
    for var in ("DPF_PG_HOST", "DPF_PG_PORT", "DPF_PG_USER", "DPF_PG_PASSWORD", "DPF_PG_DATABASE"):
        monkeypatch.delenv(var, raising=False)

    # Reads from .dlt/secrets.toml when env vars are unset
    secrets_file = prod_dir / ".dlt" / "secrets.toml"
    secrets_file.write_text(
        '[destination.postgres.credentials]\n'
        'host = "pg.toml.internal"\n'
        'port = 5433\n'
        'username = "toml_user"\n'
        'password = "toml_pw"\n'
        'database = "toml_db"\n',
        encoding="utf-8",
    )
    assert list(ns["read_mart_invoices"]()) == [{"id": "pg_1", "sample_value": 99}]
    assert pg_calls[-1] == {
        "host": "pg.toml.internal",
        "port": 5433,
        "user": "toml_user",
        "password": "toml_pw",
        "dbname": "toml_db",
    }

    # dlt.secrets overrides secrets.toml, and DPF_PG_* overrides both
    state["secrets_dict"]["destination.postgres.credentials"] = {
        "host": "pg.dlt.internal",
        "port": 6432,
        "username": "dlt_user",
        "password": "dlt_pw",
        "database": "dlt_db",
    }
    monkeypatch.setenv("DPF_PG_HOST", "pg.env.internal")
    list(ns["read_mart_invoices"]())
    assert pg_calls[-1]["host"] == "pg.env.internal"
    assert pg_calls[-1]["port"] == 6432
    assert pg_calls[-1]["user"] == "dlt_user"

    # Errors from dlt.secrets.get() are ignored safely
    state["raise_secrets"] = True
    list(ns["read_mart_invoices"]())
    assert pg_calls[-1]["dbname"] == "toml_db"

    # s3 target defaults to dlt "filesystem" destination in prod and honors DPF_EXPORT_DESTINATION
    monkeypatch.delenv("DPF_EXPORT_DESTINATION", raising=False)
    ns["run_export"]()
    assert state["pipeline_calls"][-1]["destination"] == "filesystem"

    monkeypatch.setenv("DPF_EXPORT_DESTINATION", "duckdb")
    ns["run_export"]()
    assert state["pipeline_calls"][-1]["destination"] == "duckdb"


def test_export_pipeline_runtime_motherduck_snowflake_bigquery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. MotherDuck
    md_dir, _, md_ns, md_state = _build_export_pipeline_module(
        tmp_path,
        monkeypatch,
        prod_engine="motherduck",
        targets=[{"name": "gcs_out", "fromMart": "mart_invoices", "destination": "gcs"}],
    )
    monkeypatch.setenv("DPF_ENV", "prod")
    monkeypatch.delenv("DPF_MOTHERDUCK_DATABASE", raising=False)
    monkeypatch.delenv("DPF_MOTHERDUCK_TOKEN", raising=False)

    # Without token: no config kwarg passed to duckdb.connect
    assert list(md_ns["read_mart_invoices"]()) == [{"id": "inv_1", "sample_value": 42}]
    assert md_state["duckdb_connects"][-1] == ("md:analytics", {"read_only": True})

    # Falls back to .dlt/secrets.toml database + token
    (md_dir / ".dlt" / "secrets.toml").write_text(
        '[destination.motherduck.credentials]\n'
        'database = "md:prod_wh"\n'
        'token = "toml_md_token"\n',
        encoding="utf-8",
    )
    list(md_ns["read_mart_invoices"]())
    assert md_state["duckdb_connects"][-1] == (
        "md:prod_wh",
        {"read_only": True, "config": {"motherduck_token": "toml_md_token"}},
    )

    # Env vars override secrets.toml; gcs target uses "filesystem" in prod
    monkeypatch.setenv("DPF_MOTHERDUCK_DATABASE", "md:env_wh")
    monkeypatch.setenv("DPF_MOTHERDUCK_TOKEN", "env_md_token")
    md_ns["run_export"]()
    assert md_state["duckdb_connects"][-1] == (
        "md:env_wh",
        {"read_only": True, "config": {"motherduck_token": "env_md_token"}},
    )
    assert md_state["pipeline_calls"][-1]["destination"] == "filesystem"

    # 2. Snowflake
    sf_dir, _, sf_ns, _ = _build_export_pipeline_module(
        tmp_path,
        monkeypatch,
        prod_engine="snowflake",
        targets=[{"name": "out", "fromMart": "mart_invoices"}],
    )
    sf_calls: list[dict[str, Any]] = []

    class _FakeSfCursor:
        description = [("id",), ("sample_value",)]

        def __init__(self) -> None:
            self._rows = [("sf_1", 7)]
            self._idx = 0

        def __enter__(self) -> _FakeSfCursor:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> None:
            return None

        def fetchmany(self, size: int = 10000) -> list[tuple[Any, ...]]:
            chunk = self._rows[self._idx : self._idx + size]
            self._idx += len(chunk)
            return chunk

    class _FakeSfConn:
        def __enter__(self) -> _FakeSfConn:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def cursor(self) -> _FakeSfCursor:
            return _FakeSfCursor()

    fake_sf = types.ModuleType("snowflake")
    fake_sf_conn = types.ModuleType("snowflake.connector")
    fake_sf_conn.connect = lambda **kw: (sf_calls.append(kw), _FakeSfConn())[1]  # type: ignore[attr-defined]
    fake_sf.connector = fake_sf_conn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", fake_sf)
    monkeypatch.setitem(sys.modules, "snowflake.connector", fake_sf_conn)

    for var in (
        "DPF_SNOWFLAKE_ACCOUNT",
        "DPF_SNOWFLAKE_USER",
        "DPF_SNOWFLAKE_PASSWORD",
        "DPF_SNOWFLAKE_WAREHOUSE",
        "DPF_SNOWFLAKE_DATABASE",
        "DPF_SNOWFLAKE_ROLE",
    ):
        monkeypatch.delenv(var, raising=False)
    (sf_dir / ".dlt" / "secrets.toml").write_text(
        '[destination.snowflake.credentials]\n'
        'host = "acct.toml"\n'
        'username = "sf_user"\n'
        'password = "sf_pw"\n'
        'warehouse = "WH"\n'
        'database = "PROD_DB"\n'
        'role = "SYSADMIN"\n',
        encoding="utf-8",
    )
    assert list(sf_ns["read_mart_invoices"]()) == [{"id": "sf_1", "sample_value": 7}]
    assert sf_calls[-1] == {
        "account": "acct.toml",
        "user": "sf_user",
        "password": "sf_pw",
        "warehouse": "WH",
        "database": "PROD_DB",
        "role": "SYSADMIN",
    }
    monkeypatch.setenv("DPF_SNOWFLAKE_ACCOUNT", "acct.env")
    list(sf_ns["read_mart_invoices"]())
    assert sf_calls[-1]["account"] == "acct.env"

    # 3. BigQuery
    bq_dir, _, bq_ns, _ = _build_export_pipeline_module(
        tmp_path,
        monkeypatch,
        prod_engine="bigquery",
        targets=[{"name": "out", "fromMart": "mart_invoices"}],
    )
    bq_clients: list[dict[str, Any]] = []
    sa_infos: list[dict[str, Any]] = []

    class _FakeBqRow:
        def __init__(self, vals: tuple[Any, ...]) -> None:
            self._vals = vals

        def values(self) -> tuple[Any, ...]:
            return self._vals

    class _FakeBqRowsIter:
        schema = [types.SimpleNamespace(name="id"), types.SimpleNamespace(name="sample_value")]

        def __iter__(self):
            return iter([_FakeBqRow(("bq_1", 11))])

    class _FakeBqClient:
        def __init__(self, **kwargs: Any) -> None:
            bq_clients.append(kwargs)

        def query(self, query: str) -> Any:
            return types.SimpleNamespace(result=lambda page_size=None: _FakeBqRowsIter())

    fake_google = types.ModuleType("google")
    fake_cloud = types.ModuleType("google.cloud")
    fake_bq = types.ModuleType("google.cloud.bigquery")
    fake_bq.Client = _FakeBqClient  # type: ignore[attr-defined]
    fake_cloud.bigquery = fake_bq  # type: ignore[attr-defined]
    fake_oauth2 = types.ModuleType("google.oauth2")
    fake_sa = types.ModuleType("google.oauth2.service_account")

    class _FakeCreds:
        @staticmethod
        def from_service_account_info(info: dict[str, Any]) -> str:
            sa_infos.append(info)
            return "fake-sa-creds"

    fake_sa.Credentials = _FakeCreds  # type: ignore[attr-defined]
    fake_oauth2.service_account = fake_sa  # type: ignore[attr-defined]
    fake_google.cloud = fake_cloud  # type: ignore[attr-defined]
    fake_google.oauth2 = fake_oauth2  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.cloud", fake_cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.bigquery", fake_bq)
    monkeypatch.setitem(sys.modules, "google.oauth2", fake_oauth2)
    monkeypatch.setitem(sys.modules, "google.oauth2.service_account", fake_sa)

    for var in ("DPF_BQ_PROJECT", "DPF_BQ_LOCATION", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(var, raising=False)
    (bq_dir / ".dlt" / "secrets.toml").write_text(
        '[destination.bigquery.credentials]\n'
        'project_id = "toml-proj"\n'
        'location = "EU"\n'
        'client_email = "sa@toml-proj.iam.gserviceaccount.com"\n'
        'private_key = "PEM_KEY"\n',
        encoding="utf-8",
    )
    assert list(bq_ns["read_mart_invoices"]()) == [{"id": "bq_1", "sample_value": 11}]
    assert bq_clients[-1] == {
        "project": "toml-proj",
        "location": "EU",
        "credentials": "fake-sa-creds",
    }
    assert sa_infos[-1]["client_email"] == "sa@toml-proj.iam.gserviceaccount.com"

    # When DPF_BQ_* and GOOGLE_APPLICATION_CREDENTIALS are set, ADC is used without inline SA
    monkeypatch.setenv("DPF_BQ_PROJECT", "env-proj")
    monkeypatch.setenv("DPF_BQ_LOCATION", "US")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/tmp/adc.json")
    list(bq_ns["read_mart_invoices"]())
    assert bq_clients[-1] == {"project": "env-proj", "location": "US"}


@pytest.mark.parametrize(
    "prod_engine", ["snowflake", "bigquery", "postgres", "motherduck", "databricks"]
)
@pytest.mark.parametrize("prod_auth", ["auto", "password", "key_pair", "oidc"])
def test_ci_contract_dry_run_dialect_configs_across_engines_and_auth(
    tmp_path: Path, prod_engine: str, prod_auth: str
) -> None:
    from jinja2 import Environment, StrictUndefined

    runner = CliRunner()
    repo = tmp_path / f"{prod_engine}_{prod_auth}"
    res = runner.invoke(
        main,
        [
            "init",
            "acme",
            "--path",
            str(repo),
            "--prod-engine",
            prod_engine,
            "--prod-auth",
            prod_auth,
            "--secret-provider",
            "aws_secrets_manager",
            "--transform-engine",
            "both",
        ],
    )
    assert res.exit_code == 0, res.output

    for tx_idx, tx_provider in enumerate(("sqlmesh", "dbt")):
        prod_name = f"orders_{tx_idx}"
        prod_dir = _write_manifest(
            repo,
            "sales",
            prod_name,
            {
                "apiVersion": "dpf.dev/v1alpha1",
                "kind": "DataProduct",
                "metadata": {
                    "name": prod_name,
                    "domain": "sales",
                    "owner": "@acme/sales",
                    "tags": ["core"],
                },
                "capabilities": {
                    "ingestion": {
                        "provider": "dlt",
                        "source": {"name": "erp", "resources": ["orders"]},
                    },
                    "transformation": {
                        "provider": tx_provider,
                        "dialect": "duckdb",
                        "marts": [{"name": "mart_orders", "contract": {"uniqueKey": ["id"]}}],
                    },
                    "export": {
                        "provider": "dlt",
                        "targets": [{"name": "out", "fromMart": "mart_orders"}],
                    },
                },
            },
        )
        assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
        assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

        for py_file in prod_dir.rglob("*.py"):
            ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for toml_file in prod_dir.rglob("*.toml"):
            tomllib.loads(toml_file.read_text(encoding="utf-8"))

        if tx_provider == "sqlmesh":
            cfg_raw = (prod_dir / "transform" / "config.yaml").read_text(encoding="utf-8")
            for env_mode, env_overrides in (
                ("local", {}),
                (
                    "prod",
                    {
                        "DPF_ENV": "prod",
                        "DPF_SNOWFLAKE_PRIVATE_KEY_PATH": "/keys/rsa.p8",
                        "DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": "sec",
                        "DPF_SNOWFLAKE_TOKEN": "tok",
                        "DPF_DATABRICKS_HOST": "adb.example.net",
                        "DPF_DATABRICKS_HTTP_PATH": "/sql/1.0/warehouses/wh1",
                        "DPF_DATABRICKS_TOKEN": "dapi123",
                    },
                ),
                (
                    "prod_oauth",
                    {
                        "DPF_ENV": "prod",
                        "DPF_SNOWFLAKE_AUTHENTICATOR": "externalbrowser",
                        "DPF_DATABRICKS_HOST": "adb.example.net",
                        "DPF_DATABRICKS_HTTP_PATH": "/sql/1.0/warehouses/wh1",
                    },
                ),
            ):
                jenv = Environment(undefined=StrictUndefined)
                jenv.globals["env_var"] = lambda k, d="", _o=env_overrides: _o.get(k, d)
                parsed = yaml.safe_load(jenv.from_string(cfg_raw).render())
                assert "local" in parsed["gateways"]
                if env_mode == "local":
                    assert "prod" not in parsed["gateways"]
                else:
                    conn = parsed["gateways"]["prod"]["connection"]
                    assert conn["type"] == prod_engine
        else:
            prof_raw = (prod_dir / "transform" / "profiles.yml").read_text(encoding="utf-8")
            # Must parse cleanly as pure YAML before dbt Jinja evaluation
            prof_yaml = yaml.safe_load(prof_raw)
            prod_target = prof_yaml[f"sales_{prod_name}"]["outputs"]["prod"]
            expected_type = "duckdb" if prod_engine == "motherduck" else prod_engine
            assert prod_target["type"] == expected_type
            jenv = Environment(undefined=StrictUndefined)
            jenv.globals["env_var"] = lambda k, d="": d
            jenv.filters["as_number"] = lambda v: int(v)
            rendered_prof = yaml.safe_load(jenv.from_string(prof_raw).render())
            assert rendered_prof[f"sales_{prod_name}"]["outputs"]["prod"]["type"] == expected_type


def test_export_streaming_databricks_snowflake_auth_and_secret_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Batched streaming via fetchmany (no fetchall in generated export/pipeline.py)
    prod_dir, pipeline_py, ns, state = _build_export_pipeline_module(
        tmp_path,
        monkeypatch,
        prod_engine="databricks",
        targets=[{"name": "out", "fromMart": "mart_invoices"}],
    )
    code = pipeline_py.read_text(encoding="utf-8")
    assert ".fetchall(" not in code

    local_db = tmp_path / "stream.duckdb"
    local_db.write_text("stub", encoding="utf-8")
    state["rows"] = [(f"r{i}", i) for i in range(5)]
    monkeypatch.setenv("DPF_ENV", "local")
    monkeypatch.setenv("DPF_LOCAL_DUCKDB_PATH", str(local_db))
    monkeypatch.setenv("DPF_EXPORT_BATCH_SIZE", "2")
    streamed = list(ns["read_mart_invoices"]())
    assert len(streamed) == 5
    assert state["fetchmany_sizes"] == [2, 2, 2, 2]

    monkeypatch.setenv("DPF_EXPORT_BATCH_SIZE", "0")
    with pytest.raises(ValueError, match="DPF_EXPORT_BATCH_SIZE"):
        list(ns["read_mart_invoices"]())
    monkeypatch.setenv("DPF_EXPORT_BATCH_SIZE", "10")

    # 2. Databricks reader (PAT and OAuth M2M) + secret-provider hooks
    db_calls: list[dict[str, Any]] = []

    class _FakeDbCursor:
        description = [("id",), ("sample_value",)]

        def __init__(self) -> None:
            self._rows = [("db_1", 101)]
            self._idx = 0

        def __enter__(self) -> _FakeDbCursor:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> None:
            return None

        def fetchmany(self, size: int = 10000) -> list[tuple[Any, ...]]:
            chunk = self._rows[self._idx : self._idx + size]
            self._idx += len(chunk)
            return chunk

    class _FakeDbConn:
        def __enter__(self) -> _FakeDbConn:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def cursor(self) -> _FakeDbCursor:
            return _FakeDbCursor()

    fake_db = types.ModuleType("databricks")
    fake_db_sql = types.ModuleType("databricks.sql")
    fake_db_sql.connect = lambda **kw: (db_calls.append(kw), _FakeDbConn())[1]  # type: ignore[attr-defined]
    fake_db.sql = fake_db_sql  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks", fake_db)
    monkeypatch.setitem(sys.modules, "databricks.sql", fake_db_sql)

    monkeypatch.setenv("DPF_ENV", "prod")
    monkeypatch.setenv("DPF_DATABRICKS_HOST", "adb.example.net")
    monkeypatch.setenv("DPF_DATABRICKS_HTTP_PATH", "/sql/1.0/warehouses/wh")
    monkeypatch.setenv("DPF_DATABRICKS_TOKEN", "pat_secret")
    assert list(ns["read_mart_invoices"]()) == [{"id": "db_1", "sample_value": 101}]
    assert db_calls[-1]["access_token"] == "pat_secret"

    monkeypatch.delenv("DPF_DATABRICKS_TOKEN", raising=False)
    monkeypatch.setenv("DPF_DATABRICKS_CLIENT_ID", "cid")
    monkeypatch.setenv("DPF_DATABRICKS_CLIENT_SECRET", "csec")
    list(ns["read_mart_invoices"]())
    assert db_calls[-1]["auth_type"] == "databricks-oauth"
    assert db_calls[-1]["oauth_client_id"] == "cid"
    assert db_calls[-1]["oauth_client_secret"] == "csec"

    # 3. Secret providers: custom DPF_SECRET_HOOK, AWS Secrets Manager, GCP Secret Manager, Vault
    hook_mod = types.ModuleType("custom_secret_hook")
    hook_mod.fetch_secrets = lambda *, engine, product: {  # type: ignore[attr-defined]
        "DPF_HOOK_LOADED": f"{engine}:{product}",
        "DPF_HOOK_EXPLICIT": "from_hook",
    }
    monkeypatch.setitem(sys.modules, "custom_secret_hook", hook_mod)
    monkeypatch.setenv("DPF_SECRET_HOOK", "custom_secret_hook:fetch_secrets")
    monkeypatch.setenv("DPF_HOOK_LOADED", "")
    monkeypatch.setenv("DPF_HOOK_EXPLICIT", "keep_me")
    assert ns["_load_secret_provider"]("databricks") == {
        "DPF_HOOK_LOADED": "databricks:billing/invoices",
        "DPF_HOOK_EXPLICIT": "from_hook",
    }
    assert os.environ["DPF_HOOK_LOADED"] == "databricks:billing/invoices"
    assert os.environ["DPF_HOOK_EXPLICIT"] == "keep_me"
    monkeypatch.setenv("DPF_SECRET_HOOK", "bad_format")
    with pytest.raises(ValueError, match="Invalid DPF_SECRET_HOOK"):
        ns["_load_secret_provider"]("databricks")
    monkeypatch.delenv("DPF_SECRET_HOOK", raising=False)

    # AWS Secrets Manager (also hydrates pre-existing empty env vars like GitHub secrets.*)
    fake_boto3 = types.ModuleType("boto3")

    class _FakeAwsClient:
        def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
            return {
                "SecretString": (
                    '{"DPF_AWS_HYDRATED": "yes", "DPF_AWS_EXPLICIT": "from_aws"}'
                )
            }

    fake_boto3.client = lambda svc, region_name=None: _FakeAwsClient()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setenv("DPF_SECRET_PROVIDER", "aws_secrets_manager")
    monkeypatch.delenv("DPF_AWS_SECRET_ID", raising=False)
    with pytest.raises(RuntimeError, match="DPF_AWS_SECRET_ID"):
        ns["_load_secret_provider"]("databricks")
    monkeypatch.setenv("DPF_AWS_SECRET_ID", "dpf/prod/db")
    monkeypatch.setenv("DPF_AWS_HYDRATED", "")
    monkeypatch.setenv("DPF_AWS_EXPLICIT", "keep_aws")
    assert ns["_load_secret_provider"]("databricks") == {
        "DPF_AWS_HYDRATED": "yes",
        "DPF_AWS_EXPLICIT": "from_aws",
    }
    assert os.environ["DPF_AWS_HYDRATED"] == "yes"
    assert os.environ["DPF_AWS_EXPLICIT"] == "keep_aws"

    # GCP Secret Manager
    fake_google = types.ModuleType("google")
    fake_cloud = types.ModuleType("google.cloud")
    fake_sm = types.ModuleType("google.cloud.secretmanager")

    class _FakeGcpSmClient:
        def access_secret_version(self, *, request: dict[str, str]) -> Any:
            assert request["name"] == "projects/p1/secrets/s1/versions/latest"
            return types.SimpleNamespace(
                payload=types.SimpleNamespace(data=b'{"DPF_GCP_HYDRATED": "yes"}')
            )

    fake_sm.SecretManagerServiceClient = _FakeGcpSmClient  # type: ignore[attr-defined]
    fake_cloud.secretmanager = fake_sm  # type: ignore[attr-defined]
    fake_google.cloud = fake_cloud  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.cloud", fake_cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.secretmanager", fake_sm)
    monkeypatch.setenv("DPF_SECRET_PROVIDER", "gcp_secret_manager")
    monkeypatch.delenv("DPF_GCP_SECRET_NAME", raising=False)
    monkeypatch.delenv("DPF_GCP_PROJECT", raising=False)
    monkeypatch.delenv("DPF_BQ_PROJECT", raising=False)
    monkeypatch.delenv("DPF_GCP_SECRET_ID", raising=False)
    with pytest.raises(RuntimeError, match="DPF_GCP_SECRET_NAME"):
        ns["_load_secret_provider"]("databricks")
    monkeypatch.setenv("DPF_GCP_PROJECT", "p1")
    monkeypatch.setenv("DPF_GCP_SECRET_ID", "s1")
    assert ns["_load_secret_provider"]("databricks") == {"DPF_GCP_HYDRATED": "yes"}

    # HashiCorp Vault (with JWT login fallback)
    vault_calls: list[dict[str, Any]] = []
    fake_hvac = types.ModuleType("hvac")

    class _FakeHvacClient:
        def __init__(self, *, url: str, token: str | None) -> None:
            vault_calls.append({"url": url, "token": token})
            self.auth = types.SimpleNamespace(
                jwt=types.SimpleNamespace(
                    jwt_login=lambda *, role, jwt: vault_calls.append({"role": role, "jwt": jwt})
                )
            )
            self.secrets = types.SimpleNamespace(
                kv=types.SimpleNamespace(
                    v2=types.SimpleNamespace(
                        read_secret_version=lambda *, path, mount_point: {
                            "data": {"data": {"DPF_VAULT_HYDRATED": "yes"}}
                        }
                    )
                )
            )

    fake_hvac.Client = _FakeHvacClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hvac", fake_hvac)
    monkeypatch.setenv("DPF_SECRET_PROVIDER", "vault")
    monkeypatch.delenv("VAULT_ADDR", raising=False)
    monkeypatch.delenv("DPF_VAULT_ADDR", raising=False)
    with pytest.raises(RuntimeError, match="VAULT_ADDR"):
        ns["_load_secret_provider"]("databricks")
    monkeypatch.setenv("DPF_VAULT_ADDR", "https://vault.internal:8200")
    monkeypatch.setenv("DPF_VAULT_SECRET_PATH", "dpf/prod")
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    monkeypatch.delenv("DPF_VAULT_TOKEN", raising=False)
    monkeypatch.setenv("DPF_VAULT_ROLE", "dpf-prod")
    monkeypatch.setenv("DPF_VAULT_JWT", "jwt-abc")
    assert ns["_load_secret_provider"]("databricks") == {"DPF_VAULT_HYDRATED": "yes"}
    assert {"role": "dpf-prod", "jwt": "jwt-abc"} in vault_calls

    monkeypatch.setenv("DPF_SECRET_PROVIDER", "bad_backend")
    with pytest.raises(ValueError, match="Unsupported DPF_SECRET_PROVIDER"):
        ns["_load_secret_provider"]("databricks")
    monkeypatch.setenv("DPF_SECRET_PROVIDER", "env")

    # 4. Snowflake key-pair & OIDC auth in export/pipeline.py + ingest/pipeline.py secret hook
    _, _, sf_ns, _ = _build_export_pipeline_module(
        tmp_path / "sf_auth",
        monkeypatch,
        prod_engine="snowflake",
        targets=[{"name": "out", "fromMart": "mart_invoices"}],
    )
    sf_calls: list[dict[str, Any]] = []

    class _FakeSfAuthCursorOnce:
        description = [("id",)]

        def __enter__(self) -> _FakeSfAuthCursorOnce:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> None:
            return None

        def fetchmany(self, size: int = 10000) -> list[tuple[Any, ...]]:
            if getattr(self, "_done", False):
                return []
            self._done = True
            return [("sf_auth_1",)]

    class _FakeSfAuthConn:
        def __enter__(self) -> _FakeSfAuthConn:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def cursor(self) -> _FakeSfAuthCursorOnce:
            return _FakeSfAuthCursorOnce()

    fake_sf = types.ModuleType("snowflake")
    fake_sf_conn = types.ModuleType("snowflake.connector")
    fake_sf_conn.connect = lambda **kw: (sf_calls.append(kw), _FakeSfAuthConn())[1]  # type: ignore[attr-defined]
    fake_sf.connector = fake_sf_conn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", fake_sf)
    monkeypatch.setitem(sys.modules, "snowflake.connector", fake_sf_conn)

    monkeypatch.setenv("DPF_ENV", "prod")
    monkeypatch.setenv("DPF_SNOWFLAKE_ACCOUNT", "acct")
    monkeypatch.setenv("DPF_SNOWFLAKE_USER", "usr")
    monkeypatch.setenv("DPF_SNOWFLAKE_PRIVATE_KEY_PATH", "/keys/rsa_key.p8")
    monkeypatch.setenv("DPF_SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "pass")
    assert list(sf_ns["read_mart_invoices"]()) == [{"id": "sf_auth_1"}]
    assert sf_calls[-1]["private_key_file"] == "/keys/rsa_key.p8"
    assert sf_calls[-1]["private_key_file_pwd"] == "pass"

    monkeypatch.delenv("DPF_SNOWFLAKE_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setenv("DPF_SNOWFLAKE_PRIVATE_KEY", "PEM_BODY")
    list(sf_ns["read_mart_invoices"]())
    assert sf_calls[-1]["private_key"] == "PEM_BODY"

    monkeypatch.delenv("DPF_SNOWFLAKE_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("DPF_SNOWFLAKE_AUTHENTICATOR", "oauth")
    monkeypatch.setenv("DPF_SNOWFLAKE_TOKEN", "oidc_tok")
    list(sf_ns["read_mart_invoices"]())
    assert sf_calls[-1]["authenticator"] == "oauth"
    assert sf_calls[-1]["token"] == "oidc_tok"


@pytest.mark.parametrize(
    ("prod_engine", "state_backend", "expected"),
    [
        ("snowflake", "auto", ["sqlmesh[snowflake]>=0.140.0"]),
        ("bigquery", "auto", ["sqlmesh[bigquery]>=0.140.0"]),
        ("postgres", "auto", ["sqlmesh[postgres]>=0.140.0"]),
        ("motherduck", "auto", []),
        ("databricks", "auto", ["sqlmesh[databricks]>=0.140.0", "sqlmesh[postgres]>=0.140.0"]),
        ("snowflake", "postgres", ["sqlmesh[snowflake]>=0.140.0", "sqlmesh[postgres]>=0.140.0"]),
        ("postgres", "postgres", ["sqlmesh[postgres]>=0.140.0"]),
        ("motherduck", "postgres", ["sqlmesh[postgres]>=0.140.0"]),
        ("snowflake", "engine", ["sqlmesh[snowflake]>=0.140.0"]),
        ("motherduck", "engine", []),
    ],
)
def test_sqlmesh_prod_dependencies_unit(
    prod_engine: str, state_backend: str, expected: list[str]
) -> None:
    assert sqlmesh_prod_dependencies(prod_engine, state_backend=state_backend) == expected


@pytest.mark.parametrize(
    "prod_engine", ["snowflake", "bigquery", "postgres", "motherduck", "databricks"]
)
def test_sqlmesh_config_prod_state_connection_and_dialect_across_engines(
    tmp_path: Path, cli_runner: CliRunner, prod_engine: str
) -> None:
    from jinja2 import Environment, StrictUndefined

    repo = tmp_path / f"repo_{prod_engine}"
    assert (
        cli_runner.invoke(
            main, ["init", "acme", "--path", str(repo), "--prod-engine", prod_engine]
        ).exit_code
        == 0
    )
    assert (
        cli_runner.invoke(
            main, ["product", "add", "billing/invoices", "--path", str(repo)]
        ).exit_code
        == 0
    )

    cfg_raw = (
        repo / "products" / "billing" / "invoices" / "transform" / "config.yaml"
    ).read_text(encoding="utf-8")

    def _render_cfg(raw: str, env_overrides: dict[str, str]) -> dict[str, Any]:
        jenv = Environment(undefined=StrictUndefined)
        jenv.globals["env_var"] = lambda k, d="", _o=env_overrides: _o.get(k, d)
        return yaml.safe_load(jenv.from_string(raw).render())

    # 1. DPF_ENV=local omits prod gateway completely
    local_cfg = _render_cfg(cfg_raw, {})
    assert local_cfg["default_gateway"] == "local"
    assert "local" in local_cfg["gateways"]
    assert "prod" not in local_cfg["gateways"]
    assert local_cfg["model_defaults"]["dialect"] == "duckdb"

    # 2. DPF_ENV=prod default ('auto') sets valid state_connection per engine
    prod_cfg = _render_cfg(cfg_raw, {"DPF_ENV": "prod", "DPF_PG_SSLMODE": "require"})
    assert prod_cfg["default_gateway"] == "prod"
    prod_gw = prod_cfg["gateways"]["prod"]
    assert prod_gw["connection"]["type"] == prod_engine
    expected_auto_state_type = "postgres" if prod_engine == "databricks" else prod_engine
    assert prod_gw["state_connection"]["type"] == expected_auto_state_type
    assert "state_schema" not in prod_gw

    # 3. DPF_SQLMESH_STATE_URL variants (Postgres, IPv6, DuckDB, MotherDuck)
    pg_url_cfg = _render_cfg(
        cfg_raw,
        {
            "DPF_ENV": "prod",
            "DPF_SQLMESH_STATE_URL": (
                "postgresql://sqlmesh:s3cr3t@state.internal:5433/mesh_state"
                "?sslmode=require&connect_timeout=5"
            ),
            "DPF_SQLMESH_STATE_SCHEMA": "mesh_meta",
        },
    )
    assert pg_url_cfg["gateways"]["prod"]["state_connection"] == {
        "type": "postgres",
        "host": "state.internal",
        "port": 5433,
        "user": "sqlmesh",
        "password": "s3cr3t",
        "database": "mesh_state",
        "sslmode": "require",
    }
    assert pg_url_cfg["gateways"]["prod"]["state_schema"] == "mesh_meta"

    special_url_cfg = _render_cfg(
        cfg_raw,
        {
            "DPF_ENV": "prod",
            "DPF_SQLMESH_STATE_URL": "postgres://user:p@ss:word@db.example.com/state_db",
        },
    )
    assert special_url_cfg["gateways"]["prod"]["state_connection"] == {
        "type": "postgres",
        "host": "db.example.com",
        "port": 5432,
        "user": "user",
        "password": "p@ss:word",
        "database": "state_db",
    }

    ipv6_cfg = _render_cfg(
        cfg_raw,
        {"DPF_ENV": "prod", "DPF_SQLMESH_STATE_URL": "postgresql://[::1]:5434/ipv6_state"},
    )
    assert ipv6_cfg["gateways"]["prod"]["state_connection"] == {
        "type": "postgres",
        "host": "::1",
        "port": 5434,
        "user": "",
        "password": "",
        "database": "ipv6_state",
    }
    ipv6_default_cfg = _render_cfg(
        cfg_raw,
        {"DPF_ENV": "prod", "DPF_SQLMESH_STATE_URL": "postgresql://[::1]/ipv6_default"},
    )
    assert ipv6_default_cfg["gateways"]["prod"]["state_connection"]["port"] == 5432

    duck_file_cfg = _render_cfg(
        cfg_raw,
        {"DPF_ENV": "prod", "DPF_SQLMESH_STATE_URL": "duckdb:///var/lib/sqlmesh/state.duckdb"},
    )
    assert duck_file_cfg["gateways"]["prod"]["state_connection"] == {
        "type": "duckdb",
        "database": "/var/lib/sqlmesh/state.duckdb",
    }
    duck_mem_cfg = _render_cfg(
        cfg_raw,
        {"DPF_ENV": "prod", "DPF_SQLMESH_STATE_URL": "duckdb://:memory:"},
    )
    assert duck_mem_cfg["gateways"]["prod"]["state_connection"] == {"type": "duckdb"}

    md_cfg = _render_cfg(
        cfg_raw,
        {
            "DPF_ENV": "prod",
            "DPF_SQLMESH_STATE_URL": "md:sqlmesh_state",
            "DPF_MOTHERDUCK_TOKEN": "md_tok",
        },
    )
    assert md_cfg["gateways"]["prod"]["state_connection"] == {
        "type": "motherduck",
        "database": "md:sqlmesh_state",
        "token": "md_tok",
    }

    # 4. DPF_SQLMESH_STATE_HOST discrete env vars
    host_cfg = _render_cfg(
        cfg_raw,
        {
            "DPF_ENV": "prod",
            "DPF_SQLMESH_STATE_HOST": "state.pg.internal",
            "DPF_SQLMESH_STATE_PORT": "5439",
            "DPF_SQLMESH_STATE_USER": "state_u",
            "DPF_SQLMESH_STATE_PASSWORD": "pw",
            "DPF_SQLMESH_STATE_DATABASE": "state_db",
            "DPF_SQLMESH_STATE_SSLMODE": "verify-full",
        },
    )
    assert host_cfg["gateways"]["prod"]["state_connection"] == {
        "type": "postgres",
        "host": "state.pg.internal",
        "port": 5439,
        "user": "state_u",
        "password": "pw",
        "database": "state_db",
        "sslmode": "verify-full",
    }

    # 5. sqlmeshStateBackend: postgres + sqlmeshStateSchema in platform.yaml
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["defaults"]["sqlmeshStateBackend"] = "postgres"
    plat["defaults"]["sqlmeshStateSchema"] = "platform_state"
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert cli_runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    pg_backend_raw = (
        repo / "products" / "billing" / "invoices" / "transform" / "config.yaml"
    ).read_text(encoding="utf-8")
    pg_backend_cfg = _render_cfg(
        pg_backend_raw, {"DPF_ENV": "prod", "DPF_PG_HOST": "pg.prod", "DPF_PG_SSLMODE": "require"}
    )
    assert pg_backend_cfg["gateways"]["prod"]["state_connection"]["type"] == "postgres"
    assert pg_backend_cfg["gateways"]["prod"]["state_connection"]["host"] == "pg.prod"
    assert pg_backend_cfg["gateways"]["prod"]["state_connection"]["sslmode"] == "require"
    assert pg_backend_cfg["gateways"]["prod"]["state_schema"] == "platform_state"

    member_prod = tomllib.loads(
        (repo / "products" / "billing" / "invoices" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["optional-dependencies"]["prod"]
    assert "sqlmesh[postgres]>=0.140.0" in member_prod

    # 6. sqlmeshStateBackend: engine (for non-databricks engines)
    if prod_engine != "databricks":
        plat["defaults"]["sqlmeshStateBackend"] = "engine"
        plat["defaults"]["sqlmeshStateSchema"] = None
        plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
        assert cli_runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
        eng_raw = (
            repo / "products" / "billing" / "invoices" / "transform" / "config.yaml"
        ).read_text(encoding="utf-8")
        eng_cfg = _render_cfg(
            eng_raw,
            {"DPF_ENV": "prod", "DPF_SQLMESH_STATE_URL": "postgresql://ignored/db"},
        )
        assert eng_cfg["gateways"]["prod"]["state_connection"]["type"] == prod_engine

    # 7. SQLMesh dialect transpilation compatibility check (if sqlglot installed)
    import importlib.util

    if importlib.util.find_spec("sqlglot") is not None:
        import sqlglot

        stg_sql = (
            repo
            / "products"
            / "billing"
            / "invoices"
            / "transform"
            / "models"
            / "staging"
            / "stg_invoices.sql"
        ).read_text(encoding="utf-8")
        select_sql = "SELECT " + stg_sql.split("SELECT", 1)[1]
        target_dialect = "duckdb" if prod_engine == "motherduck" else prod_engine
        transpiled = sqlglot.transpile(select_sql, read="duckdb", write=target_dialect)
        assert len(transpiled) == 1 and "sample_value" in transpiled[0]


@pytest.mark.parametrize(
    ("prod_engine", "expected_root_prod"),
    [
        (
            "snowflake",
            [
                "dlt[snowflake]>=1.4.0",
                "sqlmesh[snowflake]>=0.140.0",
                "dbt-snowflake>=1.8.0",
            ],
        ),
        (
            "bigquery",
            [
                "dlt[bigquery]>=1.4.0",
                "sqlmesh[bigquery]>=0.140.0",
                "dbt-bigquery>=1.8.0",
            ],
        ),
        (
            "postgres",
            [
                "dlt[postgres]>=1.4.0",
                "sqlmesh[postgres]>=0.140.0",
                "dbt-postgres>=1.8.0",
            ],
        ),
        ("motherduck", []),
        (
            "databricks",
            [
                "dlt[databricks]>=1.4.0",
                "sqlmesh[databricks]>=0.140.0",
                "sqlmesh[postgres]>=0.140.0",
                "dbt-databricks>=1.8.0",
            ],
        ),
    ],
)
def test_root_pyproject_aggregates_workspace_prod_dependency_group(
    tmp_path: Path,
    cli_runner: CliRunner,
    prod_engine: str,
    expected_root_prod: list[str],
) -> None:
    repo = tmp_path / f"ws_{prod_engine}"
    assert (
        cli_runner.invoke(
            main,
            [
                "init",
                "acme",
                "--path",
                str(repo),
                "--prod-engine",
                prod_engine,
                "--transform-engine",
                "both",
            ],
        ).exit_code
        == 0
    )
    assert (
        cli_runner.invoke(
            main, ["product", "add", "billing/invoices", "--path", str(repo)]
        ).exit_code
        == 0
    )
    assert (
        cli_runner.invoke(
            main,
            ["product", "add", "sales/orders", "--transform-engine", "dbt", "--path", str(repo)],
        ).exit_code
        == 0
    )
    # Add an unmanaged product whose prod deps must NOT leak into root [dependency-groups].prod
    legacy_dir = _write_manifest(
        repo,
        "core",
        "legacy",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "managed": False,
            "metadata": {"name": "legacy", "domain": "core", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "export": {
                    "provider": "dlt",
                    "targets": [
                        {"name": "s3_out", "fromMart": "mart_legacy", "destination": "s3"}
                    ],
                }
            },
        },
    )
    assert legacy_dir.is_dir()
    assert cli_runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert root_toml["project"]["dependencies"] == []
    assert root_toml["tool"]["uv"]["package"] is False
    dep_groups = root_toml["dependency-groups"]
    if expected_root_prod:
        assert dep_groups["prod"] == expected_root_prod
    else:
        assert "prod" not in dep_groups

    # Enabling sqlmeshStateBackend=postgres under motherduck adds sqlmesh[postgres] to root & member
    if prod_engine == "motherduck":
        plat_path = repo / "platform.yaml"
        plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
        plat["defaults"]["sqlmeshStateBackend"] = "postgres"
        plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
        assert cli_runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
        md_root = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
        assert md_root["dependency-groups"]["prod"] == ["sqlmesh[postgres]>=0.140.0"]
