from __future__ import annotations

import io
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner
from rich.console import Console

from dpf.cli import main
from dpf.runner import collect_doctor_checks, run_product_dev
from dpf.ux import (
    EXIT_RUNTIME_ERROR,
    EXIT_VALIDATION_ERROR,
    SelectOption,
    _can_use_tui,
    _open_key_reader,
    _read_key_from_tty,
    prompt_init_options,
    select_many,
    select_one,
    should_prompt,
)


def test_should_prompt_logic(monkeypatch: pytest.MonkeyPatch) -> None:
    assert should_prompt(True, json_output=True) is False
    assert should_prompt(True, output_format="txt") is False
    assert should_prompt(True, output_format="json") is False
    assert should_prompt(True) is True
    assert should_prompt(False) is False
    monkeypatch.setattr("dpf.ux.sys.stdin.isatty", lambda: True)
    assert should_prompt(None) is True
    assert should_prompt(None, output_format="txt") is False


def test_interactive_init_and_add_prompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    repo = tmp_path / "monorepo"

    # Non-interactive product add without PRODUCT argument fails cleanly
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    missing_arg = runner.invoke(
        main, ["product", "add", "--non-interactive", "--path", str(repo)]
    )
    assert missing_arg.exit_code != 0
    assert "Missing argument" in missing_arg.output

    # Explicit PRODUCT skips wizard unless --interactive is passed
    monkeypatch.setattr(
        "dpf.ux.Prompt.ask",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Prompt should not run")),
    )
    monkeypatch.setattr("dpf.ux.sys.stdin.isatty", lambda: True)
    res_skip = runner.invoke(
        main, ["product", "add", "sales/orders", "--no-install", "--path", str(repo)]
    )
    assert res_skip.exit_code == 0, res_skip.output

    # Interactive init in fresh directory
    repo2 = tmp_path / "interactive_repo"
    prompt_answers = iter(
        [
            "custom-plat",
            "postgres",
            "sqlmesh",
            "require_owner,require_domain_tag,require_mart_contracts",
        ]
    )
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(prompt_answers))

    res_init = runner.invoke(main, ["init", "--interactive", "--path", str(repo2)])
    assert res_init.exit_code == 0, res_init.output
    assert "Welcome to Data Product Factory" in res_init.output
    assert "Platform initialized" in res_init.output
    plat = yaml.safe_load((repo2 / "platform.yaml").read_text(encoding="utf-8"))
    assert plat["metadata"]["name"] == "custom-plat"
    assert plat["defaults"]["prodEngine"] == "postgres"
    assert plat["providers"]["transformation"] == {"allowed": ["sqlmesh"], "default": "sqlmesh"}
    assert plat["policies"]["generateCodeowners"] is False

    # Interactive product add with verified source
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
    add_confirms = iter(
        [True, True, True, False, False, False]
    )  # ingest, transform, export, bi, api, install_deps
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(add_prompts))
    monkeypatch.setattr("dpf.ux.Confirm.ask", lambda *a, **kw: next(add_confirms))

    res_add = runner.invoke(main, ["product", "add", "--interactive", "--path", str(repo2)])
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

    res_missing_check_txt = runner.invoke(main, ["check", "-o", "txt", "--path", str(repo)])
    assert res_missing_check_txt.exit_code == EXIT_RUNTIME_ERROR
    assert res_missing_check_txt.output.startswith("ERROR\t")

    res_missing_status_txt = runner.invoke(main, ["status", "-o", "txt", "--path", str(repo)])
    assert res_missing_status_txt.exit_code == EXIT_RUNTIME_ERROR
    assert res_missing_status_txt.output.startswith("ERROR\t")

    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    assert (
        runner.invoke(main, ["product", "add", "sales/orders", "--path", str(repo)]).exit_code == 0
    )
    assert (
        runner.invoke(main, ["product", "eject", "sales/orders", "--path", str(repo)]).exit_code
        == 0
    )

    # Clean check --json, -o txt, and clean status table / txt
    clean_check = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert clean_check.exit_code == 0, clean_check.output
    assert json.loads(clean_check.output)["ok"] is True

    clean_check_txt = runner.invoke(main, ["check", "-o", "txt", "--path", str(repo)])
    assert clean_check_txt.exit_code == 0
    assert clean_check_txt.output.startswith("OK\tproducts=2")

    clean_status = runner.invoke(main, ["status", "--path", str(repo)])
    assert clean_status.exit_code == 0
    assert "clean" in clean_status.output

    clean_status_txt = runner.invoke(main, ["status", "-o", "txt", "--path", str(repo)])
    assert clean_status_txt.exit_code == 0
    assert "billing/invoices\t" in clean_status_txt.output
    assert "ingest:dlt" in clean_status_txt.output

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

    # check --json and -o txt
    res_check_json = runner.invoke(main, ["check", "--json", "--path", str(repo)])
    assert res_check_json.exit_code == EXIT_VALIDATION_ERROR
    payload = json.loads(res_check_json.output)
    assert payload["ok"] is False
    assert len(payload["drift_issues"]) == 1

    res_check_txt = runner.invoke(main, ["check", "-o", "txt", "--path", str(repo)])
    assert res_check_txt.exit_code == EXIT_VALIDATION_ERROR
    assert "DRIFT\tproducts/billing/invoices/ingest/pipeline.py" in res_check_txt.output

    # sync --dry-run --diff and -o txt
    res_sync_diff = runner.invoke(main, ["sync", "--dry-run", "--diff", "--path", str(repo)])
    assert res_sync_diff.exit_code == 0
    assert "--- a/products/billing/invoices/ingest/pipeline.py" in res_sync_diff.output

    res_sync_txt = runner.invoke(main, ["sync", "--dry-run", "-o", "txt", "--path", str(repo)])
    assert res_sync_txt.exit_code == 0
    assert "update\tmanaged\tproducts/billing/invoices/ingest/pipeline.py" in res_sync_txt.output
    assert "SUMMARY\tcreated=0\tupdated=1" in res_sync_txt.output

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

    # sync fails cleanly with policy JSON, txt, and Rich panel
    res_sync_pol_json = runner.invoke(main, ["sync", "--json", "--path", str(repo)])
    assert res_sync_pol_json.exit_code == EXIT_VALIDATION_ERROR
    assert json.loads(res_sync_pol_json.output)["ok"] is False

    res_sync_pol_txt = runner.invoke(main, ["sync", "-o", "txt", "--path", str(repo)])
    assert res_sync_pol_txt.exit_code == EXIT_VALIDATION_ERROR
    assert res_sync_pol_txt.output.startswith("POLICY\t")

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

    res_fail_txt = runner.invoke(main, ["doctor", "-o", "txt", "--path", str(repo)])
    assert res_fail_txt.exit_code == EXIT_RUNTIME_ERROR
    assert "FAIL\ttoolchain\tworkspace .venv" in res_fail_txt.output

    # Simulate valid root + product .venv and installed packages + missing binary branch
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )
    venv_py = repo / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    # Missing product .venv fails doctor check
    checks_no_prod_venv = collect_doctor_checks(repo)
    assert any(c.name == "billing/invoices .venv" and not c.ok for c in checks_no_prod_venv)

    prod_venv_py = repo / "products" / "billing" / "invoices" / ".venv" / "bin" / "python"
    prod_venv_py.parent.mkdir(parents=True)
    prod_venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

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
    assert any(c.name == "billing/invoices:dlt" and c.ok for c in checks)
    assert any(c.name == "billing/invoices:sqlmesh" and not c.ok for c in checks)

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
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    venv_py = repo / "products" / "billing" / "invoices" / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n", encoding="utf-8")

    db_path = repo / "products" / "billing" / "invoices" / "local_data" / "warehouse.duckdb"

    class _OkProc:
        def __init__(self, stdout: str = "") -> None:
            self.returncode = 0
            self.stdout = stdout

    def fake_ok(cmd, **kwargs):
        if len(cmd) >= 3 and cmd[1] == "-c" and "importlib.metadata" in cmd[2]:
            return _OkProc(stdout="[]")
        if len(cmd) >= 2 and cmd[1] == "-c":
            return _OkProc(stdout=json.dumps({"invoices": {"id": "VARCHAR"}}))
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
        if len(cmd) >= 3 and cmd[1] == "-c" and "importlib.metadata" in cmd[2]:
            return _OkProc(stdout="[]")
        raise subprocess.CalledProcessError(1, cmd, output="boom stdout", stderr="boom stderr")

    monkeypatch.setattr("dpf.runner.subprocess.run", fake_fail)
    res_fail = runner.invoke(main, ["dev", "billing/invoices", "--path", str(repo)])
    assert res_fail.exit_code == EXIT_RUNTIME_ERROR
    assert "Dev step failed: Ingest (dlt)" in res_fail.output
    assert "boom stderr" in res_fail.output


