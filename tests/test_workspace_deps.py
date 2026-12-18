from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.affected import compute_affected_products
from dpf.cli import main
from dpf.runner import (
    DevStepError,
    collect_doctor_checks,
    ensure_product_environment,
    find_missing_packages,
    find_product,
    product_project_dir,
    product_venv_python,
    required_packages_for_product,
    resolve_python_executable,
    run_product_dev,
    sync_product_dependencies,
    sync_workspace_dependencies,
)
from dpf.ux import EXIT_RUNTIME_ERROR


def _add_multi_engine_products(repo: Path) -> None:
    runner = CliRunner()
    assert (
        runner.invoke(
            main, ["init", "acme", "--transform-engine", "both", "--path", str(repo)]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "add",
                "sales/orders",
                "--transform-engine",
                "dbt",
                "--bi",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            main,
            [
                "product",
                "add",
                "serving/catalog_api",
                "--no-ingest",
                "--no-transform",
                "--no-export",
                "--api",
                "--consume",
                "sales/orders.mart_orders",
                "--path",
                str(repo),
            ],
        ).exit_code
        == 0
    )


def test_multi_engine_workspace_isolates_product_pyprojects_and_executes_isolated_venvs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "monorepo"
    _add_multi_engine_products(repo)

    # Root pyproject.toml holds only dev tooling, no hoisted product deps or uv workspace
    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert root_toml["project"]["dependencies"] == []
    assert "workspace" not in root_toml.get("tool", {}).get("uv", {})
    assert "sources" not in root_toml.get("tool", {}).get("uv", {})
    assert {"pytest>=8.0.0", "ruff>=0.8.0"} <= set(root_toml["dependency-groups"]["dev"])

    # Each product owns its own deduplicated pyproject.toml with zero cross-engine leakage
    invoices_deps = tomllib.loads(
        (repo / "products" / "billing" / "invoices" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["dependencies"]
    assert invoices_deps.count("duckdb>=1.3.2,<2.0") == 1
    assert "sqlmesh>=0.140.0" in invoices_deps
    assert not any(d.startswith(("dbt-", "streamlit", "fastapi")) for d in invoices_deps)

    orders_deps = tomllib.loads(
        (repo / "products" / "sales" / "orders" / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["dependencies"]
    assert orders_deps.count("duckdb>=1.3.2,<2.0") == 1
    assert {"dbt-core>=1.8.0", "dbt-duckdb>=1.8.0", "streamlit>=1.40.0"} <= set(orders_deps)
    assert not any(d.startswith(("sqlmesh", "fastapi")) for d in orders_deps)

    api_deps = tomllib.loads(
        (repo / "products" / "serving" / "catalog_api" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )["project"]["dependencies"]
    assert {"fastapi>=0.115.0", "uvicorn>=0.32.0", "duckdb>=1.3.2,<2.0"} <= set(api_deps)
    assert not any(d.startswith(("sqlmesh", "dbt-", "streamlit", "dlt")) for d in api_deps)

    # Product workflows sync and execute with `--project <product_path>`
    invoices_wf = (repo / ".github" / "workflows" / "product-billing-invoices.yml").read_text(
        encoding="utf-8"
    )
    assert "uv sync --project products/billing/invoices --extra prod" in invoices_wf
    assert (
        "uv run --no-sync --project products/billing/invoices "
        "python products/billing/invoices/ingest/pipeline.py" in invoices_wf
    )
    assert (
        "uv run --no-sync --project products/billing/invoices "
        "sqlmesh -p products/billing/invoices/transform test" in invoices_wf
    )

    # Resolving and running mixed engines uses each product's isolated .venv (no root .venv needed)
    monkeypatch.setenv("VIRTUAL_ENV", "/some/outer/venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/some/forced/env")
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: "/usr/local/bin/uv")

    uv_cmds: list[tuple[list[str], dict[str, str]]] = []
    exec_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        cmd_list = [str(c) for c in cmd]
        if Path(cmd_list[0]).name == "uv" and cmd_list[1] == "sync":
            uv_cmds.append((cmd_list, dict(kwargs["env"])))
            project_rel = cmd_list[cmd_list.index("--project") + 1]
            venv_py = repo / project_rel / ".venv" / "bin" / "python"
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        exec_cmds.append(cmd_list)
        if len(cmd_list) >= 2 and cmd_list[1] == "-c":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"rows": {"id": "VARCHAR"}}), stderr=""
            )
        if len(cmd_list) >= 2 and cmd_list[1].endswith("ingest/pipeline.py"):
            db_path = Path(cmd_list[1]).parent.parent / "local_data" / "warehouse.duckdb"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            db_path.write_text("stub", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_run)

    res_inv = run_product_dev(repo, "billing/invoices")
    res_ord = run_product_dev(repo, "sales/orders")
    res_api = run_product_dev(repo, "serving/catalog_api")
    assert res_inv.steps and res_ord.steps and res_api.steps == []
    assert not (repo / ".venv").exists()

    assert [cmd for cmd, _ in uv_cmds] == [
        ["/usr/local/bin/uv", "sync", "--project", "products/billing/invoices"],
        ["/usr/local/bin/uv", "sync", "--project", "products/sales/orders"],
        ["/usr/local/bin/uv", "sync", "--project", "products/serving/catalog_api"],
    ]
    for _, env in uv_cmds:
        assert "VIRTUAL_ENV" not in env
        assert "UV_PROJECT_ENVIRONMENT" not in env

    assert any(
        c[0] == str(repo / "products" / "billing" / "invoices" / ".venv" / "bin" / "sqlmesh")
        for c in exec_cmds
    )
    assert any(
        c[0] == str(repo / "products" / "sales" / "orders" / ".venv" / "bin" / "dbt")
        for c in exec_cmds
    )
    assert (repo / "products" / "serving" / "catalog_api" / ".venv" / "bin" / "python").is_file()


def test_real_uv_sync_isolates_per_product_venvs_offline(tmp_path: Path) -> None:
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

    # Substitute lightweight cached packages in each product's pyproject.toml to verify real `uv`
    # creates independent lockfiles and disjoint virtualenvs without network access.
    inv_toml = repo / "products" / "billing" / "invoices" / "pyproject.toml"
    inv_toml.write_text(
        '[project]\nname = "dpf-billing-invoices"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = ["pytest>=8.0.0"]\n\n'
        "[tool.uv]\npackage = false\n",
        encoding="utf-8",
    )
    ord_toml = repo / "products" / "sales" / "orders" / "pyproject.toml"
    ord_toml.write_text(
        '[project]\nname = "dpf-sales-orders"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = ["ruff>=0.8.0"]\n\n'
        "[tool.uv]\npackage = false\n",
        encoding="utf-8",
    )

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }
    for rel in ("products/billing/invoices", "products/sales/orders"):
        proc = subprocess.run(
            ["uv", "sync", "--offline", "--project", rel],
            cwd=repo,
            env=clean_env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert (repo / rel / "uv.lock").is_file()

    inv_py = product_venv_python(repo, find_product(repo, "billing/invoices"))
    ord_py = product_venv_python(repo, find_product(repo, "sales/orders"))
    assert inv_py.is_file() and ord_py.is_file()
    assert not (repo / ".venv").exists()

    assert find_missing_packages(str(inv_py), ["pytest", "ruff"]) == ["ruff"]
    assert find_missing_packages(str(ord_py), ["pytest", "ruff"]) == ["pytest"]


def test_real_uv_sync_root_prod_dependency_group_offline(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert (
        runner.invoke(
            main, ["init", "acme", "--path", str(repo), "--prod-engine", "snowflake"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert root_toml["dependency-groups"]["prod"] == [
        "dlt[snowflake]>=1.4.0",
        "sqlmesh[snowflake]>=0.140.0",
    ]

    # Substitute cached lightweight packages in root [dependency-groups].prod to verify `uv sync`
    # installs `prod` only when `--group prod` is requested (offline, no network needed).
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = []\n\n'
        "[dependency-groups]\n"
        'dev = ["pytest>=8.0.0"]\n'
        'prod = ["ruff>=0.8.0"]\n\n'
        "[tool.uv]\npackage = false\n",
        encoding="utf-8",
    )

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }
    proc_default = subprocess.run(
        ["uv", "sync", "--offline"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert proc_default.returncode == 0, proc_default.stdout + proc_default.stderr
    root_py = repo / ".venv" / "bin" / "python"
    assert find_missing_packages(str(root_py), ["pytest", "ruff"]) == ["ruff"]

    proc_prod = subprocess.run(
        ["uv", "sync", "--offline", "--group", "prod"],
        cwd=repo,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert proc_prod.returncode == 0, proc_prod.stdout + proc_prod.stderr
    assert find_missing_packages(str(root_py), ["pytest", "ruff"]) == []


def test_required_packages_and_find_missing_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "monorepo"
    _add_multi_engine_products(repo)

    assert required_packages_for_product(find_product(repo, "billing/invoices")) == (
        "dlt",
        "sqlmesh",
        "duckdb",
    )
    assert required_packages_for_product(find_product(repo, "sales/orders")) == (
        "dlt",
        "dbt-core",
        "dbt-duckdb",
        "streamlit",
        "duckdb",
    )
    assert required_packages_for_product(find_product(repo, "serving/catalog_api")) == (
        "fastapi",
        "uvicorn",
        "duckdb",
    )

    assert find_missing_packages(sys.executable, []) == []
    assert find_missing_packages(sys.executable, ["pytest", "nonexistent-dpf-pkg-xyz"]) == [
        "nonexistent-dpf-pkg-xyz"
    ]

    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="err"),
    )
    assert find_missing_packages(sys.executable, ["dlt"]) == ["dlt"]

    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="not-json", stderr=""),
    )
    assert find_missing_packages(sys.executable, ["dlt"]) == ["dlt"]

    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout='{"a": 1}', stderr=""),
    )
    assert find_missing_packages(sys.executable, ["dlt"]) == ["dlt"]


