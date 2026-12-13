from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.explorer import serve_explorer_directory
from dpf.ir import FileOwnership, FileSpec
from dpf.synthesizer import (
    check_managed_drift,
    find_orphaned_managed_files,
    render_file_content,
    strip_managed_header,
)
from dpf.ux import EXIT_RUNTIME_ERROR


def _write_manifest(root: Path, domain: str, name: str, payload: dict) -> None:
    product_dir = root / "products" / domain / name
    product_dir.mkdir(parents=True, exist_ok=True)
    (product_dir / "data-product.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def _setup_multi_product_repo(repo: Path, *, generate_catalog: bool = True) -> CliRunner:
    runner = CliRunner()
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    plat_path = repo / "platform.yaml"
    plat = yaml.safe_load(plat_path.read_text(encoding="utf-8"))
    plat["policies"]["generateCatalog"] = generate_catalog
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
                "export": {
                    "provider": "dlt",
                    "targets": [{"name": "out", "fromMart": "mart_invoices"}],
                },
            },
        },
    )
    _write_manifest(
        repo,
        "analytics",
        "revenue",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "revenue",
                "domain": "analytics",
                "owner": "@acme/analytics",
                "tags": ["finance"],
            },
            "consumes": ["billing/invoices.mart_invoices"],
            "capabilities": {
                "transformation": {
                    "provider": "sqlmesh",
                    "marts": [
                        {
                            "name": "mart_revenue",
                            "contract": {"uniqueKey": ["id"], "notNull": ["id"]},
                        }
                    ],
                }
            },
        },
    )
    _write_manifest(
        repo,
        "serving",
        "exec_api",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "exec_api",
                "domain": "serving",
                "owner": "@acme/serving",
                "tags": ["api"],
            },
            "consumes": ["analytics/revenue.mart_revenue"],
            "capabilities": {
                "bi": {"provider": "streamlit", "port": 8502},
                "api": {"provider": "fastapi", "port": 8080},
            },
        },
    )
    _write_manifest(
        repo,
        "ops",
        "heartbeat",
        {
            "apiVersion": "dpf.dev/v1alpha1",
            "kind": "DataProduct",
            "metadata": {
                "name": "heartbeat",
                "domain": "ops",
                "owner": "@acme/ops",
                "tags": ["ops"],
            },
            "capabilities": {
                "ingestion": {
                    "provider": "dlt",
                    "source": {"name": "ping", "resources": ["pings"]},
                }
            },
        },
    )
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    return runner


def test_html_managed_header_drift_strip_and_orphan_prune(tmp_path: Path) -> None:
    spec = FileSpec(
        Path("catalog/index.html"),
        "<html><body>ok</body></html>",
        FileOwnership.MANAGED,
    )
    rendered = render_file_content(spec)
    assert rendered.startswith("<!-- DO NOT EDIT - Managed by dpf (sha256:")

    html_file = tmp_path / "catalog" / "index.html"
    html_file.parent.mkdir(parents=True)
    html_file.write_text(rendered, encoding="utf-8")

    assert check_managed_drift(tmp_path, [spec]) == []

    # Manual edit triggers checksum mismatch
    html_file.write_text(rendered + "<!-- edit -->\n", encoding="utf-8")
    issues = check_managed_drift(tmp_path, [spec])
    assert len(issues) == 1
    assert "checksum mismatch" in issues[0].reason

    # Orphan detection works for HTML files too
    html_file.write_text(rendered, encoding="utf-8")
    orphans = find_orphaned_managed_files(tmp_path, [])
    assert len(orphans) == 1
    assert orphans[0].relative_path == Path("catalog/index.html")
    assert orphans[0].reason == "Orphaned managed file (run `dpf sync --prune` to remove)"

    stripped, count = strip_managed_header(rendered)
    assert count == 1
    assert stripped == "<html><body>ok</body></html>\n"


