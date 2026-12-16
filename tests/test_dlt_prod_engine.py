from __future__ import annotations

import ast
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
from dpf.providers.dlt import DltExportProvider, DltIngestionProvider, dlt_prod_dependencies
from dpf.providers.sqlmesh import SqlmeshTransformationProvider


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
    assert dlt_prod_dependencies("postgres", ["postgres", "s3", "gcs", "filesystem"]) == [
        "dlt[postgres]>=1.4.0",
        "dlt[s3]>=1.4.0",
        "dlt[gs]>=1.4.0",
    ]
    assert dlt_prod_dependencies("motherduck", ["s3", "gcs", "webhook", "custom"]) == [
        "dlt[s3]>=1.4.0",
        "dlt[gs]>=1.4.0",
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
    for engine in ("snowflake", "bigquery", "postgres", "motherduck"):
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
    }

    class _FakeRel:
        def __init__(self) -> None:
            self.description = [(c,) for c in state["cols"]]

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(state["rows"])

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

        def __enter__(self) -> _FakePgCursor:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> None:
            state["pg_query"] = query

        def fetchall(self) -> list[tuple[Any, ...]]:
            return [("pg_1", 99)]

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

        def __enter__(self) -> _FakeSfCursor:
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

        def execute(self, query: str) -> None:
            return None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return [("sf_1", 7)]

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
            return types.SimpleNamespace(result=lambda: _FakeBqRowsIter())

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