def test_resolve_python_and_sync_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "repo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    inv = find_product(repo, "billing/invoices")
    assert product_project_dir(repo, inv) == repo / "products" / "billing" / "invoices"

    # Unmanaged product without pyproject.toml falls back to workspace root
    legacy_dir = repo / "products" / "core" / "legacy"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "data-product.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "dpf.dev/v1alpha1",
                "kind": "DataProduct",
                "managed": False,
                "metadata": {"name": "legacy", "domain": "core", "owner": "@t", "tags": ["a"]},
                "capabilities": {"transformation": {"provider": "dbt", "marts": []}},
            }
        ),
        encoding="utf-8",
    )
    legacy = find_product(repo, "core/legacy")
    assert product_project_dir(repo, legacy) == repo

    # Override always wins
    assert resolve_python_executable(repo, "/custom/python") == "/custom/python"
    assert resolve_python_executable(repo, "/custom/python", product=inv) == "/custom/python"

    # Missing .venv raises FileNotFoundError with tailored hint
    with pytest.raises(FileNotFoundError, match="Workspace .venv not found"):
        resolve_python_executable(repo)
    with pytest.raises(FileNotFoundError, match="Product 'billing/invoices' .venv not found"):
        resolve_python_executable(repo, product=inv)
    with pytest.raises(FileNotFoundError, match="Workspace .venv not found"):
        resolve_python_executable(repo, product=legacy)

    doc_missing = {c.name: c.ok for c in collect_doctor_checks(repo)}
    assert doc_missing["workspace .venv"] is False
    assert doc_missing["billing/invoices .venv"] is False
    assert "core/legacy .venv" not in doc_missing

    root_venv_py = repo / ".venv" / "bin" / "python"
    root_venv_py.parent.mkdir(parents=True)
    root_venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    assert resolve_python_executable(repo) == str(root_venv_py)
    assert resolve_python_executable(repo, product=legacy) == str(root_venv_py)

    inv_venv_py = product_venv_python(repo, inv)
    inv_venv_py.parent.mkdir(parents=True)
    inv_venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    assert resolve_python_executable(repo, product=inv) == str(inv_venv_py)

    # Missing uv binary raises FileNotFoundError
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: None)
    with pytest.raises(FileNotFoundError, match="uv` executable not found"):
        sync_workspace_dependencies(repo)
    with pytest.raises(FileNotFoundError, match="uv sync --project products/billing/invoices"):
        sync_product_dependencies(repo, inv)

    # Active VIRTUAL_ENV and UV_PROJECT_ENVIRONMENT stripped across workspace and product syncs
    monkeypatch.setenv("VIRTUAL_ENV", "/some/other/venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/some/forced/venv")
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: "/usr/local/bin/uv")
    seen_cmds: list[list[str]] = []
    seen_envs: list[dict[str, str]] = []

    def fake_sync_ok(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        seen_envs.append(dict(kwargs["env"]))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_sync_ok)
    sync_workspace_dependencies(repo)
    assert seen_cmds == [
        ["/usr/local/bin/uv", "sync"],
        ["/usr/local/bin/uv", "sync", "--project", "products/billing/invoices"],
    ]
    assert all("VIRTUAL_ENV" not in e and "UV_PROJECT_ENVIRONMENT" not in e for e in seen_envs)

    # Bare directory without platform.yaml still runs root `uv sync`
    seen_cmds.clear()
    bare = tmp_path / "bare"
    bare.mkdir()
    sync_workspace_dependencies(bare)
    assert seen_cmds == [["/usr/local/bin/uv", "sync"]]

    def fake_sync_fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(2, cmd, output="out", stderr="network error")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_sync_fail)
    with pytest.raises(DevStepError, match="Sync dependencies"):
        sync_workspace_dependencies(repo)


