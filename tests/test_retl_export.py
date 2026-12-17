from __future__ import annotations

import ast
import io
import json
import sys
import types
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.ux import EXIT_VALIDATION_ERROR


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def test_all_prod_engine_readers_across_export_bi_and_api(tmp_path: Path) -> None:
    runner = CliRunner()
    expected_markers = {
        "postgres": ("import psycopg2", "DPF_PG_DATABASE"),
        "motherduck": ("DPF_MOTHERDUCK_DATABASE", "duckdb.connect"),
        "snowflake": ("import snowflake.connector", "DPF_SNOWFLAKE_ACCOUNT"),
        "bigquery": ("from google.cloud import bigquery", "DPF_BQ_PROJECT"),
        "databricks": ("from databricks import sql", "DPF_DATABRICKS_HOST"),
    }

    for engine, (marker_a, marker_b) in expected_markers.items():
        repo = tmp_path / f"repo_{engine}"
        assert (
            runner.invoke(main, ["init", "acme", "--path", str(repo), "--prod-engine", engine])
            .exit_code
            == 0
        )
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
                    "export": {
                        "provider": "dlt",
                        "targets": [{"name": "out", "fromMart": "mart_invoices"}],
                    },
                    "bi": {"provider": "streamlit"},
                    "api": {"provider": "fastapi"},
                },
            },
        )
        assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0

        prod_dir = repo / "products" / "billing" / "invoices"
        for rel_path in (
            Path("export/pipeline.py"),
            Path("bi/dpf_marts.py"),
            Path("api/dpf_marts.py"),
        ):
            code = (prod_dir / rel_path).read_text(encoding="utf-8")
            ast.parse(code, filename=str(rel_path))
            assert marker_a in code
            assert marker_b in code


def test_webhook_and_custom_retl_sinks_scaffold_policy_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["allowedExportDestinations"] = ["filesystem", "webhook"]
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    manifest_payload = {
        "apiVersion": "dpf.dev/v1alpha1",
        "kind": "DataProduct",
        "metadata": {
            "name": "leads",
            "domain": "growth",
            "owner": "@acme/growth",
            "tags": ["crm"],
        },
        "capabilities": {
            "transformation": {
                "provider": "sqlmesh",
                "marts": [
                    {
                        "name": "mart_leads",
                        "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                    }
                ],
            },
            "export": {
                "provider": "dlt",
                "targets": [
                    {
                        "name": "crm-webhook",
                        "fromMart": "mart_leads",
                        "destination": "webhook",
                        "endpointEnv": "DPF_CRM_WEBHOOK_URL",
                    },
                    {
                        "name": "hubspot-sync",
                        "fromMart": "mart_leads",
                        "destination": "custom",
                    },
                ],
            },
        },
    }
    _write_manifest(repo, "growth", "leads", manifest_payload)

    # Disallowed custom destination rejected by policy
    bad_sync = runner.invoke(main, ["sync", "--path", str(repo)])
    assert bad_sync.exit_code == EXIT_VALIDATION_ERROR
    assert "not in allowed destinations" in bad_sync.output

    # Allow custom destination and sync
    plat["policies"]["allowedExportDestinations"] = ["filesystem", "webhook", "custom"]
    plat_path.write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    prod_dir = repo / "products" / "growth" / "leads"
    pipeline_py = prod_dir / "export" / "pipeline.py"
    sink_py = prod_dir / "export" / "sink.py"
    assert pipeline_py.is_file()
    assert sink_py.is_file()

    pipeline_code = pipeline_py.read_text(encoding="utf-8")
    sink_code = sink_py.read_text(encoding="utf-8")
    ast.parse(pipeline_code, filename="export/pipeline.py")
    ast.parse(sink_code, filename="export/sink.py")
    assert "from export.sink import" in pipeline_code
    assert "sink_crm_webhook" in pipeline_code
    assert "sink_hubspot_sync" in pipeline_code
    assert "DPF_RUN_EXPORT_SINKS" in pipeline_code
    assert "DPF_CRM_WEBHOOK_URL" in sink_code

    # Execute generated export/sink.py with stub dlt + mocked urllib
    fake_dlt = types.ModuleType("dlt")
    fake_dlt.destination = lambda **kw: (lambda fn: fn)  # type: ignore[attr-defined]
    sys.modules["dlt"] = fake_dlt
    try:
        sink_ns: dict = {"__file__": str(sink_py)}
        exec(compile(sink_code, "sink.py", "exec"), sink_ns)

        monkeypatch.delenv("DPF_CRM_WEBHOOK_URL", raising=False)
        with pytest.raises(RuntimeError, match="Missing DPF_CRM_WEBHOOK_URL"):
            sink_ns["sink_crm_webhook"]([{"id": "1"}], {"name": "mart_leads"})

        captured: list[tuple[str, bytes]] = []

        class _FakeResp(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=30):
            captured.append((req.full_url, req.data))
            return _FakeResp(b"ok")

        monkeypatch.setenv("DPF_CRM_WEBHOOK_URL", "https://hooks.example.test/leads")
        monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
        sink_ns["sink_crm_webhook"]([{"id": "1"}], {"name": "mart_leads"})
        assert captured[0][0] == "https://hooks.example.test/leads"
        assert json.loads(captured[0][1].decode("utf-8"))["table"] == "mart_leads"

        # Custom stub is callable without error
        sink_ns["sink_hubspot_sync"]([{"id": "1"}], {"name": "mart_leads"})
    finally:
        sys.modules.pop("dlt", None)

    # Scaffolded sink.py is preserved across subsequent dpf sync
    sink_py.write_text("# domain custom rETL sink\n", encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert sink_py.read_text(encoding="utf-8") == "# domain custom rETL sink\n"