def test_deterministic_catalog_html_and_strict_check(tmp_path: Path) -> None:
    repo = tmp_path / "monorepo"
    runner = _setup_multi_product_repo(repo, generate_catalog=True)
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo)]).exit_code == 0

    index_html = repo / "catalog" / "index.html"
    assert index_html.is_file()
    first_render = index_html.read_text(encoding="utf-8")
    assert first_render.startswith("<!-- DO NOT EDIT - Managed by dpf (sha256:")
    assert '<script type="application/json" id="dpf-catalog-data">' in first_render
    assert "billing/invoices" in first_render
    assert "serving/exec_api" in first_render

    # Re-running sync is strictly idempotent (deterministic output)
    sync_again = runner.invoke(main, ["sync", "--path", str(repo)])
    assert sync_again.exit_code == 0
    assert "0 created, 0 updated" in sync_again.output
    assert index_html.read_text(encoding="utf-8") == first_render


def test_cli_lineage_workspace_product_and_errors(tmp_path: Path) -> None:
    runner = CliRunner()
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()

    # Missing platform.yaml errors across all 3 formats
    assert runner.invoke(main, ["lineage", "--path", str(empty_repo)]).exit_code != 0
    res_err_json = runner.invoke(main, ["lineage", "--json", "--path", str(empty_repo)])
    assert res_err_json.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_err_json.output)["ok"] is False
    res_err_txt = runner.invoke(main, ["lineage", "-o", "txt", "--path", str(empty_repo)])
    assert res_err_txt.exit_code == EXIT_RUNTIME_ERROR
    assert res_err_txt.output.startswith("ERROR\t")

    repo = tmp_path / "monorepo"
    _setup_multi_product_repo(repo, generate_catalog=False)

    # Workspace-wide lineage across table, json, txt
    ws_tbl = runner.invoke(main, ["lineage", "--path", str(repo)])
    assert ws_tbl.exit_code == 0, ws_tbl.output
    assert "acme" in ws_tbl.output
    assert "billing/invoices" in ws_tbl.output
    assert "serving/exec_api" in ws_tbl.output

    ws_json = runner.invoke(main, ["lineage", "--json", "--path", str(repo)])
    assert ws_json.exit_code == 0
    ws_data = json.loads(ws_json.output)
    assert ws_data["product"] is None
    assert len(ws_data["products"]) == 4
    assert len(ws_data["edges"]) == 2

    ws_txt = runner.invoke(main, ["lineage", "-o", "txt", "--path", str(repo)])
    assert ws_txt.exit_code == 0
    assert "PRODUCT\tbilling/invoices" in ws_txt.output
    assert "EDGE\tanalytics/revenue\tserving/exec_api\tmart_revenue" in ws_txt.output

    # Single-product lineage (analytics/revenue has upstream + downstream blast radius)
    rev_tbl = runner.invoke(main, ["lineage", "analytics/revenue", "--path", str(repo)])
    assert rev_tbl.exit_code == 0, rev_tbl.output
    assert "Upstream" in rev_tbl.output
    assert "billing/invoices" in rev_tbl.output
    assert "Downstream (blast radius)" in rev_tbl.output
    assert "serving/exec_api" in rev_tbl.output

    # Billing/invoices shows raw datasets + transitive downstream blast radius
    bill_tbl = runner.invoke(main, ["lineage", "billing/invoices", "--path", str(repo)])
    assert bill_tbl.exit_code == 0, bill_tbl.output
    assert "raw_billing_invoices.invoices" in bill_tbl.output
    assert "serving/exec_api" in bill_tbl.output

    bill_json = runner.invoke(main, ["lineage", "billing/invoices", "--json", "--path", str(repo)])
    assert bill_json.exit_code == 0
    bill_data = json.loads(bill_json.output)
    assert bill_data["upstream_products"] == []
    assert bill_data["downstream_products"] == ["analytics/revenue", "serving/exec_api"]

    rev_txt = runner.invoke(
        main, ["lineage", "analytics/revenue", "-o", "txt", "--path", str(repo)]
    )
    assert rev_txt.exit_code == 0
    assert "UPSTREAM\tbilling/invoices\tanalytics/revenue\tmart_invoices" in rev_txt.output
    assert "DOWNSTREAM\tanalytics/revenue\tserving/exec_api\tmart_revenue" in rev_txt.output

    # Isolated product hits empty upstream & downstream branches in table render
    ops_tbl = runner.invoke(main, ["lineage", "ops/heartbeat", "--path", str(repo)])
    assert ops_tbl.exit_code == 0, ops_tbl.output
    assert "none" in ops_tbl.output

    # Missing product
    missing = runner.invoke(main, ["lineage", "missing/prod", "--json", "--path", str(repo)])
    assert missing.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(missing.output)["ok"] is False