def test_dev_auto_syncs_missing_deps_and_respects_no_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    product = find_product(repo, "billing/invoices")
    venv_py = product_venv_python(repo, product)
    db_path = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"

    # --no-install fails fast when product .venv is missing
    res_no_sync = runner.invoke(
        main, ["dev", "billing/invoices", "--no-install", "--path", str(repo)]
    )
    assert res_no_sync.exit_code != 0
    assert "Product 'billing/invoices' .venv not found" in res_no_sync.output
    assert "uv sync --project products/billing/invoices" in res_no_sync.output

    # When uv sync runs without creating .venv/bin/python, raise FileNotFoundError
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: "/usr/local/bin/uv")
    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    with pytest.raises(FileNotFoundError, match="was not created"):
        ensure_product_environment(repo, product, sync_deps=True)

    # When uv sync runs and creates product .venv/bin/python, `dpf dev` succeeds
    def fake_run_auto(cmd, **kwargs):
        if Path(cmd[0]).name == "uv" and cmd[1] == "sync":
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if len(cmd) >= 2 and cmd[1] == "-c":
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"invoices": {"id": "VARCHAR"}}), stderr=""
            )
        if len(cmd) >= 2 and str(cmd[1]).endswith("ingest/pipeline.py"):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            db_path.write_text("stub", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_run_auto)
    res_auto = runner.invoke(main, ["dev", "billing/invoices", "--path", str(repo)])
    assert res_auto.exit_code == 0, res_auto.output
    assert "Syncing product dependencies (dlt, sqlmesh, duckdb)" in res_auto.output
    assert "Dev run complete: billing/invoices" in res_auto.output

    # Existing product .venv missing `dlt`: --no-install raises RuntimeError, sync_deps=True syncs
    monkeypatch.setattr("dpf.runner.find_missing_packages", lambda py, pkgs: ["dlt"])
    with pytest.raises(RuntimeError, match="Missing product dependencies \\(dlt\\)"):
        ensure_product_environment(repo, product, sync_deps=False)

    synced: list[list[str]] = []
    assert (
        ensure_product_environment(
            repo,
            product,
            sync_deps=True,
            on_deps_sync=lambda missing: synced.append(missing),
        )
        == str(venv_py)
    )
    assert synced == [["dlt"]]


