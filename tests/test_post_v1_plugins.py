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
from dpf.models import (
    DataProduct,
    LoadedProduct,
    PlatformConfig,
)
from dpf.plugins import (
    BI_GROUP,
    POLICY_GROUP,
    WORKSPACE_GROUP,
    list_registered_providers,
    load_policy_rules,
    load_product_providers,
    load_workspace_providers,
)
from dpf.policy import validate_workspace
from dpf.providers.bi import StreamlitBiProvider


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def test_plugins_cli_and_external_bi_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    res = runner.invoke(main, ["plugins"])
    assert res.exit_code == 0, res.output
    assert "dpf.providers.bi" in res.output
    assert "streamlit" in res.output
    assert "dagster" in res.output
    assert "catalog" in res.output

    class _EvidenceBiProvider:
        name = "evidence"

        def resolve(self, platform: PlatformConfig, product_ir: ProductIR) -> list[FileSpec]:
            return [FileSpec(Path("bi/evidence.md"), "# Evidence", FileOwnership.SCAFFOLD)]

    class _FakeDist:
        name = "dpf-plugin-evidence"

    class _FakeEP:
        dist = _FakeDist()

        def load(self):
            return _EvidenceBiProvider

    def fake_entry_points(*, group: str):
        return [_FakeEP()] if group == BI_GROUP else []

    monkeypatch.setattr("dpf.plugins.metadata.entry_points", fake_entry_points)
    providers = load_product_providers()
    assert any(p.name == "evidence" for p in providers)
    listed = list_registered_providers()
    assert any(
        p.group == BI_GROUP
        and p.name == "evidence"
        and p.source == "entry_point:dpf-plugin-evidence"
        for p in listed
    )


@pytest.mark.parametrize("dpf_first", [True, False])
@pytest.mark.parametrize(
    ("group", "plugin_name", "loader"),
    [
        (BI_GROUP, "streamlit", load_product_providers),
        (WORKSPACE_GROUP, "catalog", load_workspace_providers),
        (POLICY_GROUP, "capability_fitness", load_policy_rules),
    ],
)
def test_external_entry_point_overrides_builtin_deterministically(
    monkeypatch: pytest.MonkeyPatch,
    dpf_first: bool,
    group: str,
    plugin_name: str,
    loader: object,
) -> None:
    class _OverridePlugin:
        name = plugin_name

    class _FakeDist:
        def __init__(self, name: str) -> None:
            self.name = name

    class _BuiltinEP:
        name = plugin_name
        dist = _FakeDist("dpf")

        def load(self) -> object:
            raise AssertionError("dpf built-in entry point should not be loaded")

    class _ExternalEP:
        name = plugin_name
        dist = _FakeDist("acme-dpf-overrides")

        def load(self) -> object:
            return _OverridePlugin

    eps = [_BuiltinEP(), _ExternalEP()] if dpf_first else [_ExternalEP(), _BuiltinEP()]
    target_group = group

    def _fake_entry_points(*, group: str) -> list[object]:
        return eps if group == target_group else []

    monkeypatch.setattr("dpf.plugins.metadata.entry_points", _fake_entry_points)

    loaded = loader()  # type: ignore[operator]
    matched = [item for item in loaded if item.name == plugin_name]
    assert len(matched) == 1
    assert isinstance(matched[0], _OverridePlugin)

    listed = list_registered_providers()
    assert any(
        p.group == target_group
        and p.name == plugin_name
        and p.source == "entry_point:acme-dpf-overrides"
        for p in listed
    )


@pytest.mark.parametrize("dpf_first", [True, False])
def test_nameless_dpf_entry_point_does_not_overwrite_distless_external(
    monkeypatch: pytest.MonkeyPatch,
    dpf_first: bool,
) -> None:
    class _DpfPlugin:
        name = "capability_fitness"

    class _ExternalPlugin:
        name = "capability_fitness"

    class _DpfDist:
        name = "dpf"

    class _NamelessDpfEP:
        name = None
        dist = _DpfDist()

        def load(self) -> object:
            return _DpfPlugin

    class _DistlessExternalEP:
        name = "capability_fitness"
        dist = None

        def load(self) -> object:
            return _ExternalPlugin

    eps = (
        [_NamelessDpfEP(), _DistlessExternalEP()]
        if dpf_first
        else [_DistlessExternalEP(), _NamelessDpfEP()]
    )

    monkeypatch.setattr(
        "dpf.plugins.metadata.entry_points",
        lambda *, group: eps if group == POLICY_GROUP else [],
    )

    rules = load_policy_rules()
    cap_rule = next(r for r in rules if r.name == "capability_fitness")
    assert isinstance(cap_rule, _ExternalPlugin)

    listed = list_registered_providers()
    assert any(
        p.group == POLICY_GROUP
        and p.name == "capability_fitness"
        and p.source == "entry_point:external"
        for p in listed
    )


