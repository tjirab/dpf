from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.ir import FileOwnership, FileSpec, WorkspaceIR
from dpf.plugins import WORKSPACE_GROUP, list_registered_providers, load_workspace_providers


def test_codeowners_generated_and_policy_enforced(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(
            main,
            ["product", "add", "billing/invoices", "--path", str(repo), "--owner", "@acme/billing"],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            ["product", "add", "sales/orders", "--path", str(repo), "--owner", "@acme/sales"],
        ).exit_code
        == 0
    )

    codeowners = (repo / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert "/products/billing/invoices/ @acme/billing" in codeowners
    assert "/products/sales/orders/ @acme/sales" in codeowners
    assert runner.invoke(main, ["check", "--path", str(repo)]).exit_code == 0

    # Enforce allowedExportDestinations policy
    plat = yaml.safe_load((repo / "platform.yaml").read_text(encoding="utf-8"))
    plat["policies"]["allowedExportDestinations"] = ["s3"]
    (repo / "platform.yaml").write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    res = runner.invoke(main, ["check", "--path", str(repo)])
    assert res.exit_code != 0
    assert "not in allowed destinations" in res.output


def test_affected_products_detection(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "sales/orders", "--path", str(repo)]).exit_code == 0
    )

    # Single product file change -> only billing/invoices
    res = runner.invoke(
        main,
        [
            "affected",
            "--path",
            str(repo),
            "--changed-file",
            "products/billing/invoices/transform/models/marts/mart_invoices.sql",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output) == {"ok": True, "products": ["billing/invoices"]}

    # Global platform.yaml change -> all products affected
    res_all = runner.invoke(
        main,
        ["affected", "--path", str(repo), "--changed-file", "platform.yaml", "--json"],
    )
    assert res_all.exit_code == 0, res_all.output
    assert json.loads(res_all.output) == {
        "ok": True,
        "products": ["billing/invoices", "sales/orders"],
    }


def test_entry_points_plugin_discovery_and_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    res = runner.invoke(main, ["plugins"])
    assert res.exit_code == 0, res.output
    assert "dpf.providers.ingestion" in res.output
    assert "codeowners" in res.output

    class _CustomCatalogProvider:
        name = "catalog"

        def resolve(self, workspace_ir: WorkspaceIR) -> list[FileSpec]:
            return [FileSpec(Path("catalog.json"), "{}", FileOwnership.MANAGED)]

    class _FakeDist:
        name = "dpf-plugin-catalog"

    class _FakeEP:
        dist = _FakeDist()

        def load(self):
            return _CustomCatalogProvider

    def fake_entry_points(*, group: str):
        return [_FakeEP()] if group == WORKSPACE_GROUP else []

    monkeypatch.setattr("dpf.plugins.metadata.entry_points", fake_entry_points)
    providers = load_workspace_providers()
    assert any(p.name == "catalog" for p in providers)

    listed = list_registered_providers()
    assert any(p.name == "catalog" and p.source == "entry_point:dpf-plugin-catalog" for p in listed)
