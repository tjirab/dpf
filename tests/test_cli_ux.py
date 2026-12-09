from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dpf.cli import main
from dpf.runner import collect_doctor_checks, run_product_dev
from dpf.ux import EXIT_RUNTIME_ERROR, EXIT_VALIDATION_ERROR, should_prompt


def test_should_prompt_logic(monkeypatch: pytest.MonkeyPatch) -> None:
    assert should_prompt(True, json_output=True) is False
    assert should_prompt(True) is True
    assert should_prompt(False) is False
    monkeypatch.setattr("dpf.ux.sys.stdin.isatty", lambda: True)
    assert should_prompt(None) is True


def test_interactive_init_and_add_prompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"

    # Non-interactive add without PRODUCT argument fails cleanly
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    missing_arg = runner.invoke(main, ["add", "--non-interactive", "--path", str(repo)])
    assert missing_arg.exit_code != 0
    assert "Missing argument" in missing_arg.output

    # Interactive init in fresh directory
    repo2 = tmp_path / "interactive_repo"
    prompt_answers = iter(["custom-plat", "postgres"])
    confirm_answers = iter([False])  # generate_codeowners = False
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(prompt_answers))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: next(confirm_answers))

    res_init = runner.invoke(main, ["init", "--interactive", "--path", str(repo2)])
    assert res_init.exit_code == 0, res_init.output
    plat = yaml.safe_load((repo2 / "platform.yaml").read_text(encoding="utf-8"))
    assert plat["metadata"]["name"] == "custom-plat"
    assert plat["defaults"]["prodEngine"] == "postgres"
    assert plat["policies"]["generateCodeowners"] is False

    # Interactive add with verified source
    add_prompts = iter(
        [
            "billing/invoices",
            "@acme/billing",
            "tier-1,finance",
            "verified",
            "stripe",
            "invoices,customers",
            "0 * * * *",
        ]
    )
    add_confirms = iter([True, True, True])  # ingest, transform, export
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(add_prompts))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: next(add_confirms))

    res_add = runner.invoke(main, ["add", "--interactive", "--path", str(repo2)])
    assert res_add.exit_code == 0, res_add.output
    dp = yaml.safe_load(
        (repo2 / "products" / "billing" / "invoices" / "data-product.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert dp["capabilities"]["ingestion"]["source"]["type"] == "verified"
    assert dp["capabilities"]["ingestion"]["source"]["resources"] == ["invoices", "customers"]


def test_diff_and_json_outputs_across_sync_check_and_status(tmp_path: Path) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"

    # Missing platform.yaml JSON errors
    res_missing_check = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert res_missing_check.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_missing_check.output)["ok"] is False

    res_missing_status = runner.invoke(main, ["status", "--json", "--path", str(repo)])
    assert res_missing_status.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_missing_status.output)["ok"] is False

    res_missing_status_human = runner.invoke(main, ["status", "--path", str(repo)])
    assert res_missing_status_human.exit_code == EXIT_RUNTIME_ERROR

    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["add", "billing/invoices", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["add", "sales/orders", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["eject", "sales/orders", "--path", str(repo)]).exit_code == 0

    # Clean check --json and clean status table
    clean_check = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert clean_check.exit_code == 0, clean_check.output
    assert json.loads(clean_check.output)["ok"] is True

    clean_status = runner.invoke(main, ["status", "--path", str(repo)])
    assert clean_status.exit_code == 0
    assert "clean" in clean_status.output

    # Introduce drift in billing/invoices
    managed_file = repo / "products" / "billing" / "invoices" / "ingest" / "pipeline.py"
    managed_file.write_text(
        managed_file.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8"
    )

    # check --diff
    res_check_diff = runner.invoke(main, ["check", "--diff", "--path", str(repo)])
    assert res_check_diff.exit_code == EXIT_VALIDATION_ERROR
    assert "Managed drift detected" in res_check_diff.output
    assert "# drift" in res_check_diff.output

    # check --json
    res_check_json = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert res_check_json.exit_code == EXIT_VALIDATION_ERROR
    payload = json.loads(res_check_json.output)
    assert payload["ok"] is False
    assert len(payload["drift_issues"]) == 1

    # sync --dry-run --diff
    res_sync_diff = runner.invoke(main, ["sync", "--dry-run", "--diff", "--path", str(repo)])
    assert res_sync_diff.exit_code == 0
    assert "--- a/products/billing/invoices/ingest/pipeline.py" in res_sync_diff.output

    # sync --dry-run --json
    res_sync_json = runner.invoke(main, ["sync", "--dry-run", "--json", "--path", str(repo)])
    assert res_sync_json.exit_code == 0
    sync_payload = json.loads(res_sync_json.output)
    assert sync_payload["counts"]["update"] == 1
    assert sync_payload["actions"][0]["action"] == "update"

    # status (table + JSON) with managed/drifted/ejected/policy error
    plat = yaml.safe_load((repo / "platform.yaml").read_text(encoding="utf-8"))
    plat["policies"]["allowedExportDestinations"] = ["s3"]
    (repo / "platform.yaml").write_text(yaml.safe_dump(plat, sort_keys=False), encoding="utf-8")

    res_status = runner.invoke(main, ["status", "--path", str(repo)])
    assert res_status.exit_code == 0, res_status.output
    assert "billing/invoices" in res_status.output
    assert "sales/orders" in res_status.output

    res_status_json = runner.invoke(main, ["status", "--json", "--path", str(repo)])
    assert res_status_json.exit_code == 0
    status_data = json.loads(res_status_json.output)
    by_name = {p["product"]: p for p in status_data["products"]}
    assert by_name["billing/invoices"]["drift_count"] == 1
    assert by_name["billing/invoices"]["policy_count"] == 1
    assert by_name["sales/orders"]["managed"] is False

    # sync fails cleanly with policy JSON and Rich panel
    res_sync_pol_json = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_sync_pol_json.exit_code == EXIT_VALIDATION_ERROR
    assert json.loads(res_sync_pol_json.output)["ok"] is False

    res_sync_pol = runner.invoke(main, ["sync", "--path", str(repo)])
    assert res_sync_pol.exit_code == EXIT_VALIDATION_ERROR
    assert "Policy validation failed" in res_sync_pol.output


def test_doctor_command_and_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0

    # Missing .venv in workspace triggers failure exit code
    res_fail = runner.invoke(main, ["doctor", "--path", str(repo)])
    assert res_fail.exit_code == EXIT_RUNTIME_ERROR
    assert "workspace .venv" in res_fail.output

    res_fail_json = runner.invoke(main, ["doctor", "--json", "--path", str(repo)])
    assert res_fail_json.exit_code == EXIT_RUNTIME_ERROR
    assert json.loads(res_fail_json.output)["ok"] is False

    # Simulate valid .venv and installed packages + missing binary branch
    venv_py = repo / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    class _Proc:
        def __init__(self, rc: int, stdout: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout

    def fake_run(cmd, **kwargs):
        cmd_str = " ".join(str(c) for c in cmd)
        if "sqlmesh" in cmd_str:
            return _Proc(1)
        return _Proc(0, "1.0.0")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_run)
    checks = collect_doctor_checks(repo)
    assert any(c.name == "dlt" and c.ok for c in checks)
    assert any(c.name == "sqlmesh" and not c.ok for c in checks)

    # All OK case + old python / missing binary branch
    monkeypatch.setattr("dpf.runner.subprocess.run", lambda *a, **kw: _Proc(0, "1.0.0"))
    res_ok = runner.invoke(main, ["doctor", "--path", str(repo)])
    assert res_ok.exit_code == 0, res_ok.output

    monkeypatch.setattr("dpf.runner.shutil.which", lambda name: None)
    checks_no_bins = collect_doctor_checks(tmp_path / "empty")
    assert any(c.name == "uv" and not c.ok for c in checks_no_bins)


def test_dev_step_progress_verbose_and_failure_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert runner.invoke(main, ["add", "billing/invoices", "--path", str(repo)]).exit_code == 0

    db_path = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"

    class _OkProc:
        stdout = json.dumps({"invoices": {"id": "VARCHAR"}})

    def fake_ok(cmd, **kwargs):
        if str(cmd[1]).endswith("ingest/pipeline.py"):
            db_path.parent.mkdir(parents=True, exist_ok=True)
            db_path.write_text("stub", encoding="utf-8")
        return _OkProc()

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_ok)
    res_ok = runner.invoke(main, ["dev", "billing/invoices", "--path", str(repo)])
    assert res_ok.exit_code == 0, res_ok.output
    assert "[1/5]" in res_ok.output
    assert "Dev run complete: billing/invoices" in res_ok.output

    # Verbose direct helper call without callbacks
    run_product_dev(repo, "billing/invoices", skip_ingest=True, skip_export=True, verbose=True)

    # Failure panel on DevStepError
    def fake_fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, output="boom stdout", stderr="boom stderr")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_fail)
    res_fail = runner.invoke(main, ["dev", "billing/invoices", "--path", str(repo)])
    assert res_fail.exit_code == EXIT_RUNTIME_ERROR
    assert "Dev step failed: Ingest (dlt)" in res_fail.output
    assert "boom stderr" in res_fail.output


def test_plugins_json_and_shell_completion() -> None:
    runner = CliRunner()
    res_plugins = runner.invoke(main, ["plugins", "--json"])
    assert res_plugins.exit_code == 0, res_plugins.output
    items = json.loads(res_plugins.output)
    assert any(i["name"] == "codeowners" for i in items)

    for shell in ("bash", "zsh", "fish"):
        res_comp = runner.invoke(main, ["completion", shell])
        assert res_comp.exit_code == 0, res_comp.output
        assert "_DPF_COMPLETE" in res_comp.output
