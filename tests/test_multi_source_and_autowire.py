from __future__ import annotations

import ast
import sys
import types
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.engine import resolve_workspace
from dpf.models import DataProduct, IngestionCapability, LoadedProduct, PlatformConfig


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def test_ingestion_capability_multi_source_validation() -> None:
    single = IngestionCapability.model_validate(
        {"source": {"name": "stripe", "resources": ["invoices"]}}
    )
    assert [s.name for s in single.all_sources] == ["stripe"]
    assert single.all_resources == ["invoices"]

    multi = IngestionCapability.model_validate(
        {
            "sources": [
                {"type": "verified", "name": "stripe", "resources": ["invoices", "customers"]},
                {"type": "custom", "name": "erp", "resources": ["ledger_entries"]},
            ]
        }
    )
    assert [s.name for s in multi.all_sources] == ["stripe", "erp"]
    assert multi.all_resources == ["invoices", "customers", "ledger_entries"]

    with pytest.raises(ValueError, match="cannot specify both"):
        IngestionCapability.model_validate(
            {
                "source": {"name": "a", "resources": ["t1"]},
                "sources": [{"name": "b", "resources": ["t2"]}],
            }
        )

    with pytest.raises(ValueError, match="requires either 'source' or non-empty 'sources'"):
        IngestionCapability.model_validate({})

    with pytest.raises(ValueError, match="Duplicate ingestion resource 'invoices'"):
        IngestionCapability.model_validate(
            {
                "sources": [
                    {"name": "stripe", "resources": ["invoices"]},
                    {"name": "erp", "resources": ["invoices"]},
                ]
            }
        )