def test_plugins_and_affected_output_formats(tmp_path: Path) -> None:
    runner = CliRunner()
    # plugins table, txt, json
    res_plugins_tbl = runner.invoke(main, ["plugins"])
    assert res_plugins_tbl.exit_code == 0, res_plugins_tbl.output
    assert "dpf plugins" in res_plugins_tbl.output
    assert "codeowners" in res_plugins_tbl.output

    res_plugins_txt = runner.invoke(main, ["plugins", "-o", "txt"])
    assert res_plugins_txt.exit_code == 0
    assert "dpf.workspace.providers\tcodeowners\tentry_point:dpf" in res_plugins_txt.output

    res_plugins = runner.invoke(main, ["plugins", "--json"])
    assert res_plugins.exit_code == 0, res_plugins.output
    plugins_payload = json.loads(res_plugins.output)
    assert plugins_payload["ok"] is True
    assert any(i["name"] == "codeowners" for i in plugins_payload["plugins"])

    # affected table (empty + non-empty) and txt
    repo = tmp_path / "monorepo"
    assert runner.invoke(main, ["init", "acme", "--path", str(repo)]).exit_code == 0
    assert (
        runner.invoke(main, ["product", "add", "billing/invoices", "--path", str(repo)]).exit_code
        == 0
    )

    res_aff_empty = runner.invoke(
        main, ["affected", "--path", str(repo), "--changed-file", "README.md"]
    )
    assert res_aff_empty.exit_code == 0
    assert "No affected data products" in res_aff_empty.output

    res_aff_tbl = runner.invoke(
        main,
        ["affected", "--path", str(repo), "--changed-file", "platform.yaml"],
    )
    assert res_aff_tbl.exit_code == 0
    assert "dpf affected" in res_aff_tbl.output
    assert "billing/invoices" in res_aff_tbl.output

    res_aff_txt = runner.invoke(
        main,
        ["affected", "-o", "txt", "--path", str(repo), "--changed-file", "platform.yaml"],
    )
    assert res_aff_txt.exit_code == 0
    assert res_aff_txt.output.strip() == "billing/invoices"

    for shell in ("bash", "zsh", "fish"):
        res_comp = runner.invoke(main, ["completion", shell])
        assert res_comp.exit_code == 0, res_comp.output
        assert "_DPF_COMPLETE" in res_comp.output


