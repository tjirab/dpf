from __future__ import annotations

import ast
import json
import sys
import tomllib
import types
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.ir import ExposedMart, FileOwnership, FileSpec, ProductIR
from dpf.models import DataProduct, LoadedProduct, PlatformConfig
from dpf.plugins import API_GROUP, list_registered_providers, load_product_providers
from dpf.policy import validate_workspace
from dpf.providers.api import FastApiProvider
from dpf.runner import required_packages_for_product


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def test_plugins_lists_api_and_external_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    res = runner.invoke(main, ["plugins"])
    assert res.exit_code == 0, res.output
    assert "dpf.providers.api" in res.output
    assert "fastapi" in res.output

    class _LitestarApiProvider:
        name = "litestar"

        def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
            return [FileSpec(Path("api/litestar.py"), "# Litestar", FileOwnership.SCAFFOLD)]

    class _FakeDist:
        name = "dpf-plugin-litestar"

    class _FakeEP:
        dist = _FakeDist()

        def load(self):
            return _LitestarApiProvider

    monkeypatch.setattr(
        "dpf.plugins.metadata.entry_points",
        lambda *, group: [_FakeEP()] if group == API_GROUP else [],
    )
    providers = load_product_providers()
    assert any(p.name == "litestar" for p in providers)
    listed = list_registered_providers()
    assert any(
        p.group == API_GROUP
        and p.name == "litestar"
        and p.source == "entry_point:dpf-plugin-litestar"
        for p in listed
    )


def test_api_policy_and_provider_edge_cases() -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {"api": {"allowed": ["fastapi"], "default": "fastapi"}},
        }
    )
    bad_provider = DataProduct.model_validate(
        {
            "metadata": {"name": "svc", "domain": "api", "owner": "api@acme.com", "tags": ["api"]},
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {"api": {"provider": "litestar"}},
        }
    )
    orphan_api = DataProduct.model_validate(
        {
            "metadata": {
                "name": "empty",
                "domain": "api",
                "owner": "api@acme.com",
                "tags": ["api"],
            },
            "capabilities": {"api": {"provider": "fastapi"}},
        }
    )
    upstream = DataProduct.model_validate(
        {
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "bill@acme.com",
                "tags": ["core"],
            },
            "capabilities": {
                "transformation": {
                    "marts": [{"name": "mart_invoices", "contract": {"uniqueKey": ["id"]}}]
                }
            },
        }
    )
    no_api = LoadedProduct(manifest=upstream, path=Path("products/billing/invoices"))

    violations = validate_workspace(
        platform,
        [
            no_api,
            LoadedProduct(manifest=bad_provider, path=Path("products/api/svc")),
            LoadedProduct(manifest=orphan_api, path=Path("products/api/empty")),
        ],
    )
    msgs = [(v.scope, v.message) for v in violations]
    assert (
        "api/svc",
        "API provider 'litestar' not in allowed list ['fastapi']",
    ) in msgs
    assert any(
        scope == "api/empty" and "API capability requires at least one consumed mart" in msg
        for scope, msg in msgs
    )

    # Non-matching or absent API capability returns []
    assert FastApiProvider().resolve(platform, ProductIR(upstream, no_api.path)) == []
    pir = ProductIR(
        manifest=bad_provider,
        product_path=Path("products/api/svc"),
        consumed_marts=[ExposedMart(schema_name="billing_invoices", name="mart_invoices")],
    )
    assert FastApiProvider().resolve(platform, pir) == []