def test_add_and_sync_install_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    # `dpf product add --no-install` prints product-scoped next-step hint when .venv is missing
    res_no_inst = runner.invoke(
        main, ["product", "add", "billing/invoices", "--no-install", "--path", str(repo)]
    )
    assert res_no_inst.exit_code == 0, res_no_inst.output
    assert "Next: run uv sync --project products/billing/invoices" in res_no_inst.output

    # `dpf product add --install` runs `uv sync --project <product_path>`
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: "/usr/local/bin/uv")
    uv_calls: list[list[str]] = []

    def fake_uv_ok(cmd, **kwargs):
        uv_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_uv_ok)
    res_add_inst = runner.invoke(
        main, ["product", "add", "sales/orders", "--install", "--path", str(repo)]
    )
    assert res_add_inst.exit_code == 0, res_add_inst.output
    assert "Workspace dependencies synced." in res_add_inst.output
    assert uv_calls == [["/usr/local/bin/uv", "sync", "--project", "products/sales/orders"]]

    res_add_inst_json = runner.invoke(
        main, ["product", "add", "core/events", "--install", "--json", "--path", str(repo)]
    )
    assert res_add_inst_json.exit_code == 0, res_add_inst_json.output
    assert json.loads(res_add_inst_json.output)["deps_synced"] is True
    assert uv_calls[-1] == ["/usr/local/bin/uv", "sync", "--project", "products/core/events"]

    # `dpf sync --dry-run --install --json` skips uv sync and reports deps_synced=False
    res_dry_json = runner.invoke(
        main, ["sync", "--dry-run", "--install", "--json", "--path", str(repo)]
    )
    assert res_dry_json.exit_code == 0, res_dry_json.output
    assert json.loads(res_dry_json.output)["deps_synced"] is False

    # `dpf sync --install` syncs root + all isolated products
    uv_calls.clear()
    res_sync_table = runner.invoke(main, ["sync", "--install", "--path", str(repo)])
    assert res_sync_table.exit_code == 0, res_sync_table.output
    assert "Workspace dependencies synced." in res_sync_table.output
    assert uv_calls == [
        ["/usr/local/bin/uv", "sync"],
        ["/usr/local/bin/uv", "sync", "--project", "products/billing/invoices"],
        ["/usr/local/bin/uv", "sync", "--project", "products/core/events"],
        ["/usr/local/bin/uv", "sync", "--project", "products/sales/orders"],
    ]

    # `dpf sync --install --json` runs uv sync and reports deps_synced=True
    res_sync_json = runner.invoke(main, ["sync", "--install", "--json", "--path", str(repo)])
    assert res_sync_json.exit_code == 0, res_sync_json.output
    assert json.loads(res_sync_json.output)["deps_synced"] is True

    # `dpf sync --install` and `dpf product add --install` handle DevStepError & missing uv
    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda *a, **kw: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, a[0], output="", stderr="sync boom")
        ),
    )
    res_add_fail = runner.invoke(
        main, ["product", "add", "finance/ledger", "--install", "--path", str(repo)]
    )
    assert res_add_fail.exit_code == EXIT_RUNTIME_ERROR
    assert "uv sync --project products/finance/ledger" in res_add_fail.output

    res_sync_fail = runner.invoke(main, ["sync", "--install", "--path", str(repo)])
    assert res_sync_fail.exit_code == EXIT_RUNTIME_ERROR
    assert "Dependency sync failed" in res_sync_fail.output

    res_sync_fail_json = runner.invoke(main, ["sync", "--install", "--json", "--path", str(repo)])
    assert res_sync_fail_json.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_sync_fail_json.output)["ok"] is False

    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: None)
    res_no_uv = runner.invoke(main, ["sync", "--install", "--path", str(repo)])
    assert res_no_uv.exit_code != 0
    assert "uv` executable not found" in res_no_uv.output