def test_tui_key_reader_and_tty_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    r_fd, w_fd = os.pipe()
    try:
        sequences = [
            (b"\x1b[A", "UP"),
            (b"\x1b[B", "DOWN"),
            (b"\x1b[C", "RIGHT"),
            (b"\x1b[D", "LEFT"),
            (b"\x1b[Z", "UNKNOWN"),
            (b"\x1bx", "ESC"),
            (b"\x1b", "ESC"),
            (b"\r", "ENTER"),
            (b"\n", "ENTER"),
            (b" ", "SPACE"),
            (b"\x03", "CTRL_C"),
            (b"k", "UP"),
            (b"j", "DOWN"),
            (b"a", "ALL"),
            (b"z", "UNKNOWN"),
        ]
        for raw, expected in sequences:
            os.write(w_fd, raw)
            assert _read_key_from_tty(r_fd) == expected
    finally:
        os.close(r_fd)
        os.close(w_fd)

    # _can_use_tui branches
    monkeypatch.setattr("dpf.ux.sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("dpf.ux.sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("dpf.ux.sys.stdin.fileno", lambda: 0)
    assert _can_use_tui() is True

    def _no_fileno() -> int:
        raise OSError("no fd")

    monkeypatch.setattr("dpf.ux.sys.stdin.fileno", _no_fileno)
    assert _can_use_tui() is False

    monkeypatch.setattr("dpf.ux.sys.stdin.isatty", lambda: False)
    assert _can_use_tui() is False

    monkeypatch.setattr("dpf.ux._TERMIOS", None)
    assert _can_use_tui() is False


def test_open_key_reader_restores_termios(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _FakeTermios:
        TCSADRAIN = 1

        @staticmethod
        def tcgetattr(fd: int) -> list[int]:
            calls.append(f"get:{fd}")
            return [1, 2, 3]

        @staticmethod
        def tcsetattr(fd: int, when: int, attrs: list[int]) -> None:
            calls.append(f"set:{fd}:{when}:{attrs}")

    class _FakeTty:
        @staticmethod
        def setcbreak(fd: int) -> None:
            calls.append(f"cbreak:{fd}")

    monkeypatch.setattr("dpf.ux._TERMIOS", _FakeTermios)
    monkeypatch.setattr("dpf.ux._TTY", _FakeTty)
    monkeypatch.setattr("dpf.ux.sys.stdin.fileno", lambda: 7)
    monkeypatch.setattr("dpf.ux._read_key_from_tty", lambda fd: "ENTER")

    with _open_key_reader() as read_key:
        assert read_key() == "ENTER"

    assert calls == ["get:7", "cbreak:7", "set:7:1:[1, 2, 3]"]


def test_select_one_and_select_many_tui_interactions(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = io.StringIO()
    out = Console(file=buf, force_terminal=False)
    opts = [
        SelectOption("snowflake", "snowflake", "Snowflake"),
        SelectOption("bigquery", "bigquery", "BigQuery"),
        SelectOption("postgres", "postgres", "Postgres"),
    ]

    # Navigate DOWN, DOWN, UP, ignore UNKNOWN, ENTER -> bigquery
    keys = iter(["DOWN", "DOWN", "UP", "UNKNOWN", "ENTER"])
    chosen = select_one(
        "Warehouse",
        opts,
        default="snowflake",
        console=out,
        key_reader=lambda: next(keys),
    )
    assert chosen == "bigquery"
    assert "Warehouse: bigquery" in buf.getvalue()

    # ESC aborts
    with pytest.raises(click.Abort):
        select_one("Warehouse", opts, console=out, key_reader=lambda: "ESC")

    # select_many: toggle all on, toggle all off, hit ENTER below min_selected,
    # move DOWN, SPACE to check second, UP, SPACE to check first, UNKNOWN, ENTER
    cb_opts = [
        SelectOption("sqlmesh", "sqlmesh", "SQLMesh", checked=True),
        SelectOption("dbt", "dbt", "dbt-core", checked=False),
    ]
    cb_keys = iter(["ALL", "ALL", "ENTER", "DOWN", "SPACE", "UP", "SPACE", "UNKNOWN", "ENTER"])
    chosen_many = select_many(
        "Engines",
        cb_opts,
        min_selected=1,
        console=out,
        key_reader=lambda: next(cb_keys),
    )
    assert chosen_many == ["sqlmesh", "dbt"]

    # SPACE unchecks already-selected item
    cb_keys2 = iter(["SPACE", "DOWN", "SPACE", "ENTER"])
    chosen_many2 = select_many(
        "Engines",
        cb_opts,
        defaults=["sqlmesh"],
        min_selected=1,
        console=out,
        key_reader=lambda: next(cb_keys2),
    )
    assert chosen_many2 == ["dbt"]

    # Fallback validation: invalid choice, empty when min_selected=1, "none" when min_selected=0
    fb_answers = iter(["invalid_opt", "none", "sqlmesh", "none"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(fb_answers))
    monkeypatch.setattr("dpf.ux._can_use_tui", lambda: False)
    assert select_many("Engines", cb_opts, min_selected=1, console=out) == ["sqlmesh"]
    assert "Invalid choice(s): invalid_opt" in buf.getvalue()
    assert "Select at least 1 option(s)." in buf.getvalue()
    assert select_many("Optional", cb_opts, min_selected=0, console=out) == []


def test_init_interactive_tui_mode_and_policy_checkboxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = tmp_path / "tui_repo"

    # Simulate real TTY mode via _can_use_tui + _open_key_reader
    monkeypatch.setattr("dpf.ux._can_use_tui", lambda: True)
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: "tui-platform")

    # 1. Prod engine: default snowflake -> DOWN -> bigquery -> ENTER
    # 2. Transform engines: default [sqlmesh] -> DOWN -> SPACE (add dbt) -> ENTER
    # 3. Default transform: default sqlmesh -> DOWN -> dbt -> ENTER
    # 4. Platform features: [codeowners, _, _, require_owner, require_domain_tag, mart_contracts]
    #    -> SPACE (uncheck codeowners) -> DOWN -> SPACE (check dagster)
    #    -> DOWN -> SPACE (check catalog) -> ENTER
    menu_scripts = iter(
        [
            iter(["DOWN", "ENTER"]),
            iter(["DOWN", "SPACE", "ENTER"]),
            iter(["DOWN", "ENTER"]),
            iter(["SPACE", "DOWN", "SPACE", "DOWN", "SPACE", "ENTER"]),
        ]
    )

    @contextmanager
    def _fake_open_key_reader():
        script = next(menu_scripts)
        yield lambda: next(script)

    monkeypatch.setattr("dpf.ux._open_key_reader", _fake_open_key_reader)

    res = runner.invoke(main, ["init", "--interactive", "--path", str(repo)])
    assert res.exit_code == 0, res.output

    plat = yaml.safe_load((repo / "platform.yaml").read_text(encoding="utf-8"))
    assert plat["metadata"]["name"] == "tui-platform"
    assert plat["defaults"]["prodEngine"] == "bigquery"
    assert plat["providers"]["transformation"] == {"allowed": ["sqlmesh", "dbt"], "default": "dbt"}
    assert plat["policies"]["generateCodeowners"] is False
    assert plat["policies"]["generateDagster"] is True
    assert plat["policies"]["generateCatalog"] is True
    assert (repo / "orchestration" / "dagster_definitions.py").is_file()
    assert (repo / "catalog" / "catalog.yaml").is_file()

    # Direct prompt_init_options test when transform_engine='both' and default not in selected
    monkeypatch.setattr("dpf.ux._can_use_tui", lambda: False)
    direct_answers = iter(["plat-d", "snowflake", "sqlmesh,dbt", "sqlmesh", "generate_codeowners"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(direct_answers))
    opts = prompt_init_options("plat-d", "snowflake", transform_engine="both")
    assert opts["allowed_transforms"] == ["sqlmesh", "dbt"]
    assert opts["default_transform"] == "sqlmesh"

    direct_answers2 = iter(["plat-e", "snowflake", "dbt", "generate_codeowners"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(direct_answers2))
    opts2 = prompt_init_options("plat-e", "snowflake", allowed_transforms=["sqlmesh", "dbt"])
    assert opts2["default_transform"] == "dbt"

    direct_answers3 = iter(["plat-f", "snowflake", "dbt", "generate_codeowners"])
    monkeypatch.setattr("dpf.ux.Prompt.ask", lambda *a, **kw: next(direct_answers3))
    opts3 = prompt_init_options("plat-f", "snowflake", transform_engine="dbt")
    assert opts3["allowed_transforms"] == ["dbt"]
    assert opts3["default_transform"] == "dbt"