def test_fastapi_provider_end_to_end_cli_status_info_and_prune(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["generateDagster"] = True
    plat["policies"]["generateCatalog"] = True
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    _write_manifest(
        repo,
        "billing",
        "invoices",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "@acme/billing",
                "tags": ["core"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "stripe", "resources": ["invoices"]},
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_invoices",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                },
                "api": {"provider": "fastapi"},
            },
        },
    )

    _write_manifest(
        repo,
        "serving",
        "invoices_api",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "invoices_api",
                "domain": "serving",
                "owner": "@acme/serving",
                "tags": ["api"],
            },
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {
                "api": {
                    "provider": "fastapi",
                    "title": "Invoices Serving API",
                    "port": 8080,
                }
            },
        },
    )

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    # Status, workspace info, product info, and runner required packages include api:fastapi
    status_res = runner.invoke(main, ["status", "--path", str(repo), "--json"])
    assert status_res.exit_code == 0
    serving_row = next(
        r
        for r in json.loads(status_res.output)["products"]
        if r["product"] == "serving/invoices_api"
    )
    assert serving_row["capabilities"] == ["api:fastapi"]

    ws_info_res = runner.invoke(main, ["status", "--platform", "--path", str(repo)])
    assert ws_info_res.exit_code == 0
    assert "Provider (api)" in ws_info_res.output

    prod_info_res = runner.invoke(main, ["status", "serving/invoices_api", "--path", str(repo)])
    assert prod_info_res.exit_code == 0
    assert "api:fastapi (port 8080)" in prod_info_res.output

    prod_info_json = json.loads(
        runner.invoke(
            main, ["status", "serving/invoices_api", "--json", "--path", str(repo)]
        ).output
    )
    assert prod_info_json["capabilities"]["api"] == {
        "provider": "fastapi",
        "title": "Invoices Serving API",
        "port": 8080,
    }

    serving_dir = repo / "products" / "serving" / "invoices_api"
    loaded_serving = LoadedProduct(
        manifest=DataProduct.model_validate(
            yaml.safe_load((serving_dir / "data-product.yaml").read_text(encoding="utf-8"))
        ),
        path=Path("products/serving/invoices_api"),
    )
    assert required_packages_for_product(loaded_serving) == ("fastapi", "uvicorn", "duckdb")

    marts_py = (serving_dir / "api" / "dpf_marts.py").read_text(encoding="utf-8")
    main_py = (serving_dir / "api" / "main.py").read_text(encoding="utf-8")
    ast.parse(marts_py, filename="dpf_marts.py")
    ast.parse(main_py, filename="main.py")
    assert "parents[4]" not in marts_py
    assert "API_PORT = 8080" in marts_py
    assert "Invoices Serving API" in main_py

    # Dependencies in product pyproject.toml
    serving_toml = tomllib.loads((serving_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert "fastapi>=0.115.0" in serving_toml["project"]["dependencies"]
    assert "uvicorn>=0.32.0" in serving_toml["project"]["dependencies"]

    # Execute generated dpf_marts.py and main.py against lightweight stub duckdb & fastapi
    class _FakeRel:
        description = [("id",)]

        def fetchall(self):
            return [("inv_1",)]

    class _FakeConn:
        def __init__(self) -> None:
            self.queries: list[str] = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query: str):
            self.queries.append(query)
            return _FakeRel()

    fake_conn = _FakeConn()
    fake_duckdb = types.ModuleType("duckdb")
    fake_duckdb.connect = lambda *a, **kw: fake_conn  # type: ignore[attr-defined]

    class _FakeHTTPException(Exception):
        def __init__(self, status_code: int, detail: str) -> None:
            self.status_code = status_code
            self.detail = detail
            super().__init__(detail)

    class _FakeFastAPI:
        def __init__(self, **kw) -> None:
            self.kw = kw
            self.routes: dict[str, object] = {}

        def get(self, path: str):
            def _dec(fn):
                self.routes[path] = fn
                return fn

            return _dec

    fake_fastapi = types.ModuleType("fastapi")
    fake_fastapi.FastAPI = _FakeFastAPI  # type: ignore[attr-defined]
    fake_fastapi.HTTPException = _FakeHTTPException  # type: ignore[attr-defined]
    fake_fastapi.Query = lambda default=None, **kw: default  # type: ignore[attr-defined]

    upstream_db = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"
    upstream_db.parent.mkdir(parents=True, exist_ok=True)
    upstream_db.write_text("stub", encoding="utf-8")

    sys.modules["duckdb"] = fake_duckdb
    sys.modules["fastapi"] = fake_fastapi
    fake_api_pkg = types.ModuleType("api")
    sys.modules["api"] = fake_api_pkg
    try:
        marts_mod = types.ModuleType("api.dpf_marts")
        marts_mod.__file__ = str(serving_dir / "api" / "dpf_marts.py")
        exec(compile(marts_py, "dpf_marts.py", "exec"), marts_mod.__dict__)
        sys.modules["api.dpf_marts"] = marts_mod

        assert "billing_invoices.mart_invoices" in marts_mod.MARTS
        cols, rows = marts_mod.load_mart("billing_invoices.mart_invoices", limit=5)
        assert cols == ["id"]
        assert rows == [("inv_1",)]
        assert fake_conn.queries[-1].endswith("LIMIT 5")

        main_ns: dict = {"__file__": str(serving_dir / "api" / "main.py")}
        exec(compile(main_py, "main.py", "exec"), main_ns)
        app = main_ns["app"]
        assert app.routes["/health"]()["status"] == "ok"
        assert "billing_invoices.mart_invoices" in app.routes["/marts"]()["marts"]
        res = app.routes["/marts/{mart_id}"]("billing_invoices.mart_invoices", limit=10)
        assert res["count"] == 1
        assert res["rows"] == [{"id": "inv_1"}]
        with pytest.raises(_FakeHTTPException) as exc_info:
            app.routes["/marts/{mart_id}"]("missing.mart", limit=10)
        assert exc_info.value.status_code == 404
    finally:
        sys.modules.pop("api.dpf_marts", None)
        sys.modules.pop("api", None)
        sys.modules.pop("fastapi", None)
        sys.modules.pop("duckdb", None)

    # Dropping api from billing/invoices + sync --prune removes api/dpf_marts.py cleanly
    bill_manifest = repo / "products" / "billing" / "invoices" / "data-product.yaml"
    bill_data = yaml.safe_load(bill_manifest.read_text(encoding="utf-8"))
    bill_data["capabilities"].pop("api")
    bill_manifest.write_text(yaml.safe_dump(bill_data, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--prune", "--path", str(repo)]).exit_code == 0
    assert not (repo / "products" / "billing" / "invoices" / "api" / "dpf_marts.py").exists()
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0


def test_dpf_marts_container_paths_and_contract_exporter_e2e(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert (
        runner.invoke(
            main,
            [
                "init",
                "acme",
                "--path",
                str(repo),
                "--prod-engine",
                "databricks",
                "--secret-provider",
                "vault",
            ],
        ).exit_code
        == 0
    )

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["generateContracts"] = True
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    _write_manifest(
        repo,
        "billing",
        "invoices",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "invoices",
                "domain": "billing",
                "owner": "@acme/billing",
                "tags": ["core"],
            },
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_invoices",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                },
                "bi": {"provider": "streamlit"},
            },
        },
    )
    _write_manifest(
        repo,
        "serving",
        "invoices_api",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "invoices_api",
                "domain": "serving",
                "owner": "@acme/serving",
                "tags": ["api"],
            },
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {"api": {"provider": "fastapi"}},
        },
    )

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    # Secret provider dependency registered on serving product
    serving_toml = tomllib.loads(
        (repo / "products" / "serving" / "invoices_api" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    assert "hvac>=2.1.0" in serving_toml["project"]["optional-dependencies"]["prod"]

    # Container-safe path resolution with shallow __file__ (no parents[4] IndexError)
    marts_py = (repo / "products" / "serving" / "invoices_api" / "api" / "dpf_marts.py").read_text(
        encoding="utf-8"
    )
    assert "parents[4]" not in marts_py

    class _FakeRel:
        description = [("id",)]

        def fetchall(self):
            return [("c_1",)]

    class _FakeDuckConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query: str):
            return _FakeRel()

    duck_paths: list[str] = []
    fake_duckdb = types.ModuleType("duckdb")
    fake_duckdb.connect = lambda path, **kw: (duck_paths.append(path), _FakeDuckConn())[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "duckdb", fake_duckdb)

    container_ns: dict = {"__file__": "/app/api/dpf_marts.py"}
    exec(compile(marts_py, "dpf_marts.py", "exec"), container_ns)

    # 1. DPF_WORKSPACE_ROOT resolution
    upstream_db = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"
    upstream_db.parent.mkdir(parents=True, exist_ok=True)
    upstream_db.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("DPF_ENV", "local")
    monkeypatch.delenv("DPF_LOCAL_DUCKDB_PATH", raising=False)
    monkeypatch.delenv("DPF_UPSTREAM_BILLING_INVOICES_DUCKDB", raising=False)
    monkeypatch.setenv("DPF_WORKSPACE_ROOT", str(repo))
    cols, rows = container_ns["load_mart"]("billing_invoices.mart_invoices")
    assert cols == ["id"] and rows == [("c_1",)]
    assert duck_paths[-1] == str(upstream_db)

    # 2. DPF_UPSTREAM_<SCHEMA>_DUCKDB override
    custom_up = tmp_path / "custom_up.duckdb"
    custom_up.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("DPF_UPSTREAM_BILLING_INVOICES_DUCKDB", str(custom_up))
    container_ns["load_mart"]("billing_invoices.mart_invoices")
    assert duck_paths[-1] == str(custom_up)

    # 3. Local container fallback (<PRODUCT_ROOT>/local_data/warehouse.duckdb)
    monkeypatch.delenv("DPF_UPSTREAM_BILLING_INVOICES_DUCKDB", raising=False)
    monkeypatch.setenv("DPF_WORKSPACE_ROOT", str(tmp_path / "empty_ws"))
    app_dir = tmp_path / "app"
    local_container_db = app_dir / "local_data" / "warehouse.duckdb"
    local_container_db.parent.mkdir(parents=True, exist_ok=True)
    local_container_db.write_text("stub", encoding="utf-8")
    shallow_ns: dict = {"__file__": str(app_dir / "api" / "dpf_marts.py")}
    exec(compile(marts_py, "dpf_marts.py", "exec"), shallow_ns)
    shallow_ns["load_mart"]("billing_invoices.mart_invoices")
    assert duck_paths[-1] == str(local_container_db)

    # 4. ContractExporterWorkspaceProvider outputs (YAML, JSON Schema, OpenAPI)
    contracts_yaml = yaml.safe_load(
        (repo / "contracts" / "contracts.yaml").read_text(encoding="utf-8")
    )
    assert contracts_yaml["contractVersion"] == "1.0.0"
    assert contracts_yaml["platform"]["prodEngine"] == "databricks"
    assert len(contracts_yaml["marts"]) == 1
    assert contracts_yaml["marts"][0]["id"] == "billing_invoices.mart_invoices"

    schema_file = repo / "contracts" / "schemas" / "billing_invoices.mart_invoices.schema.json"
    schema_json = json.loads(schema_file.read_text(encoding="utf-8"))
    assert schema_json["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema_json["$comment"].startswith("DO NOT EDIT - Managed by dpf")
    assert schema_json["required"] == ["id"]
    assert schema_json["properties"]["id"] == {"type": "string"}

    openapi_yaml = yaml.safe_load(
        (repo / "contracts" / "openapi.yaml").read_text(encoding="utf-8")
    )
    assert openapi_yaml["openapi"] == "3.1.0"
    assert "/marts/billing_invoices.mart_invoices" in openapi_yaml["paths"]
    assert "billing_invoices.mart_invoices" in openapi_yaml["components"]["schemas"]

    # Manual JSON edit triggers checksum mismatch in dpf check
    schema_file.write_text(
        schema_file.read_text(encoding="utf-8").replace('"string"', '"integer"'),
        encoding="utf-8",
    )
    drift_res = runner.invoke(main, ["check", "--path", str(repo)])
    assert drift_res.exit_code != 0
    assert "checksum mismatch" in drift_res.output

    # Disabling generateContracts + sync --prune removes contracts/ cleanly
    plat["policies"]["generateContracts"] = False
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--prune", "--path", str(repo)]).exit_code == 0
    assert not (repo / "contracts").exists()

    # Unit-test SQL type mapping in ContractExporterWorkspaceProvider
    from dpf.ir import WorkspaceIR
    from dpf.providers.extensions import ContractExporterWorkspaceProvider

    plat_obj = PlatformConfig.model_validate(
        {"metadata": {"name": "acme"}, "policies": {"generateContracts": True}}
    )
    dp_types = DataProduct.model_validate(
        {
            "metadata": {"name": "metrics", "domain": "bi", "owner": "@t", "tags": ["a"]},
            "capabilities": {
                "transformation": {
                    "marts": [{"name": "mart_metrics", "contract": {"uniqueKey": ["id"]}}]
                }
            },
        }
    )
    wir = WorkspaceIR(
        platform=plat_obj,
        products=[
            ProductIR(
                manifest=dp_types,
                product_path=Path("products/bi/metrics"),
                exposed_marts=[
                    ExposedMart(
                        schema_name="bi_metrics",
                        name="mart_metrics",
                        unique_key=["id"],
                        not_null=["amount"],
                        columns={
                            "id": "BIGINT",
                            "amount": "DECIMAL(10,2)",
                            "active": "BOOLEAN",
                            "dt": "DATE",
                            "ts": "TIMESTAMP",
                            "label": "TEXT",
                        },
                    )
                ],
            )
        ],
    )
    exported = {
        f.relative_path.as_posix(): f.content
        for f in ContractExporterWorkspaceProvider().resolve(wir)
    }
    typed_schema = json.loads(exported["contracts/schemas/bi_metrics.mart_metrics.schema.json"])
    assert typed_schema["properties"] == {
        "id": {"type": "integer"},
        "amount": {"type": "number"},
        "active": {"type": "boolean"},
        "dt": {"type": "string", "format": "date"},
        "ts": {"type": "string", "format": "date-time"},
        "label": {"type": "string"},
    }

    # plugins command lists contracts provider
    plugins_res = runner.invoke(main, ["plugins", "--json"])
    assert plugins_res.exit_code == 0
    assert any(p["name"] == "contracts" for p in json.loads(plugins_res.output)["plugins"])