def test_narrowed_affected_triggers_isolate_product_dependency_changes(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    _add_multi_engine_products(repo)

    # Editing a single product's dependencies leaves root pyproject.toml unchanged
    root_before = (repo / "pyproject.toml").read_text(encoding="utf-8")
    inv_manifest = repo / "products" / "billing" / "invoices" / "data-product.yaml"
    inv_data = yaml.safe_load(inv_manifest.read_text(encoding="utf-8"))
    inv_data["dependencies"] = ["httpx>=0.27.0"]
    inv_manifest.write_text(yaml.safe_dump(inv_data, sort_keys=False), encoding="utf-8")
    assert runner.invoke(main, ["sync", "--path", str(repo)]).exit_code == 0
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == root_before

    # Single-product dependency edits mark only that product (not unrelated products)
    for changed in (
        ["products/billing/invoices/data-product.yaml"],
        ["products/billing/invoices/pyproject.toml"],
        ["products/billing/invoices/uv.lock"],
        ["products/billing/invoices/pyproject.toml", "products/billing/invoices/uv.lock"],
    ):
        assert compute_affected_products(repo, changed_files=changed) == ["billing/invoices"]

    # Transitive consumes propagation still works when upstream product deps change,
    # without marking unrelated billing/invoices
    assert compute_affected_products(
        repo, changed_files=["products/sales/orders/pyproject.toml"]
    ) == ["sales/orders", "serving/catalog_api"]

    # Root pyproject.toml / uv.lock changes alone do not trigger isolated products
    assert compute_affected_products(repo, changed_files=["pyproject.toml"]) == []
    assert compute_affected_products(repo, changed_files=["uv.lock"]) == []
    assert compute_affected_products(
        repo,
        changed_files=["pyproject.toml", "products/billing/invoices/pyproject.toml"],
    ) == ["billing/invoices"]

    # Shared-root product without its own pyproject.toml IS impacted by root pyproject.toml/uv.lock
    # (and propagates transitively to its consumers), while unrelated isolated products are not
    legacy_dir = repo / "products" / "core" / "legacy"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "data-product.yaml").write_text(
        yaml.safe_dump(
            {
                "apiVersion": "dpf.dev/v1alpha1",
                "kind": "DataProduct",
                "managed": False,
                "metadata": {"name": "legacy", "domain": "core", "owner": "@t", "tags": ["a"]},
                "capabilities": {
                    "transformation": {
                        "provider": "dbt",
                        "marts": [{"name": "mart_legacy", "contract": {"uniqueKey": ["id"]}}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert compute_affected_products(repo, changed_files=["pyproject.toml"]) == ["core/legacy"]
    assert compute_affected_products(repo, changed_files=["uv.lock"]) == ["core/legacy"]

    # platform.yaml remains a true global trigger across all products
    assert compute_affected_products(repo, changed_files=["platform.yaml"]) == [
        "billing/invoices",
        "core/legacy",
        "sales/orders",
        "serving/catalog_api",
    ]
