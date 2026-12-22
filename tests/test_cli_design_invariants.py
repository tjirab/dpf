"""Automated design-invariant tests preventing CLI surface, flag, and contract drift."""

from __future__ import annotations

import json
from pathlib import Path

import click
import pytest
from click.testing import CliRunner
from conftest import DpfCli

from dpf.cli import main
from dpf.cli.shared import COMMAND_SECTIONS

_EXPECTED_TOP_LEVEL_COMMANDS = {
    "init",
    "sync",
    "check",
    "affected",
    "product",
    "dev",
    "status",
    "doctor",
    "lineage",
    "explore",
    "plugins",
    "upgrade",
    "completion",
}

_REMOVED_TOP_LEVEL_COMMANDS = {
    "debug",
    "info",
    "capture-schema",
    "add",
    "update",
    "remove",
    "eject",
    "adopt",
    "capability",
    "mart",
    "consume",
    "source",
    "export-target",
}

_EXPECTED_PRODUCT_SUBCOMMANDS = {
    "add": None,
    "adopt": None,
    "update": None,
    "remove": None,
    "eject": None,
    "capability": {"add", "remove"},
    "mart": {"add", "remove"},
    "consume": {"add", "remove"},
    "source": {"add", "remove", "add-resource", "remove-resource"},
    "export-target": {"add", "remove"},
}

_ALLOWED_UPDATE_PARAM_NAMES = {
    "product_id",
    "owner",
    "add_tags",
    "remove_tags",
    "schedule",
    "bi_title",
    "bi_port",
    "api_title",
    "api_port",
    "interactive",
    "root_dir",
    "dry_run",
    "show_diff",
    "do_sync",
    "prune",
    "output_fmt",
    "as_json",
}


def _iter_commands(
    group: click.Command, prefix: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], click.Command]]:
    items: list[tuple[tuple[str, ...], click.Command]] = [(prefix or ("dpf",), group)]
    if isinstance(group, click.Group):
        for name, sub in sorted(group.commands.items()):
            items.extend(_iter_commands(sub, (*prefix, name)))
    return items


def test_top_level_cli_surface_and_help_sections() -> None:
    actual = set(main.commands)
    assert actual == _EXPECTED_TOP_LEVEL_COMMANDS
    assert actual.isdisjoint(_REMOVED_TOP_LEVEL_COMMANDS)

    section_commands = [cmd for _, cmds in COMMAND_SECTIONS for cmd in cmds]
    assert len(section_commands) == len(set(section_commands))
    assert set(section_commands) == _EXPECTED_TOP_LEVEL_COMMANDS

    res = CliRunner().invoke(main, ["--help"])
    assert res.exit_code == 0, res.output
    for title, _ in COMMAND_SECTIONS:
        assert f"{title}:" in res.output


def test_product_group_hierarchy_and_slim_update_flags() -> None:
    product_group = main.commands["product"]
    assert isinstance(product_group, click.Group)
    assert set(product_group.commands) == set(_EXPECTED_PRODUCT_SUBCOMMANDS)

    for sub_name, nested in _EXPECTED_PRODUCT_SUBCOMMANDS.items():
        sub_cmd = product_group.commands[sub_name]
        if nested is None:
            assert not isinstance(sub_cmd, click.Group)
        else:
            assert isinstance(sub_cmd, click.Group)
            assert set(sub_cmd.commands) == nested

    update_cmd = product_group.commands["update"]
    actual_params = {p.name for p in update_cmd.params}
    assert actual_params == _ALLOWED_UPDATE_PARAM_NAMES
    forbidden_flags = {
        "--add-capability",
        "--remove-capability",
        "--add-consume",
        "--remove-consume",
        "--transform-engine",
        "--mart-name",
        "--source-type",
        "--destination",
    }
    all_opts = {opt for p in update_cmd.params for opt in p.opts}
    assert all_opts.isdisjoint(forbidden_flags)


def test_recursive_command_help_path_output_and_dev_flag_conventions() -> None:
    for path, cmd in _iter_commands(main):
        label = " ".join(path)
        assert cmd.help and cmd.help.strip(), f"Missing command help on '{label}'"

        option_flags: set[str] = set()
        output_param: click.Option | None = None
        for param in cmd.params:
            if not isinstance(param, click.Option):
                continue
            option_flags.update(param.opts)
            if set(param.opts) & {"--help", "--version"}:
                continue
            assert param.help and param.help.strip(), (
                f"Missing option help for {param.opts} on '{label}'"
            )
            if "--path" in param.opts and param.default is not None:
                assert param.show_default is True, f"--path missing show_default=True on '{label}'"
            if "--output" in param.opts:
                output_param = param

        if output_param is not None:
            assert isinstance(output_param.type, click.Choice)
            assert tuple(output_param.type.choices) == ("table", "json", "txt")
            assert "--json" in option_flags, f"--output missing --json shortcut on '{label}'"

    dev_cmd = main.commands["dev"]
    dev_opts = {
        opt for p in dev_cmd.params for opt in (*p.opts, *p.secondary_opts)
    }
    assert {"--ingest", "--no-ingest", "--export", "--no-export"}.issubset(dev_opts)
    assert {"--capture-schema", "--no-capture-schema", "--capture-schema-only"}.issubset(dev_opts)
    assert {"--install", "--no-install"}.issubset(dev_opts)
    assert not any(opt.startswith("--skip-") for opt in dev_opts)
    assert "--sync-deps" not in dev_opts
    assert "--no-sync-deps" not in dev_opts


