from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from dpf.cli import main
from dpf.runner import (
    DevStepError,
    ensure_product_environment,
    find_missing_packages,
    find_product,
    required_packages_for_product,
    resolve_python_executable,
    sync_workspace_dependencies,
)
from dpf.ux import EXIT_RUNTIME_ERROR


def test_root_pyproject_deduplicates_duckdb_dependency(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    root_toml = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    deps = root_toml["project"]["dependencies"]
    assert deps.count("duckdb>=1.3.2,<2.0") == 1
    assert "dlt[duckdb,parquet]>=1.4.0" in deps


def test_required_packages_and_find_missing_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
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
            ["product", "add", "sales/orders", "--transform-engine", "dbt", "--path", str(repo)],
        ).exit_code
        == 0
    )

    # Add streamlit BI capability to sales/orders
    manifest_path = repo / "products" / "sales" / "orders" / "data-product.yaml"
    manifest_text = manifest_path.read_text(encoding="utf-8") + "\n  bi:\n    provider: streamlit\n"
    manifest_path.write_text(manifest_text, encoding="utf-8")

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

    # Empty package list
    assert find_missing_packages(sys.executable, []) == []

    # Real python checks (definitely missing fake pkg, definitely present pytest)
    assert find_missing_packages(sys.executable, ["pytest", "nonexistent-dpf-pkg-xyz"]) == [
        "nonexistent-dpf-pkg-xyz"
    ]

    # Non-zero returncode and malformed JSON fall back to all packages missing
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


def test_resolve_python_and_sync_workspace_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    # Override always wins
    assert resolve_python_executable(repo, "/custom/python") == "/custom/python"

    # Missing .venv raises FileNotFoundError instead of falling back to sys.executable
    with pytest.raises(FileNotFoundError, match="Workspace .venv not found"):
        resolve_python_executable(repo)

    venv_py = repo / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    assert resolve_python_executable(repo) == str(venv_py)

    # Missing uv binary raises FileNotFoundError
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: None)
    with pytest.raises(FileNotFoundError, match="uv` executable not found"):
        sync_workspace_dependencies(repo)

    # Active VIRTUAL_ENV is stripped and uv sync failure raises DevStepError
    monkeypatch.setenv("VIRTUAL_ENV", "/some/other/venv")
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: "/usr/local/bin/uv")
    seen_envs: list[dict[str, str]] = []

    def fake_sync_ok(cmd, **kwargs):
        seen_envs.append(dict(kwargs["env"]))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_sync_ok)
    sync_workspace_dependencies(repo)
    assert "VIRTUAL_ENV" not in seen_envs[0]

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
    venv_py = repo / ".venv" / "bin" / "python"
    db_path = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"

    # --no-install fails fast when .venv is missing
    res_no_sync = runner.invoke(
        main, ["dev", "billing/invoices", "--no-install", "--path", str(repo)]
    )
    assert res_no_sync.exit_code != 0
    assert "Workspace .venv not found" in res_no_sync.output

    # When uv sync runs without creating .venv/bin/python, raise FileNotFoundError
    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: "/usr/local/bin/uv")
    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    with pytest.raises(FileNotFoundError, match="was not created"):
        ensure_product_environment(repo, product, sync_deps=True)

    # When uv sync runs and creates .venv/bin/python, `dpf dev` succeeds seamlessly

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
    assert "Syncing workspace dependencies (dlt, sqlmesh, duckdb)" in res_auto.output
    assert "Dev run complete: billing/invoices" in res_auto.output

    # Existing .venv missing `dlt`: --no-install raises RuntimeError, sync_deps=True syncs it
    monkeypatch.setattr("dpf.runner.find_missing_packages", lambda py, pkgs: ["dlt"])
    with pytest.raises(RuntimeError, match="Missing workspace dependencies \\(dlt\\)"):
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

    # `dpf product add --no-install` prints next-step hint when .venv is missing
    res_no_inst = runner.invoke(
        main, ["product", "add", "billing/invoices", "--no-install", "--path", str(repo)]
    )
    assert res_no_inst.exit_code == 0, res_no_inst.output
    assert "Next: run uv sync" in res_no_inst.output

    # `dpf product add --install` runs uv sync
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
    assert uv_calls == [["/usr/local/bin/uv", "sync"]]

    res_add_inst_json = runner.invoke(
        main, ["product", "add", "core/events", "--install", "--json", "--path", str(repo)]
    )
    assert res_add_inst_json.exit_code == 0, res_add_inst_json.output
    assert json.loads(res_add_inst_json.output)["deps_synced"] is True

    # `dpf sync --dry-run --install --json` skips uv sync and reports deps_synced=False
    res_dry_json = runner.invoke(
        main, ["sync", "--dry-run", "--install", "--json", "--path", str(repo)]
    )
    assert res_dry_json.exit_code == 0, res_dry_json.output
    assert json.loads(res_dry_json.output)["deps_synced"] is False

    # `dpf sync --install` (table mode) prints confirmation
    res_sync_table = runner.invoke(main, ["sync", "--install", "--path", str(repo)])
    assert res_sync_table.exit_code == 0, res_sync_table.output
    assert "Workspace dependencies synced." in res_sync_table.output

    # `dpf sync --install --json` runs uv sync and reports deps_synced=True
    res_sync_json = runner.invoke(main, ["sync", "--install", "--json", "--path", str(repo)])
    assert res_sync_json.exit_code == 0, res_sync_json.output
    assert json.loads(res_sync_json.output)["deps_synced"] is True

    # `dpf sync --install` handles DevStepError and missing uv cleanly
    monkeypatch.setattr(
        "dpf.runner.subprocess.run",
        lambda *a, **kw: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, a[0], output="", stderr="sync boom")
        ),
    )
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