def test_cli_explore_paths_open_and_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert runner.invoke(main, ["explore", "--path", str(empty)]).exit_code != 0

    # Without generateCatalog -> writes .dpf/explorer.html
    repo_no_cat = tmp_path / "repo_no_cat"
    _setup_multi_product_repo(repo_no_cat, generate_catalog=False)
    res_default = runner.invoke(main, ["explore", "--path", str(repo_no_cat)])
    assert res_default.exit_code == 0, res_default.output
    default_html = repo_no_cat / ".dpf" / "explorer.html"
    assert default_html.is_file()
    assert "billing/invoices" in default_html.read_text(encoding="utf-8")

    # With generateCatalog -> writes catalog/index.html with managed header (dpf check stays clean)
    repo_cat = tmp_path / "repo_cat"
    _setup_multi_product_repo(repo_cat, generate_catalog=True)
    opened_urls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened_urls.append(url) or True)

    served_calls: list[tuple[Path, int]] = []

    def _fake_serve(directory: Path, *, port: int = 8765, on_ready=None) -> None:
        served_calls.append((directory, port))
        if on_ready is not None:
            on_ready(f"http://127.0.0.1:{port}")

    monkeypatch.setattr("dpf.explorer.serve_explorer_directory", _fake_serve)
    res_cat = runner.invoke(
        main,
        ["explore", "--open", "--serve", "--port", "9012", "--path", str(repo_cat)],
    )
    assert res_cat.exit_code == 0, res_cat.output
    assert (repo_cat / "catalog" / "index.html").is_file()
    assert len(opened_urls) == 1 and opened_urls[0].endswith("catalog/index.html")
    assert served_calls == [(repo_cat / "catalog", 9012)]
    assert "Serving explorer at http://127.0.0.1:9012/index.html" in res_cat.output
    assert runner.invoke(main, ["check", "--strict", "--path", str(repo_cat)]).exit_code == 0

    # Custom --out path
    custom_out = tmp_path / "custom" / "map.html"
    res_out = runner.invoke(
        main, ["explore", "--out", str(custom_out), "--path", str(repo_cat)]
    )
    assert res_out.exit_code == 0, res_out.output
    assert custom_out.is_file()

    # Exercise serve_explorer_directory cleanly without opening live network sockets
    captured_url: list[str] = []
    server_events: list[str] = []

    class _FakeServer:
        def __init__(self, server_address, handler_cls):
            self.server_address = (server_address[0], 9876)
            assert handler_cls.keywords["directory"] == str(repo_cat / "catalog")
            server_events.append("init")

        def serve_forever(self) -> None:
            server_events.append("serve")

        def server_close(self) -> None:
            server_events.append("close")

    monkeypatch.setattr("dpf.explorer.ThreadingHTTPServer", _FakeServer)
    serve_explorer_directory(
        repo_cat / "catalog",
        port=0,
        on_ready=lambda url: captured_url.append(url),
    )
    assert captured_url == ["http://127.0.0.1:9876"]
    assert server_events == ["init", "serve", "close"]