def test_bi_policy_and_provider_edge_cases() -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {"bi": {"allowed": ["streamlit"], "default": "streamlit"}},
        }
    )
    bad_provider = DataProduct.model_validate(
        {
            "metadata": {"name": "dash", "domain": "bi", "owner": "bi@acme.com", "tags": ["bi"]},
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {"bi": {"provider": "evidence"}},
        }
    )
    orphan_bi = DataProduct.model_validate(
        {
            "metadata": {"name": "empty", "domain": "bi", "owner": "bi@acme.com", "tags": ["bi"]},
            "capabilities": {"bi": {"provider": "streamlit"}},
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

    violations = validate_workspace(
        platform,
        [
            LoadedProduct(manifest=upstream, path=Path("products/billing/invoices")),
            LoadedProduct(manifest=bad_provider, path=Path("products/bi/dash")),
            LoadedProduct(manifest=orphan_bi, path=Path("products/bi/empty")),
        ],
    )
    msgs = [(v.scope, v.message) for v in violations]
    assert (
        "bi/dash",
        "BI provider 'evidence' not in allowed list ['streamlit']",
    ) in msgs
    assert any(
        scope == "bi/empty" and "requires at least one consumed mart" in msg
        for scope, msg in msgs
    )

    # Non-matching provider returns []
    pir = ProductIR(
        manifest=bad_provider,
        product_path=Path("products/bi/dash"),
        consumed_marts=[
            ExposedMart(schema_name="billing_invoices", name="mart_invoices"),
            ExposedMart(schema_name="billing_invoices", name="mart_invoices"),
        ],
    )
    assert StreamlitBiProvider().resolve(platform, pir) == []


def test_consumer_only_streamlit_bi_dagster_and_catalog_end_to_end(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    # Enable opt-in Dagster & Catalog horizontal workspace extensions
    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["generateDagster"] = True
    plat["policies"]["generateCatalog"] = True
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    # 1. Upstream product with ingestion + transformation (2 marts) + local BI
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
                    "schedule": "0 * * * *",
                },
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_monthly_revenue",
                            "contract": {
                                "uniqueKey": ["month"],
                                "notNull": ["month", "revenue"],
                            },
                        },
                        {
                            "name": "mart_invoice_counts",
                            "contract": {"uniqueKey": ["month"], "notNull": ["month"]},
                        },
                    ],
                },
                "bi": {"provider": "streamlit"},
            },
        },
    )

    # 2. Consumer-only BI product (consumes two marts from billing/invoices, no ingest/transform)
    _write_manifest(
        repo,
        "analytics",
        "dashboard",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "dashboard",
                "domain": "analytics",
                "owner": "@acme/analytics",
                "tags": ["bi"],
            },
            "consumes": [
                "billing/invoices.mart_monthly_revenue",
                "billing/invoices.mart_invoice_counts",
            ],
            "capabilities": {
                "bi": {
                    "provider": "streamlit",
                    "title": "Executive Revenue",
                    "port": 8502,
                }
            },
        },
    )

    # 3. Ejected (managed: false) product omitted from Dagster defs, kept in catalog
    _write_manifest(
        repo,
        "legacy",
        "events",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "managed": False,
            "metadata": {
                "name": "events",
                "domain": "legacy",
                "owner": "@acme/legacy",
                "tags": ["legacy"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "events", "resources": ["events"]},
                }
            },
        },
    )

    sync_res = runner.invoke(main, ["sync", "--path", str(repo)])
    assert sync_res.exit_code == 0, sync_res.output
    check_res = runner.invoke(main, ["check", "--path", str(repo)])
    assert check_res.exit_code == 0, check_res.output

    # Verify status reports bi:streamlit capability
    status_res = runner.invoke(main, ["status", "--path", str(repo), "--json"])
    assert status_res.exit_code == 0, status_res.output
    status_data = json.loads(status_res.output)
    dash_row = next(r for r in status_data["products"] if r["product"] == "analytics/dashboard")
    assert dash_row["capabilities"] == ["bi:streamlit"]

    # Verify consumer-only Streamlit BI outputs & deps
    dash_dir = repo / "products" / "analytics" / "dashboard"
    marts_py = (dash_dir / "bi" / "dpf_marts.py").read_text(encoding="utf-8")
    app_py = (dash_dir / "bi" / "app.py").read_text(encoding="utf-8")
    ast.parse(marts_py, filename="dpf_marts.py")
    ast.parse(app_py, filename="app.py")
    assert "products/billing/invoices/local_data/warehouse.duckdb" in marts_py
    assert "parents[4]" not in marts_py
    assert "STREAMLIT_PORT = 8502" in marts_py
    assert "Executive Revenue" in app_py

    # Execute generated dpf_marts.py with a stub duckdb module (shallow container path)
    fake_duckdb = types.ModuleType("duckdb")
    sys.modules["duckdb"] = fake_duckdb
    try:
        marts_ns: dict = {"__file__": "/app/bi/dpf_marts.py"}
        exec(compile(marts_py, "dpf_marts.py", "exec"), marts_ns)
        assert "billing_invoices.mart_monthly_revenue" in marts_ns["MARTS"]
        assert "billing_invoices.mart_invoice_counts" in marts_ns["MARTS"]
    finally:
        sys.modules.pop("duckdb", None)

    dash_toml = tomllib.loads((dash_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert "streamlit>=1.40.0" in dash_toml["project"]["dependencies"]

    # Verify Dagster definitions syntax, dependency deduplication, schedule, and unmanaged skip
    dagster_py = (repo / "orchestration" / "dagster_definitions.py").read_text(encoding="utf-8")
    ast.parse(dagster_py, filename="dagster_definitions.py")
    assert "billing_invoices" in dagster_py
    assert "analytics_dashboard" in dagster_py
    assert "legacy_events" not in dagster_py
    assert "cron_schedule" in dagster_py

    # Execute generated build_definitions() against a lightweight stub dagster module
    fake_dagster = types.ModuleType("dagster")
    fake_dagster.asset = lambda **kw: (lambda fn: {"fn": fn, **kw})  # type: ignore[attr-defined]
    fake_dagster.define_asset_job = lambda **kw: kw  # type: ignore[attr-defined]
    fake_dagster.ScheduleDefinition = lambda **kw: kw  # type: ignore[attr-defined]
    fake_dagster.Definitions = lambda **kw: kw  # type: ignore[attr-defined]
    sys.modules["dagster"] = fake_dagster
    try:
        ns: dict = {"__file__": str(repo / "orchestration" / "dagster_definitions.py")}
        exec(compile(dagster_py, "dagster_definitions.py", "exec"), ns)
        defs = ns["build_definitions"]()
        assert len(defs["assets"]) == 2
        assert len(defs["schedules"]) == 1
        assert defs["schedules"][0]["cron_schedule"] == "0 * * * *"
        dash_asset = next(a for a in defs["assets"] if a["name"] == "analytics_dashboard")
        assert dash_asset["deps"] == ["billing_invoices"]
    finally:
        sys.modules.pop("dagster", None)

    # Verify Catalog YAML + Markdown lineage
    catalog_yaml = yaml.safe_load((repo / "catalog" / "catalog.yaml").read_text(encoding="utf-8"))
    assert catalog_yaml["platform"]["name"] == "acme"
    assert len(catalog_yaml["products"]) == 3
    assert len(catalog_yaml["lineage"]) == 2

    catalog_md = (repo / "catalog" / "CATALOG.md").read_text(encoding="utf-8")
    assert "```mermaid" in catalog_md
    assert 'billing_invoices -- "mart_monthly_revenue" --> analytics_dashboard' in catalog_md

    # Verify disabling generateDagster + --prune removes orchestration/dagster_definitions.py
    plat["policies"]["generateDagster"] = False
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    prune_res = runner.invoke(main, ["sync", "--prune", "--path", str(repo)])
    assert prune_res.exit_code == 0, prune_res.output
    assert not (repo / "orchestration" / "dagster_definitions.py").exists()
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0