def test_json_envelopes_doctor_shape_and_error_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = DpfCli(runner=CliRunner(), repo=tmp_path / "monorepo")

    init_payload = cli.run_json("init", "acme")
    assert init_payload["ok"] is True
    assert init_payload["platform"] == "acme"

    init_txt_repo = tmp_path / "txt_init_repo"
    init_txt = cli.runner.invoke(
        main, ["init", "acme-txt", "-o", "txt", "--path", str(init_txt_repo)]
    )
    assert init_txt.exit_code == 0, init_txt.output
    assert init_txt.output.startswith("INIT\tacme-txt\tplatform.yaml")
    init_dup = cli.runner.invoke(main, ["init", "acme", "--json", "--path", str(cli.repo)])
    assert init_dup.exit_code != 0
    assert json.loads(init_dup.output)["ok"] is False

    add_payload = cli.run_json("product", "add", "billing/invoices")
    assert add_payload["ok"] is True
    assert add_payload["product"] == "billing/invoices"

    add_txt = cli.runner.invoke(
        main, ["product", "add", "sales/orders", "-o", "txt", "--path", str(cli.repo)]
    )
    assert add_txt.exit_code == 0, add_txt.output
    assert add_txt.output.startswith("ADD\tsales/orders\t")

    for bad_add in (
        ["product", "add", "InvalidName", "--json", "--path", str(cli.repo)],
        ["product", "add", "billing/invoices", "--json", "--path", str(cli.repo)],
    ):
        bad_res = cli.runner.invoke(main, bad_add)
        assert bad_res.exit_code != 0
        assert json.loads(bad_res.output)["ok"] is False

    for args in (
        ("sync", "--dry-run"),
        ("check",),
        ("affected",),
        ("status",),
        ("status", "--platform"),
        ("status", "billing/invoices"),
        ("lineage",),
        ("lineage", "billing/invoices"),
        ("product", "update", "billing/invoices", "--owner", "@acme/billing", "--dry-run"),
        ("product", "remove", "billing/invoices", "--dry-run"),
    ):
        payload = cli.run_json(*args)
        assert isinstance(payload, dict)
        assert payload["ok"] is True

    plugins_res = cli.runner.invoke(main, ["plugins", "--json"])
    assert plugins_res.exit_code == 0, plugins_res.output
    plugins_payload = json.loads(plugins_res.output)
    assert plugins_payload["ok"] is True

    doctor_payload = cli.run_json("doctor", "billing/invoices", "--full", expect=None)
    assert isinstance(doctor_payload["ok"], bool)
    assert doctor_payload["product"]["product"] == "billing/invoices"
    assert {"environment", "env_vars", "git"}.issubset(doctor_payload)
    for chk in doctor_payload["checks"]:
        assert set(chk.keys()) == {"category", "name", "status", "detail", "hint"}

    # Machine-readable errors must never emit Rich panels/tracebacks or trigger TTY prompts
    monkeypatch.setattr("dpf.ux.sys.stdin.isatty", lambda: True)
    empty_repo = tmp_path / "empty"
    empty_repo.mkdir()
    bad_plat_repo = tmp_path / "bad_plat"
    bad_plat_repo.mkdir()
    (bad_plat_repo / "platform.yaml").write_text("not: [valid: yaml", encoding="utf-8")
    for err_args in (
        ["sync", "--path", str(empty_repo)],
        ["check", "--path", str(empty_repo)],
        ["status", "--path", str(empty_repo)],
        ["lineage", "--path", str(empty_repo)],
        ["affected", "--path", str(bad_plat_repo)],
        ["product", "add", "core/item", "--path", str(bad_plat_repo)],
        ["product", "update", "--path", str(cli.repo)],
        ["product", "capability", "add", "billing/invoices", "--path", str(cli.repo)],
    ):
        json_err = cli.runner.invoke(main, [*err_args, "--json"])
        assert json_err.exit_code != 0
        parsed = json.loads(json_err.output)
        assert parsed["ok"] is False
        assert isinstance(parsed["error"], str) and parsed["error"]

        txt_err = cli.runner.invoke(main, [*err_args, "-o", "txt"])
        assert txt_err.exit_code != 0
        assert txt_err.output.startswith("ERROR\t")
        assert "Traceback" not in txt_err.output


@pytest.mark.parametrize(
    "args",
    [
        ("add", "sales/orders"),
        ("update", "billing/invoices", "--owner", "@billing/owners"),
        ("remove", "billing/invoices", "--yes"),
        ("adopt", "legacy", "--owner", "@billing/owners"),
    ],
)
def test_product_corrupt_baseline(dpf_repo: DpfCli, args: tuple[str, ...]) -> None:
    dpf_repo.add()
    legacy = dpf_repo.repo / "legacy"
    legacy.mkdir()
    (legacy / "config.yaml").write_text("model_defaults:\n  dialect: duckdb\n", encoding="utf-8")
    (dpf_repo.repo / ".dpf-baseline.json").write_text("{", encoding="utf-8")

    payload = dpf_repo.run_json("product", *args, expect=1)

    assert payload["ok"] is False
    assert "baseline" in str(payload)


def test_doctor_corrupt_baseline(dpf_repo: DpfCli) -> None:
    (dpf_repo.repo / ".dpf-baseline.json").write_text("{", encoding="utf-8")
    report = dpf_repo.run_json("doctor", expect=None)
    assert "update-baseline" in str(report)