def test_mixed_multi_source_ingestion_and_per_resource_staging_sqlmesh_and_dbt(
    tmp_path: Path,
) -> None:
    platform = PlatformConfig.model_validate(
        {
            "metadata": {"name": "acme"},
            "providers": {"transformation": {"allowed": ["sqlmesh", "dbt"], "default": "sqlmesh"}},
        }
    )

    def _manifest(transform_provider: str) -> DataProduct:
        return DataProduct.model_validate(
            {
                "metadata": {
                    "name": "ledger",
                    "domain": "fin",
                    "owner": "fin@acme.com",
                    "tags": ["core"],
                },
                "capabilities": {
                    "ingestion": {
                        "provider": "dlt",
                        "sources": [
                            {
                                "type": "custom",
                                "name": "erp",
                                "resources": ["journal_lines", "accounts"],
                                "primaryKey": "id",
                            },
                            {
                                "type": "verified",
                                "name": "stripe",
                                "resources": ["payouts"],
                            },
                        ],
                    },
                    "transformation": {
                        "provider": transform_provider,
                        "marts": [
                            {
                                "name": "mart_ledger",
                                "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                            }
                        ],
                    },
                },
            }
        )

    for engine in ("sqlmesh", "dbt"):
        wir, specs = resolve_workspace(
            platform,
            [LoadedProduct(manifest=_manifest(engine), path=Path("products/fin/ledger"))],
        )
        pir = wir.products[0]
        assert len(pir.exposed_datasets) == 2
        assert pir.exposed_datasets[0].table_names == ["journal_lines", "accounts"]
        assert pir.exposed_datasets[1].table_names == ["payouts"]

        by_path = {s.relative_path.as_posix(): s.content for s in specs}
        for table in ("journal_lines", "accounts", "payouts"):
            assert f"products/fin/ledger/transform/models/staging/stg_{table}.sql" in by_path

        mart_sql = by_path["products/fin/ledger/transform/models/marts/mart_ledger.sql"]
        if engine == "sqlmesh":
            assert "FROM fin_ledger.stg_journal_lines" in mart_sql
            ext = by_path["products/fin/ledger/transform/external_models.yaml"]
            assert "raw_fin_ledger.journal_lines" in ext
            assert "raw_fin_ledger.payouts" in ext
        else:
            assert "{{ ref('stg_journal_lines') }}" in mart_sql
            sources_yml = by_path["products/fin/ledger/transform/models/sources.yml"]
            assert "name: journal_lines" in sources_yml
            assert "name: payouts" in sources_yml


def test_adding_new_resource_autowires_registry_and_preserves_existing_scaffolds(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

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
                    "sources": [
                        {
                            "type": "custom",
                            "name": "erp",
                            "resources": ["invoices"],
                            "primaryKey": "id",
                        },
                        {
                            "type": "verified",
                            "name": "stripe_verified",
                            "resources": ["charges"],
                        },
                    ],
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
            },
        },
    )

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    prod_dir = repo / "products" / "billing" / "invoices"
    inv_res_py = prod_dir / "ingest" / "resources" / "invoices.py"
    inv_stg_sql = prod_dir / "transform" / "models" / "staging" / "stg_invoices.sql"
    assert inv_res_py.is_file()
    assert (prod_dir / "ingest" / "registry.py").is_file()
    assert (prod_dir / "ingest" / "source.py").is_file()
    assert inv_stg_sql.is_file()
    assert (prod_dir / "transform" / "models" / "staging" / "stg_charges.sql").is_file()

    # Domain engineer customizes invoices resource & staging SQL
    inv_res_py.write_text(
        "import dlt\n\n@dlt.resource(name='invoices')\ndef invoices_resource():\n"
        "    yield {'id': 'custom_inv'}\n",
        encoding="utf-8",
    )
    inv_stg_sql.write_text("-- custom staging SQL\nSELECT id FROM raw_billing_invoices.invoices\n")

    # Add a new resource `credit_notes` to the custom source
    manifest_path = prod_dir / "data-product.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["capabilities"]["ingestion"]["sources"][0]["resources"].append("credit_notes")
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    # Existing custom edits are preserved; new resource + staging SQL + registry are wired
    assert "custom_inv" in inv_res_py.read_text(encoding="utf-8")
    assert "custom staging SQL" in inv_stg_sql.read_text(encoding="utf-8")
    assert (prod_dir / "ingest" / "resources" / "credit_notes.py").is_file()
    assert (prod_dir / "transform" / "models" / "staging" / "stg_credit_notes.sql").is_file()
    registry_code = (prod_dir / "ingest" / "registry.py").read_text(encoding="utf-8")
    assert "credit_notes_resource" in registry_code
    assert "invoices_resource" in registry_code

    ext_models = (prod_dir / "transform" / "external_models.yaml").read_text(encoding="utf-8")
    assert "raw_billing_invoices.credit_notes" in ext_models

    # Verify dpf status shows flattened resources & sources list
    info_res = runner.invoke(main, ["status", "billing/invoices", "--json", "--path", str(repo)])
    assert info_res.exit_code == 0
    import json

    ing_info = json.loads(info_res.output)["capabilities"]["ingestion"]
    assert ing_info["resources"] == ["invoices", "credit_notes", "charges"]
    assert len(ing_info["sources"]) == 2

    # Execute generated ingest/pipeline.py build_resources() with stub dlt & verified module
    pipeline_code = (prod_dir / "ingest" / "pipeline.py").read_text(encoding="utf-8")
    ast.parse(pipeline_code, filename="pipeline.py")

    fake_dlt = types.ModuleType("dlt")
    fake_dlt.resource = lambda **kw: (lambda fn: (lambda: {"resource": kw["name"], "fn": fn}))  # type: ignore[attr-defined]
    fake_stripe = types.ModuleType("stripe_verified")

    class _FakeSource:
        def with_resources(self, *names: str):
            return {"verified": list(names)}

    fake_stripe.source = lambda: _FakeSource()  # type: ignore[attr-defined]

    sys.modules["dlt"] = fake_dlt
    sys.modules["stripe_verified"] = fake_stripe
    sys.path.insert(0, str(prod_dir))
    try:
        ns: dict = {"__file__": str(prod_dir / "ingest" / "pipeline.py")}
        exec(compile(pipeline_code, "pipeline.py", "exec"), ns)
        built = ns["build_resources"]()
        assert len(built) == 3
        assert built[2] == {"verified": ["charges"]}
    finally:
        if str(prod_dir) in sys.path:
            sys.path.remove(str(prod_dir))
        for mod_name in list(sys.modules):
            if mod_name == "ingest" or mod_name.startswith("ingest."):
                sys.modules.pop(mod_name, None)
        sys.modules.pop("stripe_verified", None)
        sys.modules.pop("dlt", None)
